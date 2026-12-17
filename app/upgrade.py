"""One transactional import on first PostgreSQL start. Never write to SQLite."""
from pathlib import Path
from sqlalchemy import create_engine, select, func, inspect, Integer, DateTime, text
from cryptography.fernet import Fernet
from .config import env
from .db import Base
from . import models, migration_models


def bootstrap(conn, path=Path('/data/db/archiver.sqlite3')):
    cipher = Fernet(env.app_secret_key.encode())
    # Other roles wait for even a multi-million row initial import.
    conn.exec_driver_sql("SET LOCAL lock_timeout = 0")
    conn.exec_driver_sql("SELECT pg_advisory_xact_lock(808512)")
    conn.exec_driver_sql("CREATE TABLE IF NOT EXISTS archive_versions (version integer PRIMARY KEY)")
    if conn.scalar(text('SELECT 1 FROM archive_versions WHERE version=12')):
        return
    Base.metadata.create_all(conn)
    conn.exec_driver_sql('CREATE INDEX IF NOT EXISTS imap_snapshot_idx ON imap_messages(migration_id,generation,folder_key,uid)')
    tables = Base.metadata.sorted_tables
    if any(conn.scalar(select(1).select_from(t).limit(1)) for t in tables):
        raise RuntimeError('Unmarked PostgreSQL database contains data. Import stopped.')
    if path.exists():
        source = create_engine('sqlite:///file:' + path.as_posix() + '?mode=ro&uri=true')
        try:
            with source.connect() as old:
                old.exec_driver_sql('BEGIN')
                if old.exec_driver_sql('PRAGMA quick_check').scalar() != 'ok':
                    raise RuntimeError('SQLite quick_check failed')
                names = set(inspect(old).get_table_names())
                if not {'jobs','users','settings','job_events'} <= names:
                    raise RuntimeError('Incomplete SQLite database')
                if 'imap_migrations' in names and 'imap_messages' not in names:
                    raise RuntimeError('Missing IMAP message index')
                for t in tables:
                    if t.name not in names:
                        continue
                    present = {c['name'] for c in inspect(old).get_columns(t.name)}
                    cols = [c for c in t.columns if c.name in present]
                    count = 0
                    for rows in old.execute(select(*cols)).mappings().partitions(1000):
                        batch = [dict(r) for r in rows]
                        for r in batch:
                            secret = r.get('secret') or (r.get('value') if r.get('encrypted') else None)
                            if secret:
                                cipher.decrypt(secret.encode())
                        conn.execute(t.insert(), batch)
                        count += len(batch)
                    if count != conn.scalar(select(func.count()).select_from(t)):
                        raise RuntimeError('Row count mismatch: ' + t.name)
                    if count and 'id' in t.c and isinstance(t.c.id.type, Integer):
                        conn.execute(text("SELECT setval(pg_get_serial_sequence(:name,'id'),:n,true)"),
                                     dict(name=t.name,n=conn.scalar(select(func.max(t.c.id)))))
                    print('Imported', t.name, count, flush=True)
        finally:
            source.dispose()
    conn.exec_driver_sql('INSERT INTO archive_versions VALUES (12)')
