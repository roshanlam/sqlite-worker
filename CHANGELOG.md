# Changelog

## 1.0.0

A rebuilt core. The 0.x API still works; the behaviour behind it is now
correct under concurrency.

### Fixed

- **`close()` dropped queued writes.** It now drains the queue, and also runs
  at interpreter exit.
- **A read right after a write could miss it.** A thread now always sees its
  own earlier writes.
- **Transactions were not isolated.** Another thread's write could land inside
  your open transaction and be rolled back with it. Other threads now wait.
- **A failed migration was recorded as applied.** Migrations are atomic and
  raise on failure.
- **Named parameters stored the wrong value** (`{"v": 7}` inserted `'v'`).
- **An unopenable database hung callers forever.** The constructor now raises.
- Unfetched `SELECT` tokens no longer exhaust a fixed pool of result slots.
- Script splitting no longer breaks triggers or strings containing `;`.

### Added

- `run`, `run_many`, `run_script`, `query`, `query_one`, `query_value`.
- `Result(rows, rowcount, lastrowid)`.
- `AsyncSqliteWorker` and `async with db.transaction()`.
- Nested transactions (savepoints); `tx.run()` / `tx.query()` on the
  transaction object.
- `migrate()`, `backup()`, `health_check()`, `get_metrics()`.
- Options: `read_pool_size`, `queue_timeout`, `busy_timeout`,
  `wal_size_limit`, `pragmas`, `row_factory`, `detect_types`; `dict_row`.
- Automatic WAL truncation under constant read traffic.
- Type hints (`py.typed`), `pyproject.toml`, CI, benchmarks, a randomized
  stress test.

### Changed — read this when upgrading from 0.x

- **Errors are raised.** `fetch_results()` used to *return* the exception
  object; it now raises it. Replace `isinstance(result, Exception)` checks
  with `try/except sqlite3.Error`.
- **Tokens are opaque objects**, not strings. Pass them to `fetch_results()`
  as before.
- **A full queue blocks** the submitter (as in 0.0.x) instead of failing; set
  `queue_timeout` to get `QueueFullError`.
- **`detect_types` defaults to `0`**, like the standard library, so
  `TIMESTAMP` columns come back as stored strings. The old default relied on
  converters deprecated in Python 3.12 that crash on ISO-8601 values; pass
  `detect_types=sqlite3.PARSE_DECLTYPES` to keep it.
- **WAL mode is on by default** for file databases (`wal_mode=False` to opt out).
- The `_migrations` table is created on first use rather than at startup.
- Hooks for writes fire after commit, and not at all for rolled-back work.
- `PRAGMA temp_store=MEMORY` is no longer set; it made parallel reads slower.
- Python 3.9+ is required.
