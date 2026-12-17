import threading
import time
from pathlib import Path
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from app.db import Base
from app.models import Setting, now
from app.migration_models import Migration
from app.migration_scheduler import Scheduler, claim_phase
from app import migration_runner as runner
from test_migration import imap_server


@pytest.fixture
def sessions(tmp_path):
    engine = create_engine('sqlite:///' + str(tmp_path/'parallel.sqlite'),
        connect_args={'check_same_thread': False, 'timeout': 30}, pool_size=25)
    @event.listens_for(engine, 'connect')
    def pragmas(connection, _):
        connection.execute('PRAGMA journal_mode=WAL')
        connection.execute('PRAGMA busy_timeout=30000')
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    (tmp_path/'storage').mkdir()
    with factory() as db:
        for key, value in {'imap_parallel_downloads':'2', 'min_free_gb':'0',
                           'work_dir':str(tmp_path/'storage')}.items():
            db.add(Setting(key=key, value=value, encrypted=False))
        db.commit()
    yield factory
    engine.dispose()


def add_jobs(sessions, tmp_path, count):
    from app.security import encrypt
    with sessions() as db:
        jobs = [Migration(id=f'{i:032d}', batch='parallel', account=f'{i}@example.com',
            target=f'{i}@example.com', secret=encrypt('test'), host='localhost', port=993,
            tls='ssl', storage=str(tmp_path/'storage'), use_nas=False, want_tgz=True,
            want_pst=False) for i in range(count)]
        db.add_all(jobs); db.commit()
        return [j.id for j in jobs]


def until(scheduler, condition, timeout=15):
    deadline = time.monotonic()+timeout
    while not condition():
        assert time.monotonic() < deadline, 'Pipeline did not make progress'
        scheduler.step(); time.sleep(.02)


def test_bounded_downloads_fifo_writer_and_live_limit(sessions, tmp_path, monkeypatch):
    ids = add_jobs(sessions, tmp_path, 4)
    started = [threading.Event() for _ in ids]
    release = [threading.Event() for _ in ids]
    packaged = []
    package_gate = threading.Event()
    def process(db, job, phase):
        index = ids.index(job.id)
        if phase == 'DOWNLOAD':
            started[index].set()
            assert release[index].wait(10)
            job.phase = 'PACKAGE'; job.download_ready_at = now(); job.status = 'DOWNLOADED'
        else:
            packaged.append(index)
            assert package_gate.wait(10)
            job.status = 'COMPLETED'
        db.commit()
    monkeypatch.setattr(runner, 'process', process)
    scheduler = Scheduler(sessions)
    try:
        until(scheduler, lambda: started[0].is_set() and started[1].is_set())
        assert not started[2].is_set()
        release[1].set()  # second mailbox downloads before first
        until(scheduler, lambda: packaged == [1] and started[2].is_set())
        assert not release[0].is_set()  # packaging did not wait for the batch
        with sessions() as db:
            db.get(Setting, 'imap_parallel_downloads').value = '1'; db.commit()
        release[2].set()
        until(scheduler, lambda: len(scheduler.downloads) == 1)
        assert not started[3].is_set() and packaged == [1]  # writer still busy
        release[0].set()
        until(scheduler, lambda: started[3].is_set())
        package_gate.set(); release[3].set()
        until(scheduler, lambda: len(packaged) == 4)
        assert packaged == [1, 2, 0, 3]
    finally:
        for gate in release: gate.set()
        package_gate.set(); scheduler.close()


def test_twenty_real_imap_downloads_sqlite_and_packaging(sessions, tmp_path, imap_server, monkeypatch):
    _, connector = imap_server
    ids = add_jobs(sessions, tmp_path, 20)
    with sessions() as db:
        db.get(Setting, 'imap_parallel_downloads').value = '5'; db.commit()
    original = runner.process
    barrier = threading.Barrier(5)
    def process(db, job, phase):
        if phase == 'DOWNLOAD': barrier.wait(timeout=15)
        return original(db, job, connector, phase=phase)
    monkeypatch.setattr(runner, 'process', process)
    scheduler = Scheduler(sessions)
    def finished():
        with sessions() as db:
            return all(j.status == 'COMPLETED' for j in db.scalars(select(Migration)))
    try:
        until(scheduler, finished, timeout=45)
        with sessions() as db:
            jobs = list(db.scalars(select(Migration)))
            assert len(jobs) == 20
            assert all(j.downloaded == 2 and Path(j.tgz_path).is_file() for j in jobs)
    finally: scheduler.close()


@pytest.mark.parametrize('saved', [None,'10','20','bad','0'])
def test_default_serial_queue(sessions,tmp_path,monkeypatch,saved):
    ids = add_jobs(sessions,tmp_path,6)
    with sessions() as db:
        row = db.get(Setting,'imap_parallel_downloads')
        if saved is None: db.delete(row)
        else: row.value = saved
        db.commit()
    gate = threading.Event()
    scheduler = Scheduler(sessions, downloads_only=True)
    monkeypatch.setattr(scheduler,'run',lambda *_: gate.wait(5))
    try:
        scheduler.step()
        scheduler.step()
        with sessions() as db:
            assert list(db.scalars(select(Migration.id).where(Migration.status=='SCANNING'))) == ids[:1]
    finally:
        gate.set()
        scheduler.close()


def test_cancelled_ready_job_not_claimed(sessions, tmp_path):
    job_id = add_jobs(sessions, tmp_path, 1)[0]
    with sessions() as db:
        job = db.get(Migration, job_id)
        job.phase = 'PACKAGE'; job.status = 'DOWNLOADED'; job.cancel = True
        db.commit()
    with sessions() as db: assert claim_phase(db, 'PACKAGE') is None
