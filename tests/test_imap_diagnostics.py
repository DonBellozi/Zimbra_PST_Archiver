from types import SimpleNamespace
import pytest
from imapclient import IMAPClient
from app import imap_source as source, migration_runner as runner
from test_migration import db, imap_server, new_job


def test_wire_split_then_complete(db, tmp_path, imap_server):
    state, factory = imap_server
    state.max_batch = 1
    state.messages['INBOX'][12] = b'Subject: three\r\n\r\nthree'
    job = new_job(db, tmp_path)
    runner.process(db, job, factory)
    assert job.status == 'COMPLETED' and job.total == 3


def test_wire_single_failure_persisted_retry(db, tmp_path, imap_server, monkeypatch):
    state, factory = imap_server
    state.messages['INBOX'][12] = b'Subject: three\r\n\r\nthree'
    state.bad_uid = 12
    job = new_job(db, tmp_path)
    original = runner.process
    monkeypatch.setattr(runner, 'process', lambda db, job: original(db, job, factory))
    runner.tick(db)
    assert job.status == 'FAILED' and not job.scanned and not job.tgz_path
    assert 'INBOX' in job.error and 'UID: 12;' in job.error and 'SERVERBUG' in job.error
    state.bad_uid = None
    job.status = 'QUEUED'; db.commit()
    runner.tick(db)
    assert job.status == 'COMPLETED' and job.total == 3


def test_uid_wire_budget():
    uids = list(range(4294960000, 4294960500))
    batches = list(source.uid_batches(uids))
    assert [uid for batch in batches for uid in batch] == uids
    assert all(len(batch) <= 100 and len(','.join(map(str, batch))) + 160 <= 1000 for batch in batches)


def test_abort_not_split_and_cancellation():
    calls = []
    def abort(*args):
        calls.append(1); raise IMAPClient.AbortError('socket closed')
    client = SimpleNamespace(fetch=abort)
    with pytest.raises(source.SourceChanged, match='socket closed'):
        list(source.metadata_batches(client, 'Папка', [1, 2, 3], lambda _: None))
    assert len(calls) == 1
    def cancel(_): raise runner.Cancelled()
    with pytest.raises(runner.Cancelled):
        list(source.metadata_batches(client, 'Папка', [1, 2], cancel))
    assert len(calls) == 1


def test_no_missing_uid_accepted():
    client = SimpleNamespace(fetch=lambda *args: {1: {}})
    with pytest.raises(source.SourceChanged, match='2'):
        list(source.metadata_batches(client, 'Папка', [1, 2], lambda _: None))


@pytest.mark.parametrize('command', ['LIST', 'EXAMINE', 'UID SEARCH ALL', 'UID FETCH BODY.PEEK[]<0.1024>'])
def test_diagnostics_redact_and_bound(command):
    client = SimpleNamespace(_archive_secret='private-password')
    def fail(): raise IMAPClient.Error('NO password=private-password\r\n[SERVERBUG] ' + 'x'*2000)
    with pytest.raises(source.ReadError) as caught:
        source.imap_call(client, command, 'РКС - Отправленные', [123], fail)
    text = str(caught.value)
    assert command in text and 'UID: 123' in text and 'РКС - Отправленные' in text
    assert 'private-password' not in text and '\n' not in text and len(text) < 800
