"""Randomized invariant test: every code path at once, nothing lost or torn.

Set SQLITE_WORKER_STRESS_SECONDS for a longer soak (default: about a second).
"""

import asyncio
import os
import random
import sqlite3
import threading
import time

import pytest

from sqlite_worker import AsyncSqliteWorker

ACCOUNTS = 20
START_BALANCE = 1000
SECONDS = float(os.environ.get("SQLITE_WORKER_STRESS_SECONDS", "1.0"))


class Abort(Exception):
    pass


def transfer(tx, rng):
    a, b = rng.sample(range(1, ACCOUNTS + 1), 2)
    amount = rng.randint(1, 50)
    balance = tx.query_value("SELECT balance FROM accounts WHERE id = ?", (a,))
    tx.run("UPDATE accounts SET balance = ? WHERE id = ?", (balance - amount, a))
    if rng.random() < 0.2:
        raise Abort            # half-applied transfer must vanish
    tx.run("UPDATE accounts SET balance = balance + ? WHERE id = ?", (amount, b))


@pytest.mark.parametrize("mode", ["wal", "memory", "durable"])
def test_mixed_workload_keeps_every_invariant(tmp_path, mode):
    path = ":memory:" if mode == "memory" else str(tmp_path / "stress.db")
    options = {"pragmas": {"synchronous": "FULL"}} if mode == "durable" else {}
    adb = AsyncSqliteWorker(path, max_queue_size=64, max_count=16,
                            wal_size_limit=128 * 1024, **options)
    db = adb.sync
    db.run_script("""
        CREATE TABLE accounts (id INTEGER PRIMARY KEY, balance INTEGER NOT NULL);
        CREATE TABLE log (id INTEGER PRIMARY KEY, who TEXT NOT NULL, seq INTEGER NOT NULL);
    """)
    db.run_many("INSERT INTO accounts VALUES (?, ?)",
                [(i, START_BALANCE) for i in range(1, ACCOUNTS + 1)])
    deadline = time.monotonic() + SECONDS
    expected = {}          # who -> number of log rows it must end up with
    errors = []

    def check_snapshot(rows):
        assert sum(r[0] for r in rows) == ACCOUNTS * START_BALANCE, "torn read"

    def thread_worker(name, seed):
        rng = random.Random(seed)
        seq = 0
        try:
            while time.monotonic() < deadline:
                roll = rng.random()
                if roll < 0.25:
                    db.run("INSERT INTO log (who, seq) VALUES (?, ?)", (name, seq)); seq += 1
                elif roll < 0.45:
                    db.execute("INSERT INTO log (who, seq) VALUES (?, ?)", (name, seq)); seq += 1
                    # read-your-writes, even for fire-and-forget
                    assert db.query_value(
                        "SELECT count(*) FROM log WHERE who = ?", (name,)) == seq
                elif roll < 0.55:
                    db.run_many("INSERT INTO log (who, seq) VALUES (?, ?)",
                                [(name, seq + i) for i in range(5)]); seq += 5
                elif roll < 0.80:
                    try:
                        with db.transaction() as tx:
                            transfer(tx, rng)
                    except Abort:
                        pass
                elif roll < 0.85:
                    with pytest.raises(sqlite3.Error):
                        db.run("INSERT INTO no_such_table VALUES (1)")
                else:
                    check_snapshot(db.query("SELECT balance FROM accounts"))
        except BaseException as err:
            errors.append(err)
        expected[name] = seq

    async def task_worker(name, seed):
        rng = random.Random(seed)
        seq = 0
        while time.monotonic() < deadline:
            roll = rng.random()
            if roll < 0.4:
                await adb.run("INSERT INTO log (who, seq) VALUES (?, ?)", (name, seq)); seq += 1
            elif roll < 0.7:
                try:
                    async with adb.transaction() as tx:
                        a, b = rng.sample(range(1, ACCOUNTS + 1), 2)
                        bal = await tx.query_value("SELECT balance FROM accounts WHERE id = ?", (a,))
                        await tx.run("UPDATE accounts SET balance = ? WHERE id = ?", (bal - 7, a))
                        if rng.random() < 0.2:
                            raise Abort
                        await tx.run("UPDATE accounts SET balance = balance + 7 WHERE id = ?", (b,))
                except Abort:
                    pass
            else:
                check_snapshot(await adb.query("SELECT balance FROM accounts"))
        expected[name] = seq

    def loop_thread():
        async def main():
            await asyncio.gather(*[task_worker(f"task{i}", 1000 + i) for i in range(6)])
        try:
            asyncio.run(main())
        except BaseException as err:
            errors.append(err)

    threads = [threading.Thread(target=thread_worker, args=(f"thread{i}", i)) for i in range(8)]
    threads.append(threading.Thread(target=loop_thread))
    [t.start() for t in threads]
    [t.join(SECONDS + 60) for t in threads]
    assert not any(t.is_alive() for t in threads), "deadlock: workers never finished"
    assert not errors, errors[:3]

    assert db.query_value("SELECT sum(balance) FROM accounts") == ACCOUNTS * START_BALANCE
    for who, count in expected.items():
        seqs = [r[0] for r in db.query("SELECT seq FROM log WHERE who = ? ORDER BY id", (who,))]
        assert seqs == list(range(count)), f"{who}: lost, duplicated or reordered writes"
    assert db.query_value("PRAGMA integrity_check") == "ok"
    db.close()
