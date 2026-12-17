"""sqlite-worker: thread-safe and asyncio-safe SQLite for Python.

One writer thread with group commit, pooled WAL readers, isolated
transactions, zero dependencies.
"""

from .async_worker import AsyncSqliteWorker, AsyncTransaction
from .exceptions import (
    QueueFullError,
    SlotExhaustedError,
    SqliteWorkerError,
    TransactionError,
    WorkerClosedError,
)
from .main import (
    QueryPriority,
    QueryToken,
    Result,
    SqliteWorker,
    Transaction,
    dict_row,
)

__version__ = "1.0.0"

__all__ = [
    "SqliteWorker",
    "AsyncSqliteWorker",
    "Transaction",
    "AsyncTransaction",
    "Result",
    "QueryToken",
    "QueryPriority",
    "dict_row",
    "SqliteWorkerError",
    "WorkerClosedError",
    "QueueFullError",
    "SlotExhaustedError",
    "TransactionError",
    "__version__",
]
