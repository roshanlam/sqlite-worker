# sqlite-worker

[![PyPI version](https://img.shields.io/pypi/v/sqlite-worker.svg)](https://pypi.org/project/sqlite-worker/)
[![Python versions](https://img.shields.io/pypi/pyversions/sqlite-worker.svg)](https://pypi.org/project/sqlite-worker/)
[![CI](https://github.com/roshanlam/sqlite-worker/actions/workflows/ci.yml/badge.svg)](https://github.com/roshanlam/sqlite-worker/actions/workflows/ci.yml)
[![License](https://img.shields.io/github/license/roshanlam/sqlite-worker.svg)](LICENSE)
[![PyPI Downloads](https://static.pepy.tech/personalized-badge/sqlite-worker?period=total&units=INTERNATIONAL_SYSTEM&left_color=BLACK&right_color=GREEN&left_text=downloads)](https://pepy.tech/projects/sqlite-worker)

**Use one SQLite database from many threads or asyncio tasks without `database is locked`, lost writes, or blocked readers.**

![sqlite-worker in 20 seconds](docs/demo.gif)

```sh
pip install sqlite-worker
```

Zero dependencies. Python 3.9+, including free-threaded builds. Fully typed.

```python
from sqlite_worker import SqliteWorker

db = SqliteWorker("app.db")            # share this one object with every thread

db.run("CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, name TEXT)")
user_id = db.run("INSERT INTO users (name) VALUES (?)", ("Ada",)).lastrowid

db.query("SELECT id, name FROM users")                           # [(1, 'Ada')]
db.query_value("SELECT count(*) FROM users")                     # 1

with db.transaction() as tx:                                     # atomic and isolated
    tx.run("UPDATE users SET name = ? WHERE id = ?", ("Grace", user_id))

db.close()                                                       # flushes everything
```

The same thing with asyncio, without ever blocking the event loop:

```python
from sqlite_worker import AsyncSqliteWorker

async with AsyncSqliteWorker("app.db") as db:
    await db.run("INSERT INTO users (name) VALUES (?)", ("Ada",))
    rows = await db.query("SELECT * FROM users")
    async with db.transaction() as tx:
        await tx.run("DELETE FROM users WHERE id = ?", (1,))
```

## What it guarantees

SQLite allows one writer at a time. sqlite-worker gives the database exactly one
write connection, coordinates every write through it, and serves reads from a
pool of read-only connections (WAL mode). Each of these is covered by a test in
[`tests/`](tests/):

| Guarantee | What it means |
|---|---|
| **No lock errors between your threads** | Writes are serialized, never racing for SQLite's lock. Locks held by *other processes* are retried with backoff. |
| **A write that returned is committed** | `run()`, `await run()` and `fetch_results()` return after the commit, not before. |
| **Read-your-writes** | A thread always sees its own earlier writes, including fire-and-forget ones. |
| **Isolated transactions** | Other threads' statements never slip into your open transaction or get rolled back with it. Nested blocks are savepoints. |
| **Readers never wait for writers** | Reads see a consistent committed snapshot and run in parallel. |
| **Nothing dropped on shutdown** | `close()` drains the queue; it also runs at interpreter exit. |
| **Errors are raised** | You get the original `sqlite3.IntegrityError`, `sqlite3.OperationalError`, … |
| **The WAL file stays bounded** | Under constant read traffic SQLite never resets its log; sqlite-worker truncates it once it passes `wal_size_limit`. |

## When to use it, and when not

Use it when a single Python process has several threads or tasks sharing one
SQLite file: web apps (FastAPI, Flask, Django side-stores), background workers,
job queues, loggers, scrapers, desktop apps, bots.

Don't use it for work spread across many machines (use a client/server
database), and you don't need it for a single-threaded script — plain
`sqlite3` is already the right tool there. Several *processes* can each open
their own worker on the same file; they cooperate through SQLite's normal
locking with retries.

## API

### Queries

```python
db.run(sql, params=None)             # -> Result(rows, rowcount, lastrowid), after commit
db.run_many(sql, [params, ...])      # executemany, all-or-nothing
db.run_script("CREATE ...; CREATE ...;")   # multi-statement, all-or-nothing
db.query(sql, params=None)           # -> list of rows
db.query_one(sql, params=None)       # -> first row or None
db.query_value(sql, params=None, default=None)   # -> first column of first row
```

Parameters may be a sequence (`?`) or a mapping (`:name`). Rows are tuples by
default; pass `row_factory=sqlite3.Row` or `row_factory=dict_row` for
name-based access. `INSERT … RETURNING`, CTEs, `PRAGMA` and `VACUUM` all work.

### Fire-and-forget writes

When you don't need to wait (logging, metrics, event capture), queue the write
and move on. Queued writes are folded into group commits, which makes this the
fastest path:

```python
db.execute("INSERT INTO events (kind) VALUES (?)", ("click",))        # returns immediately
db.execute_many("INSERT INTO events (kind) VALUES (?)", [("a",), ("b",)])
```

A failed fire-and-forget statement is logged (logger `SqliteWorker`) and counted
in `get_metrics()["failed"]`. If the queue fills up (`max_queue_size`), callers
block until there is room, or get `QueueFullError` after `queue_timeout`.
`QueryPriority.HIGH / NORMAL / LOW` controls queue order.

### Transactions

```python
with db.transaction() as tx:
    balance = tx.query_value("SELECT balance FROM accounts WHERE id = ?", (1,))
    tx.run("UPDATE accounts SET balance = ? WHERE id = ?", (balance - 50, 1))
    tx.run("UPDATE accounts SET balance = balance + 50 WHERE id = ?", (2,))
# committed here; rolled back if the block raised
```

Inside the block, calls on `tx` *and* calls on `db` from the same thread (or
the same asyncio task) belong to the transaction and see its uncommitted
changes. Everyone else waits for it to finish and never sees partial state.
A transaction whose thread dies, or that is open when the worker closes, is
rolled back.

### Migrations

```python
db.migrate([
    ("001", "create users", "CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT);"),
    ("002", "add email",    "ALTER TABLE users ADD COLUMN email TEXT;"),
])                                    # -> versions newly applied, e.g. ["002"]
db.get_applied_migrations()           # [(version, name, applied_at), ...]
db.rollback_migration("002", "ALTER TABLE users DROP COLUMN email;")
```

Each migration and its bookkeeping row commit atomically: if any statement
fails, nothing is applied and the error is raised. Scripts are split with
SQLite's own tokenizer, so triggers and string literals containing `;` are safe.

### Hooks

```python
db.register_hook("on_insert", lambda query, values: print("committed:", values))
```

`on_query`, `on_insert`, `on_update`, `on_delete`, `on_select`. Write hooks
fire after the change is **committed** (never for rolled-back work) and before
the writing call returns. Inside a hook you may read and may queue writes with
`execute()`; waiting on a write raises `SqliteWorkerError` rather than deadlock.

### Operations

```python
db.backup("snapshot.db")     # consistent online backup; does not block writers
db.health_check()            # True if the database answers
db.get_metrics()             # counters + p50/p95/p99 latencies, queue depth, commits
```

### CRUD helpers and the classic token API

`insert / update / delete / select` build parameterized SQL from dicts with
validated identifiers. On `SqliteWorker` they return a token for
`fetch_results()`; on `AsyncSqliteWorker` they are awaited directly.

```python
token = db.select("users", columns=["name"], conditions={"id": 1}, order_by="name ASC", limit=10)
rows = db.fetch_results(token)
```

`execute()` returns a token for statements that produce rows and `None` for
plain writes; `execute_and_fetch()` does both steps. This API from 0.x keeps
working — see the [changelog](CHANGELOG.md) for the few behaviours that changed.

### Configuration

```python
SqliteWorker(
    "app.db",
    max_queue_size=1000,        # queued writes before submitters block
    queue_timeout=None,         # seconds to block when full (None = wait, 0 = raise)
    max_count=100,              # max statements per group commit
    read_pool_size=None,        # read connections; default min(8, cpu_count)
    busy_timeout=5.0,           # seconds SQLite waits on another process's lock
    max_retries=5, retry_delay=0.5,   # then retry with jittered backoff
    wal_size_limit=64 * 2**20,  # truncate the WAL past this size (0 = off)
    pragmas={"foreign_keys": "ON"},   # applied to every connection
    row_factory=None,           # sqlite3.Row, dict_row, ...
    execute_init=(),            # SQL run once on the write connection
    wal_mode=True, read_pool=True,
)
```

Defaults: `journal_mode=WAL`, `synchronous=NORMAL`, 32 MB page cache, 256 MB
mmap. With `synchronous=NORMAL` a committed transaction survives an application
crash; a power failure can lose the last few commits but cannot corrupt the
database. Pass `pragmas={"synchronous": "FULL"}` to fsync every commit — then
concurrent writers automatically share fsyncs through group commit.

`":memory:"` databases work too (all statements then use the single connection).

## How it works

```
 threads / tasks
   │  run(), transaction()        ── writer idle ──▶ execute directly on the write connection
   │  execute() (no wait), async  ── or busy ─────▶ priority queue ─▶ writer thread ─▶ group commit
   │
   └─ query()  ─────────────────────────────────────▶ pool of read-only WAL connections
```

* **One write connection.** A blocking write runs straight on the caller's
  thread when the writer is idle (no thread hand-off); otherwise it is queued
  and the writer thread folds everything waiting into one transaction.
* **Read pool.** Reads run on the calling thread using pooled read-only
  connections. Statements measured to be very cheap take turns on a single
  connection, because with the GIL parallel micro-queries are slower than
  serial ones; expensive statements run fully in parallel.
* **asyncio.** Writes are resolved onto the event loop from the writer thread
  with `call_soon_threadsafe`; reads use a small dedicated thread pool.

## Benchmarks

`python benchmarks/bench.py` (standard library only). Every contender uses WAL
and `synchronous=NORMAL`, and every write is committed before the call returns
unless stated. Numbers below: Python 3.12, SQLite 3.46, Linux arm64 in Docker;
treat them as shapes, not absolutes, and run it on your own hardware.

**Heavy reads next to a busy writer** — the case that hurts in production
(8 threads aggregating 200k rows while another thread commits continuously):

| strategy | reads/s | writes/s meanwhile |
|---|---:|---:|
| `sqlite3`, shared connection + `Lock` | 23 | 1 |
| **sqlite-worker** | **102** | **30,378** |

**Inserts per second**

| strategy | 1 thread | 4 threads | 16 threads | 64 threads |
|---|---:|---:|---:|---:|
| `sqlite3`, shared connection + `Lock` | 151,081 | 72,683 | 73,202 | 70,882 |
| `sqlite3`, connection per thread | 163,160 | 160,793 | 146,045 | 84,802 |
| sqlite-worker `run()` (waits for commit) | 126,434 | 46,072 | 45,074 | 44,460 |
| **sqlite-worker `execute()` (fire-and-forget)** | **364,575** | 191,808 | **351,393** | **339,011** |

**Three-statement read-modify-write transactions per second**

| strategy | 1 thread | 4 threads | 16 threads | 64 threads |
|---|---:|---:|---:|---:|
| `sqlite3`, shared connection + `Lock` | 166,522 | 80,787 | 88,112 | 84,584 |
| sqlite-worker `transaction()` | 87,888 | 63,361 | 63,338 | 61,889 |

**Primary-key lookups, 8 threads, next to a busy writer**

| strategy | reads/s | writes/s meanwhile |
|---|---:|---:|
| `sqlite3`, shared connection + `Lock` | 100,207 | 11,629 |
| sqlite-worker | 44,157 | 24,925 |

Reading these honestly: for microsecond-sized statements a hand-rolled lock
around one connection is 1.3–2× faster, because there is nothing to
parallelize and sqlite-worker does more bookkeeping per call. sqlite-worker
wins where a lock falls over — any query slow enough to block everyone else —
and on fire-and-forget throughput, and it gives you the guarantees above
without you having to get the locking, transactions, shutdown and WAL
management right yourself.

## Examples

Runnable examples live in [`examples/`](examples/) (FastAPI, Flask, Django,
Streamlit, task queue, batch processing, logging, e-commerce) and starter
projects in [`templates/`](templates/).

```python
# FastAPI
from contextlib import asynccontextmanager
from fastapi import FastAPI
from sqlite_worker import AsyncSqliteWorker

@asynccontextmanager
async def lifespan(app):
    app.state.db = AsyncSqliteWorker("app.db")
    yield
    await app.state.db.close()

app = FastAPI(lifespan=lifespan)

@app.get("/users/{user_id}")
async def get_user(user_id: int):
    return await app.state.db.query_one("SELECT id, name FROM users WHERE id = ?", (user_id,))
```

## Development

```sh
pip install -e ".[dev]"
pytest                                             # ~7 s
SQLITE_WORKER_STRESS_SECONDS=30 pytest tests/test_stress.py   # randomized soak
python benchmarks/bench.py --quick
```

The stress test runs threads and asyncio tasks against one database with
random writes, transactions that abort halfway, and concurrent readers, then
checks that no write was lost, duplicated, reordered or torn.

## Contributing

Bug reports, ideas and pull requests are welcome — see
[CONTRIBUTING.md](CONTRIBUTING.md), the
[issue tracker](https://github.com/roshanlam/sqlite-worker/issues) and
[discussions](https://github.com/roshanlam/sqlite-worker/discussions).

<a href="https://github.com/roshanlam/sqlite-worker/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=roshanlam/sqlite-worker" />
</a>

## License

MIT — see [LICENSE](LICENSE).

## Acknowledgements

Special thanks to [Johannes Ahlmann](https://github.com/codinguncut) for the
suggestion of initialization actions and regular commits.
