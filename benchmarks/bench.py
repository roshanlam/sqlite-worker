"""Reproducible benchmark: sqlite-worker vs. the usual ways of sharing SQLite
between threads.  Standard library only.

    python benchmarks/bench.py            # full run
    python benchmarks/bench.py --quick    # smaller, for CI smoke tests

Every contender uses the same settings (WAL, synchronous=NORMAL) and every
write is individually committed before the call returns, so the comparison is
about concurrency strategy, not durability shortcuts.
"""

import argparse
import os
import platform
import sqlite3
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlite_worker import SqliteWorker, __version__  # noqa: E402

SCHEMA = "CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, thread INTEGER, payload TEXT)"
INSERT = "INSERT INTO events (thread, payload) VALUES (?, ?)"
SELECT = "SELECT id, thread, payload FROM events WHERE id = ?"
SCAN = "SELECT thread, count(*), sum(length(payload)) FROM events WHERE id > ? GROUP BY thread"
PAYLOAD = "x" * 100


def plain_connection(path):
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def run_threads(n, target):
    """Run target(thread_index) on n threads; return (seconds, errors)."""
    errors = []
    barrier = threading.Barrier(n + 1)

    def wrapped(i):
        barrier.wait()
        try:
            target(i)
        except Exception as err:  # noqa: BLE001
            errors.append(err)

    threads = [threading.Thread(target=wrapped, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    barrier.wait()
    t0 = time.perf_counter()
    for t in threads:
        t.join()
    return time.perf_counter() - t0, errors


# ------------------------------------------------------------------ writes

def writes_shared_lock(path, threads, per_thread):
    """One connection shared by all threads behind a threading.Lock."""
    conn = plain_connection(path)
    conn.execute(SCHEMA)
    lock = threading.Lock()

    def work(i):
        for _ in range(per_thread):
            with lock:
                conn.execute(INSERT, (i, PAYLOAD))
                conn.commit()

    result = run_threads(threads, work)
    conn.close()
    return result


def writes_conn_per_thread(path, threads, per_thread):
    """A connection per thread; SQLite's busy handler arbitrates."""
    plain_connection(path).execute(SCHEMA).connection.close()

    def work(i):
        conn = plain_connection(path)
        for _ in range(per_thread):
            conn.execute(INSERT, (i, PAYLOAD))
            conn.commit()
        conn.close()

    return run_threads(threads, work)


def writes_worker(path, threads, per_thread):
    """sqlite-worker: run() returns after the group commit."""
    with SqliteWorker(path) as db:
        db.run(SCHEMA)

        def work(i):
            for _ in range(per_thread):
                db.run(INSERT, (i, PAYLOAD))

        return run_threads(threads, work)


def writes_worker_nowait(path, threads, per_thread):
    """sqlite-worker fire-and-forget; time includes the final flush."""
    db = SqliteWorker(path, max_queue_size=100_000)
    db.run(SCHEMA)

    def work(i):
        for _ in range(per_thread):
            db.execute(INSERT, (i, PAYLOAD))

    barrier_result = [None]

    def timed():
        barrier_result[0] = run_threads(threads, work)

    t0 = time.perf_counter()
    timed()
    db.close()
    return time.perf_counter() - t0, barrier_result[0][1]


# ------------------------------------------------------------------ transactions

TX_SCHEMA = "CREATE TABLE IF NOT EXISTS accounts (id INTEGER PRIMARY KEY, balance INTEGER)"


def tx_shared_lock(path, threads, per_thread):
    """Read-modify-write transfer under one lock on a shared connection."""
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(TX_SCHEMA)
    conn.executemany("INSERT INTO accounts VALUES (?, 1000)", [(i,) for i in range(1, 101)])
    lock = threading.Lock()

    def work(i):
        for n in range(per_thread):
            a, b = n % 100 + 1, (n + 7) % 100 + 1
            with lock:
                conn.execute("BEGIN IMMEDIATE")
                bal = conn.execute("SELECT balance FROM accounts WHERE id = ?", (a,)).fetchone()[0]
                conn.execute("UPDATE accounts SET balance = ? WHERE id = ?", (bal - 1, a))
                conn.execute("UPDATE accounts SET balance = balance + 1 WHERE id = ?", (b,))
                conn.execute("COMMIT")

    result = run_threads(threads, work)
    conn.close()
    return result


def tx_worker(path, threads, per_thread):
    with SqliteWorker(path) as db:
        db.run(TX_SCHEMA)
        db.run_many("INSERT INTO accounts VALUES (?, 1000)", [(i,) for i in range(1, 101)])

        def work(i):
            for n in range(per_thread):
                a, b = n % 100 + 1, (n + 7) % 100 + 1
                with db.transaction() as tx:
                    bal = tx.query_value("SELECT balance FROM accounts WHERE id = ?", (a,))
                    tx.run("UPDATE accounts SET balance = ? WHERE id = ?", (bal - 1, a))
                    tx.run("UPDATE accounts SET balance = balance + 1 WHERE id = ?", (b,))

        return run_threads(threads, work)


# ------------------------------------------------------------------ reads under write load

def mixed(path, readers, reads_each, strategy, sql, rows):
    """Reader threads query while one thread commits writes continuously."""
    seed = plain_connection(path)
    seed.execute(SCHEMA)
    seed.executemany(INSERT, [(i % 97, PAYLOAD) for i in range(rows)])
    seed.commit()
    seed.close()
    stop = threading.Event()

    if strategy == "lock":
        conn = plain_connection(path)
        lock = threading.Lock()

        def write():
            with lock:
                conn.execute(INSERT, (0, PAYLOAD))
                conn.commit()

        def read(k):
            with lock:
                return conn.execute(sql, (k,)).fetchall()

        closer = conn.close
    else:
        db = SqliteWorker(path)
        write = lambda: db.run(INSERT, (0, PAYLOAD))          # noqa: E731
        read = lambda k: db.query(sql, (k,))                  # noqa: E731
        closer = db.close

    written = [0]

    def writer():
        while not stop.is_set():
            write()
            written[0] += 1

    wt = threading.Thread(target=writer)
    wt.start()

    def work(i):
        for n in range(reads_each):
            read((n * 7919 + i) % 1000 + 1)

    seconds, errors = run_threads(readers, work)
    stop.set()
    wt.join()
    closer()
    mixed.writes_per_s = written[0] / seconds
    return seconds, errors


# ------------------------------------------------------------------ driver

def bench(fn, *args, repeat=3):
    best, errs = None, 0
    for _ in range(repeat):
        with tempfile.TemporaryDirectory() as tmp:
            seconds, errors = fn(os.path.join(tmp, "bench.db"), *args)
        errs = max(errs, len(errors))
        best = seconds if best is None else min(best, seconds)
    return best, errs


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick", action="store_true")
    args = parser.parse_args()
    total = 4000 if args.quick else 40000
    repeat = 1 if args.quick else 3
    thread_counts = (1, 8) if args.quick else (1, 4, 16, 64)

    print(f"sqlite-worker {__version__} | Python {platform.python_version()} | "
          f"SQLite {sqlite3.sqlite_version} | {platform.system()} {platform.machine()}")
    print(f"\n## Committed inserts/second ({total:,} inserts, best of {repeat})\n")
    contenders = [
        ("sqlite3, shared connection + Lock", writes_shared_lock),
        ("sqlite3, connection per thread", writes_conn_per_thread),
        ("sqlite-worker  run()", writes_worker),
        ("sqlite-worker  execute() fire-and-forget", writes_worker_nowait),
    ]
    print("| strategy | " + " | ".join(f"{n} thread{'s' if n > 1 else ''}" for n in thread_counts) + " |")
    print("|---|" + "---:|" * len(thread_counts))
    for label, fn in contenders:
        cells = []
        for n in thread_counts:
            seconds, errs = bench(fn, n, total // n, repeat=repeat)
            cell = f"{total / seconds:,.0f}"
            if errs:
                cell += f" ({errs} threads failed)"
            cells.append(cell)
        print(f"| {label} | " + " | ".join(cells) + " |")

    tx_total = total // 2
    print(f"\n## Read-modify-write transactions/second ({tx_total:,} transfers of 3 statements)\n")
    print("| strategy | " + " | ".join(f"{n} thread{'s' if n > 1 else ''}" for n in thread_counts) + " |")
    print("|---|" + "---:|" * len(thread_counts))
    for label, fn in (("sqlite3, shared connection + Lock", tx_shared_lock),
                      ("sqlite-worker  transaction()", tx_worker)):
        cells = []
        for n in thread_counts:
            seconds, errs = bench(fn, n, tx_total // n, repeat=repeat)
            cells.append(f"{tx_total / seconds:,.0f}" + (f" ({errs} failed)" if errs else ""))
        print(f"| {label} | " + " | ".join(cells) + " |")

    readers = 8
    scenarios = [
        ("point lookup by primary key", SELECT, 5000, total // readers // 2),
        ("aggregate over 200k rows", SCAN, 200_000, 3 if args.quick else 20),
    ]
    for title, sql, rows, reads_each in scenarios:
        print(f"\n## {title}: {readers} reader threads while a writer commits continuously\n")
        print("| strategy | reads/s | concurrent writes/s |")
        print("|---|---:|---:|")
        for label, strategy in (("sqlite3, shared connection + Lock", "lock"),
                                ("sqlite-worker  query()", "worker")):
            seconds, _ = bench(mixed, readers, reads_each, strategy, sql, rows, repeat=repeat)
            print(f"| {label} | {readers * reads_each / seconds:,.0f} | {mixed.writes_per_s:,.0f} |")


if __name__ == "__main__":
    main()
