"""SQLite 并发 PRAGMA 与 MySQL 轻量连接池回归。"""
from __future__ import annotations

import queue
import sys
from types import ModuleType, SimpleNamespace

import pytest

from momentum_agent.storage.mysql import MYSQL_POOL_SIZE, MySQLTaskStore
from momentum_agent.storage.sqlite import SQLiteTaskStore


def test_sqlite_connections_enable_wal_busy_timeout_foreign_keys(tmp_path):
    file_store = SQLiteTaskStore(tmp_path / "pragmas.sqlite3")
    conn = file_store.open_connection()
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()

    memory_store = SQLiteTaskStore(":memory:")
    mem_conn = memory_store.open_connection()
    try:
        assert mem_conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert mem_conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        mem_conn.close()
        memory_store.close()


class _PoolFakeConnection:
    def __init__(self, index: int, created: list):
        self.index = index
        self.created = created
        self.ping_calls: list[bool] = []
        self.ping_failures = 0
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def ping(self, reconnect=False):
        self.ping_calls.append(reconnect)
        if self.ping_failures > 0:
            self.ping_failures -= 1
            raise RuntimeError("connection lost")
        if self.closed:
            raise RuntimeError("connection already closed")
        return True

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


def _install_fake_pymysql(monkeypatch):
    created: list[_PoolFakeConnection] = []

    def fake_connect(**kwargs):
        conn = _PoolFakeConnection(len(created) + 1, created)
        created.append(conn)
        return conn

    pymysql_module = ModuleType("pymysql")
    pymysql_module.__path__ = []
    pymysql_module.connect = fake_connect
    cursors_module = ModuleType("pymysql.cursors")

    class DictCursor:
        pass

    cursors_module.DictCursor = DictCursor
    pymysql_module.cursors = cursors_module
    monkeypatch.setitem(sys.modules, "pymysql", pymysql_module)
    monkeypatch.setitem(sys.modules, "pymysql.cursors", cursors_module)
    return created


def _new_pool_store() -> MySQLTaskStore:
    store = MySQLTaskStore.__new__(MySQLTaskStore)
    store._connect_kwargs = {
        "host": "memory-only.invalid",
        "cursorclass": "pymysql.cursors.DictCursor",
        "autocommit": False,
    }
    return store


def test_mysql_pool_reuses_connection_and_pings_before_borrow(monkeypatch):
    created = _install_fake_pymysql(monkeypatch)
    store = _new_pool_store()

    with store._connect() as first:
        assert first is created[0]
        assert first.ping_calls == [True]
        assert not first.closed
    assert isinstance(store._pool, queue.Queue)
    assert store._pool.maxsize == MYSQL_POOL_SIZE
    assert store._pool.qsize() == 1
    assert not first.closed, "成功归还的连接应留在池中而不是关闭"

    with store._connect() as second:
        assert second is first, "顺序借出应复用池中连接"
        assert second.ping_calls == [True, True], "每次借出前都必须 ping(reconnect=True)"
    assert created == [first]
    assert first.commits == 2
    assert store._pool.qsize() == 1


def test_mysql_pool_discards_dead_connection_and_failed_transaction(monkeypatch):
    created = _install_fake_pymysql(monkeypatch)
    store = _new_pool_store()

    with store._connect() as first:
        pass
    first.ping_failures = 1
    with store._connect() as second:
        assert second is not first
        assert first.closed, "ping 失败的池化连接应被关闭丢弃"
        assert second.ping_calls == [True]
    assert len(created) == 2

    with pytest.raises(RuntimeError, match="boom"):
        with store._connect() as failing:
            raise RuntimeError("boom")
    assert failing.closed, "事务失败的连接不应回池"
    assert failing.rollbacks == 1
    assert failing is second
    assert store._pool.qsize() == 0, "失败连接被丢弃，池中不应留下坏连接"

    with store._connect() as third:
        assert third is created[2]
        assert third is not failing
        assert third.ping_calls == [True]


def test_mysql_real_constructor_creates_fixed_pool(monkeypatch):
    created = _install_fake_pymysql(monkeypatch)
    monkeypatch.setattr(MySQLTaskStore, "_init_schema", lambda self: None)
    store = MySQLTaskStore("mysql://user:pass@memory-only.invalid:3306/momentum")
    try:
        assert isinstance(store._pool, queue.Queue)
        assert store._pool.maxsize == MYSQL_POOL_SIZE
        assert store._pool.qsize() == 0
        assert created == []
    finally:
        pass
