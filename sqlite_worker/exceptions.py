class SqliteWorkerError(Exception):
    """Base class for all sqlite-worker errors.

    Errors raised by SQLite itself (bad SQL, constraint violations ...) are
    re-raised unchanged as ``sqlite3.Error`` subclasses.
    """


class WorkerClosedError(SqliteWorkerError):
    """The worker has been closed (or its writer stopped) and accepts no more work."""


class QueueFullError(SqliteWorkerError):
    """The write queue stayed full for longer than ``queue_timeout``."""


class TransactionError(SqliteWorkerError):
    """Invalid transaction usage, e.g. committing with no transaction open."""


class SlotExhaustedError(SqliteWorkerError):
    """Deprecated: never raised.  Kept so existing ``except`` clauses still import."""
