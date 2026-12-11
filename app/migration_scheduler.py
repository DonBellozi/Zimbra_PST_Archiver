"""One locked worker: bounded IMAP readers and one shared artifact writer."""
import logging
from concurrent.futures import ThreadPoolExecutor
from sqlalchemy import select, or_, update
from .migration_models import Migration
from .models import now
from .settings import get_all
from . import migration_runner as runner


def claim_phase(db, phase):
    # Serialize against UI cancellation/rescan as well as other claims.
    if db.bind.dialect.name == 'sqlite':
        db.connection().exec_driver_sql('BEGIN IMMEDIATE')
    statuses = runner.READY | ({'DOWNLOADED'} if phase == 'PACKAGE' else set())
    order = (Migration.download_ready_at, Migration.id) if phase == 'PACKAGE' else (Migration.created_at, Migration.id)
    job = db.scalar(select(Migration).where(Migration.phase == phase,
        Migration.status.in_(statuses), Migration.cancel.is_(False),
        or_(Migration.next_try.is_(None), Migration.next_try <= now())).order_by(*order).limit(1))
    if job is None:
        db.commit(); return None
    job.status = 'SCANNING' if phase == 'DOWNLOAD' else 'VERIFYING'
    job.error = None
    job_id = job.id
    db.commit()
    return job_id


class Scheduler:
    def __init__(self, sessions, legacy_step=None):
        self.sessions = sessions
        self.legacy_step = legacy_step
        self.download_pool = ThreadPoolExecutor(max_workers=20, thread_name_prefix='imap')
        self.package_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='package')
        self.downloads = set()
        self.package = None

    def run(self, job_id, phase):
        with self.sessions() as db:
            job = db.get(Migration, job_id)
            try:
                runner.run_claimed(db, job, phase)
            except Exception:
                # A failed database commit must not leave a permanently active job.
                db.rollback()
                db.execute(update(Migration).where(Migration.id == job_id).values(
                    status='QUEUED', stage='Повтор после ошибки рабочего потока'))
                db.commit()
                raise

    @staticmethod
    def result(future):
        try: future.result()
        except Exception:
            # Avoid logging server responses or credentials from exception text.
            logging.error('Background job failed; job checkpoint retained')

    def step(self):
        for future in list(self.downloads):
            if future.done():
                self.result(future); self.downloads.remove(future)
        if self.package is not None and self.package.done():
            self.result(self.package); self.package = None
        with self.sessions() as db:
            try: limit = max(1, min(20, int(get_all(db)['imap_parallel_downloads'])))
            except (ValueError, TypeError): limit = 10
        while len(self.downloads) < limit:
            with self.sessions() as db: job_id = claim_phase(db, 'DOWNLOAD')
            if job_id is None: break
            self.downloads.add(self.download_pool.submit(self.run, job_id, 'DOWNLOAD'))
        if self.package is None:
            with self.sessions() as db: job_id = claim_phase(db, 'PACKAGE')
            if job_id is not None:
                self.package = self.package_pool.submit(self.run, job_id, 'PACKAGE')
            elif self.legacy_step is not None:
                self.package = self.package_pool.submit(self.legacy_step)

    def close(self):
        self.download_pool.shutdown(wait=True)
        self.package_pool.shutdown(wait=True)
