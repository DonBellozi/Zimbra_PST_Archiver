from sqlalchemy import create_engine, event, inspect
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from .config import env

class Base(DeclarativeBase): pass

connect_args={"check_same_thread":False,"timeout":30} if env.database_url.startswith("sqlite") else {}
pool_options = {} if env.database_url in ('sqlite://', 'sqlite:///:memory:') else {'pool_size': 25, 'max_overflow': 10}
engine = create_engine(env.database_url, pool_pre_ping=True, connect_args=connect_args, **pool_options)

if env.database_url.startswith("sqlite"):
    @event.listens_for(engine,"connect")
    def sqlite_pragmas(connection,_):
        cursor=connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()
SessionLocal = sessionmaker(engine, expire_on_commit=False)

def db_session():
    with SessionLocal() as db:
        yield db

def initialize_schema():
    """Serialise additive SQLite DDL when web and worker start together."""
    with engine.connect() as connection:
        if engine.dialect.name == 'sqlite': connection.exec_driver_sql('BEGIN IMMEDIATE')
        Base.metadata.create_all(connection)
        if inspect(connection).has_table('imap_migrations'):
            columns = {c['name'] for c in inspect(connection).get_columns('imap_migrations')}
            if 'phase' not in columns:
                connection.exec_driver_sql("ALTER TABLE imap_migrations ADD COLUMN phase VARCHAR(16) NOT NULL DEFAULT 'DOWNLOAD'")
            if 'download_ready_at' not in columns:
                connection.exec_driver_sql('ALTER TABLE imap_migrations ADD COLUMN download_ready_at DATETIME')
        connection.commit()
