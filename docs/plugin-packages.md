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
  "python_dependencies": []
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
