"""
权限管理器模块

该模块负责管理用户权限，支持 admin、op、user 三个权限级别。
以 permissions.json 文件作为主要数据源，Redis 用于加速访问。
"""
import asyncio
import orjson
import os
import json
import tempfile
from contextlib import contextmanager
from typing import Callable, Dict, Set, Tuple

from ..utils.logger import logger
from ..utils.singleton import Singleton
from .redis_manager import redis_manager
from ..permission import Permission


# 用于从字符串名称查找权限对象的字典
_PERMISSIONS: Dict[str, Permission] = {
    p.value: p for p in Permission
}


class PermissionManager(Singleton):
    """
    权限管理器类

    以 permissions.json 文件作为权限数据的主要来源，Redis 用于高速缓存访问。
    所有写操作会同时更新文件和Redis缓存，确保数据一致性。
    """
    _REDIS_KEY = "neobot:permissions"  # 用于存储用户权限的 Redis Hash 键
    _REDIS_ADMINS_KEY = "neobot:admins"  # 用于存储管理员列表的 Redis 键

    def __init__(self):
        """
        初始化权限管理器
        """
        if hasattr(self, '_initialized') and self._initialized:
            return

        # 权限数据文件路径，作为主要数据源
        self.data_file = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "..",
            "data",
            "permissions.json"
        )
        
        os.makedirs(os.path.dirname(self.data_file), exist_ok=True)
        # 进程内串行化所有写操作，避免并发管理命令读改写互相覆盖
        self._lock: asyncio.Lock | None = None
        # legacy 测试兼容字段
        self._data: Dict[str, Dict] = {"users": {}}

        # 文件不存在时视为空权限集，首次写入时再以 0600 权限创建，
        # 避免模块导入阶段在仓库/工作目录产生空权限文件。
        if os.path.exists(self.data_file):
            # 收缩已有权限文件的权限，防止管理员账号等敏感信息被同机其他用户读取
            try:
                os.chmod(self.data_file, 0o600)
            except OSError as e:
                logger.warning(f"无法收紧权限文件权限 {self.data_file}: {e}")

        logger.info("权限管理器初始化完成")
        super().__init__()

    def _get_lock(self) -> asyncio.Lock:
        """延迟创建 asyncio.Lock，避免在无事件循环的导入/测试阶段绑定错误循环。"""
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    @staticmethod
    def permission_key(user_id: int, platform: str | None = None) -> str:
        """生成权限存储键：QQ（默认）沿用裸 user_id，其它平台使用 ``platform:user_id``。

        不同平台的用户 ID 可能撞号（例如 Telegram 与 QQ 都是纯数字），
        按平台命名空间隔离可避免权限串号，同时保持既有 permissions.json 向后兼容。
        """
        platform_name = (platform or "").strip().lower()
        if not platform_name or platform_name == "qq":
            return str(user_id)
        return f"{platform_name}:{user_id}"

    @contextmanager
    def _file_lock(self):
        """跨进程文件锁（POSIX），与进程内 asyncio.Lock 组合保护读改写。"""
        lock_path = self.data_file + ".lock"
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        locked = False
        try:
            try:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX)
                locked = True
            except (ImportError, OSError):
                # 非 POSIX 平台退化为进程内锁
                pass
            yield
        finally:
            if locked:
                try:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except (ImportError, OSError):
                    pass
            os.close(fd)

    def _atomic_write_json(self, data: Dict) -> None:
        """原子写入权限文件：临时文件 0600 → fsync → rename → 再次收敛权限。"""
        directory = os.path.dirname(self.data_file) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            prefix=os.path.basename(self.data_file) + ".",
            suffix=".tmp",
            dir=directory,
        )
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.data_file)
            os.chmod(self.data_file, 0o600)
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def _load_users_unlocked(self) -> Dict[str, str]:
        """读取 users 字典（调用方需持有锁）。"""
        if not os.path.exists(self.data_file):
            return {}
        with open(self.data_file, "r", encoding="utf-8") as f:
            data = orjson.loads(f.read())
        users = data.get("users", {}) if isinstance(data, dict) else {}
        return users if isinstance(users, dict) else {}

    async def _update_users(self, mutator: Callable[[Dict[str, str]], Tuple[bool, object]]):
        """在锁保护下读取 users → 应用变更 → 原子写回 → 同步 Redis。

        mutator 返回 (changed, result)；changed 为 False 时跳过写文件与 Redis 同步。
        """
        async with self._get_lock():
            with self._file_lock():
                users = self._load_users_unlocked()
                changed, result = mutator(users)
                if changed:
                    self._atomic_write_json({"users": users})
            if changed:
                try:
                    await self._sync_users_to_redis(users)
                except Exception as e:
                    # 文件是主数据源，Redis 同步失败不回滚已落盘的权限变更
                    logger.error(f"同步权限数据到 Redis 失败: {e}")
            return result

    async def initialize(self):
        """
        异步初始化，以 permissions.json 文件内容为主，同步到 Redis 缓存
        """
        try:
            # 总是以文件内容为主，强制同步到 Redis
            logger.info("以 permissions.json 文件内容为准，同步到 Redis 缓存...")
            await self._sync_file_to_redis()
            
            # 检查 Redis 中的数据量
            perm_count = await redis_manager.redis.hlen(self._REDIS_KEY)
            admin_count = await redis_manager.redis.scard(self._REDIS_ADMINS_KEY)
            logger.info(f"Redis 缓存已同步，权限数据: {perm_count} 条，管理员: {admin_count} 位。")
        except Exception as e:
            logger.error(f"初始化权限数据时发生错误: {e}")

    async def _sync_users_to_redis(self, users: Dict[str, str]) -> None:
        """在单个 Redis 事务中替换权限缓存，避免 delete 与写入之间出现权限真空。"""
        normal_perms: Dict[str, str] = {}
        admin_ids: Set[str] = set()
        for user_id, level_name in users.items():
            if level_name == Permission.ADMIN.value:
                admin_ids.add(str(user_id))
            else:
                normal_perms[str(user_id)] = level_name

        async with redis_manager.redis.pipeline(transaction=True) as pipe:
            pipe.delete(self._REDIS_KEY, self._REDIS_ADMINS_KEY)
            for user_id, level_name in normal_perms.items():
                pipe.hset(self._REDIS_KEY, user_id, level_name)
            if admin_ids:
                pipe.sadd(self._REDIS_ADMINS_KEY, *admin_ids)
            await pipe.execute()

        logger.success(
            f"成功同步 {len(users)} 条权限数据到 Redis "
            f"(普通权限: {len(normal_perms)}, 管理员: {len(admin_ids)})"
        )

    async def _sync_file_to_redis(self):
        """
        将 permissions.json 文件内容同步到 Redis 缓存
        """
        async with self._get_lock():
            try:
                if os.path.exists(self.data_file):
                    with self._file_lock():
                        users = self._load_users_unlocked()
                    if users:
                        await self._sync_users_to_redis(users)
                    else:
                        await self._sync_users_to_redis({})
                        logger.info("permissions.json 文件中没有权限数据，已清空 Redis 缓存。")
                else:
                    await self._sync_users_to_redis({})
                    logger.warning(f"权限文件 {self.data_file} 不存在，已清空 Redis 缓存。")
            except ValueError as e:
                logger.error(f"解析 permissions.json 失败: {e}")
            except Exception as e:
                logger.error(f"同步文件到 Redis 失败: {e}")

    async def _migrate_from_file_to_redis(self):
        """
        从 permissions.json 加载权限数据并存入 Redis Hash
        """
        perms_to_migrate = {}
        try:
            if os.path.exists(self.data_file):
                with open(self.data_file, "r", encoding="utf-8") as f:
                    data = orjson.loads(f.read())
                    perms_to_migrate = data.get("users", {})
            
            if perms_to_migrate:
                # 使用 pipeline 批量写入，提高效率
                async with redis_manager.redis.pipeline(transaction=True) as pipe:
                    for user_id, level_name in perms_to_migrate.items():
                        pipe.hset(self._REDIS_KEY, user_id, level_name)
                    await pipe.execute()
                logger.success(f"成功从文件迁移 {len(perms_to_migrate)} 条权限数据到 Redis。")
            else:
                logger.info("permissions.json 文件为空或不存在，无需迁移。")

        except ValueError as e:
            logger.error(f"解析 permissions.json 失败，无法迁移: {e}")
        except Exception as e:
            logger.error(f"迁移权限数据到 Redis 失败: {e}")

    async def _migrate_admins_from_file_to_redis(self):
        """
        从 permissions.json 加载管理员列表并存入 Redis
        """
        admins_to_migrate = set()
        try:
            if os.path.exists(self.data_file):
                with open(self.data_file, "r", encoding="utf-8") as f:
                    data = orjson.loads(f.read())
                    # 从 users 字段中查找权限为 admin 的用户
                    users = data.get("users", {})
                    for user_id, level_name in users.items():
                        if level_name == Permission.ADMIN.value:
                            admins_to_migrate.add(user_id)
                    
                    # 同时兼容旧版的 admins 字段（如果存在的话）
                    old_admins = data.get("admins", [])
                    for admin_id in old_admins:
                        admins_to_migrate.add(str(admin_id))
            
            if admins_to_migrate:
                await redis_manager.redis.sadd(self._REDIS_ADMINS_KEY, *admins_to_migrate)
                logger.success(f"成功从文件迁移 {len(admins_to_migrate)} 位管理员到 Redis。")
            else:
                logger.info("permissions.json 文件中没有管理员数据，无需迁移。")

        except ValueError as e:
            logger.error(f"解析 permissions.json 失败，无法迁移管理员数据: {e}")
        except Exception as e:
            logger.error(f"迁移管理员数据到 Redis 失败: {e}")

    async def _save_to_file_backup(self):
        """
        将 Redis 中的权限数据和管理员列表完整备份到 permissions.json
        """
        try:
            all_perms = await redis_manager.redis.hgetall(self._REDIS_KEY)
            # 由于Redis连接已设置decode_responses=True，所以直接使用字符串
            users_data = {k: v for k, v in all_perms.items()}
            
            # 获取Redis中的管理员列表并合并到数据中
            all_admins = await redis_manager.redis.smembers(self._REDIS_ADMINS_KEY)
            for admin_id in all_admins:
                users_data[admin_id] = Permission.ADMIN.value  # 管理员拥有最高权限
            
            async with self._get_lock():
                with self._file_lock():
                    self._atomic_write_json({"users": users_data})
            logger.debug(f"权限数据已备份到 {self.data_file}")
        except Exception as e:
            logger.error(f"备份权限数据到 permissions.json 失败: {e}")

    async def get_user_permission(self, user_id: int, platform: str | None = None) -> Permission:
        """
        获取指定用户的权限对象

        优先检查是否为机器人管理员，然后从 Redis 查询。
        `platform` 用于跨平台隔离：QQ 沿用裸 user_id（向后兼容），
        其他平台使用 ``platform:user_id`` 命名空间键，避免不同平台数字 ID 撞号串权。
        """
        key = self.permission_key(user_id, platform)
        # 检查用户是否为管理员（Redis Set 中的存在性检查）
        try:
            if await redis_manager.redis.sismember(self._REDIS_ADMINS_KEY, key):
                return Permission.ADMIN
        except Exception as e:
            logger.error(f"从 Redis 检查管理员权限失败: {e}")

        try:
            level_name = await redis_manager.redis.hget(self._REDIS_KEY, key)
            if level_name:
                return _PERMISSIONS.get(level_name, Permission.USER)
        except Exception as e:
            logger.error(f"从 Redis 获取用户 {key} 权限失败: {e}")
        
        return Permission.USER

    async def set_user_permission(
        self, user_id: int, permission: Permission, platform: str | None = None
    ) -> None:
        """
        设置指定用户的权限级别，首先更新文件，然后同步到 Redis 缓存
        """
        if not isinstance(permission, Permission):
            raise ValueError(f"无效的权限对象: {permission}")

        key = self.permission_key(user_id, platform)
        try:
            def _mutate(users: Dict[str, str]):
                users[key] = permission.value
                return True, None

            await self._update_users(_mutate)
            logger.info(f"已设置用户 {key} 的权限为 {permission.value}，并同步到 Redis")
        except Exception as e:
            logger.error(f"设置用户 {key} 权限失败: {e}")

    async def remove_user(self, user_id: int, platform: str | None = None) -> None:
        """
        从权限设置中移除指定用户，首先更新文件，然后同步到 Redis 缓存
        """
        key = self.permission_key(user_id, platform)
        try:
            def _mutate(users: Dict[str, str]):
                changed = key in users
                if changed:
                    del users[key]
                return changed, None

            await self._update_users(_mutate)
            logger.info(f"已从权限设置中移除用户 {key}，并同步到 Redis")
        except Exception as e:
            logger.error(f"移除用户 {key} 权限失败: {e}")

    async def check_permission(
        self, user_id: int, required_permission: Permission, platform: str | None = None
    ) -> bool:
        """
        检查用户是否具有指定权限级别

        `platform` 指定消息来源平台（`qq` / `telegram` / ...）；为 None 时按
        QQ 裸 user_id 处理，保持既有调用与数据文件的兼容性。
        """
        user_permission = await self.get_user_permission(user_id, platform)
        
        # 增强类型检查，防止将property对象等错误类型传递进来
        if not isinstance(required_permission, Permission):
            logger.error(f"权限检查失败：required_permission 不是 Permission 枚举类型，而是 {type(required_permission).__name__}")
            return False
            
        return user_permission >= required_permission

    async def get_all_user_permissions(self) -> Dict[str, str]:
        """
        获取所有已配置的用户权限（合并普通权限和管理员）
        """
        permissions = {}
        try:
            # 从 Redis 获取基础权限
            all_perms = await redis_manager.redis.hgetall(self._REDIS_KEY)
            # 由于Redis连接已设置decode_responses=True，所以直接使用字符串
            permissions = {k: v for k, v in all_perms.items()}
        except Exception as e:
            logger.error(f"从 Redis 获取所有权限失败: {e}")

        # 获取 Redis 中的管理员列表并添加到权限字典中
        try:
            admins = await redis_manager.redis.smembers(self._REDIS_ADMINS_KEY)
            for admin_id in admins:
                permissions[str(admin_id)] = Permission.ADMIN.value
        except Exception as e:
            logger.error(f"获取管理员列表以合并权限时失败: {e}")
            
        return permissions

    async def is_admin(self, user_id: int, platform: str | None = None) -> bool:
        """
        检查用户是否为管理员
        """
        try:
            return await redis_manager.redis.sismember(
                self._REDIS_ADMINS_KEY, self.permission_key(user_id, platform)
            )
        except Exception as e:
            logger.error(f"从 Redis 检查管理员权限失败: {e}")
            return False

    async def add_admin(self, user_id: int, platform: str | None = None) -> bool:
        """
        添加管理员，首先更新文件，然后同步到 Redis 缓存
        """
        key = self.permission_key(user_id, platform)
        try:
            def _mutate(users: Dict[str, str]):
                if users.get(key) == Permission.ADMIN.value:
                    return False, False
                users[key] = Permission.ADMIN.value
                return True, True

            changed = await self._update_users(_mutate)
            if not changed:
                return False  # 用户已经是管理员
            logger.info(f"已添加新管理员 {key}，并同步到 Redis")
            return True
        except Exception as e:
            logger.error(f"添加管理员 {key} 失败: {e}")
            return False

    async def remove_admin(self, user_id: int, platform: str | None = None) -> bool:
        """
        从管理员列表中移除用户，首先更新文件，然后同步到 Redis 缓存
        """
        key = self.permission_key(user_id, platform)
        try:
            def _mutate(users: Dict[str, str]):
                if users.get(key) != Permission.ADMIN.value:
                    return False, False
                # 将管理员降级为普通用户
                users[key] = Permission.USER.value
                return True, True

            changed = await self._update_users(_mutate)
            if not changed:
                return False  # 用户不是管理员
            logger.info(f"已从管理员列表中移除用户 {key}，并同步到 Redis")
            return True
        except Exception as e:
            logger.error(f"移除管理员 {key} 失败: {e}")
            return False

    async def get_all_admins(self) -> Set[int]:
        """
        从 Redis 获取所有管理员的集合（仅包含 QQ 裸数字 ID，跨平台键不在此列）
        """
        try:
            admins = await redis_manager.redis.smembers(self._REDIS_ADMINS_KEY)
            result: Set[int] = set()
            for admin_id in admins:
                admin_id_str = str(admin_id)
                if admin_id_str.isascii() and admin_id_str.isdigit():
                    result.add(int(admin_id_str))
            return result
        except Exception as e:
            logger.error(f"从 Redis 获取所有管理员失败: {e}")
            return set()

    async def clear_all(self) -> None:
        """
        清空所有权限设置，首先更新文件，然后同步到 Redis 缓存
        """
        try:
            def _mutate(users: Dict[str, str]):
                users.clear()
                return True, None

            await self._update_users(_mutate)
            logger.info("已清空所有权限设置，并同步到 Redis")
        except Exception as e:
            logger.error(f"清空权限数据失败: {e}")


def require_admin(func):
    """
    一个装饰器，用于限制命令只能由管理员执行。
    """
    from functools import wraps
    from neobot.models.events.message import MessageEvent

    @wraps(func)
    async def wrapper(event: MessageEvent, *args, **kwargs):
        from neobot.core.managers import permission_manager
        pm = permission_manager
        if not await pm.is_admin(event.user_id):
            await event.reply("此命令仅限管理员使用")
            return
        return await func(event, *args, **kwargs)
    return wrapper


permission_manager = PermissionManager()
