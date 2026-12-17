"""One locked worker: bounded IMAP readers and one shared artifact writer."""
import logging
from datetime import timedelta
import traceback


def log_failure(job_id, phase, exc):
    frame = traceback.extract_tb(exc.__traceback__)[-1]
    cause = getattr(exc, 'orig', exc)
    logging.error('job=%s phase=%s error=%s sqlstate=%s location=%s:%s',
                  job_id, phase, type(cause).__name__, getattr(cause, 'sqlstate', '-'),
                  frame.filename, frame.lineno)

from concurrent.futures import ThreadPoolExecutor
from sqlalchemy import select, or_, update
from .migration_models import Migration
from .models import now
from .settings import get_all, MAX_DOWNLOADS
from . import migration_runner as runner


def claim_phase(db, phase):
    statuses = runner.READY | ({'DOWNLOADED'} if phase == 'PACKAGE' else set())
    order = (Migration.download_ready_at, Migration.id) if phase == 'PACKAGE' else (Migration.created_at, Migration.id)
    query = select(Migration).where(Migration.phase == phase,
        Migration.status.in_(statuses), Migration.cancel.is_(False),
        or_(Migration.next_try.is_(None), Migration.next_try <= now())).order_by(*order).limit(1)
    if db.bind.dialect.name == "postgresql":
        query = query.with_for_update(skip_locked=True)
    job = db.scalar(query)
    if job is None:
        db.commit(); return None
    job.activity = now()
    job.rate = None
    job.status = 'SCANNING' if phase == 'DOWNLOAD' else 'VERIFYING'
    job.error = None
    job_id = job.id
    db.commit()
    return job_id


class Scheduler:
    def __init__(self, sessions, legacy_step=None, downloads_only=False):
        self.sessions = sessions
        self.downloads_only = downloads_only
        self.legacy_step = legacy_step
        self.download_pool = ThreadPoolExecutor(max_workers=MAX_DOWNLOADS, thread_name_prefix='imap')
        self.package_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='package')
        self.downloads = set()
        self.package = None

    def run(self, job_id, phase):
        with self.sessions() as db:
            job = db.get(Migration, job_id)
            try:
                runner.run_claimed(db, job, phase)
            except Exception as exc:
                db.rollback()
                log_failure(job_id, phase, exc)
                job = db.get(Migration, job_id, with_for_update=True)
                if job and job.status in runner.ACTIVE:
                    job.retries += 1
                    job.status = 'CANCELLED' if job.cancel else ('QUEUED' if job.retries <= 5 else 'FAILED')
                    job.next_try = now() + timedelta(seconds=min(300, 10 * 2**min(5, job.retries)))
                    job.error = f'Ошибка рабочего процесса {phase}: {type(exc).__name__}'
                    db.commit()

    @staticmethod
    def result(future):
        try: future.result()
        except Exception as exc:
            log_failure('scheduler', 'recovery', exc)
            raise RuntimeError('Worker recovery failed') from None  # container restart recovers abandoned claims

    def step(self):
        for future in list(self.downloads):
            if future.done():
                self.result(future); self.downloads.remove(future)
        if self.package is not None and self.package.done():
            self.result(self.package); self.package = None
        with self.sessions() as db:
            limit = int(get_all(db)['imap_parallel_downloads'])
        while len(self.downloads) < limit:
            with self.sessions() as db: job_id = claim_phase(db, 'DOWNLOAD')
            if job_id is None: break
            self.downloads.add(self.download_pool.submit(self.run, job_id, 'DOWNLOAD'))
        if self.package is None and not self.downloads_only:
            with self.sessions() as db: job_id = claim_phase(db, 'PACKAGE')
            if job_id is not None:
                self.package = self.package_pool.submit(self.run, job_id, 'PACKAGE')
            elif self.legacy_step is not None:
                self.package = self.package_pool.submit(self.legacy_step)

    def close(self):
        self.download_pool.shutdown(wait=True)
        self.package_pool.shutdown(wait=True)
