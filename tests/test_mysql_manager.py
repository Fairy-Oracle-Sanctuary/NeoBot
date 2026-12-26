# -*- coding: utf-8 -*-
"""MySQLManager 真实事务语义回归测试（使用假连接池，无需外部 MySQL）。"""
from __future__ import annotations

import asyncio
import importlib

import pytest


def _mm_module():
    # 注意：neobot.core.managers 导出的 mysql_manager 是单例实例，需取模块本身
    return importlib.import_module("neobot.core.managers.mysql_manager")


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, sql, args=None):
        self.conn.executed.append((sql, args))
        self.rowcount = len(self.conn.next_all)

    async def fetchone(self):
        return self.conn.next_one

    async def fetchall(self):
        return self.conn.next_all


class FakeConn:
    def __init__(self, name):
        self.name = name
        self.executed = []
        self.commits = 0
        self.rollbacks = 0
        self.next_one = {"id": 1}
        self.next_all = [{"id": 1}]

    def cursor(self, cursor_type=None):
        return FakeCursor(self)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


class AcquireContext:
    def __init__(self, pool):
        self.pool = pool
        self.conn = None

    def _ensure_conn(self):
        if self.conn is None:
            self.conn = self.pool._new_conn()
        return self.conn

    def __await__(self):
        async def _get():
            return self._ensure_conn()

        return _get().__await__()

    async def __aenter__(self):
        return self._ensure_conn()

    async def __aexit__(self, exc_type, exc, tb):
        self.pool.released.append(self._ensure_conn())
        return False


class FakePool:
    def __init__(self):
        self.created = []
        self.released = []

    def _new_conn(self):
        conn = FakeConn(f"conn-{len(self.created) + 1}")
        self.created.append(conn)
        return conn

    def acquire(self):
        return AcquireContext(self)

    async def release(self, conn):
        self.released.append(conn)


@pytest.fixture(autouse=True)
def reset_tx_state():
    mm = _mm_module()
    mm._tx_state.set(None)
    yield
    mm._tx_state.set(None)


def _make_manager(pool):
    mm = _mm_module()
    mgr = object.__new__(mm.MySQLManager)
    mgr._pool = pool
    return mgr


@pytest.mark.asyncio
async def test_transaction_uses_same_connection_and_rolls_back():
    pool = FakePool()
    mgr = _make_manager(pool)

    conn = await mgr.begin_transaction()
    await mgr.execute("INSERT INTO t VALUES (%s)", (1,))
    assert await mgr.fetchone("SELECT * FROM t WHERE id=%s", (1,)) == {"id": 1}
    assert await mgr.fetchall("SELECT * FROM t") == [{"id": 1}]

    # 事务内的语句全部落在事务连接上，且不会自动提交
    assert [sql for sql, _ in conn.executed] == [
        "INSERT INTO t VALUES (%s)",
        "SELECT * FROM t WHERE id=%s",
        "SELECT * FROM t",
    ]
    assert conn.commits == 0
    assert len(pool.created) == 1

    await mgr.rollback_transaction(conn)
    assert conn.rollbacks == 1
    assert conn in pool.released

    # 事务结束后恢复普通池连接并自动提交
    await mgr.execute("INSERT INTO t VALUES (%s)", (2,))
    assert len(pool.created) == 2
    assert pool.created[1].commits == 1


@pytest.mark.asyncio
async def test_commit_releases_connection_and_clears_state():
    pool = FakePool()
    mgr = _make_manager(pool)

    conn = await mgr.begin_transaction()
    await mgr.execute("INSERT INTO t VALUES (%s)", (1,))
    await mgr.commit_transaction(conn)

    assert conn.commits == 1
    assert conn in pool.released

    # 状态清理后可重新开启事务
    conn2 = await mgr.begin_transaction()
    assert conn2 is not conn
    await mgr.rollback_transaction(conn2)


@pytest.mark.asyncio
async def test_nested_transaction_rejected():
    pool = FakePool()
    mgr = _make_manager(pool)
    conn = await mgr.begin_transaction()
    with pytest.raises(RuntimeError):
        await mgr.begin_transaction()
    await mgr.rollback_transaction(conn)


@pytest.mark.asyncio
async def test_transaction_not_shared_across_tasks():
    pool = FakePool()
    mgr = _make_manager(pool)
    conn = await mgr.begin_transaction()

    task = asyncio.create_task(mgr.execute("INSERT INTO t VALUES (1)"))
    with pytest.raises(RuntimeError):
        await task

    # 事务连接本身未被其他任务误用
    assert conn.executed == []
    await mgr.rollback_transaction(conn)


@pytest.mark.asyncio
async def test_uninitialized_pool_raises_connection_error():
    mgr = _make_manager(None)
    with pytest.raises(ConnectionError):
        await mgr.execute("SELECT 1")
    with pytest.raises(ConnectionError):
        await mgr.fetchone("SELECT 1")
    with pytest.raises(ConnectionError):
        await mgr.fetchall("SELECT 1")
    with pytest.raises(ConnectionError):
        await mgr.begin_transaction()
