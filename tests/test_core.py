"""Behavioural guarantees of SqliteWorker."""

import logging
import sqlite3
import threading
import time

import pytest

from sqlite_worker import (
    QueryPriority,
    QueueFullError,
    Result,
    SqliteWorker,
    TransactionError,
    WorkerClosedError,
    dict_row,
)
from sqlite_worker.main import _classify, _split_statements, _READ, _READ_MAYBE, _WRITE, _AUTOCOMMIT


def raw_count(path, table="t"):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


# ---------------------------------------------------------------- basics

def test_run_returns_result(any_db):
    res = any_db.run("INSERT INTO t (v) VALUES (?)", ("a",))
    assert isinstance(res, Result)
    assert res.rowcount == 1 and res.lastrowid == 1 and res.rows == []
    assert any_db.run("UPDATE t SET v = 'b'").rowcount == 1


def test_query_helpers(any_db):
    any_db.run_many("INSERT INTO t (v) VALUES (?)", [("a",), ("b",), ("c",)])
    assert any_db.query("SELECT v FROM t ORDER BY id") == [("a",), ("b",), ("c",)]
    assert any_db.query_one("SELECT v FROM t WHERE id = ?", (2,)) == ("b",)
    assert any_db.query_one("SELECT v FROM t WHERE id = 99") is None
    assert any_db.query_value("SELECT count(*) FROM t") == 3
    assert any_db.query_value("SELECT v FROM t WHERE id = 99", default="x") == "x"


def test_named_parameters(any_db):
    any_db.run("INSERT INTO t (v) VALUES (:v)", {"v": 7})
    assert any_db.query_value("SELECT v FROM t WHERE v = :v", {"v": 7}) == 7
    any_db.execute("INSERT INTO t (v) VALUES (:v)", {"v": 8})
    assert any_db.query("SELECT v FROM t ORDER BY v") == [(7,), (8,)]


def test_string_params_rejected(db):
    with pytest.raises(TypeError, match="Did you mean"):
        db.run("INSERT INTO t (v) VALUES (?)", "abc")


def test_returning_clause(any_db):
    if sqlite3.sqlite_version_info < (3, 35):
        pytest.skip("RETURNING needs SQLite 3.35+")
    assert any_db.query("INSERT INTO t (v) VALUES ('x') RETURNING id, v") == [(1, "x")]
    token = any_db.execute("INSERT INTO t (v) VALUES ('y') RETURNING id")
    assert any_db.fetch_results(token) == [(2,)]


def test_cte_select_and_cte_write(any_db):
    assert any_db.query("WITH c(n) AS (SELECT 41) SELECT n + 1 FROM c") == [(42,)]
    any_db.query("WITH c(n) AS (SELECT 5) INSERT INTO t (v) SELECT n FROM c")
    assert any_db.query_value("SELECT v FROM t") == 5


def test_pragma_and_vacuum(db):
    assert db.query_value("PRAGMA journal_mode") == "wal"
    db.run("INSERT INTO t (v) VALUES (1)")
    db.run("VACUUM")
    assert db.query_value("SELECT count(*) FROM t") == 1


def test_custom_pragmas_apply_to_all_connections(db_path):
    with SqliteWorker(db_path, pragmas={"foreign_keys": "ON"}) as db:
        assert db.query_value("PRAGMA foreign_keys") == 1          # writer
        db.run_script("""
            CREATE TABLE parent (id INTEGER PRIMARY KEY);
            CREATE TABLE child (p REFERENCES parent(id));
        """)
        with pytest.raises(sqlite3.IntegrityError):
            db.run("INSERT INTO child VALUES (1)")
    with pytest.raises(ValueError):
        SqliteWorker(db_path, pragmas={"foreign_keys": "ON; DROP TABLE x"})


def test_row_factories(db_path):
    with SqliteWorker(db_path, row_factory=dict_row) as db:
        db.run("CREATE TABLE t (id INTEGER PRIMARY KEY, v)")
        db.run("INSERT INTO t (v) VALUES ('a')")
        assert db.query("SELECT * FROM t") == [{"id": 1, "v": "a"}]
        assert db.query_value("SELECT v FROM t") == "a"
    with SqliteWorker(db_path, row_factory=sqlite3.Row) as db:
        assert db.query_one("SELECT * FROM t")["v"] == "a"


def test_pathlike_and_context_manager(tmp_path):
    with SqliteWorker(tmp_path / "p.db") as db:
        db.run("CREATE TABLE t (v)")
        assert db.health_check()
    assert db.closed and not db.health_check()


def test_classifier():
    assert _classify("  select 1") == _READ
    assert _classify("-- hi\n/* x */ SELECT 1") == _READ
    assert _classify("WITH x AS (SELECT 1) SELECT * FROM x") == _READ_MAYBE
    assert _classify("insert into t values (1)") == _WRITE
    assert _classify("PRAGMA user_version") == _AUTOCOMMIT
    assert _classify("ROLLBACK TO sp") == _WRITE


def test_script_splitting_respects_triggers_and_strings():
    script = """
        CREATE TABLE a (x);  -- comment; with semicolon
        INSERT INTO a VALUES ('semi;colon');
        CREATE TRIGGER trg AFTER INSERT ON a BEGIN
            UPDATE a SET x = 1;
            DELETE FROM a WHERE x = 2;
        END;
        SELECT 1
    """
    parts = _split_statements(script)
    assert len(parts) == 4
    assert parts[2].startswith("CREATE TRIGGER") and parts[2].rstrip().endswith("END;")


# ---------------------------------------------------------------- errors

def test_errors_raise_original_sqlite_exceptions(any_db):
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        any_db.query("SELECT * FROM missing")
    with pytest.raises(sqlite3.OperationalError):
        any_db.run("INSERT INTO missing VALUES (1)")
    any_db.run("INSERT INTO t (id, v) VALUES (1, 'a')")
    with pytest.raises(sqlite3.IntegrityError):
        any_db.run("INSERT INTO t (id, v) VALUES (1, 'dup')")
    with pytest.raises(sqlite3.OperationalError):
        any_db.fetch_results(any_db.execute("SELECT * FROM missing"))
    # The worker is still perfectly usable afterwards.
    assert any_db.query_value("SELECT count(*) FROM t") == 1


def test_fire_and_forget_error_is_logged_and_counted(db, caplog):
    with caplog.at_level(logging.ERROR, logger="SqliteWorker"):
        db.execute("INSERT INTO missing VALUES (1)")
        db.query("SELECT 1")          # waits for the write above
    assert "no such table" in caplog.text
    assert db.get_metrics()["failed"] == 1


def test_failed_statement_does_not_poison_its_batch(db):
    with caplog_disabled():
        for i in range(20):
            db.execute("INSERT INTO t (v) VALUES (?)", (i,))
            if i % 5 == 0:
                db.execute("INSERT INTO nope VALUES (1)")
    assert db.query_value("SELECT count(*) FROM t") == 20


class caplog_disabled:
    def __enter__(self):
        logging.disable(logging.CRITICAL)

    def __exit__(self, *a):
        logging.disable(logging.NOTSET)


def test_unopenable_database_raises_immediately(tmp_path):
    t0 = time.monotonic()
    with pytest.raises(sqlite3.OperationalError):
        SqliteWorker(str(tmp_path / "no_such_dir" / "x.db"))
    assert time.monotonic() - t0 < 2


def test_bad_init_statement_raises(db_path):
    with pytest.raises(sqlite3.OperationalError):
        SqliteWorker(db_path, execute_init=["THIS IS NOT SQL"])


def test_closed_worker_rejects_work(db):
    db.close()
    db.close()  # idempotent
    with pytest.raises(WorkerClosedError):
        db.run("INSERT INTO t (v) VALUES (1)")
    with pytest.raises(WorkerClosedError):
        db.execute("INSERT INTO t (v) VALUES (1)")
    with pytest.raises(WorkerClosedError):
        db.query("SELECT 1")


# ---------------------------------------------------------------- durability / ordering

def test_close_flushes_every_queued_write(db_path):
    db = SqliteWorker(db_path, max_queue_size=100_000)
    db.execute("CREATE TABLE t (v INTEGER)")
    for i in range(5000):
        db.execute("INSERT INTO t VALUES (?)", (i,))
    db.close()
    assert raw_count(db_path) == 5000


def test_acknowledged_write_is_visible_to_other_connections(db, db_path):
    for i in range(50):
        db.run("INSERT INTO t (v) VALUES (?)", (i,))
        assert raw_count(db_path) == i + 1     # committed before run() returned


def test_read_your_writes_after_fire_and_forget(db):
    for i in range(300):
        db.execute("INSERT INTO t (v) VALUES (?)", (i,))
        assert db.query_value("SELECT count(*) FROM t") == i + 1


def test_read_your_writes_per_thread_under_contention(db):
    errors = []

    def work(n):
        try:
            for i in range(100):
                db.execute("INSERT INTO t (v) VALUES (?)", (f"{n}-{i}",))
                got = db.query_value("SELECT count(*) FROM t WHERE v = ?", (f"{n}-{i}",))
                assert got == 1, f"thread {n} could not see its own write {i}"
        except BaseException as err:
            errors.append(err)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    assert db.query_value("SELECT count(*) FROM t") == 800


def test_concurrent_writers_lose_nothing(db):
    def work(n):
        for i in range(250):
            db.run("INSERT INTO t (v) VALUES (?)", (n * 1000 + i,))

    threads = [threading.Thread(target=work, args=(n,)) for n in range(16)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert db.query_value("SELECT count(*), count(DISTINCT v) FROM t") == 4000
    assert db.query_one("SELECT count(*), count(DISTINCT v) FROM t") == (4000, 4000)
    assert db.get_metrics()["failed"] == 0


def test_queued_writes_are_group_committed(db):
    for i in range(5000):
        db.execute("INSERT INTO t (v) VALUES (?)", (i,))
    assert db.query_value("SELECT count(*) FROM t") == 5000
    metrics = db.get_metrics()
    assert metrics["commits"] < metrics["executed_writes"] / 5


def test_durable_commits_are_grouped_under_contention(db_path):
    """With synchronous=FULL every commit is an fsync, so writers share them."""
    with SqliteWorker(db_path, pragmas={"synchronous": "FULL"}) as db:
        db.run("CREATE TABLE t (v)")

        def work(n):
            for i in range(100):
                db.run("INSERT INTO t VALUES (?)", (n * 1000 + i,))

        threads = [threading.Thread(target=work, args=(n,)) for n in range(16)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert db.query_value("SELECT count(*) FROM t") == 1600
        metrics = db.get_metrics()
        assert metrics["commits"] < metrics["executed_writes"]


def test_fifo_order_within_a_priority(db):
    for i in range(500):
        db.execute("INSERT INTO t (v) VALUES (?)", (i,))
    assert [r[0] for r in db.query("SELECT v FROM t ORDER BY id")] == list(range(500))


def test_priorities_jump_the_queue(db_path):
    db = SqliteWorker(db_path, max_count=1)
    db.run("CREATE TABLE t (id INTEGER PRIMARY KEY, v)")
    gate = threading.Event()
    db.register_hook("on_insert", lambda q, v: gate.wait(5) if v == ("block",) else None)
    db.execute("INSERT INTO t (v) VALUES (?)", ("block",))
    time.sleep(0.1)                       # writer is now parked inside the hook
    db.execute("INSERT INTO t (v) VALUES (?)", ("low",), priority=QueryPriority.LOW)
    db.execute("INSERT INTO t (v) VALUES (?)", ("normal",))
    db.execute("INSERT INTO t (v) VALUES (?)", ("high",), priority=QueryPriority.HIGH)
    gate.set()
    assert [r[0] for r in db.query("SELECT v FROM t ORDER BY id")] == [
        "block", "high", "normal", "low"]
    db.close()


def test_readers_do_not_wait_for_a_busy_writer(db):
    db.run("INSERT INTO t (v) VALUES (0)")
    gate, entered = threading.Event(), threading.Event()

    def hook(q, v):
        entered.set()
        gate.wait(5)

    db.register_hook("on_update", hook)
    writer = threading.Thread(target=lambda: db.run("UPDATE t SET v = 1"))
    writer.start()
    assert entered.wait(5)
    result = []
    reader = threading.Thread(target=lambda: result.append(db.query_value("SELECT count(*) FROM t")))
    reader.start()
    reader.join(2)
    assert result == [1], "a read blocked behind the writer"
    gate.set()
    writer.join()


def test_run_many_is_atomic(any_db):
    any_db.run("CREATE UNIQUE INDEX u ON t (v)")
    with pytest.raises(sqlite3.IntegrityError):
        any_db.run_many("INSERT INTO t (v) VALUES (?)", [(1,), (2,), (1,)])
    assert any_db.query_value("SELECT count(*) FROM t") == 0
    assert any_db.run_many("INSERT INTO t (v) VALUES (?)", [(1,), (2,), (3,)]).rowcount == 3


def test_run_script_is_atomic(any_db):
    with pytest.raises(sqlite3.OperationalError):
        any_db.run_script("INSERT INTO t (v) VALUES (1); INSERT INTO nope VALUES (2);")
    assert any_db.query_value("SELECT count(*) FROM t") == 0


def test_execute_many_fire_and_forget(any_db):
    any_db.execute_many("INSERT INTO t (v) VALUES (?)", [(i,) for i in range(1000)])
    assert any_db.query_value("SELECT count(*) FROM t") == 1000


def test_dropped_tokens_do_not_leak(db):
    for _ in range(5000):
        db.execute("SELECT 1")
    assert db.fetch_results(db.execute("SELECT 2")) == [(2,)]


def test_fetch_results_timeout(db):
    gate = threading.Event()
    db.register_hook("on_insert", lambda q, v: gate.wait(5))
    token = db.execute("INSERT INTO t (v) VALUES (1)", always_return_token=True)
    with pytest.raises(TimeoutError):
        db.fetch_results(token, timeout=0.05)
    gate.set()
    assert db.fetch_results(token) == []
    assert token.done()


# ---------------------------------------------------------------- backpressure

def test_backpressure_blocks_instead_of_dropping(db_path):
    db = SqliteWorker(db_path, max_queue_size=4)
    db.run("CREATE TABLE t (v)")
    for i in range(2000):
        db.execute("INSERT INTO t VALUES (?)", (i,))
    assert db.query_value("SELECT count(*) FROM t") == 2000
    db.close()


def test_queue_timeout_raises_queue_full(db_path):
    db = SqliteWorker(db_path, max_queue_size=2, max_count=1, queue_timeout=0.05)
    db.run("CREATE TABLE t (v)")
    gate = threading.Event()
    db.register_hook("on_insert", lambda q, v: gate.wait(5))
    with pytest.raises(QueueFullError):
        for i in range(10):
            db.execute("INSERT INTO t VALUES (?)", (i,))
    gate.set()
    db.close()


# ---------------------------------------------------------------- hooks

def test_hooks_fire_after_commit_only(db):
    seen = []
    db.register_hook("on_insert", lambda q, v: seen.append(v))
    with pytest.raises(RuntimeError):
        with db.transaction() as tx:
            tx.run("INSERT INTO t (v) VALUES (?)", ("rolled-back",))
            raise RuntimeError
    with db.transaction() as tx:
        tx.run("INSERT INTO t (v) VALUES (?)", ("kept",))
        assert seen == []                 # not yet committed
    assert seen == [("kept",)]


def test_hook_cannot_deadlock_the_writer(db, caplog):
    outcome = []

    def hook(q, v):
        try:
            db.run("INSERT INTO t (v) VALUES ('from-hook')")
        except Exception as err:
            outcome.append(type(err).__name__)

    db.register_hook("on_insert", hook)
    db.run("INSERT INTO t (v) VALUES ('x')")
    assert outcome == ["SqliteWorkerError"]
    db.unregister_hook("on_insert")
    assert db.run("INSERT INTO t (v) VALUES ('y')").rowcount == 1


# ---------------------------------------------------------------- transactions

def test_transaction_commit_and_rollback(any_db):
    with any_db.transaction() as tx:
        tx.run("INSERT INTO t (v) VALUES (1)")
        assert tx.query_value("SELECT count(*) FROM t") == 1     # sees own writes
    with pytest.raises(ZeroDivisionError):
        with any_db.transaction() as tx:
            tx.run("INSERT INTO t (v) VALUES (2)")
            1 / 0
    assert any_db.query("SELECT v FROM t") == [(1,)]


def test_worker_calls_on_the_same_thread_join_the_transaction(any_db):
    with pytest.raises(sqlite3.OperationalError):
        with any_db.transaction():
            any_db.execute("INSERT INTO t (v) VALUES (1)")
            assert any_db.query_value("SELECT count(*) FROM t") == 1
            any_db.execute("INSERT INTO missing VALUES (1)")   # raises, even via execute()
    assert any_db.query_value("SELECT count(*) FROM t") == 0


def test_other_threads_writes_do_not_join_or_roll_back_with_a_transaction(any_db):
    started = threading.Event()

    def bystander():
        started.set()
        any_db.run("INSERT INTO t (v) VALUES ('bystander')")

    with pytest.raises(RuntimeError):
        with any_db.transaction() as tx:
            tx.run("INSERT INTO t (v) VALUES ('owner')")
            thread = threading.Thread(target=bystander)
            thread.start()
            started.wait()
            time.sleep(0.1)
            raise RuntimeError("roll back")
    thread.join()
    assert any_db.query("SELECT v FROM t") == [("bystander",)]


def test_uncommitted_changes_are_invisible_to_other_threads(db):
    seen = []
    with db.transaction() as tx:
        tx.run("INSERT INTO t (v) VALUES (1)")
        thread = threading.Thread(target=lambda: seen.append(db.query_value("SELECT count(*) FROM t")))
        thread.start()
        thread.join()
    assert seen == [0]
    assert db.query_value("SELECT count(*) FROM t") == 1


def test_transactions_are_serializable(any_db):
    any_db.run("INSERT INTO t (id, v) VALUES (1, 0)")

    def work():
        for _ in range(50):
            with any_db.transaction() as tx:
                value = tx.query_value("SELECT v FROM t WHERE id = 1")
                tx.run("UPDATE t SET v = ? WHERE id = 1", (value + 1,))

    threads = [threading.Thread(target=work) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert any_db.query_value("SELECT v FROM t WHERE id = 1") == 400   # no lost updates


def test_nested_transactions_are_savepoints(any_db):
    with any_db.transaction() as tx:
        tx.run("INSERT INTO t (v) VALUES ('outer')")
        with pytest.raises(ValueError):
            with any_db.transaction() as inner:
                inner.run("INSERT INTO t (v) VALUES ('inner')")
                raise ValueError
        with any_db.transaction() as inner:
            inner.run("INSERT INTO t (v) VALUES ('inner-kept')")
    assert any_db.query("SELECT v FROM t ORDER BY id") == [("outer",), ("inner-kept",)]


def test_manual_transaction_api(any_db):
    any_db.begin_transaction()
    with pytest.raises(TransactionError):
        any_db.begin_transaction()
    any_db.execute("INSERT INTO t (v) VALUES (1)")
    any_db.rollback_transaction()
    with pytest.raises(TransactionError):
        any_db.commit_transaction()
    any_db.execute("BEGIN")
    any_db.execute("INSERT INTO t (v) VALUES (2)")
    any_db.execute("COMMIT")
    assert any_db.query("SELECT v FROM t") == [(2,)]


def test_explicit_commit_inside_block(any_db):
    with any_db.transaction() as tx:
        tx.run("INSERT INTO t (v) VALUES (1)")
        tx.commit()
    with pytest.raises(TransactionError):
        tx.run("INSERT INTO t (v) VALUES (2)")
    assert any_db.query_value("SELECT count(*) FROM t") == 1


def test_abandoned_transaction_is_rolled_back_when_its_thread_dies(db):
    def leak():
        db.begin_transaction()
        db.execute("INSERT INTO t (v) VALUES ('leaked')")

    thread = threading.Thread(target=leak)
    thread.start()
    thread.join()
    assert db.run("INSERT INTO t (v) VALUES ('after')").rowcount == 1
    assert db.query("SELECT v FROM t") == [("after",)]


def test_close_with_open_transaction_rolls_back(db_path):
    db = SqliteWorker(db_path)
    db.run("CREATE TABLE t (v)")
    db.begin_transaction()
    db.execute("INSERT INTO t VALUES (1)")
    db.close()
    assert raw_count(db_path) == 0


# ---------------------------------------------------------------- migrations / ops

def test_migrations(any_db):
    assert any_db.get_applied_migrations() == []
    assert any_db.apply_migration("001", "users", "CREATE TABLE users (id INTEGER PRIMARY KEY);")
    assert not any_db.apply_migration("001", "users", "CREATE TABLE users (id INTEGER PRIMARY KEY);")
    assert any_db.migrate([
        ("001", "users", "ignored"),
        ("002", "posts", "CREATE TABLE posts (id INTEGER PRIMARY KEY); CREATE INDEX p ON posts(id);"),
    ]) == ["002"]
    assert [m[:2] for m in any_db.get_applied_migrations()] == [("001", "users"), ("002", "posts")]
    assert any_db.rollback_migration("002", "DROP TABLE posts;")
    assert not any_db.rollback_migration("002", "DROP TABLE posts;")
    assert [m[0] for m in any_db.get_applied_migrations()] == ["001"]


def test_failed_migration_applies_nothing(any_db):
    with pytest.raises(sqlite3.OperationalError):
        any_db.apply_migration("001", "bad", "CREATE TABLE a (x); INSERT INTO nope VALUES (1);")
    assert any_db.get_applied_migrations() == []
    assert any_db.query("SELECT name FROM sqlite_master WHERE name = 'a'") == []


def test_no_migration_table_until_used(db):
    assert db.query("SELECT name FROM sqlite_master WHERE name = '_migrations'") == []


def test_backup(any_db, tmp_path):
    any_db.execute_many("INSERT INTO t (v) VALUES (?)", [(i,) for i in range(100)])
    target = tmp_path / "backup.db"
    any_db.backup(target)
    assert raw_count(str(target)) == 100


def test_metrics_shape(db):
    db.run("INSERT INTO t (v) VALUES (1)")
    db.query("SELECT * FROM t")
    m = db.get_metrics()
    assert m["executed_reads"] >= 1 and m["executed_writes"] >= 2
    assert m["worker_alive"] and m["queue_depth"] == 0 and m["read_pool_size"] > 0
    assert m["write_latency_p99_ms"] >= m["write_latency_p50_ms"] >= 0
    assert "open" in repr(db)


def test_two_workers_on_one_file_cooperate(db_path):
    """Two writers (as with two processes) retry instead of failing."""
    a = SqliteWorker(db_path)
    b = SqliteWorker(db_path)
    a.run("CREATE TABLE t (v)")

    def work(w):
        for i in range(200):
            w.run("INSERT INTO t VALUES (?)", (i,))

    threads = [threading.Thread(target=work, args=(w,)) for w in (a, b)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert a.query_value("SELECT count(*) FROM t") == 400
    a.close()
    b.close()


# ---------------------------------------------------------------- fast paths / WAL control

def test_hooks_may_read_and_queue_but_not_block(db):
    seen = []

    def hook(query, values):
        seen.append(db.query_value("SELECT count(*) FROM t"))          # reading is fine
        if values == ("first",):
            db.execute("INSERT INTO t (v) VALUES (?)", ("queued-by-hook",))

    db.register_hook("on_insert", hook)
    db.run("INSERT INTO t (v) VALUES (?)", ("first",))
    assert sorted(r[0] for r in db.query("SELECT v FROM t")) == ["first", "queued-by-hook"]
    assert seen[0] == 1


def test_direct_and_queued_writes_interleave_safely(db):
    """Mix blocking writes (direct path) with fire-and-forget ones (queue)."""
    def work(n):
        for i in range(200):
            if i % 3:
                db.run("INSERT INTO t (v) VALUES (?)", (f"{n}:{i}",))
            else:
                db.execute("INSERT INTO t (v) VALUES (?)", (f"{n}:{i}",))
            if i % 50 == 0:
                with db.transaction() as tx:
                    tx.run("INSERT INTO t (v) VALUES (?)", (f"{n}:tx{i}",))

    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert db.query_one("SELECT count(*), count(DISTINCT v) FROM t") == (1632, 1632)
    assert db.get_metrics()["failed"] == 0


def test_per_thread_order_is_preserved_across_paths(db):
    for i in range(300):
        if i % 2:
            db.execute("INSERT INTO t (v) VALUES (?)", (i,))
        else:
            db.run("INSERT INTO t (v) VALUES (?)", (i,))
    assert [r[0] for r in db.query("SELECT v FROM t ORDER BY id")] == list(range(300))


def test_cheap_reads_use_the_lane_and_stay_correct(db):
    db.run_many("INSERT INTO t (v) VALUES (?)", [(i,) for i in range(1000)])
    results = []

    def work():
        ok = all(db.query_value("SELECT v FROM t WHERE id = ?", (k,)) == k - 1
                 for k in range(1, 1001))
        results.append(ok)

    threads = [threading.Thread(target=work) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results == [True] * 8


def test_oversized_wal_is_truncated(db_path):
    """SQLite's passive auto-checkpoint never shrinks the log file; we do."""
    import os
    limit = 256 * 1024
    db = SqliteWorker(db_path, wal_size_limit=limit)
    db.run("CREATE TABLE t (id INTEGER PRIMARY KEY, v)")
    stop = threading.Event()

    def reader():
        while not stop.is_set():
            db.query("SELECT count(*), sum(length(v)) FROM t")
            time.sleep(0.001)

    readers = [threading.Thread(target=reader) for _ in range(4)]
    [t.start() for t in readers]
    deadline = time.monotonic() + 1.0
    written = 0
    while time.monotonic() < deadline:
        db.run("INSERT INTO t (v) VALUES (?)", ("y" * 500,))
        written += 1
    stop.set()
    [t.join() for t in readers]
    assert db.get_metrics()["wal_checkpoints"] > 0
    time.sleep(0.3)                       # let any checkpoint back-off expire
    for _ in range(128):
        db.run("INSERT INTO t (v) VALUES (?)", ("z",))
    assert os.path.getsize(db_path + "-wal") < 2 * limit
    assert db.query_value("SELECT count(*) FROM t") == written + 128
    db.close()


def test_wal_limit_can_be_disabled(db_path):
    import os
    with SqliteWorker(db_path, wal_size_limit=0) as db:
        db.run("CREATE TABLE t (v)")
        for _ in range(300):
            db.run("INSERT INTO t VALUES (?)", ("y" * 2000,))
        assert db.get_metrics()["wal_checkpoints"] == 0
        assert os.path.getsize(db_path + "-wal") > 0


def test_last_insert_rowid_and_changes_use_the_write_connection(any_db):
    any_db.run("INSERT INTO t (v) VALUES ('a')")
    any_db.execute("INSERT INTO t (v) VALUES ('b')")
    assert any_db.fetch_results(any_db.execute("SELECT last_insert_rowid()")) == [(2,)]
    assert any_db.query("SELECT v FROM t WHERE rowid = last_insert_rowid()") == [("b",)]
    any_db.run("UPDATE t SET v = 'c'")
    assert any_db.query_value("SELECT changes()") == 2
