"""asyncio interface to sqlite-worker.

Writes are handed straight to the writer thread and resolved back onto the
event loop with ``call_soon_threadsafe`` — no executor hop, no thread per
call.  Reads run on a small dedicated thread pool backed by the read-only
connection pool.  The event loop is never blocked.

::

    async with AsyncSqliteWorker("app.db") as db:
        await db.run("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY, v TEXT)")
        await db.run("INSERT INTO t (v) VALUES (?)", ("hello",))
        rows = await db.query("SELECT * FROM t")

        async with db.transaction() as tx:
            await tx.run("UPDATE t SET v = ? WHERE id = ?", ("bye", 1))
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .exceptions import QueueFullError, SqliteWorkerError, TransactionError
from .main import (
    _BEGIN,
    _COMMIT,
    _EXEC,
    _MANY,
    _READ_MAYBE,
    _ROLLBACK,
    _SCRIPT,
    _TX_BEGIN,
    _WRITE,
    Params,
    QueryPriority,
    QueryToken,
    Result,
    SqliteWorker,
    _build_delete,
    _build_insert,
    _build_select,
    _build_update,
    _classify,
    _normalize_params,
    _TxState,
)


def _resolve(future: "asyncio.Future[Result]", token: QueryToken) -> None:
    if future.done():          # the awaiting task was cancelled
        return
    if token._error is not None:
        future.set_exception(token._error)
    else:
        future.set_result(token._value)  # type: ignore[arg-type]


class _AsyncQueryAPI:
    """Awaitable convenience methods shared by the worker and its transactions."""

    async def _exec(self, kind: int, sql: Any, params: Any, priority: int = QueryPriority.NORMAL) -> Result:
        raise NotImplementedError

    async def run(self, sql: str, params: Params = None, *, priority: int = QueryPriority.NORMAL) -> Result:
        """Execute one statement; resolves once it is **committed**."""
        return await self._exec(_EXEC, sql, _normalize_params(params), priority)

    async def run_many(
        self, sql: str, seq_of_params: Iterable[Params], *, priority: int = QueryPriority.NORMAL
    ) -> Result:
        """Execute one statement for every parameter set, atomically."""
        rows = [_normalize_params(p) for p in seq_of_params]
        return await self._exec(_MANY, sql, rows, priority)

    async def run_script(self, script: str) -> None:
        """Execute a multi-statement SQL script atomically."""
        await self._exec(_SCRIPT, script, (), QueryPriority.NORMAL)

    async def query(self, sql: str, params: Params = None) -> List[Any]:
        """Run a query and return all rows."""
        return (await self._exec(_EXEC, sql, _normalize_params(params))).rows

    async def query_one(self, sql: str, params: Params = None) -> Any:
        """Return the first row, or ``None``."""
        rows = await self.query(sql, params)
        return rows[0] if rows else None

    async def query_value(self, sql: str, params: Params = None, default: Any = None) -> Any:
        """Return the first column of the first row, or *default*."""
        row = await self.query_one(sql, params)
        if row is None:
            return default
        if isinstance(row, Mapping):
            return next(iter(row.values()))
        return row[0]

    # CRUD helpers -------------------------------------------------------

    async def insert(self, table: str, data: Dict[str, Any]) -> Result:
        return await self.run(*_build_insert(table, data))

    async def update(self, table: str, data: Dict[str, Any], conditions: Dict[str, Any]) -> Result:
        return await self.run(*_build_update(table, data, conditions))

    async def delete(self, table: str, conditions: Dict[str, Any]) -> Result:
        return await self.run(*_build_delete(table, conditions))

    async def select(
        self,
        table: str,
        columns: Optional[Sequence[str]] = None,
        conditions: Optional[Mapping[str, Any]] = None,
        order_by: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> List[Any]:
        return await self.query(*_build_select(table, columns, conditions, order_by, limit))


class AsyncSqliteWorker(_AsyncQueryAPI):
    """asyncio-native SQLite worker.  Accepts the same options as :class:`SqliteWorker`."""

    def __init__(self, file_name: Any, *args: Any, **kwargs: Any) -> None:
        self._worker = SqliteWorker(file_name, *args, **kwargs)
        self._read_executor = ThreadPoolExecutor(
            max_workers=max(1, self._worker.read_pool_size),
            thread_name_prefix="sqlite-worker-read",
        )
        self._last_nowait: Optional["asyncio.Future[Result]"] = None

    @property
    def sync(self) -> SqliteWorker:
        """The underlying :class:`SqliteWorker` (safe to share with threads)."""
        return self._worker

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _submit(
        self,
        kind: int,
        sql: Any,
        params: Any,
        priority: int = QueryPriority.NORMAL,
        *,
        tx: Optional[_TxState] = None,
        begin: Optional[_TxState] = None,
        block: bool = False,
    ) -> "asyncio.Future[Result]":
        """Queue a job; return a future resolved from the writer thread."""
        loop = asyncio.get_running_loop()
        future: "asyncio.Future[Result]" = loop.create_future()

        def on_done(token: QueryToken) -> None:
            try:
                loop.call_soon_threadsafe(_resolve, future, token)
            except RuntimeError:   # loop already closed
                pass

        self._worker._enqueue(
            kind, sql, params, priority, tx=tx, begin=begin, callback=on_done, block=block
        )
        return future

    async def _write(
        self,
        kind: int,
        sql: Any,
        params: Any,
        priority: int = QueryPriority.NORMAL,
        *,
        tx: Optional[_TxState] = None,
        begin: Optional[_TxState] = None,
    ) -> "asyncio.Future[Result]":
        try:
            return self._submit(kind, sql, params, priority, tx=tx, begin=begin)
        except QueueFullError:
            pass
        # Backpressure: wait for room off the event loop.
        loop = asyncio.get_running_loop()
        future: "asyncio.Future[Result]" = loop.create_future()

        def on_done(token: QueryToken) -> None:
            try:
                loop.call_soon_threadsafe(_resolve, future, token)
            except RuntimeError:
                pass

        await loop.run_in_executor(
            None,
            lambda: self._worker._enqueue(
                kind, sql, params, priority, begin=begin, callback=on_done, block=True
            ),
        )
        return future

    async def _exec(self, kind: int, sql: Any, params: Any, priority: int = QueryPriority.NORMAL) -> Result:
        worker = self._worker
        sql_kind = _classify(sql) if kind == _EXEC else _WRITE
        if sql_kind >= _TX_BEGIN:
            raise TransactionError(
                "Use 'async with db.transaction()' instead of raw BEGIN/COMMIT/ROLLBACK"
            )
        tx = worker._current_tx()
        if tx is not None:
            return await self._submit(kind, sql, params, tx=tx)
        if sql_kind <= _READ_MAYBE and worker._read_pool is not None:
            pending = self._last_nowait
            if pending is not None:
                # Read-your-writes for execute_nowait().
                self._last_nowait = None
                if not pending.done():
                    await asyncio.wait([pending])
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                self._read_executor, worker._read, sql, params, sql_kind
            )
        return await (await self._write(kind, sql, params, priority))

    # ------------------------------------------------------------------
    # Extra API
    # ------------------------------------------------------------------

    async def execute(
        self, query: str, values: Params = None, priority: int = QueryPriority.NORMAL
    ) -> List[Any]:
        """Execute a statement and return its rows (``[]`` for plain writes)."""
        return (await self.run(query, values, priority=priority)).rows

    execute_and_fetch = execute

    async def execute_nowait(
        self, query: str, values: Params = None, priority: int = QueryPriority.NORMAL
    ) -> None:
        """Queue a write without waiting for it.  Failures are logged."""
        future = await self._write(_EXEC, query, _normalize_params(values), priority)
        future.add_done_callback(_log_failure)
        self._last_nowait = future

    async def execute_many(
        self, query: str, values_list: Iterable[Params], priority: int = QueryPriority.NORMAL
    ) -> None:
        await self.run_many(query, values_list, priority=priority)

    def transaction(self) -> "AsyncTransaction":
        """``async with db.transaction() as tx:`` — atomic and isolated."""
        return AsyncTransaction(self)

    # hooks / migrations / ops ------------------------------------------

    def register_hook(self, event: str, callback: Callable[..., Any]) -> None:
        self._worker.register_hook(event, callback)

    def unregister_hook(self, event: str, callback: Optional[Callable[..., Any]] = None) -> None:
        self._worker.unregister_hook(event, callback)

    async def _in_thread(self, fn: Callable[..., Any], *args: Any) -> Any:
        return await asyncio.get_running_loop().run_in_executor(None, fn, *args)

    async def apply_migration(self, version: str, name: str, sql: str) -> bool:
        return await self._in_thread(self._worker.apply_migration, version, name, sql)

    async def rollback_migration(self, version: str, down_sql: str) -> bool:
        return await self._in_thread(self._worker.rollback_migration, version, down_sql)

    async def migrate(self, migrations: Iterable[Tuple[str, str, str]]) -> List[str]:
        return await self._in_thread(self._worker.migrate, list(migrations))

    async def get_applied_migrations(self) -> List[Tuple[str, str, str]]:
        return await self._in_thread(self._worker.get_applied_migrations)

    async def backup(self, target: Any) -> None:
        await self._in_thread(self._worker.backup, target)

    async def health_check(self) -> bool:
        return await self._in_thread(self._worker.health_check)

    def get_metrics(self) -> Dict[str, Any]:
        return self._worker.get_metrics()

    @property
    def queue_size(self) -> int:
        return self._worker.queue_size

    # lifecycle ----------------------------------------------------------

    async def close(self) -> None:
        """Flush all queued writes and release every connection."""
        await self._in_thread(self._worker.close)
        self._read_executor.shutdown(wait=False)

    async def __aenter__(self) -> "AsyncSqliteWorker":
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()

    def __repr__(self) -> str:
        return "Async" + repr(self._worker)


def _log_failure(future: "asyncio.Future[Result]") -> None:
    if not future.cancelled() and future.exception() is not None:
        from .main import LOGGER
        LOGGER.error("Query failed: %s", future.exception())


class AsyncTransaction(_AsyncQueryAPI):
    """Async transaction; see :meth:`AsyncSqliteWorker.transaction`.

    Statements awaited on the transaction object — or on the worker from the
    same task — run inside it.  Other tasks' writes wait until it ends.
    """

    def __init__(self, db: AsyncSqliteWorker) -> None:
        self._db = db
        self._state: Optional[_TxState] = None
        self._outer: Optional[_TxState] = None
        self._savepoint: Optional[str] = None
        self._active = False

    async def _exec(self, kind: int, sql: Any, params: Any, priority: int = QueryPriority.NORMAL) -> Result:
        if not self._active or self._state is None:
            raise TransactionError("Transaction is not active")
        return await self._db._submit(kind, sql, params, tx=self._state)

    async def __aenter__(self) -> "AsyncTransaction":
        if self._active:
            raise TransactionError("Transaction already started")
        worker = self._db._worker
        outer = worker._current_tx()
        if outer is not None:
            outer.depth += 1
            self._state = outer
            self._savepoint = f"sqlite_worker_sp_{outer.depth}"
            self._active = True
            try:
                await self._exec(_EXEC, f"SAVEPOINT {self._savepoint}", ())
            except BaseException:
                outer.depth -= 1
                self._active = False
                raise
            return self

        state = _TxState(None)
        state.handle = self
        future = await self._db._write(_BEGIN, "BEGIN", (), begin=state)
        try:
            await asyncio.shield(future)
        except BaseException:
            # Cancelled while waiting for our turn: queue a rollback so the
            # writer is never left inside a transaction nobody will finish.
            try:
                worker._enqueue(_ROLLBACK, "ROLLBACK", (), tx=state, detached=True)
            except SqliteWorkerError:
                pass
            raise
        self._state = state
        self._outer = worker._ctx_tx.get()
        worker._ctx_tx.set(state)
        self._active = True
        return self

    async def _finish(self, commit: bool) -> None:
        if not self._active or self._state is None:
            raise TransactionError("Transaction is not active")
        worker = self._db._worker
        state = self._state
        if self._savepoint is not None:
            try:
                if not commit:
                    await self._exec(_EXEC, f"ROLLBACK TO {self._savepoint}", ())
                await self._exec(_EXEC, f"RELEASE {self._savepoint}", ())
            finally:
                state.depth -= 1
                self._active = False
            return
        try:
            kind, sql = (_COMMIT, "COMMIT") if commit else (_ROLLBACK, "ROLLBACK")
            # Shielded: once queued, the outcome must not depend on cancellation.
            await asyncio.shield(self._db._submit(kind, sql, (), tx=state))
        finally:
            self._active = False
            if worker._ctx_tx.get() is state:
                worker._ctx_tx.set(self._outer)

    async def commit(self) -> None:
        await self._finish(commit=True)

    async def rollback(self) -> None:
        await self._finish(commit=False)

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if not self._active:
            return
        if exc_type is None:
            await self._finish(commit=True)
            return
        try:
            await self._finish(commit=False)
        except Exception:
            pass



__all__ = ["AsyncSqliteWorker", "AsyncTransaction"]
