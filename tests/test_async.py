"""AsyncSqliteWorker behaviour (plain asyncio.run, no plugin needed)."""

import asyncio
import sqlite3
import time

import pytest

from sqlite_worker import AsyncSqliteWorker, TransactionError, dict_row


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(params=["file", "memory"])
def path(request, tmp_path):
    return str(tmp_path / "a.db") if request.param == "file" else ":memory:"


def test_basic_roundtrip(path):
    async def main():
        async with AsyncSqliteWorker(path) as db:
            await db.run("CREATE TABLE t (id INTEGER PRIMARY KEY, v)")
            res = await db.run("INSERT INTO t (v) VALUES (?)", ("a",))
            assert res.lastrowid == 1 and res.rowcount == 1
            await db.run_many("INSERT INTO t (v) VALUES (?)", [("b",), ("c",)])
            assert await db.query_value("SELECT count(*) FROM t") == 3
            assert await db.query_one("SELECT v FROM t WHERE id = :i", {"i": 2}) == ("b",)
            assert await db.execute("SELECT v FROM t WHERE id = 3") == [("c",)]
            assert (await db.insert("t", {"v": "d"})).lastrowid == 4
            assert await db.select("t", columns=["v"], conditions={"id": 4}) == [("d",)]
            assert (await db.update("t", {"v": "e"}, {"id": 4})).rowcount == 1
            assert (await db.delete("t", {"id": 4})).rowcount == 1
            assert await db.health_check()
        return True

    assert run(main())


def test_errors_raise(path):
    async def main():
        async with AsyncSqliteWorker(path) as db:
            with pytest.raises(sqlite3.OperationalError):
                await db.query("SELECT * FROM missing")
            with pytest.raises(sqlite3.OperationalError):
                await db.run("INSERT INTO missing VALUES (1)")
            with pytest.raises(TransactionError):
                await db.run("BEGIN")

    run(main())


def test_event_loop_is_never_blocked(tmp_path):
    async def main():
        async with AsyncSqliteWorker(str(tmp_path / "a.db")) as db:
            await db.run("CREATE TABLE t (v)")
            worst = 0.0
            stop = False

            async def heartbeat():
                nonlocal worst
                while not stop:
                    t0 = time.perf_counter()
                    await asyncio.sleep(0.001)
                    worst = max(worst, time.perf_counter() - t0 - 0.001)

            beat = asyncio.create_task(heartbeat())
            await asyncio.gather(*[
                db.run("INSERT INTO t VALUES (?)", (i,)) for i in range(3000)
            ])
            await asyncio.gather(*[db.query("SELECT count(*) FROM t") for _ in range(200)])
            stop = True
            await beat
            assert await db.query_value("SELECT count(*) FROM t") == 3000
            assert worst < 0.25, f"event loop stalled for {worst:.3f}s"
            m = db.get_metrics()
            assert m["commits"] < m["executed_writes"]     # writes were group-committed

    run(main())


def test_transactions_isolated_between_tasks(path):
    async def main():
        async with AsyncSqliteWorker(path) as db:
            await db.run("CREATE TABLE t (id INTEGER PRIMARY KEY, v)")
            await db.run("INSERT INTO t (id, v) VALUES (1, 0)")

            async def bump():
                for _ in range(25):
                    async with db.transaction() as tx:
                        value = await tx.query_value("SELECT v FROM t WHERE id = 1")
                        await asyncio.sleep(0)
                        await tx.run("UPDATE t SET v = ? WHERE id = 1", (value + 1,))

            await asyncio.gather(*[bump() for _ in range(8)])
            assert await db.query_value("SELECT v FROM t WHERE id = 1") == 200

    run(main())


def test_transaction_rollback_and_bystander(path):
    async def main():
        async with AsyncSqliteWorker(path) as db:
            await db.run("CREATE TABLE t (v)")
            bystander = None
            with pytest.raises(RuntimeError):
                async with db.transaction():
                    await db.run("INSERT INTO t VALUES ('owner')")     # joins via the task
                    assert await db.query_value("SELECT count(*) FROM t") == 1
                    bystander = asyncio.get_running_loop().create_task(_bystander(db))
                    await asyncio.sleep(0.05)
                    raise RuntimeError
            await bystander
            assert await db.query("SELECT v FROM t") == [("bystander",)]

    async def _bystander(db):
        # A task created inside the block inherits its context, so opt out
        # explicitly by using the underlying worker from a clean context.
        import contextvars
        ctx = contextvars.Context()
        fut = asyncio.get_running_loop().create_future()

        def submit():
            asyncio.ensure_future(db.run("INSERT INTO t VALUES ('bystander')")).add_done_callback(
                lambda f: fut.set_result(None))

        ctx.run(submit)
        await fut

    run(main())


def test_nested_savepoint_and_cancellation(path):
    async def main():
        async with AsyncSqliteWorker(path) as db:
            await db.run("CREATE TABLE t (v)")
            async with db.transaction() as tx:
                await tx.run("INSERT INTO t VALUES (1)")
                with pytest.raises(ValueError):
                    async with db.transaction() as inner:
                        await inner.run("INSERT INTO t VALUES (2)")
                        raise ValueError
            assert await db.query("SELECT v FROM t") == [(1,)]

            async def slow_tx():
                async with db.transaction() as tx:
                    await tx.run("INSERT INTO t VALUES (99)")
                    await asyncio.sleep(10)

            task = asyncio.create_task(slow_tx())
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            # The cancelled transaction was rolled back and the writer is free.
            await asyncio.wait_for(db.run("INSERT INTO t VALUES (3)"), 2)
            assert await db.query("SELECT v FROM t ORDER BY v") == [(1,), (3,)]

    run(main())


def test_nowait_read_your_writes_and_backpressure(tmp_path):
    async def main():
        async with AsyncSqliteWorker(str(tmp_path / "a.db"), max_queue_size=8) as db:
            await db.run("CREATE TABLE t (v)")
            for i in range(500):
                await db.execute_nowait("INSERT INTO t VALUES (?)", (i,))
            assert await db.query_value("SELECT count(*) FROM t") == 500

    run(main())


def test_migrations_backup_and_row_factory(tmp_path):
    async def main():
        async with AsyncSqliteWorker(str(tmp_path / "a.db"), row_factory=dict_row) as db:
            assert await db.migrate([("001", "t", "CREATE TABLE t (v); INSERT INTO t VALUES (1);")]) == ["001"]
            assert await db.apply_migration("001", "t", "x") is False
            assert len(await db.get_applied_migrations()) == 1
            assert await db.query("SELECT v FROM t") == [{"v": 1}]
            assert await db.query_value("SELECT v FROM t") == 1
            await db.backup(tmp_path / "b.db")
        conn = sqlite3.connect(tmp_path / "b.db")
        assert conn.execute("SELECT v FROM t").fetchall() == [(1,)]
        conn.close()

    run(main())
