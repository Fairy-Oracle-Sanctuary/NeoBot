# 外部独立插件包（插件系统解耦）

插件不再必须写死在 `src/neobot/plugins/` 中：框架现在支持从外部目录发现、校验并加载**独立打包**的插件，同时支持运行期安装、更新、卸载、启用、禁用与失败回滚。

内置插件仍保留在 `src/neobot/plugins/` 作为随框架发布的兼容插件；第三方/自建插件以独立目录或 zip 包形式放在外部插件目录中，二者可以并存，共同受 `neobot.plugin_api` 契约约束。

## 1. 目录结构

默认外部插件目录为项目根目录下的 `plugins/`（相对进程工作目录解析），可通过 `config.toml` 覆盖：

```toml
[plugins]
dirs = ["plugins"]        # 可配置多个目录；不存在会自动跳过
state_file = ""           # 留空使用 src/neobot/core/data/plugins_state.json
```

也支持环境变量：`NEOBOT_PLUGIN_DIRS`（逗号分隔）、`NEOBOT_PLUGINS_STATE_FILE`。

每个插件是外部目录下的一个独立子目录：

```
plugins/
  hello_world/
    manifest.json
    plugin.py            # manifest.entry 指定入口
    helper.py            # 可选：支持相对 import
```

### manifest.json

```json
{
  "name": "hello_world",
  "version": "1.0.0",
  "api_version": "1",
  "entry": "plugin.py",
  "description": "一个示例外部插件",
  "usage": "/hello - 打招呼",
  "author": "your-name",
  "license": "MIT",
  "dependencies": [],
  "python_dependencies": [],
  "trust": "low",
  "permissions": [],
  "isolation": "inprocess",
  "limits": {
    "timeout_seconds": 10.0,
    "memory_mb": 512,
    "cpu_seconds": 30,
    "open_files": 128
  }
}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `name` | 是 | 1-64 位字母/数字/下划线/连字符，字母开头；与模块名 `neobot.plugins.<name>` 对应 |
| `version` | 否 | semver（默认 `0.1.0`），独立版本化 |
| `api_version` | 否 | 插件 API 契约版本，当前仅支持 `"1"` |
| `entry` | 是 | 包内 `.py` 入口相对路径，禁止绝对路径/`..`/符号链接 |
| `description` / `usage` / `author` / `license` | 否 | 展示与元信息 |
| `dependencies` | 否 | 依赖的其他插件名（必须已加载/启用；按依赖拓扑加载） |
| `python_dependencies` | 否 | Python 发行包名列表（安装/加载前用 `importlib.metadata` 检查，缺失即拒绝并提示） |
| `trust` | 否 | 期望信任级别：`low`（默认）/`high`；低信任默认降权，`high` 才可启用申请的能力（见第 7 节） |
| `permissions` | 否 | 申请的能力清单：`network`、`redis`、`database`、`filesystem_read`、`filesystem_write`、`subprocess`、`native`、`plugin_manage`、`secrets`；支持 `"*"` 表示全部 |
| `isolation` | 否 | 期望隔离模式：`inprocess`（默认，能力守卫）/`process`（独立子进程）；全局 `default_isolation = "process"` 时强制进程隔离 |
| `limits` | 否 | 进程隔离资源限制：`timeout_seconds`、`start_timeout_seconds`、`memory_mb`、`cpu_seconds`、`open_files`（覆盖全局默认） |

## 2. 入口插件写法

入口模块与其他插件一致，只能从 `neobot.plugin_api` 导入（外部插件强制递归扫描整个包目录的契约边界，任何文件 import `neobot.core.*` / `neobot.adapters.*` 都会被拒绝加载）：

```python
from neobot.plugin_api import (
    MessageEvent,
    define_plugin,
    on_shutdown,
    on_startup,
    platform_command,
)

plugin_manifest = define_plugin(
    name="hello_world",
    description="一个示例外部插件",
    usage="/hello - 打招呼",
    version="1.0.0",
    author="your-name",
)

@platform_command(["qq", "discord"], "hello")
async def handle_hello(event: MessageEvent, args: list[str]):
    await event.reply("你好！")

@on_startup
async def start():
    ...

@on_shutdown
async def stop():
    ...
```

完整模板见 `examples/plugin_template/`。

外部插件的独立配置写入 `plugins_config/<插件名>.toml`（目录可由 `[plugins] config_dir` / `NEOBOT_PLUGIN_CONFIG_DIR` 覆盖），插件代码通过 `neobot.plugin_api.plugin_config` 读取默认值与覆盖项：

```python
from neobot.plugin_api import plugin_config

cfg = plugin_config.get("hello_world", defaults={"greeting": "你好！"})
```

完整说明见 [配置指南](configuration.md) 第 3 节。

## 3. 运行期管理（热插拔）

### 3.1 管理员指令

要求 `Permission.ADMIN`：

```
/plugin list                      查看外部插件及加载/禁用状态
/plugin info <name>               查看插件详细信息
/plugin install <目录或zip>        安装并热加载
/plugin update <name> <目录或zip>  更新（新版本加载失败自动回滚并恢复旧版本）
/plugin uninstall <name>          卸载（停止运行并删除目录）
/plugin enable <name>             启用并持久化
/plugin disable <name>            禁用并持久化
/plugin reload <name>             热重载（也支持内置插件）
/plugin trust <name> <low|high|default>  设置/清除信任级别覆盖（热重载生效）
/plugin sync                      重新同步外部插件目录
```

### 3.2 Python / 插件 API

`neobot.plugin_api.plugin_manager` 提供以下异步方法：

```python
await plugin_manager.install_plugin_package(source, digests=...)
await plugin_manager.update_plugin_package(name, source, digests=...)
await plugin_manager.uninstall_plugin_package(name)
await plugin_manager.enable_plugin_package(name)
await plugin_manager.disable_plugin_package(name)
await plugin_manager.sync_external_plugins()
plugin_manager.list_external_plugins()
```

热插拔行为：

- 安装/启用成功后若框架已执行过启动钩子，会立即调用该插件的 `on_startup`；
- 禁用/卸载/更新前会先调用 `on_shutdown`（插件应在关闭钩子中取消后台任务）；
- 卸载/禁用会清理命令、消息/通知/请求处理器、生命周期钩子、`sys.modules` 与 `loaded_plugins` 状态；
- 更新采用 `staging → 备份旧目录 → 替换 → 加载` 流程，新包校验/导入/契约检查失败时自动恢复旧目录、重新加载旧版本并重启旧钩子；
- 禁用状态持久化在 `plugins_state.json`，重启后自动跳过被禁用插件。

## 4. 离线 CLI

```bash
python scripts/plugin_manager.py list
python scripts/plugin_manager.py info hello_world
python scripts/plugin_manager.py install ./dist/hello_world
python scripts/plugin_manager.py install ./hello_world.zip --index index.json
python scripts/plugin_manager.py update hello_world ./dist/hello_world_v2
python scripts/plugin_manager.py verify hello_world --index index.json
python scripts/plugin_manager.py disable hello_world
python scripts/plugin_manager.py enable hello_world
python scripts/plugin_manager.py trust hello_world high
python scripts/plugin_manager.py uninstall hello_world
```

- `--dir <path>` 可覆盖外部插件目录（可重复）；
- `--state-file <path>` 可覆盖状态文件；
- 运行中的机器人通过 watchdog 监听外部插件目录与内置插件目录，新增/修改文件会自动加载或重载；`enable/disable` 状态变更可用 `/plugin enable|disable` 或 `/plugin sync` 立即生效。

## 5. 安全与完整性

- **契约边界**：外部插件安装/加载前递归扫描包目录内所有 `.py`，只允许 `neobot.plugin_api`（及 `neobot.models`、同级插件）导入；
- **包校验**：`manifest.json` 严格校验字段；`entry` 必须是包内相对路径；
- **安全解包**：目录/zip 均拒绝符号链接、路径穿越、绝对路径、加密 zip、超限文件数/体积；
- **SHA256**：传入 `digests` / `--index index.json` 时逐文件严格校验，支持 `<name>/<path>` 前缀索引片段，缺失/多出/篡改均拒绝；
- **冲突保护**：拒绝与内置插件或已安装外部插件重名；卸载、更新、安装失败自动回滚文件与运行时状态；
- **依赖检查**：`dependencies` 需对应已启用插件；`python_dependencies` 缺失时明确报错。

## 6. 与内置插件的关系

- 内置插件目录 `src/neobot/plugins/` 继续按原机制加载；
- 外部插件以同样的 `neobot.plugins.<name>` 命名空间加载，默认内置插件优先，重名外部插件会被拒绝；
- 后续版本可逐步将内置插件迁移到独立仓库/外部包，框架加载逻辑已兼容两种来源。

## 7. 插件隔离、信任分级与权限控制

外部插件默认被视为**低信任**：只能读取自身插件包目录并读写专属数据目录，不能写其他文件、访问网络、启动子进程、连接数据库或使用 Redis 等核心服务。高信任插件可在 `manifest.json` 中申请权限，经管理员确认后生效。

### 7.1 能力清单

| 能力 | 说明 |
|---|---|
| `network` | 发起网络连接 / DNS 解析（socket、HTTP 客户端等） |
| `redis` | 通过 `neobot.plugin_api.redis_manager` 访问 Redis |
| `database` | 使用 `sqlite3` / `aiomysql` / `pymysql` 等数据库驱动 |
| `filesystem_read` | 读取插件包目录与专属数据目录之外的文件（如 `config.toml` 需额外受 `secrets` 限制） |
| `filesystem_write` | 写入专属数据目录之外的文件 |
| `subprocess` | 启动子进程 / 执行外部命令 |
| `native` | 加载 `ctypes` / `cffi` 原生扩展 |
| `plugin_manage` | 调用 `plugin_manager` / `permission_manager` 修改插件与权限 |
| `secrets` | 读取 `global_config` 中的令牌、密码等敏感字段 |

低信任插件即使声明了 `permissions` 也不会获得任何能力；专属数据目录为 `src/neobot/core/data/plugin_data/<name>/`（或状态文件同级的 `plugin_data/<name>/`），插件可通过环境变量 `NEOBOT_PLUGIN_DATA_DIR` 获取。

### 7.2 生效规则

- **信任级别**：`trust` 默认 `low`；`high` 才会授予 manifest 中申请的能力；
- **管理员覆盖**：`/plugin trust <name> low|high|default` 或 `scripts/plugin_manager.py trust <name> low|high|default` 持久化在 `plugins_state.json`；`default` 清除覆盖恢复 manifest 声明；
- **显式审批**：`[plugins] require_trust_approval = true` 时，manifest 的 `trust = "high"` 仅视为申请，审批前按低信任运行；
- **隔离模式**：`isolation` 可为 `inprocess`（默认）或 `process`；全局 `[plugins] default_isolation = "process"` 会强制所有外部插件在独立进程运行（优先级高于 manifest 的 `inprocess`）；
- **进程限制**：`[plugins] process_*` / manifest `limits` 控制超时、启动超时、内存（`RLIMIT_AS`）、CPU 时间、打开文件数。

### 7.3 进程内隔离（inprocess）

- 外部插件的模块顶层导入、命令/消息处理器、生命周期钩子均在隔离作用域（`plugin_scope`）内执行；
- 全局 Python 审计钩子拦截受保护操作：写文件、读取外部路径、网络、子进程、SQLite、原生扩展，以及运行期导入 `neobot.core.*` / `neobot.adapters.*`；
- `plugin_api` 导出的 `redis_manager` / `plugin_manager` / `permission_manager` / `download_to_local` 与 `global_config` 为能力守卫代理：内置插件不受影响；外部插件缺少能力时抛出 `PluginCapabilityError`，并记录拒绝次数；
- 同步处理器会通过线程池复制上下文，隔离策略在线程中同样生效；
- **注意**：进程内审计钩子属于纵深防御，无法抵御任意恶意代码的所有绕过手段；对不信任的第三方插件请使用 `isolation = "process"` 或 `default_isolation = "process"`。

### 7.4 进程级隔离（process）

- 每个插件运行在独立子进程中，由 `src/neobot/core/isolation/worker.py` 加载；
- 子进程只保留最小环境变量（`PATH`、语言、`NEOBOT_PLUGIN_*` 等），**不继承主进程的配置、数据库密码、API Token 等环境变量**；以 `python -I -B` 启动，工作目录为插件包目录；
- 处理器在子进程内通过轻量 `neobot.plugin_api` shim 运行，支持模块级装饰器（`platform_command` / `command` / `on_message` / `platform_message` / `on_notice` / `on_request` / `on_startup` / `on_shutdown`）、`Plugin` / `SimplePlugin` 类风格插件、`MessageSegment` 与 `event.reply` / `bot.send` / `send_group_msg` / `send_private_msg`；
- 回复/发送动作通过 JSON 行协议回传父进程，由真实 Bot/事件发送；核心服务（`redis_manager`、`global_config` 等）在子进程内不可用，直接访问会报 `PluginIsolationError`；
- 子进程同样受能力策略约束（审计钩子与能力集合随初始配置下发），并受 CPU/内存/文件句柄限制；
- 处理器执行超时会终止该插件进程并记录错误，不会阻塞或拖垮主进程；插件意外退出（崩溃）也只影响自身，管理指令可重新加载/启用；
- 禁用、卸载、更新、回滚会自动发送关闭钩子并终止子进程（含进程组清理），不会残留孤儿进程；
- **安全边界说明**：独立进程默认仍与主进程使用同一系统用户，未启用 Linux namespace / 容器级隔离时，文件系统与网络限制由子进程内的 Python 审计守卫执行，属于纵深防御而非针对恶意代码的强隔离；对完全不信任的插件应配合容器/独立低权限用户运行。

### 7.5 进程隔离模式的能力边界

- 进程隔离下插件不能直接使用主进程的 Redis/MySQL 连接、图片渲染、本地文件服务和跨平台消息总线；需要这些能力的插件应保持 `inprocess` 并仅申请最小权限，或等待后续容器/RPC 服务扩展；
- `manifest.dependencies` 仅保证加载顺序，不提供跨进程 Python 模块导入；
- 容器级隔离（复用 `sandbox.Dockerfile`）作为后续增强方向，接口层已按可替换宿主设计（`ProcessPluginHost` 协议不变）。

## 8. 兼容性校验、CI 与模板脚手架

### 8.1 兼容性校验

使用 `scripts/validate_plugins.py` 可一次性校验内置插件与外部插件目录：

```bash
python scripts/validate_plugins.py                 # 内置插件 + examples 模板 + 默认外部插件目录
python scripts/validate_plugins.py --dir plugins -v
python scripts/validate_plugins.py --json
```

校验内容：

- **内置插件**：静态解析 `plugin_manifest = define_plugin(...)`，校验 `name` / `version` 格式与 `api_version` 是否与当前 `API_VERSION` 一致，并扫描是否 import `neobot.core.*` / `neobot.adapters.*`；未声明清单的低调/工具模块默认仅告警（`--require-builtin-manifest` 可改为错误）。
- **外部插件包**：校验 `manifest.json` 结构、接口版本、入口文件、插件依赖是否存在、Python 依赖是否满足、整包递归契约边界，以及插件名与内置插件冲突。
- 校验脚本只做静态分析与清单解析，不会导入或执行插件代码，可安全用于 CI 与离线环境；存在错误时退出码为 1。

自动化测试 `tests/test_plugin_api_compat.py` 会固化 `neobot.plugin_api` 的公开符号与关键函数签名，并在框架升级时自动验证所有内置插件、示例模板与外部插件目录；破坏兼容性的改动应在测试中显式更新并提升 `API_VERSION`。

### 8.2 从模板创建插件

模板目录 `examples/plugin_template/` 包含：

```
manifest.json          # 插件清单
plugin.py              # 入口文件（仅从 neobot.plugin_api 导入）
README.md              # 使用说明
tests/test_plugin.py   # 最小 pytest：清单一致性、契约边界、指令处理
```

可直接复制目录，或用脚手架生成并自动替换插件名/指令/描述/作者：

```bash
python scripts/new_plugin.py my_plugin --dest plugins --command hello \
  --description "我的插件" --author your-name

# 生成后可运行模板自带测试与校验
python -m pytest -q plugins/my_plugin/tests
python scripts/validate_plugins.py --dir plugins
```

生成器默认生成 `isolation = "process"`、`trust = "low"` 的声明，可按需修改 `manifest.json`。

### 8.3 CI 门禁

`.github/workflows/ci.yml` 在原有密钥扫描与依赖漏洞扫描之外，包含：

| Job | 内容 |
|---|---|
| `lint` | 全仓 `ruff check .` |
| `test` | 安装 `requirements.txt` 后执行 `python -m pytest --tb=short -q` |
| `plugins` | 执行 `scripts/validate_plugins.py --verbose` 校验 manifest/契约，并运行 `examples/plugin_template/tests` |
