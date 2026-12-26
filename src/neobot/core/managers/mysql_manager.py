import asyncio
import ssl
from contextvars import ContextVar
from typing import Optional, Tuple

import aiomysql
from ..config_loader import global_config as config
from ..utils.logger import logger
from ..utils.singleton import Singleton


# 当前事件循环任务内正在进行的事务：使 execute/fetchone/fetchall
# 自动复用事务连接，避免事务语句被分配到连接池中的其他连接而无法回滚。
_tx_state: ContextVar[Optional[Tuple["asyncio.Task", aiomysql.Connection]]] = ContextVar(
    "neobot_mysql_tx_state", default=None
)


class MySQLManager(Singleton):
    """
    MySQL 数据库连接管理器（异步单例）
    """
    _pool = None

    def __init__(self):
        """
        初始化 MySQL 管理器
        """
        super().__init__()

    async def initialize(self):
        """
        异步初始化 MySQL 连接池并进行健康检查
        """
        if self._pool is None:
            try:
                mysql_config = config.mysql
                host = mysql_config.host
                port = mysql_config.port
                user = mysql_config.user
                password = mysql_config.password
                db = mysql_config.db
                charset = mysql_config.charset
                use_ssl = bool(getattr(mysql_config, "ssl", False))
                ssl_ca = getattr(mysql_config, "ssl_ca", None) or None
                ssl_ctx = ssl.create_default_context(cafile=ssl_ca) if use_ssl else None

                # 空密码加固：明确警告，防止弱凭证配置被忽视
                if not password:
                    logger.warning(
                        f"[MySQL] 数据库 {user}@{host}:{port} 未配置密码（空凭证），"
                        "存在被未授权访问的风险，建议为 MySQL 设置强密码并限制访问来源"
                    )

                logger.info(f"正在尝试连接 MySQL: {host}:{port}, DB: {db}, TLS: {use_ssl}")

                pool_kwargs = {
                    "host": host,
                    "port": port,
                    "user": user,
                    "password": password,
                    "db": db,
                    "charset": charset,
                    "autocommit": False,
                    "maxsize": 10,
                    "minsize": 1,
                }
                if ssl_ctx is not None:
                    pool_kwargs["ssl"] = ssl_ctx

                self._pool = await aiomysql.create_pool(**pool_kwargs)

                async with self._pool.acquire() as conn:
                    async with conn.cursor() as cur:
                        await cur.execute("SELECT 1")
                        result = await cur.fetchone()
                        if result and result[0] == 1:
                            logger.success("MySQL 连接成功！")
                        else:
                            logger.error("MySQL 连接失败: 健康检查失败")
            except Exception as e:
                logger.exception(f"MySQL 初始化时发生未知错误: {e}")
                self._pool = None

    @property
    def pool(self):
        """
        获取 MySQL 连接池实例
        """
        if self._pool is None:
            raise ConnectionError("MySQL 未初始化或连接失败，请先调用 initialize()")
        return self._pool

    async def execute(self, sql: str, args: tuple = None, conn=None):
        """
        执行 SQL 语句（用于 INSERT、UPDATE、DELETE）

        Args:
            sql: SQL 语句
            args: 参数元组
            conn: 可选的事务连接；不传时若当前任务处于 begin_transaction()
                开启的事务中，会自动复用该事务连接且不自动提交。

        Returns:
            影响的行数
        """
        tx_conn = self._resolve_conn(conn)
        if tx_conn is not None:
            async with tx_conn.cursor() as cur:
                await cur.execute(sql, args)
                return cur.rowcount

        async with self.pool.acquire() as pool_conn:
            async with pool_conn.cursor() as cur:
                await cur.execute(sql, args)
                await pool_conn.commit()
                return cur.rowcount

    async def fetchone(self, sql: str, args: tuple = None, conn=None):
        """
        查询单条记录

        Args:
            sql: SQL 语句
            args: 参数元组
            conn: 可选的事务连接；不传时若当前任务处于事务中则自动复用

        Returns:
            单条记录字典
        """
        tx_conn = self._resolve_conn(conn)
        if tx_conn is not None:
            async with tx_conn.cursor(aiomysql.DictCursor) as cur:
                await cur.execute(sql, args)
                return await cur.fetchone()

        async with self.pool.acquire() as pool_conn:
            async with pool_conn.cursor(aiomysql.DictCursor) as cur:
                await cur.execute(sql, args)
                return await cur.fetchone()

    async def fetchall(self, sql: str, args: tuple = None, conn=None):
        """
        查询多条记录

        Args:
            sql: SQL 语句
            args: 参数元组
            conn: 可选的事务连接；不传时若当前任务处于事务中则自动复用

        Returns:
            记录列表
        """
        tx_conn = self._resolve_conn(conn)
        if tx_conn is not None:
            async with tx_conn.cursor(aiomysql.DictCursor) as cur:
                await cur.execute(sql, args)
                return await cur.fetchall()

        async with self.pool.acquire() as pool_conn:
            async with pool_conn.cursor(aiomysql.DictCursor) as cur:
                await cur.execute(sql, args)
                return await cur.fetchall()

    @staticmethod
    def _current_tx_conn():
        """返回当前任务绑定的事务连接；跨任务继承的上下文不共享事务连接。"""
        state = _tx_state.get()
        if state is None:
            return None
        owner_task, tx_conn = state
        if owner_task is not asyncio.current_task():
            raise RuntimeError("MySQL 事务连接只能在开启事务的同一异步任务中使用")
        return tx_conn

    def _resolve_conn(self, conn=None):
        if conn is not None:
            return conn
        return self._current_tx_conn()

    @staticmethod
    def _clear_tx_state(conn) -> None:
        state = _tx_state.get()
        if state is not None and state[1] is conn:
            _tx_state.set(None)

    async def begin_transaction(self):
        """
        开始事务

        Returns:
            事务连接对象

        注意：事务连接会绑定到当前异步任务，后续在事务中调用
        execute/fetchone/fetchall 会自动复用该连接，不会自动提交；
        必须先调用 commit_transaction(conn) 或 rollback_transaction(conn)。
        """
        if self._current_tx_conn() is not None:
            raise RuntimeError("当前异步任务已存在进行中的 MySQL 事务，请先提交或回滚")
        conn = await self.pool.acquire()
        _tx_state.set((asyncio.current_task(), conn))
        return conn

    async def commit_transaction(self, conn):
        """
        提交事务

        Args:
            conn: 事务连接对象
        """
        try:
            await conn.commit()
        finally:
            self._clear_tx_state(conn)
            await self.pool.release(conn)

    async def rollback_transaction(self, conn):
        """
        回滚事务

        Args:
            conn: 事务连接对象
        """
        try:
            await conn.rollback()
        finally:
            self._clear_tx_state(conn)
            await self.pool.release(conn)


mysql_manager = MySQLManager()
