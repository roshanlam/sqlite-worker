"""Core of sqlite-worker: one writer thread, group commit, pooled WAL readers.

Design in one paragraph
-----------------------
SQLite allows exactly one writer at a time.  Instead of letting threads fight
over the write lock (``database is locked``), every write is handed to a single
writer thread that owns the only read-write connection.  The writer folds
whatever is queued into one transaction (*group commit*) and only then wakes
the callers, so a write that has returned is a write that has been committed.
Reads never queue: in WAL mode they run on the calling thread through a small
pool of read-only connections and see a consistent committed snapshot.
"""

from __future__ import annotations

import atexit
import collections
import contextvars
import logging
import os
import random
import re
import sqlite3
import sys
import threading
import time
import weakref
from functools import lru_cache
from typing import (
    Any,
    Callable,
    Deque,
    Dict,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from .exceptions import (
    QueueFullError,
    SqliteWorkerError,
    TransactionError,
    WorkerClosedError,
)

LOGGER = logging.getLogger("SqliteWorker")

# Kept for backward compatibility — no longer used internally.
SILENT_TOKEN_SUFFIX = "-silent"

Params = Union[Sequence[Any], Mapping[str, Any], None]


class QueryPriority:
    """Scheduling priority for queued writes.  Lower runs first."""

    HIGH = 0
    NORMAL = 1
    LOW = 2


class Result(NamedTuple):
    """Outcome of one statement.

    ``rows`` is the fetched result set (empty for statements that return
    nothing), ``rowcount`` the number of rows changed (``-1`` when SQLite does
    not report one, e.g. for SELECT) and ``lastrowid`` the rowid of the last
    inserted row.
    """

    rows: List[Any]
    rowcount: int
    lastrowid: Optional[int]


_EMPTY = Result([], -1, None)


def dict_row(cursor: sqlite3.Cursor, row: Tuple[Any, ...]) -> Dict[str, Any]:
    """Row factory returning plain dicts: ``SqliteWorker(path, row_factory=dict_row)``."""
    return {col[0]: row[i] for i, col in enumerate(cursor.description)}


# ---------------------------------------------------------------------------
# SQL classification
# ---------------------------------------------------------------------------

_READ = 0        # SELECT / VALUES / EXPLAIN: always safe on a read-only connection
_READ_MAYBE = 1  # WITH ...: usually a read, but may wrap INSERT/UPDATE/DELETE
_WRITE = 2
_AUTOCOMMIT = 3  # PRAGMA / VACUUM / ATTACH / DETACH: must run outside a transaction
_TX_BEGIN = 4
_TX_COMMIT = 5
_TX_ROLLBACK = 6

_LEADING_KEYWORD = re.compile(
    r"(?:\s+|--[^\n]*(?:\n|$)|/\*.*?\*/)*([A-Za-z]+)", re.DOTALL
)
_ROLLBACK_TO = re.compile(r"ROLLBACK\s+(?:TRANSACTION\s+)?TO\b", re.IGNORECASE)
_RETURNING = re.compile(r"\bRETURNING\b", re.IGNORECASE)
# Functions whose answer lives on the connection that did the writing.
_WRITER_STATE = re.compile(r"\b(?:last_insert_rowid|changes|total_changes)\s*\(", re.IGNORECASE)


@lru_cache(maxsize=4096)
def _classify(sql: str) -> int:
    match = _LEADING_KEYWORD.match(sql)
    keyword = match.group(1).upper() if match else ""
    if keyword in ("SELECT", "VALUES", "EXPLAIN", "WITH"):
        if _WRITER_STATE.search(sql):
            return _WRITE          # must run on the write connection
        return _READ if keyword != "WITH" else _READ_MAYBE
    if keyword in ("PRAGMA", "VACUUM", "ATTACH", "DETACH"):
        return _AUTOCOMMIT
    if keyword == "BEGIN":
        return _TX_BEGIN
    if keyword in ("COMMIT", "END"):
        return _TX_COMMIT
    if keyword == "ROLLBACK":
        return _WRITE if _ROLLBACK_TO.search(sql) else _TX_ROLLBACK
    return _WRITE


@lru_cache(maxsize=4096)
def _returns_rows(sql: str) -> bool:
    kind = _classify(sql)
    if kind in (_READ, _READ_MAYBE):
        return True
    match = _LEADING_KEYWORD.match(sql)
    if match and match.group(1).upper() in ("SELECT", "VALUES", "EXPLAIN", "WITH"):
        return True
    if kind == _AUTOCOMMIT:
        return sql.lstrip()[:6].upper() == "PRAGMA"
    return bool(_RETURNING.search(sql))


def _split_statements(script: str) -> List[str]:
    """Split a SQL script into statements.

    Uses SQLite's own tokenizer (``sqlite3.complete_statement``) so semicolons
    inside string literals, comments and ``CREATE TRIGGER ... BEGIN ... END``
    bodies do not split a statement in half.
    """
    statements: List[str] = []
    buf = ""
    for chunk in script.split(";"):
        buf += chunk + ";"
        if sqlite3.complete_statement(buf):
            stmt = buf.strip()
            if stmt.strip(";").strip():
                statements.append(stmt)
            buf = ""
    tail = buf.rstrip(";").strip()
    if tail and _LEADING_KEYWORD.match(tail):
        statements.append(tail)
    return statements


def _normalize_params(values: Params) -> Union[Tuple[Any, ...], Mapping[str, Any]]:
    if values is None:
        return ()
    if isinstance(values, Mapping):
        return values
    if isinstance(values, (str, bytes, bytearray)):
        raise TypeError(
            "SQL parameters must be a sequence or mapping, not "
            f"{type(values).__name__}. Did you mean ({values!r},)?"
        )
    return tuple(values)


_IDENTIFIER = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_PRAGMA_VALUE = re.compile(r"^-?[A-Za-z0-9_.]+$")


def _validate_identifier(identifier: str) -> str:
    """Validate SQL identifiers (table/column names) to prevent injection."""
    if not identifier or not isinstance(identifier, str):
        raise ValueError("Identifier must be a non-empty string")
    if not _IDENTIFIER.match(identifier):
        raise ValueError(
            f"Invalid identifier '{identifier}': must contain only alphanumeric "
            "characters and underscores, and start with a letter or underscore"
        )
    return identifier


def _jittered_backoff(attempt: int, base: float = 0.5, cap: float = 30.0) -> float:
    """Full-jitter exponential backoff."""
    return random.uniform(0.0, min(cap, base * (2.0 ** attempt)))


def _is_busy(err: BaseException) -> bool:
    """True for SQLITE_BUSY / SQLITE_LOCKED: another process holds the lock."""
    code = getattr(err, "sqlite_errorcode", None)
    if code is not None:
        return (code & 0xFF) in (5, 6)
    msg = str(err).lower()
    return "locked" in msg or "busy" in msg


# ---------------------------------------------------------------------------
# CRUD statement builders (shared by the sync and async workers)
# ---------------------------------------------------------------------------

def _build_insert(table: str, data: Mapping[str, Any]) -> Tuple[str, Tuple[Any, ...]]:
    if not data:
        raise ValueError("Data dictionary cannot be empty")
    table = _validate_identifier(table)
    cols = ", ".join(_validate_identifier(c) for c in data)
    marks = ", ".join("?" for _ in data)
    return f"INSERT INTO {table} ({cols}) VALUES ({marks})", tuple(data.values())


def _build_update(
    table: str, data: Mapping[str, Any], conditions: Mapping[str, Any]
) -> Tuple[str, Tuple[Any, ...]]:
    if not data:
        raise ValueError("Data dictionary cannot be empty")
    if not conditions:
        raise ValueError("Conditions cannot be empty")
    table = _validate_identifier(table)
    set_clause = ", ".join(f"{_validate_identifier(c)} = ?" for c in data)
    where = " AND ".join(f"{_validate_identifier(c)} = ?" for c in conditions)
    return (
        f"UPDATE {table} SET {set_clause} WHERE {where}",
        tuple(data.values()) + tuple(conditions.values()),
    )


def _build_delete(
    table: str, conditions: Mapping[str, Any]
) -> Tuple[str, Tuple[Any, ...]]:
    if not conditions:
        raise ValueError("Conditions cannot be empty")
    table = _validate_identifier(table)
    where = " AND ".join(f"{_validate_identifier(c)} = ?" for c in conditions)
    return f"DELETE FROM {table} WHERE {where}", tuple(conditions.values())


def _build_select(
    table: str,
    columns: Optional[Sequence[str]] = None,
    conditions: Optional[Mapping[str, Any]] = None,
    order_by: Optional[str] = None,
    limit: Optional[int] = None,
) -> Tuple[str, Tuple[Any, ...]]:
    table = _validate_identifier(table)
    cols = ", ".join(_validate_identifier(c) for c in columns) if columns else "*"
    query = f"SELECT {cols} FROM {table}"
    values: Tuple[Any, ...] = ()
    if conditions:
        query += " WHERE " + " AND ".join(
            f"{_validate_identifier(c)} = ?" for c in conditions
        )
        values = tuple(conditions.values())
    if order_by:
        parts = order_by.strip().split()
        if len(parts) not in (1, 2):
            raise ValueError("order_by must be 'column' or 'column ASC/DESC'")
        _validate_identifier(parts[0])
        if len(parts) == 2 and parts[1].upper() not in ("ASC", "DESC"):
            raise ValueError("order_by direction must be ASC or DESC")
        query += " ORDER BY " + " ".join(parts)
    if limit is not None:
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
            raise ValueError("limit must be a non-negative integer")
        query += f" LIMIT {limit}"
    return query, values


_MIGRATIONS_DDL = """
    CREATE TABLE IF NOT EXISTS _migrations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        version TEXT UNIQUE NOT NULL,
        name TEXT NOT NULL,
        applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
"""


# ---------------------------------------------------------------------------
# Pending results
# ---------------------------------------------------------------------------

class QueryToken:
    """Handle for a submitted statement; a minimal thread-safe future.

    Returned by :meth:`SqliteWorker.execute` and consumed by
    :meth:`SqliteWorker.fetch_results`.  The result lives on the token itself,
    so a token that is dropped without being fetched costs nothing.
    """

    __slots__ = ("_lock", "_done", "_value", "_error", "_callback")

    def __init__(self, callback: Optional[Callable[["QueryToken"], None]] = None):
        self._lock = threading.Lock()
        self._lock.acquire()
        self._done = False
        self._value: Optional[Result] = None
        self._error: Optional[BaseException] = None
        self._callback = callback

    def _settle(self, value: Optional[Result], error: Optional[BaseException] = None) -> None:
        if self._done:
            return
        self._value = value
        self._error = error
        self._done = True
        self._lock.release()
        if self._callback is not None:
            try:
                self._callback(self)
            except Exception:  # a broken callback must never kill the writer
                LOGGER.exception("Result callback failed")

    def _wait(self, timeout: Optional[float] = None) -> None:
        if self._done:
            return
        if timeout is None:
            self._lock.acquire()
        elif not self._lock.acquire(timeout=max(0.0, timeout)):
            raise TimeoutError("Timed out waiting for the query to finish")
        self._lock.release()

    def done(self) -> bool:
        """True once the statement has been executed (and committed)."""
        return self._done

    def __repr__(self) -> str:
        state = "pending" if not self._done else ("error" if self._error else "done")
        return f"<QueryToken {state}>"


class _Job:
    __slots__ = ("kind", "sql", "params", "token", "detached", "autocommit", "tx")

    def __init__(self, kind: int, sql: Any, params: Any, token: QueryToken, detached: bool):
        self.kind = kind
        self.sql = sql
        self.params = params
        self.token = token
        self.detached = detached      # nobody waits: log failures instead
        self.autocommit = False
        self.tx: Optional[_TxState] = None


# job kinds
_EXEC = 0
_MANY = 1
_SCRIPT = 2
_CALL = 3
_BEGIN = 4
_COMMIT = 5
_ROLLBACK = 6


class _TxState:
    """Server-side state of one explicit transaction."""

    __slots__ = ("jobs", "finished", "owner_thread", "depth", "handle",
                 "direct", "done", "broken", "executed", "held", "guard")

    def __init__(self, owner_thread: Optional[threading.Thread], direct: bool = False):
        self.jobs: Deque[_Job] = collections.deque()
        self.finished = False
        self.owner_thread = owner_thread
        self.depth = 0
        self.handle: Any = None
        # Direct transactions borrow the write connection and run their
        # statements on the calling thread (no hand-off per statement).
        self.direct = direct
        self.done = False
        self.broken: Optional[BaseException] = None
        self.executed: List[Tuple[Any, Any]] = []
        # held: the owner thread itself holds the write connection for the
        # whole transaction.  Otherwise the writer thread lent it out.
        # guard serializes statements against a forced rollback.
        self.held = False
        self.guard: Any = None


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

class _LatencyTracker:
    """Sliding-window latency tracker for P50/P95/P99 reporting."""

    _SIZE = 2048

    def __init__(self) -> None:
        self._buf: Deque[float] = collections.deque(maxlen=self._SIZE)
        self._lock = threading.Lock()
        self._total = 0.0
        self._count = 0

    def record(self, ms: float) -> None:
        with self._lock:
            self._buf.append(ms)
            self._total += ms
            self._count += 1

    def summary(self) -> Tuple[float, float, float, float, int]:
        with self._lock:
            data = sorted(self._buf)
            total, count = self._total, self._count
        if not data:
            return 0.0, 0.0, 0.0, 0.0, 0

        def pct(p: float) -> float:
            return data[min(int(len(data) * p / 100.0), len(data) - 1)]

        return pct(50), pct(95), pct(99), total / count, count


# ---------------------------------------------------------------------------
# Read connection pool
# ---------------------------------------------------------------------------

# With the GIL, threads running very short queries in parallel spend most of
# their time handing the GIL back and forth (every SQLite call releases it).
# Such queries are faster taking turns on one connection, so the pool learns
# which statements are cheap and routes them through a single "lane".
# Expensive statements keep running fully in parallel.  Without a GIL (or
# where per-thread CPU clocks are too coarse to tell) everything is parallel.
_ADAPTIVE_LANE = (
    getattr(sys, "_is_gil_enabled", lambda: True)() and sys.platform != "win32"
)
_CHEAP_CPU_SECONDS = 20e-6


class _ReadPool:
    """Bounded pool of read-only connections.

    WAL mode lets any number of readers run alongside the single writer.
    Connections are opened lazily, reused LIFO and capped at ``size`` so a
    thread-per-request server cannot leak file descriptors.
    """

    def __init__(self, opener: Callable[[], sqlite3.Connection], size: int,
                 adaptive: bool = _ADAPTIVE_LANE) -> None:
        self._opener = opener
        self.size = size
        self._slots = threading.BoundedSemaphore(size)
        self._idle: Deque[sqlite3.Connection] = collections.deque()
        self._closed = False
        self._adaptive = adaptive
        self._cheap: set = set()              # SQL texts measured as cheap
        self._lane = threading.Lock()
        self._lane_conn: Optional[sqlite3.Connection] = None
        self._lane_tick = 0

    def execute(self, sql: str, params: Any) -> List[Any]:
        if sql in self._cheap:
            with self._lane:
                if self._closed:
                    raise WorkerClosedError("SqliteWorker is closed")
                conn = self._lane_conn
                if conn is None:
                    conn = self._lane_conn = self._opener()
                self._lane_tick += 1
                if self._lane_tick & 15:
                    return conn.execute(sql, params).fetchall()
                # Re-measure one call in 16 so a statement that stops being
                # cheap (bigger table, different parameters) leaves the lane.
                t0 = time.thread_time()
                rows = conn.execute(sql, params).fetchall()
                if time.thread_time() - t0 > 2 * _CHEAP_CPU_SECONDS:
                    self._cheap.discard(sql)
                return rows

        self._slots.acquire()
        conn = None
        try:
            if self._closed:
                raise WorkerClosedError("SqliteWorker is closed")
            try:
                conn = self._idle.pop()
            except IndexError:
                conn = self._opener()
            if not self._adaptive:
                return conn.execute(sql, params).fetchall()
            t0 = time.thread_time()
            rows = conn.execute(sql, params).fetchall()
            if time.thread_time() - t0 < _CHEAP_CPU_SECONDS:
                if len(self._cheap) >= 4096:
                    self._cheap.clear()
                self._cheap.add(sql)
            return rows
        finally:
            if conn is not None:
                if self._closed:
                    conn.close()
                else:
                    self._idle.append(conn)
            self._slots.release()

    def close(self) -> None:
        self._closed = True
        with self._lane:
            if self._lane_conn is not None:
                self._lane_conn.close()
                self._lane_conn = None
        while True:
            try:
                self._idle.pop().close()
            except IndexError:
                return


# ---------------------------------------------------------------------------
# Shared convenience API
# ---------------------------------------------------------------------------

class _QueryAPI:
    """Blocking convenience methods shared by SqliteWorker and Transaction."""

    def _exec(self, kind: int, sql: Any, params: Any, priority: int = QueryPriority.NORMAL) -> Result:
        raise NotImplementedError

    def run(self, sql: str, params: Params = None, *, priority: int = QueryPriority.NORMAL) -> Result:
        """Execute one statement and return once it is **committed**.

        Returns a :class:`Result` (``rows``, ``rowcount``, ``lastrowid``).
        Raises the original ``sqlite3`` exception on failure.
        """
        return self._exec(_EXEC, sql, _normalize_params(params), priority)

    def run_many(
        self, sql: str, seq_of_params: Iterable[Params], *, priority: int = QueryPriority.NORMAL
    ) -> Result:
        """Execute one statement for every parameter set, atomically."""
        rows = [_normalize_params(p) for p in seq_of_params]
        return self._exec(_MANY, sql, rows, priority)

    def run_script(self, script: str) -> None:
        """Execute a multi-statement SQL script atomically."""
        self._exec(_SCRIPT, script, (), QueryPriority.NORMAL)

    def query(self, sql: str, params: Params = None) -> List[Any]:
        """Run a query and return all rows."""
        return self._exec(_EXEC, sql, _normalize_params(params)).rows

    def query_one(self, sql: str, params: Params = None) -> Any:
        """Return the first row, or ``None`` when there is none."""
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def query_value(self, sql: str, params: Params = None, default: Any = None) -> Any:
        """Return the first column of the first row, or *default*."""
        row = self.query_one(sql, params)
        if row is None:
            return default
        if isinstance(row, Mapping):
            return next(iter(row.values()))
        return row[0]


# ---------------------------------------------------------------------------
# SqliteWorker
# ---------------------------------------------------------------------------

_LIVE_WORKERS: "weakref.WeakSet[SqliteWorker]" = weakref.WeakSet()


@atexit.register
def _close_all_at_exit() -> None:
    for worker in list(_LIVE_WORKERS):
        try:
            worker.close()
        except Exception:
            pass


class SqliteWorker(_QueryAPI):
    """Thread-safe SQLite access: one writer thread, group commit, pooled readers.

    Guarantees
    ----------
    * **No "database is locked" between your own threads.**  All writes are
      serialized through one connection.
    * **Durable acknowledgement.**  :meth:`run`, :meth:`fetch_results` and
      friends return only after the statement's transaction has committed.
    * **Read-your-writes.**  A thread always sees its own earlier writes, even
      fire-and-forget ones.
    * **Isolated transactions.**  Statements from other threads never leak
      into an open :meth:`transaction`; they wait until it finishes.
    * **Nothing is dropped on shutdown.**  :meth:`close` (also registered with
      ``atexit``) drains the queue before returning.

    Parameters
    ----------
    file_name:
        Path to the database, ``":memory:"`` or a ``file:`` URI.
    max_queue_size:
        Maximum number of queued writes.  When full, submitters block (see
        *queue_timeout*).  Default 1000.
    execute_init:
        SQL statements executed once on the writer connection at startup.
    max_count:
        Maximum statements folded into one group commit.  Default 100.
    auto_reconnect, max_retries, retry_delay:
        When another *process* holds the database lock, retry with jittered
        exponential backoff up to *max_retries* times before failing the
        statement.
    wal_mode:
        Use WAL journaling (required for concurrent readers).  Default True.
    read_pool:
        Serve reads from pooled read-only connections.  Default True.
    read_pool_size:
        Maximum concurrent read connections.  Default ``min(8, cpu_count)``.
        Larger values help long analytical queries; on GIL builds of Python
        very short lookups do not get faster with more connections.
    queue_timeout:
        Seconds to block when the queue is full before raising
        :class:`QueueFullError`.  ``None`` (default) blocks until there is
        room; ``0`` never blocks.
    busy_timeout:
        Seconds SQLite itself waits on a lock held by another process.
    wal_size_limit:
        When the write-ahead log grows past this many bytes the worker runs a
        truncating checkpoint.  Busy readers can otherwise keep SQLite from
        ever resetting the log, which then grows without bound and slows
        every read.  ``0`` disables this.  Default 64 MB.
    pragmas:
        Extra ``PRAGMA name=value`` settings applied to every connection,
        e.g. ``{"foreign_keys": "ON"}``.
    row_factory:
        ``sqlite3.Row``, :func:`dict_row` or any sqlite3 row factory.
    detect_types:
        Passed to ``sqlite3.connect``.  Default ``0`` (values come back as
        stored), like the standard library.  Pass
        ``sqlite3.PARSE_DECLTYPES`` to get the pre-1.0 behaviour.
    """

    def __init__(
        self,
        file_name: Union[str, "os.PathLike[str]"],
        max_queue_size: int = 1000,
        execute_init: Sequence[str] = (),
        max_count: int = 100,
        auto_reconnect: bool = True,
        max_retries: int = 5,
        retry_delay: float = 0.5,
        wal_mode: bool = True,
        read_pool: bool = True,
        *,
        read_pool_size: Optional[int] = None,
        queue_timeout: Optional[float] = None,
        busy_timeout: float = 5.0,
        wal_size_limit: int = 64 * 1024 * 1024,
        pragmas: Optional[Mapping[str, Any]] = None,
        row_factory: Optional[Callable[[sqlite3.Cursor, Tuple[Any, ...]], Any]] = None,
        detect_types: int = 0,
    ) -> None:
        if max_queue_size < 1:
            raise ValueError("max_queue_size must be >= 1")
        if max_count < 1:
            raise ValueError("max_count must be >= 1")

        self._file_name = os.fspath(file_name)
        self._max_queue_size = max_queue_size
        self.execute_init = tuple(execute_init)
        self.max_count = max_count
        self.auto_reconnect = auto_reconnect
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self._queue_timeout = queue_timeout
        self._busy_timeout = busy_timeout
        self._wal_size_limit = wal_size_limit
        self._wal_path: Optional[str] = None
        self._n_checkpoints = 0
        self._checkpoint_retry_at = 0.0
        self._checkpoint_wait = 0.02
        self._slowest_read = 0.0       # decaying max of read durations (seconds)
        self._row_factory = row_factory
        self._detect_types = detect_types

        name = self._file_name
        self._is_uri = name.startswith("file:")
        self._is_memory = name in (":memory:", "") or "mode=memory" in name
        self._wal_mode = wal_mode and not self._is_memory

        # Measured, not folklore (see benchmarks/): a roomy page cache and
        # mmap let readers scale across cores.  temp_store=MEMORY is
        # deliberately absent: it funnels every reader through the allocator
        # and made parallel scans ~10x slower.
        self._pragmas: Dict[str, str] = {
            "cache_size": "-32000",       # 32 MB page cache per connection
            "mmap_size": "268435456",     # 256 MB memory-mapped I/O
        }
        if self._wal_mode:
            self._pragmas["synchronous"] = "NORMAL"
        for key, value in (pragmas or {}).items():
            _validate_identifier(key)
            if not _PRAGMA_VALUE.match(str(value)):
                raise ValueError(f"Invalid value for PRAGMA {key}: {value!r}")
            self._pragmas[key.lower()] = str(value)

        # When a commit is cheap (no fsync), callers simply take turns on the
        # connection.  When every commit must reach the disk, contended
        # callers queue up instead so one fsync covers the whole group.
        sync = self._pragmas.get("synchronous", "FULL").upper()
        self._direct_wait = (
            self._is_memory
            or sync in ("OFF", "0")
            or (self._wal_mode and sync in ("NORMAL", "1"))
        )

        # ---- write queue: three priority lanes behind one lock ----
        self._lock = threading.Lock()
        self._cv_jobs = threading.Condition(self._lock)    # writer waits here
        self._cv_space = threading.Condition(self._lock)   # blocked submitters
        self._lanes: Tuple[Deque[_Job], Deque[_Job], Deque[_Job]] = (
            collections.deque(), collections.deque(), collections.deque()
        )
        self._pending = 0
        self._writer_waiting = False
        # The write connection is guarded by _conn_lock.  The writer thread
        # holds it while it has work; when idle, a caller may take it and
        # execute directly instead of paying two thread hand-offs.
        self._conn_lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None
        self._cur: Optional[sqlite3.Cursor] = None
        self._writer_busy = False      # writer has popped work it has not finished
        self._writer_has_conn = False
        self._held_tx: Optional[_TxState] = None   # transaction holding the connection
        self._space_waiters = 0
        self._closing = False
        self._closed = False
        self._fatal: Optional[BaseException] = None

        # ---- transactions / read-your-writes ----
        self._ctx_tx: "contextvars.ContextVar[Optional[_TxState]]" = contextvars.ContextVar(
            f"sqlite_worker_tx_{id(self)}", default=None
        )
        self._tl = threading.local()

        # ---- hooks ----
        self._query_hooks: Dict[str, List[Callable[..., Any]]] = {}
        self._hooks_lock = threading.Lock()

        # ---- metrics ----
        self._stats_lock = threading.Lock()
        self._n_submitted = 0
        self._n_writes = 0
        self._n_failed = 0
        self._n_retries = 0
        self._n_commits = 0
        self._write_latency = _LatencyTracker()
        self._read_latency = _LatencyTracker()

        # ---- read pool ----
        if read_pool_size is None:
            read_pool_size = min(8, os.cpu_count() or 4)
        self._read_pool: Optional[_ReadPool] = (
            _ReadPool(lambda: self._connect(readonly=True), read_pool_size)
            if (self._wal_mode and read_pool and read_pool_size > 0)
            else None
        )

        # ---- start the writer and wait until the database is actually open ----
        self._ready = threading.Event()
        self._thread = threading.Thread(
            target=self._writer_main, name="sqlite-worker-writer", daemon=True
        )
        self._thread.start()
        self._ready.wait()
        if self._fatal is not None:
            self._thread.join()
            self._closed = True
            if self._read_pool:
                self._read_pool.close()
            raise self._fatal
        _LIVE_WORKERS.add(self)

    # ------------------------------------------------------------------
    # Connections
    # ------------------------------------------------------------------

    def _connect(self, readonly: bool) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self._file_name,
            timeout=self._busy_timeout,
            isolation_level=None,          # we issue BEGIN/COMMIT ourselves
            check_same_thread=False,
            detect_types=self._detect_types,
            cached_statements=256,
            uri=self._is_uri,
        )
        try:
            if self._wal_mode and not readonly:
                mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                if str(mode).lower() != "wal":
                    LOGGER.warning(
                        "Could not enable WAL (journal_mode=%s); reads will go "
                        "through the writer", mode,
                    )
                    self._read_pool = None
            for key, value in self._pragmas.items():
                if readonly and key in ("journal_mode", "synchronous"):
                    continue
                conn.execute(f"PRAGMA {key}={value}")
            if readonly:
                conn.execute("PRAGMA query_only=ON")
            if self._row_factory is not None:
                conn.row_factory = self._row_factory
        except BaseException:
            conn.close()
            raise
        return conn

    def _open_writer(self) -> sqlite3.Connection:
        attempt = 0
        while True:
            try:
                conn = self._connect(readonly=False)
                try:
                    for action in self.execute_init:
                        conn.execute(action)
                    if self._wal_mode and self._wal_size_limit > 0:
                        probe = conn.cursor()
                        probe.row_factory = None       # plain tuples regardless of row_factory
                        main_file = probe.execute("PRAGMA database_list").fetchone()[2]
                        probe.close()
                        if main_file:
                            self._wal_path = main_file + "-wal"
                except BaseException:
                    conn.close()
                    raise
                return conn
            except sqlite3.Error as err:
                if not (self.auto_reconnect and _is_busy(err)) or attempt >= self.max_retries:
                    raise
                attempt += 1
                self._n_retries += 1
                delay = _jittered_backoff(attempt, self.retry_delay)
                LOGGER.warning("Database busy on open, retry %d/%d in %.2fs",
                               attempt, self.max_retries, delay)
                time.sleep(delay)

    # ------------------------------------------------------------------
    # Writer thread
    # ------------------------------------------------------------------

    def _writer_main(self) -> None:
        try:
            conn = self._open_writer()
        except BaseException as err:
            self._fatal = err
            self._closing = True
            self._ready.set()
            return
        self._conn = conn
        self._cur = conn.cursor()
        self._ready.set()
        try:
            self._writer_loop(conn)
        except BaseException as err:  # pragma: no cover - defensive
            LOGGER.critical("Write worker crashed: %s", err, exc_info=True)
            self._fatal = err
        finally:
            with self._lock:
                self._closing = True
                self._writer_busy = True       # no more direct execution
                leftovers = [job for lane in self._lanes for job in lane]
                for lane in self._lanes:
                    lane.clear()
                self._pending = 0
                self._cv_space.notify_all()
            for job in leftovers:
                job.token._settle(None, self._closed_error())
            if not self._writer_has_conn:
                self._writer_acquire()         # wait out any direct statement
            try:
                if conn.in_transaction:
                    conn.rollback()
                if self._fatal is None:
                    conn.execute("PRAGMA optimize")
            except sqlite3.Error:
                pass
            conn.close()
            self._conn = self._cur = None
            self._writer_has_conn = False
            self._conn_lock.release()

    def _take(self, wait: bool) -> List[_Job]:
        """Pop up to ``max_count`` queued jobs, highest priority first.

        Returns with the write connection held whenever it returns jobs.
        """
        with self._lock:
            while self._pending == 0:
                if not wait or self._closing:
                    return []
                # Going idle: let callers use the connection directly.
                self._writer_busy = False
                if self._writer_has_conn:
                    self._writer_has_conn = False
                    self._conn_lock.release()
                self._writer_waiting = True
                self._cv_jobs.wait()
                self._writer_waiting = False
            self._writer_busy = True
            out: List[_Job] = []
            limit = self.max_count
            for lane in self._lanes:
                while lane and len(out) < limit:
                    out.append(lane.popleft())
            self._pending -= len(out)
            if self._space_waiters:
                self._cv_space.notify_all()
        if not self._writer_has_conn:
            self._writer_acquire()             # waits for a direct statement
        return out

    def _writer_acquire(self) -> None:
        lock = self._conn_lock
        while not lock.acquire(timeout=0.5):
            tx = self._held_tx
            if tx is not None and (self._closing or self._orphaned(tx)):
                if self._steal(tx):
                    break
        self._writer_has_conn = True

    @staticmethod
    def _orphaned(tx: _TxState) -> bool:
        owner = tx.owner_thread
        return owner is not None and not owner.is_alive()

    def _steal(self, tx: _TxState) -> bool:
        """Forcibly roll back a transaction that holds the connection.

        Used when its owning thread died or the worker is closing.  On success
        the caller owns ``_conn_lock`` (the old owner will not release it).
        """
        with tx.guard:                     # waits for an in-flight statement
            with self._lock:
                if self._held_tx is not tx or tx.finished:
                    return False           # it ended normally in the meantime
                tx.finished = True
                self._held_tx = None
            LOGGER.warning("Rolling back abandoned transaction")
            conn = self._conn
            try:
                if conn is not None and conn.in_transaction:
                    conn.rollback()
            except sqlite3.Error:
                pass
        return True

    def _hold_conn(self) -> bool:
        """Take the write connection for the calling thread if the writer is idle."""
        lock = self._conn_lock
        if not lock.acquire(False):
            if (not self._direct_wait or self._writer_busy or self._pending
                    or self._closing):
                return False
            while not lock.acquire(timeout=0.5):
                if self._closing:
                    return False
                tx = self._held_tx
                if tx is not None and self._orphaned(tx) and self._steal(tx):
                    break
        with self._lock:
            idle = not (self._pending or self._writer_busy or self._closing)
        if not idle or self._conn is None:
            lock.release()
            return False
        return True

    def _take_tx(self, tx: _TxState) -> Optional[_Job]:
        """Next statement of the open transaction, or None to abort it."""
        with self._lock:
            while not tx.jobs:
                owner = tx.owner_thread
                if self._closing or (owner is not None and not owner.is_alive()):
                    return None
                self._writer_waiting = True
                self._cv_jobs.wait(1.0)
                self._writer_waiting = False
            return tx.jobs.popleft()

    def _begin(self, cur: sqlite3.Cursor) -> Optional[BaseException]:
        """BEGIN IMMEDIATE, retrying while another process holds the lock."""
        attempt = 0
        while True:
            try:
                cur.execute("BEGIN IMMEDIATE")
                return None
            except sqlite3.Error as err:
                if not (self.auto_reconnect and _is_busy(err)) or attempt >= self.max_retries:
                    return err
                attempt += 1
                self._n_retries += 1
                delay = _jittered_backoff(attempt, self.retry_delay)
                LOGGER.warning("Database locked by another process, retry %d/%d in %.2fs",
                               attempt, self.max_retries, delay)
                time.sleep(delay)

    def _run_job(self, conn: sqlite3.Connection, cur: sqlite3.Cursor, job: _Job) -> Result:
        return self._run(conn, cur, job.kind, job.sql, job.params)

    def _run(self, conn: sqlite3.Connection, cur: sqlite3.Cursor, kind: int, sql: Any, params: Any) -> Result:
        """Execute one unit of work.  Caller must hold the write connection."""
        t0 = time.perf_counter()
        if kind == _EXEC:
            cur.execute(sql, params)
            rows = cur.fetchall() if cur.description is not None else []
            result = Result(rows, cur.rowcount, cur.lastrowid)
        elif kind in (_MANY, _SCRIPT):
            # Multi-statement jobs are all-or-nothing: a savepoint undoes the
            # partial work if a later row or statement fails.
            cur.execute("SAVEPOINT sqlite_worker_job")
            try:
                if kind == _MANY:
                    cur.executemany(sql, params)
                    result = Result([], cur.rowcount, cur.lastrowid)
                else:
                    for statement in _split_statements(sql):
                        cur.execute(statement)
                    result = _EMPTY
            except BaseException:
                if conn.in_transaction:
                    cur.execute("ROLLBACK TO sqlite_worker_job")
                    cur.execute("RELEASE sqlite_worker_job")
                raise
            if conn.in_transaction:
                cur.execute("RELEASE sqlite_worker_job")
        else:  # _CALL
            sql(conn)
            result = _EMPTY
        self._write_latency.record((time.perf_counter() - t0) * 1000.0)
        self._n_writes += 1
        return result

    def _committed(self, cur: sqlite3.Cursor) -> None:
        """Bookkeeping after every commit.  Caller holds the write connection."""
        self._n_commits += 1
        if self._wal_path is not None and not (self._n_commits & 63):
            self._limit_wal(cur)

    def _limit_wal(self, cur: sqlite3.Cursor) -> None:
        """Truncate the WAL once it outgrows ``wal_size_limit``.

        SQLite's automatic checkpoint is passive: it can only reset the log
        when no reader is using it, which under steady read traffic is never.
        A TRUNCATE checkpoint waits (briefly) for in-flight readers; readers
        that start meanwhile are not blocked.
        """
        try:
            if os.path.getsize(self._wal_path) < self._wal_size_limit:  # type: ignore[arg-type]
                return
        except OSError:
            return
        now = time.monotonic()
        if now < self._checkpoint_retry_at:
            return
        # The checkpoint must outwait the readers currently in flight, so the
        # wait is sized from the slowest recent read.  Each failure doubles
        # it (up to 1 s) and pushes the next attempt out by four times the
        # wait, so even in the worst case writes stall at most a fifth of
        # the time.
        wait = min(1.0, max(self._checkpoint_wait, 4.0 * self._slowest_read))
        self._slowest_read *= 0.5
        try:
            cur.execute(f"PRAGMA busy_timeout={int(wait * 1000)}")
            row = cur.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            busy = bool(tuple(row)[0]) if row is not None and not isinstance(row, dict) \
                else bool(row and next(iter(row.values())))
            if busy:
                self._checkpoint_retry_at = time.monotonic() + 4 * wait
                self._checkpoint_wait = min(1.0, wait * 2)
            else:
                self._n_checkpoints += 1
                self._checkpoint_wait = 0.02
        except sqlite3.Error as err:
            self._checkpoint_retry_at = time.monotonic() + 4 * wait
            LOGGER.debug("WAL checkpoint skipped: %s", err)
        finally:
            try:
                cur.execute(f"PRAGMA busy_timeout={int(self._busy_timeout * 1000)}")
            except sqlite3.Error:
                pass

    def _fail(self, job: _Job, err: BaseException) -> None:
        self._n_failed += 1
        if job.detached:
            LOGGER.error("Query failed: %s %r: %s", job.sql, job.params, err)
        job.token._settle(None, err)

    def _commit_batch(self, cur: sqlite3.Cursor, batch: List[Tuple[_Job, Result]]) -> None:
        try:
            cur.execute("COMMIT")
        except sqlite3.Error as err:
            try:
                cur.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            for job, _ in batch:
                self._fail(job, err)
            batch.clear()
            return
        self._committed(cur)
        # Hooks run before callers are woken, so by the time a write returns
        # its observers have already been notified.
        if self._query_hooks:
            for job, _ in batch:
                if job.kind != _CALL:
                    self._trigger_hooks(job.sql, job.params)
        for job, result in batch:
            job.token._settle(result)
        batch.clear()

    def _writer_loop(self, conn: sqlite3.Connection) -> None:
        cur = self._cur
        assert cur is not None
        batch: List[Tuple[_Job, Result]] = []
        batch_open = False

        while True:
            # While a batch is open, don't sleep: an empty queue means "commit".
            jobs = self._take(wait=not batch_open)
            if not jobs:
                if batch_open:
                    self._commit_batch(cur, batch)
                    batch_open = False
                    continue
                return  # closing and fully drained

            for job in jobs:
                if job.kind == _BEGIN or job.autocommit:
                    if batch_open:
                        self._commit_batch(cur, batch)
                        batch_open = False
                    if job.kind == _BEGIN:
                        self._serve_transaction(conn, cur, job)
                    else:
                        self._run_autocommit(conn, cur, job)
                    continue

                if not batch_open:
                    err = self._begin(cur)
                    if err is not None:
                        self._fail(job, err)
                        continue
                    batch_open = True

                try:
                    result = self._run_job(conn, cur, job)
                except Exception as err:
                    # SQLite rolls back just the failed statement; the rest of
                    # the batch is unaffected unless the error was severe
                    # enough to abort the whole transaction.
                    self._fail(job, err)
                    if not conn.in_transaction:
                        for other, _ in batch:
                            self._fail(other, err)
                        batch.clear()
                        batch_open = False
                    continue

                batch.append((job, result))
                if not conn.in_transaction:      # statement ended the transaction
                    self._committed(cur)
                    for other, res in batch:
                        other.token._settle(res)
                    batch.clear()
                    batch_open = False
                elif len(batch) >= self.max_count:
                    self._commit_batch(cur, batch)
                    batch_open = False

    def _run_autocommit(self, conn: sqlite3.Connection, cur: sqlite3.Cursor, job: _Job) -> None:
        attempt = 0
        while True:
            try:
                result = self._run_job(conn, cur, job)
            except Exception as err:
                if (self.auto_reconnect and _is_busy(err) and attempt < self.max_retries):
                    attempt += 1
                    self._n_retries += 1
                    time.sleep(_jittered_backoff(attempt, self.retry_delay))
                    continue
                if conn.in_transaction:
                    conn.rollback()
                self._fail(job, err)
                return
            if conn.in_transaction:
                conn.commit()
            if self._query_hooks and job.kind != _CALL:
                self._trigger_hooks(job.sql, job.params)
            job.token._settle(result)
            return

    def _serve_transaction(self, conn: sqlite3.Connection, cur: sqlite3.Cursor, begin: _Job) -> None:
        """Run one explicit transaction to completion.

        While it is open the writer only accepts that transaction's own
        statements; everything else stays queued, which is what isolates it.
        """
        tx = begin.tx
        assert tx is not None
        err = self._begin(cur)
        if err is not None:
            self._fail(begin, err)
            self._finish_tx(tx, err)
            return
        if tx.direct:
            self._lend_connection(conn, cur, begin, tx)
            return
        begin.token._settle(_EMPTY)

        executed: List[_Job] = []
        broken: Optional[BaseException] = None

        while True:
            job = self._take_tx(tx)
            if job is None:  # worker closing, or the owning thread died
                LOGGER.warning("Rolling back abandoned transaction")
                break
            if job.kind == _COMMIT:
                if broken is not None:
                    error = TransactionError(
                        "Transaction was rolled back by SQLite and cannot be committed"
                    )
                    error.__cause__ = broken
                    self._fail(job, error)
                    break
                try:
                    cur.execute("COMMIT")
                except sqlite3.Error as commit_err:
                    self._fail(job, commit_err)
                    break
                self._committed(cur)
                if self._query_hooks:
                    for done in executed:
                        self._trigger_hooks(done.sql, done.params)
                job.token._settle(_EMPTY)
                break
            if job.kind == _ROLLBACK:
                try:
                    if conn.in_transaction:
                        cur.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                job.token._settle(_EMPTY)
                break
            if broken is not None:
                error = TransactionError("Transaction is no longer active")
                error.__cause__ = broken
                self._fail(job, error)
                continue
            try:
                result = self._run_job(conn, cur, job)
            except Exception as stmt_err:
                self._fail(job, stmt_err)
                if not conn.in_transaction:
                    broken = stmt_err
                continue
            job.token._settle(result)
            executed.append(job)
            if not conn.in_transaction:
                broken = TransactionError("A statement ended the transaction early")

        if conn.in_transaction:
            try:
                cur.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        self._finish_tx(tx, TransactionError("Transaction is no longer active"))

    def _lend_connection(self, conn: sqlite3.Connection, cur: sqlite3.Cursor,
                         begin: _Job, tx: _TxState) -> None:
        """Hand the open transaction to its owner thread and wait for it.

        The owner executes on the connection under ``_conn_lock``; the writer
        stays parked (and ``_writer_busy`` stays set) so nothing else can use
        the connection until the transaction is over.
        """
        self._writer_has_conn = False
        self._conn_lock.release()
        begin.token._settle(_EMPTY)
        with self._lock:
            while not tx.done:
                owner = tx.owner_thread
                if self._closing or (owner is not None and not owner.is_alive()):
                    break
                self._writer_waiting = True
                self._cv_jobs.wait(1.0)
                self._writer_waiting = False
        self._writer_acquire()
        tx.finished = True
        if conn.in_transaction:
            LOGGER.warning("Rolling back abandoned transaction")
            try:
                cur.execute("ROLLBACK")
            except sqlite3.Error:
                pass

    def _finish_tx(self, tx: _TxState, err: BaseException) -> None:
        with self._lock:
            tx.finished = True
            leftovers = list(tx.jobs)
            tx.jobs.clear()
        for job in leftovers:
            job.token._settle(None, err)

    # ------------------------------------------------------------------
    # Submission primitives (shared with AsyncSqliteWorker)
    # ------------------------------------------------------------------

    def _closed_error(self) -> WorkerClosedError:
        if self._fatal is not None:
            err = WorkerClosedError(f"SqliteWorker stopped: {self._fatal}")
            err.__cause__ = self._fatal
            return err
        return WorkerClosedError("SqliteWorker is closed")

    def _current_tx(self) -> Optional[_TxState]:
        tx = self._ctx_tx.get()
        if tx is not None and not tx.finished:
            return tx
        return None

    def _enqueue(
        self,
        kind: int,
        sql: Any,
        params: Any,
        priority: int = QueryPriority.NORMAL,
        *,
        tx: Optional[_TxState] = None,
        begin: Optional[_TxState] = None,
        detached: bool = False,
        callback: Optional[Callable[[QueryToken], None]] = None,
        block: bool = True,
    ) -> QueryToken:
        token = QueryToken(callback)
        job = _Job(kind, sql, params, token, detached)
        if tx is None:
            job.tx = begin
            job.autocommit = kind == _CALL or (
                kind == _EXEC and _classify(sql) == _AUTOCOMMIT
            )
        lane = self._lanes[min(max(int(priority), 0), 2)]

        with self._lock:
            if self._closing:
                raise self._closed_error()
            if tx is not None:
                if tx.finished:
                    raise TransactionError("Transaction is no longer active")
                tx.jobs.append(job)
            else:
                if self._pending >= self._max_queue_size:
                    self._wait_for_space(block)
                lane.append(job)
                self._pending += 1
            self._n_submitted += 1
            if self._writer_waiting:
                self._cv_jobs.notify()

        if tx is None and callback is None and kind != _BEGIN:
            # Remember this thread's latest write per lane for read-your-writes.
            last = getattr(self._tl, "last", None)
            if last is None:
                last = self._tl.last = [None, None, None]
            last[min(max(int(priority), 0), 2)] = token
        return token

    def _wait_for_space(self, block: bool) -> None:
        """Called with the lock held while the queue is full."""
        timeout = self._queue_timeout
        on_writer = threading.current_thread() is self._thread
        if not block or on_writer or (timeout is not None and timeout <= 0):
            raise QueueFullError(
                f"Write queue is full ({self._max_queue_size} items). "
                "Reduce the write rate or increase max_queue_size."
            )
        deadline = None if timeout is None else time.monotonic() + timeout
        self._space_waiters += 1
        try:
            while self._pending >= self._max_queue_size:
                if self._closing:
                    raise self._closed_error()
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise QueueFullError(
                        f"Write queue still full after {timeout}s "
                        f"({self._max_queue_size} items)."
                    )
                self._cv_space.wait(remaining)
            if self._closing:
                raise self._closed_error()
        finally:
            self._space_waiters -= 1

    def _result(self, token: QueryToken, timeout: Optional[float] = None) -> Result:
        if not token._done:
            if self._in_hook():
                raise self._hook_error()
            token._wait(timeout)
        if token._error is not None:
            raise token._error
        assert token._value is not None
        return token._value

    def _in_hook(self) -> bool:
        return (
            getattr(self._tl, "in_hook", False)
            or threading.current_thread() is self._thread
        )

    @staticmethod
    def _hook_error() -> SqliteWorkerError:
        return SqliteWorkerError(
            "Hooks may read, or queue writes with execute(), but must not wait "
            "on a write: that could deadlock the writer. Hand the work to "
            "another thread instead."
        )

    def _await_own_writes(self) -> None:
        """Read-your-writes: wait until this thread's queued writes committed."""
        last = getattr(self._tl, "last", None)
        if last is None or self._in_hook():
            return
        for i in (0, 1, 2):
            token = last[i]
            if token is not None:
                if not token._done:
                    token._wait()
                last[i] = None

    def _read(self, sql: str, params: Any, kind: int = _READ) -> Result:
        """Execute a read on the calling thread via the read pool."""
        pool = self._read_pool
        assert pool is not None
        self._await_own_writes()
        t0 = time.perf_counter()
        try:
            rows = pool.execute(sql, params)
        except sqlite3.OperationalError as err:
            if kind == _READ_MAYBE and "readonly" in str(err).lower():
                # A WITH ... INSERT/UPDATE/DELETE: hand it to the writer.
                return self._result(self._enqueue(_EXEC, sql, params))
            with self._stats_lock:
                self._n_failed += 1
            raise
        except sqlite3.Error:
            with self._stats_lock:
                self._n_failed += 1
            raise
        elapsed = time.perf_counter() - t0
        if elapsed > self._slowest_read:
            self._slowest_read = elapsed
        self._read_latency.record(elapsed * 1000.0)
        if self._query_hooks:
            self._trigger_hooks(sql, params)
        return Result(rows, -1, None)

    def _exec(self, kind: int, sql: Any, params: Any, priority: int = QueryPriority.NORMAL) -> Result:
        sql_kind = _classify(sql) if kind == _EXEC else _WRITE
        if sql_kind >= _TX_BEGIN:
            self._transaction_control(sql_kind)
            return _EMPTY
        tx = self._current_tx()
        if tx is not None:
            return self._in_tx(tx, kind, sql, params)
        if sql_kind <= _READ_MAYBE and self._read_pool is not None:
            return self._read(sql, params, sql_kind)
        if self._in_hook():
            raise self._hook_error()
        result = self._try_direct(kind, sql, params, sql_kind == _AUTOCOMMIT or kind == _CALL)
        if result is not None:
            return result
        return self._result(self._enqueue(kind, sql, params, priority))

    def _try_direct(self, kind: int, sql: Any, params: Any, autocommit: bool) -> Optional[Result]:
        """Run a write on the calling thread when the writer is idle.

        Handing a statement to the writer thread and waiting for the answer
        costs two context switches — more than a small write itself.  When
        nothing is queued the caller simply borrows the connection, exactly
        like a lock-protected connection would.  Under contention this
        returns ``None`` and the statement is queued for group commit.
        """
        if not self._hold_conn():
            return None
        try:
            conn, cur = self._conn, self._cur
            assert conn is not None and cur is not None
            if not autocommit:
                try:
                    cur.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as err:
                    if _is_busy(err):
                        return None          # let the writer retry with backoff
                    raise
            try:
                result = self._run(conn, cur, kind, sql, params)
                if conn.in_transaction:
                    cur.execute("COMMIT")
            except BaseException:
                self._n_failed += 1
                if conn.in_transaction:
                    try:
                        cur.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise
            self._committed(cur)
        finally:
            self._conn_lock.release()
        if self._query_hooks and kind != _CALL:
            self._trigger_hooks(sql, params)
        return result

    def _begin_held(self, tx: _TxState) -> bool:
        """Start *tx* on the calling thread, holding the connection throughout.

        Returns False when the writer has a backlog (the transaction then
        waits its turn in the queue and the writer lends the connection).
        """
        if not self._hold_conn():
            return False
        try:
            self._cur.execute("BEGIN IMMEDIATE")  # type: ignore[union-attr]
        except BaseException as err:
            self._conn_lock.release()
            if isinstance(err, sqlite3.OperationalError) and _is_busy(err):
                return False                 # queue it: the writer retries with backoff
            raise
        tx.held = True
        tx.guard = threading.Lock()
        with self._lock:
            self._held_tx = tx
        return True

    def _in_tx(self, tx: _TxState, kind: int, sql: Any, params: Any) -> Result:
        """Execute inside an open transaction."""
        if not tx.direct:
            return self._result(self._enqueue(kind, sql, params, tx=tx))
        with tx.guard:
            conn, cur = self._conn, self._cur
            if tx.finished or tx.done or conn is None or cur is None:
                raise TransactionError("Transaction is no longer active")
            if tx.broken is not None:
                raise TransactionError("Transaction is no longer active") from tx.broken
            try:
                result = self._run(conn, cur, kind, sql, params)
            except Exception as err:
                self._n_failed += 1
                if not conn.in_transaction:      # SQLite aborted the whole thing
                    tx.broken = err
                raise
            if not conn.in_transaction:
                tx.broken = TransactionError("A statement ended the transaction early")
            elif self._query_hooks and kind != _CALL:
                tx.executed.append((sql, params))
            return result

    def _end_direct_tx(self, tx: _TxState, commit: bool) -> None:
        hooks: List[Tuple[Any, Any]] = []
        release = False
        try:
            with tx.guard:
                conn, cur = self._conn, self._cur
                if tx.finished or tx.done or conn is None or cur is None:
                    if commit:
                        raise TransactionError("Transaction is no longer active")
                    return
                try:
                    if not commit:
                        if conn.in_transaction:
                            cur.execute("ROLLBACK")
                    elif tx.broken is not None:
                        raise TransactionError(
                            "Transaction was rolled back by SQLite and cannot be committed"
                        ) from tx.broken
                    else:
                        cur.execute("COMMIT")
                        self._committed(cur)
                        hooks = tx.executed
                finally:
                    if conn.in_transaction:
                        try:
                            cur.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                    with self._lock:
                        tx.done = True
                        if tx.held:
                            tx.finished = True
                            self._held_tx = None
                            release = True
                        elif self._writer_waiting:
                            self._cv_jobs.notify()
        finally:
            if release:
                self._conn_lock.release()
        for sql, params in hooks:        # after commit, outside every lock
            self._trigger_hooks(sql, params)

    def _transaction_control(self, sql_kind: int) -> None:
        """Map raw BEGIN / COMMIT / ROLLBACK strings onto the real API."""
        if sql_kind == _TX_BEGIN:
            self.begin_transaction()
        elif sql_kind == _TX_COMMIT:
            self.commit_transaction()
        else:
            self.rollback_transaction()

    # ------------------------------------------------------------------
    # Classic token API (backward compatible)
    # ------------------------------------------------------------------

    def execute(
        self,
        query: str,
        values: Params = None,
        always_return_token: bool = False,
        priority: int = QueryPriority.NORMAL,
    ) -> Optional[QueryToken]:
        """Submit a statement without waiting for it.

        Statements that return rows (``SELECT``, ``WITH``, ``PRAGMA``,
        ``... RETURNING``) — and any statement when ``always_return_token`` is
        true — return a :class:`QueryToken` for :meth:`fetch_results`.  Other
        statements are fire-and-forget and return ``None``; if one fails the
        error is logged and counted in :meth:`get_metrics`.

        Prefer :meth:`run` / :meth:`query` unless you specifically want
        fire-and-forget writes.

        Inside a :meth:`transaction`, statements run synchronously and raise
        on failure so a transaction can never commit half-applied.
        """
        params = _normalize_params(values)
        sql_kind = _classify(query)
        wants = always_return_token or _returns_rows(query)

        if sql_kind >= _TX_BEGIN:
            self._transaction_control(sql_kind)
            return self._settled(_EMPTY) if always_return_token else None

        tx = self._current_tx()
        if tx is not None:
            result = self._in_tx(tx, _EXEC, query, params)
            return self._settled(result) if wants else None

        if sql_kind <= _READ_MAYBE and self._read_pool is not None:
            token = QueryToken()
            try:
                token._settle(self._read(query, params, sql_kind))
            except Exception as err:
                token._settle(None, err)
            return token

        token = self._enqueue(_EXEC, query, params, priority, detached=not wants)
        return token if wants else None

    @staticmethod
    def _settled(result: Result) -> QueryToken:
        token = QueryToken()
        token._settle(result)
        return token

    def fetch_results(self, token: Optional[QueryToken], timeout: Optional[float] = None) -> Any:
        """Wait for *token* and return its rows.

        Raises the statement's ``sqlite3`` exception if it failed, and
        ``TimeoutError`` if *timeout* seconds pass first.  Returns ``None``
        when *token* is ``None`` (a fire-and-forget statement).
        """
        if token is None:
            return None
        if not isinstance(token, QueryToken):
            raise TypeError("fetch_results() expects the token returned by execute()")
        return self._result(token, timeout).rows

    def execute_and_fetch(self, query: str, values: Params = None, always_synchronous: bool = True) -> Any:
        """Submit a statement, wait for it to commit, and return its rows."""
        return self.fetch_results(
            self.execute(query, values, always_return_token=always_synchronous)
        )

    def execute_many(
        self,
        query: str,
        values_list: Iterable[Params],
        priority: int = QueryPriority.NORMAL,
    ) -> None:
        """Fire-and-forget ``executemany``.  Use :meth:`run_many` to wait."""
        rows = [_normalize_params(v) for v in values_list]
        tx = self._current_tx()
        if tx is not None:
            self._in_tx(tx, _MANY, query, rows)
        else:
            self._enqueue(_MANY, query, rows, priority, detached=True)

    # ------------------------------------------------------------------
    # Transactions
    # ------------------------------------------------------------------

    def transaction(self) -> "Transaction":
        """Return a context manager for an atomic, isolated transaction.

        ::

            with db.transaction() as tx:
                tx.run("UPDATE accounts SET balance = balance - ? WHERE id = ?", (50, 1))
                tx.run("UPDATE accounts SET balance = balance + ? WHERE id = ?", (50, 2))

        Commits on success, rolls back if the block raises.  Nested blocks
        become savepoints.
        """
        return Transaction(self)

    def begin_transaction(self) -> None:
        if self._current_tx() is not None:
            raise TransactionError("Transaction already in progress")
        Transaction(self).__enter__()

    def commit_transaction(self) -> None:
        tx = self._current_tx()
        if tx is None:
            raise TransactionError("No transaction in progress")
        tx.handle._finish(commit=True)

    def rollback_transaction(self) -> None:
        tx = self._current_tx()
        if tx is None:
            raise TransactionError("No transaction in progress")
        tx.handle._finish(commit=False)

    # ------------------------------------------------------------------
    # CRUD helpers
    # ------------------------------------------------------------------

    def insert(self, table_name: str, data: Dict[str, Any]) -> Optional[QueryToken]:
        sql, params = _build_insert(table_name, data)
        return self.execute(sql, params, always_return_token=True)

    def update(self, table_name: str, data: Dict[str, Any], conditions: Dict[str, Any]) -> Optional[QueryToken]:
        sql, params = _build_update(table_name, data, conditions)
        return self.execute(sql, params, always_return_token=True)

    def delete(self, table_name: str, conditions: Dict[str, Any]) -> Optional[QueryToken]:
        sql, params = _build_delete(table_name, conditions)
        return self.execute(sql, params, always_return_token=True)

    def select(
        self,
        table_name: str,
        columns: Optional[List[str]] = None,
        conditions: Optional[Dict[str, Any]] = None,
        order_by: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> Optional[QueryToken]:
        sql, params = _build_select(table_name, columns, conditions, order_by, limit)
        return self.execute(sql, params)

    # ------------------------------------------------------------------
    # Hooks
    # ------------------------------------------------------------------

    def register_hook(self, hook_name: str, callback: Callable[..., Any]) -> None:
        """Call ``callback(query, values)`` after matching statements.

        Hook names: ``on_query``, ``on_insert``, ``on_update``, ``on_delete``,
        ``on_select``.  Write hooks fire **after the change is committed**
        (never for rolled-back work) and before the writing call returns.
        They may run on the writer thread, so keep them quick.  Inside a hook
        you may read and may queue writes with :meth:`execute`, but waiting
        on a write (``run`` / ``fetch_results``) raises ``SqliteWorkerError``.
        """
        with self._hooks_lock:
            hooks = dict(self._query_hooks)
            hooks[hook_name] = hooks.get(hook_name, []) + [callback]
            self._query_hooks = hooks

    def unregister_hook(self, hook_name: str, callback: Optional[Callable[..., Any]] = None) -> None:
        with self._hooks_lock:
            hooks = dict(self._query_hooks)
            if hook_name in hooks:
                remaining = (
                    [] if callback is None
                    else [cb for cb in hooks[hook_name] if cb != callback]
                )
                if remaining:
                    hooks[hook_name] = remaining
                else:
                    del hooks[hook_name]
            self._query_hooks = hooks

    def _trigger_hooks(self, query: Any, values: Any) -> None:
        registry = self._query_hooks       # replaced, never mutated: safe to read
        if not registry or not isinstance(query, str):
            return
        hooks = list(registry.get("on_query", ()))
        head = query.lstrip()[:6].lower()
        specific = {"insert": "on_insert", "update": "on_update",
                    "delete": "on_delete", "select": "on_select"}.get(head)
        if specific:
            hooks.extend(registry.get(specific, ()))
        tl = self._tl
        outer = getattr(tl, "in_hook", False)
        tl.in_hook = True
        try:
            for hook in hooks:
                try:
                    hook(query, values)
                except Exception as err:
                    LOGGER.error("Hook error: %s", err, exc_info=True)
        finally:
            tl.in_hook = outer

    # ------------------------------------------------------------------
    # Migrations
    # ------------------------------------------------------------------

    def apply_migration(self, version: str, name: str, up_sql: str) -> bool:
        """Apply a migration once.  Returns False if *version* was already applied.

        The whole migration and its bookkeeping row commit atomically: if any
        statement fails, nothing is applied and the error is raised.
        """
        with self.transaction() as tx:
            tx.run(_MIGRATIONS_DDL)
            if tx.query_one("SELECT 1 FROM _migrations WHERE version = ?", (version,)):
                LOGGER.info("Migration %s already applied", version)
                return False
            tx.run_script(up_sql)
            tx.run("INSERT INTO _migrations (version, name) VALUES (?, ?)", (version, name))
        LOGGER.info("Migration %s applied", version)
        return True

    def rollback_migration(self, version: str, down_sql: str) -> bool:
        """Run *down_sql* and forget *version*.  Returns False if it was not applied."""
        with self.transaction() as tx:
            tx.run(_MIGRATIONS_DDL)
            if not tx.query_one("SELECT 1 FROM _migrations WHERE version = ?", (version,)):
                LOGGER.info("Migration %s not found", version)
                return False
            tx.run_script(down_sql)
            tx.run("DELETE FROM _migrations WHERE version = ?", (version,))
        LOGGER.info("Migration %s rolled back", version)
        return True

    def migrate(self, migrations: Iterable[Tuple[str, str, str]]) -> List[str]:
        """Apply ``(version, name, sql)`` migrations in order; return the versions newly applied."""
        return [
            version for version, name, sql in migrations
            if self.apply_migration(version, name, sql)
        ]

    def get_applied_migrations(self) -> List[Tuple[str, str, str]]:
        """Return ``(version, name, applied_at)`` for every applied migration."""
        exists = self.query_one(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = '_migrations'"
        )
        if not exists:
            return []
        return self.query(
            "SELECT version, name, CAST(applied_at AS TEXT) FROM _migrations ORDER BY id"
        )

    # ------------------------------------------------------------------
    # Operations
    # ------------------------------------------------------------------

    def backup(self, target: Union[str, "os.PathLike[str]"]) -> None:
        """Write a consistent snapshot of the live database to *target*.

        Uses SQLite's online backup API.  For file databases it does not block
        writers.
        """
        target = os.fspath(target)

        def copy(source: sqlite3.Connection) -> None:
            dest = sqlite3.connect(target)
            try:
                source.backup(dest)
            finally:
                dest.close()

        tx = self._current_tx()
        if tx is not None:
            self._in_tx(tx, _CALL, copy, ())
            return
        if self._is_memory:
            self._exec(_CALL, copy, ())
            return
        self._await_own_writes()
        if self._closing:
            raise self._closed_error()
        source = sqlite3.connect(self._file_name, timeout=self._busy_timeout, uri=self._is_uri)
        try:
            copy(source)
        finally:
            source.close()

    @property
    def queue_size(self) -> int:
        """Writes waiting in the queue (not yet picked up by the writer)."""
        return self._pending

    @property
    def read_pool_size(self) -> int:
        """Maximum pooled read connections (0 when reads go through the writer)."""
        return self._read_pool.size if self._read_pool else 0

    @property
    def closed(self) -> bool:
        return self._closing

    def get_metrics(self) -> Dict[str, Any]:
        """Point-in-time counters and latency percentiles (milliseconds)."""
        w50, w95, w99, wmean, _ = self._write_latency.summary()
        r50, r95, r99, rmean, n_reads = self._read_latency.summary()
        return {
            "submitted": self._n_submitted,
            "executed_writes": self._n_writes,
            "executed_reads": n_reads,
            "commits": self._n_commits,
            "wal_checkpoints": self._n_checkpoints,
            "failed": self._n_failed,
            "retries": self._n_retries,
            "reconnects": 0,
            "queue_depth": self._pending,
            "worker_alive": self._thread.is_alive(),
            "read_pool_size": self.read_pool_size,
            "write_latency_p50_ms": round(w50, 3),
            "write_latency_p95_ms": round(w95, 3),
            "write_latency_p99_ms": round(w99, 3),
            "write_latency_mean_ms": round(wmean, 3),
            "read_latency_p50_ms": round(r50, 3),
            "read_latency_p95_ms": round(r95, 3),
            "read_latency_p99_ms": round(r99, 3),
            "read_latency_mean_ms": round(rmean, 3),
        }

    def health_check(self) -> bool:
        """True if the writer is alive and the database answers a query."""
        try:
            return self._thread.is_alive() and self.query_value("SELECT 1") == 1
        except Exception as err:
            LOGGER.warning("Health check failed: %s", err)
            return False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def close(self) -> None:
        """Flush every queued write, commit, and release all connections.

        Idempotent.  Also runs automatically at interpreter exit.
        """
        with self._lock:
            already = self._closing
            self._closing = True
            self._cv_jobs.notify_all()
            self._cv_space.notify_all()
        if threading.current_thread() is not self._thread:
            self._thread.join()
        if already and self._closed:
            return
        self._closed = True
        if self._read_pool:
            self._read_pool.close()
        _LIVE_WORKERS.discard(self)

    def __enter__(self) -> "SqliteWorker":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def __repr__(self) -> str:
        status = "closed" if self._closing else "open"
        return (
            f"SqliteWorker(file={self._file_name!r}, "
            f"queue={self.queue_size}/{self._max_queue_size}, "
            f"status={status})"
        )


# ---------------------------------------------------------------------------
# Transactions
# ---------------------------------------------------------------------------

class Transaction(_QueryAPI):
    """An explicit transaction; see :meth:`SqliteWorker.transaction`.

    Use the methods on this object (``tx.run``, ``tx.query`` ...) or keep
    calling the worker from the same thread — both join the transaction.
    Other threads' statements wait until it finishes.
    """

    def __init__(self, worker: SqliteWorker) -> None:
        self.worker = worker
        self._state: Optional[_TxState] = None
        self._savepoint: Optional[str] = None
        self._outer: Optional[_TxState] = None
        self._active = False

    def _exec(self, kind: int, sql: Any, params: Any, priority: int = QueryPriority.NORMAL) -> Result:
        if not self._active or self._state is None:
            raise TransactionError("Transaction is not active")
        return self.worker._in_tx(self._state, kind, sql, params)

    def __enter__(self) -> "Transaction":
        if self._active:
            raise TransactionError("Transaction already started")
        worker = self.worker
        outer = worker._current_tx()
        if outer is not None:
            # Nested: a savepoint inside the enclosing transaction.
            outer.depth += 1
            self._state = outer
            self._savepoint = f"sqlite_worker_sp_{outer.depth}"
            self._active = True
            try:
                self._exec(_EXEC, f"SAVEPOINT {self._savepoint}", ())
            except BaseException:
                outer.depth -= 1
                self._active = False
                raise
            return self

        if worker._in_hook():
            raise worker._hook_error()
        state = _TxState(threading.current_thread(), direct=True)
        state.handle = self
        if not worker._begin_held(state):
            # The writer is busy: wait in line, then borrow the connection.
            state.guard = worker._conn_lock
            token = worker._enqueue(_BEGIN, "BEGIN", (), begin=state)
            try:
                worker._result(token)
            except BaseException:
                # Interrupted while waiting for our turn: make sure the writer
                # is not left with a transaction nobody will finish.
                worker._end_direct_tx(state, commit=False)
                raise
        self._state = state
        self._outer = worker._ctx_tx.get()
        worker._ctx_tx.set(state)
        self._active = True
        return self

    def _finish(self, commit: bool) -> None:
        if not self._active or self._state is None:
            raise TransactionError("Transaction is not active")
        worker = self.worker
        state = self._state
        if self._savepoint is not None:
            try:
                if not commit:
                    self._exec(_EXEC, f"ROLLBACK TO {self._savepoint}", ())
                self._exec(_EXEC, f"RELEASE {self._savepoint}", ())
            finally:
                state.depth -= 1
                self._active = False
            return
        try:
            worker._end_direct_tx(state, commit)
        finally:
            self._active = False
            if worker._ctx_tx.get() is state:
                worker._ctx_tx.set(self._outer)

    def commit(self) -> None:
        self._finish(commit=True)

    def rollback(self) -> None:
        self._finish(commit=False)

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if not self._active:
            return           # already committed / rolled back by hand
        if exc_type is None:
            self._finish(commit=True)
            return
        try:
            self._finish(commit=False)
        except Exception as err:
            LOGGER.warning("Rollback failed: %s", err)



# Backward-compatible name.
TransactionContext = Transaction
