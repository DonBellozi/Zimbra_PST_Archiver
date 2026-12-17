import os
from pathlib import Path
import uuid
from types import SimpleNamespace
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session
from app import worker, imap_source, migration_runner
from app.upgrade import bootstrap
from app.db import Base
from app.models import Job, JobStatus, Setting
from app.migration_models import Migration, MigrationMessage
from app.migration_scheduler import claim_phase
from app.security import encrypt, decrypt
from test_migration import db, new_job, imap_server


def test_resume_part(tmp_path):
    path = tmp_path/'8.eml.part'
    message = b'x'*1048576 + b'final'
    row = SimpleNamespace(validity=1, uid=8, size=len(message), folder='INBOX')
    def fetch(ids, fields):
        if fields[0].startswith('BODY.PEEK[]<0.'):
            return {8:{b'BODY[]<0>':message[:1048576]}}
        raise ConnectionError('reset')
    with pytest.raises(imap_source.SourceChanged):
        imap_source.download_message(SimpleNamespace(fetch=fetch), row, path, lambda _:None)
    def resume(ids, fields):
        assert fields == ['BODY.PEEK[]<1048576.5>']
        return {8:{b'BODY[]<1048576>':b'final'}}
    imap_source.download_message(SimpleNamespace(fetch=resume), row, path, lambda _:None)
    assert path.read_bytes() == message


def test_ssh_resume_local(db, tmp_path):
    path = tmp_path/'work'/'12'/'mailbox.tgz'
    path.parent.mkdir()
    path.write_bytes(b'local')
    job = Job(id=12,account='a@b',status=JobStatus.DOWNLOADING,progress=40,
              tgz_bytes=5,local_tgz=str(path))
    db.add(job); db.commit()
    worker.recover_role(db,'converter')
    assert job.status == JobStatus.DOWNLOADING
    worker.recover_role(db,'ssh')
    worker.process(db, worker.claim(db))
    assert job.status == JobStatus.READY_TO_CONVERT
    assert worker.claim(db) is None
    assert worker.claim(db, True).status == JobStatus.COUNTING


@pytest.mark.skipif(not os.getenv('ZPA_TEST_PG'), reason='requires disposable PostgreSQL')
def test_pg_upgrade_and_claim(tmp_path, imap_server):
    path = tmp_path/'old.db'
    old = create_engine('sqlite:///'+str(path))
    Base.metadata.create_all(old)
    with Session(old, expire_on_commit=False) as db:
        (tmp_path/'nas').mkdir()
        db.add(Setting(key='work_dir',value=str(tmp_path/'scratch'),encrypted=False))
        db.add(Setting(key='min_free_gb',value='0',encrypted=False))
        j = new_job(db,tmp_path)
        j.scan_generation = 1
        db.add(Job(id=12,account='sample@example.com',status=JobStatus.DOWNLOADING,
                   tgz_bytes=6921157534,progress=40))
        db.add(Setting(key='zimbra_password',value=encrypt('synthetic'),encrypted=True))
        db.add(MigrationMessage(migration_id=j.id,folder_key='inbox',folder='INBOX',
            target_folder='Inbox',validity=5,uid=8,received_at=1,size=42,flags='[]',
            generation=1,relative_path='inbox/5/8.eml',sha256='saved'))
        db.commit()
    with old.begin() as conn:
        for table, fields in [('jobs',['rate','transferred']),('imap_migrations',['partial_bytes','activity','rate'])]:
            for field in fields: conn.exec_driver_sql(f'ALTER TABLE {table} DROP COLUMN {field}')
    old.dispose()
    pg = create_engine(os.environ['ZPA_TEST_PG'])
    schema = 'test_'+uuid.uuid4().hex
    with pg.begin() as conn: conn.exec_driver_sql('CREATE SCHEMA '+schema)
    test = create_engine(os.environ['ZPA_TEST_PG'],connect_args={'options':'-c search_path='+schema})
    try:
        for _ in range(2):
            with test.begin() as conn: bootstrap(conn,path)
        with Session(test,expire_on_commit=False) as db, Session(test) as other:
            assert decrypt(db.get(Setting,'zimbra_password').value)=='synthetic'
            assert db.get(Job,12).tgz_bytes==6921157534
            assert db.scalar(select(MigrationMessage.sha256))=='saved'
            account = Job(account='b@c')
            db.add(account); db.commit()
            assert account.id==13
            db.scalar(select(Migration).with_for_update())
            assert claim_phase(other,'DOWNLOAD') is None
            assert worker.claim(other).id == 13
            db.rollback()
            assert claim_phase(other,'DOWNLOAD') == j.id
        with Session(test,expire_on_commit=False) as db:
            job = db.get(Migration,j.id)
            migration_runner.process(db,job,imap_server[1],phase='DOWNLOAD')
            assert isinstance(job.total_bytes, int)
            assert claim_phase(db,'PACKAGE') == j.id
            migration_runner.process(db,job,phase='PACKAGE')
            assert job.status=='COMPLETED' and Path(job.tgz_path).is_file()
            assert job.downloaded==2
    finally:
        test.dispose()
        with pg.begin() as conn: conn.exec_driver_sql('DROP SCHEMA '+schema+' CASCADE')
        pg.dispose()
