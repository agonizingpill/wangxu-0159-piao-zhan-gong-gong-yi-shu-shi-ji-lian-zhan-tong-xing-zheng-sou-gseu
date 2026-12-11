"""Open the small SQLite store and apply local migrations atomically."""
from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import threading

from runtime.errors import BusinessError

BASE = Path(__file__).resolve().parents[1]
DOMAIN = BASE / "domain"

# A process only applies migrations when it first opens a database file. Later
# connections in the same process skip the metadata scan, which keeps hot
# command paths out of the migration lookup on every request.
INITIALIZED_FILES: set[str] = set()

# The threaded HTTP server handles one request per worker thread. Reusing one
# connection per thread/database avoids paying connect, WAL setup and close
# costs on every command, which keeps the hot issue path under its latency
# budget. Direct connect() callers (e.g. backups) still get a private
# connection; only the transaction() context participates in the pool.
_POOL: threading.local = threading.local()


def location():
    return Path(os.environ.get("SERVICE_DATABASE", "./data/service.sqlite3"))


def statements(path):
    buffer = []
    for line in path.read_text(encoding="utf-8").splitlines(keepends=True):
        buffer.append(line)
        value = "".join(buffer)
        if sqlite3.complete_statement(value):
            yield value.strip()
            buffer.clear()
    if any(line.strip() and not line.lstrip().startswith("--") for line in buffer):
        raise RuntimeError(f"Incomplete SQL in {path.name}")


def initialize(conn):
    schema = DOMAIN / "schema.sql"
    migrations = sorted((DOMAIN / "migrations").glob("*.sql"))
    known = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='service_metadata'"
    ).fetchone()
    if known and not migrations and conn.execute(
        "SELECT 1 FROM service_metadata WHERE name='schema:domain'"
    ).fetchone():
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        for sql in statements(BASE / "runtime" / "schema.sql"):
            conn.execute(sql)
        for key, path in [("schema:domain", schema), *((f"schema:{p.name}", p) for p in migrations)]:
            if not path.is_file() or conn.execute(
                "SELECT 1 FROM service_metadata WHERE name=?", (key,),
            ).fetchone():
                continue
            for sql in statements(path):
                conn.execute(sql)
            conn.execute("INSERT INTO service_metadata VALUES (?, 'applied')", (key,))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def connect(path=None):
    path = Path(path) if path is not None else location()
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=8)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=8000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        # WAL + NORMAL never corrupts the database; only the last committed
        # transaction can be lost on a power failure. FULL restores the
        # stricter fsync-on-every-commit behavior for deployments that need it.
        conn.execute(f"PRAGMA synchronous={os.environ.get('SERVICE_SYNCHRONOUS', 'NORMAL')}")
        cache_key = str(path.resolve()) if str(path) != ":memory:" else None
        if cache_key is None or cache_key not in INITIALIZED_FILES:
            initialize(conn)
            if cache_key is not None:
                INITIALIZED_FILES.add(cache_key)
    except BaseException:
        conn.close()
        raise
    return conn


def _pool_map():
    entries = getattr(_POOL, "entries", None)
    if entries is None:
        entries = {}
        _POOL.entries = entries
    return entries


def close_pool():
    """Close every pooled connection owned by the calling thread."""
    for conn in _pool_map().values():
        conn.close()
    _POOL.entries = {}


def _pooled_connection(key):
    entries = _pool_map()
    conn = entries.get(key)
    if conn is not None:
        try:
            conn.execute("SELECT 1")
            return conn
        except sqlite3.Error:
            conn.close()
    conn = connect(Path(key))
    entries[key] = conn
    return conn


@contextmanager
def transaction(path=None, *, write=True):
    target = Path(path) if path is not None else location()
    pooled = str(target) != ":memory:"
    conn = _pooled_connection(str(target.resolve())) if pooled else connect(target)
    try:
        conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield conn
        conn.commit()
    except sqlite3.IntegrityError as error:
        conn.rollback()
        raise BusinessError("This record conflicts with persistent constraints", code="constraint") from error
    except BaseException:
        conn.rollback()
        raise
    finally:
        if not pooled:
            conn.close()
