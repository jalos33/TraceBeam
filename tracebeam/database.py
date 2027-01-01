"""SQLAlchemy database setup."""

import logging
import threading
from pathlib import Path

from platformdirs import user_data_dir
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker, declarative_base

logger = logging.getLogger("tracebeam.database")

_data_dir = Path(user_data_dir("TraceBeam", "TraceBeam"))
_data_dir.mkdir(parents=True, exist_ok=True)
DB_PATH = _data_dir / "tracebeam.db"

engine = create_engine(
    f"sqlite:///{DB_PATH}",
    connect_args={"check_same_thread": False, "timeout": 30},
    pool_pre_ping=True,
    # The API request handlers, the sampler, the rollup job and the pruner all
    # want connections at once; the default pool of 5 becomes the bottleneck
    # once there are enough targets for those jobs to overlap.
    pool_size=10,
    max_overflow=20,
)


@event.listens_for(engine, "connect")
def _sqlite_pragmas(dbapi_conn, _record):
    """WAL lets reads happen while the scheduler writes (no reader lock-out),
    which keeps the dashboard snappy under continuous sampling."""
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA synchronous=NORMAL")
    cur.execute("PRAGMA busy_timeout=5000")
    # Thousands of targets means a sample table in the millions of rows; the
    # 2MB default page cache thrashes on the range scans the dashboard does.
    cur.execute("PRAGMA cache_size=-32000")     # ~32MB, negative == KiB
    cur.execute("PRAGMA temp_store=MEMORY")
    cur.close()


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    """Yield a DB session; closes it on exit.

    Deliberately a bare generator, NOT ``@contextmanager``-wrapped -- FastAPI's
    dependency cleanup calls ``.throw()`` on whatever this returns when an
    exception propagates, and a ``_GeneratorContextManager`` doesn't support
    that (surfaces as a 500 on every endpoint using this dependency).
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


_last_target_id = 0
_target_id_lock = threading.Lock()


def allocate_target_ids(db, count: int = 1) -> list[int]:
    """Reserve ``count`` target ids that have never been used before.

    Left to itself SQLite hands out max(id)+1, so deleting the newest target
    and adding another reuses its id -- and a ping or trace still in flight for
    the old target is then stored as the new one's history. The in-memory
    high-water mark covers that; consulting the history tables as well covers
    leftover rows from a previous run. Every max() here is an index seek.
    """
    global _last_target_id
    from tracebeam.models import HopStat, MonitorTarget, PingRollup, PingSample

    with _target_id_lock:
        for column in (MonitorTarget.id, PingSample.target_id,
                       PingRollup.target_id, HopStat.target_id):
            _last_target_id = max(
                _last_target_id, db.execute(select(func.max(column))).scalar() or 0)
        first = _last_target_id + 1
        _last_target_id += count
        return list(range(first, first + count))


def _ensure_indexes():
    """Create any index that's declared on a model but missing from the DB.

    ``create_all`` only builds indexes for tables it actually creates, so a
    database written by an older TraceBeam keeps its old index set forever.
    Creating them is idempotent (``checkfirst``) and, for a big existing
    sample table, is the difference between a usable dashboard and a scan of
    every row on every poll -- so it's worth the one-off cost at startup.
    """
    with engine.begin() as conn:
        for table in Base.metadata.tables.values():
            for index in table.indexes:
                try:
                    index.create(bind=conn, checkfirst=True)
                except Exception:
                    logger.exception("Could not create index %s", index.name)


def init_db():
    """Create all tables (and backfill indexes on pre-existing databases)."""
    from tracebeam import models  # noqa: F401  (registers models on Base.metadata)
    Base.metadata.create_all(bind=engine)
    _ensure_indexes()
    # Prime the high-water mark, so a target deleted before anything is added
    # in this run still has its id retired.
    with SessionLocal() as db:
        allocate_target_ids(db, 0)
