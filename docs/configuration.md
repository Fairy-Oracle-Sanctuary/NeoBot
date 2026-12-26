# 配置指南

NeoBot 的配置由三层组成：

1. **主配置 `config.toml`**：核心 / 平台 / 基础设施 / 功能插件的分节配置；
2. **可选分文件覆盖 `config.d/*.toml`**：把平台或插件配置拆出去，按文件名排序深度合并覆盖主配置；
3. **插件独立配置 `plugins_config/<插件名>.toml`**：单个插件的私有配置，只需写覆盖项，缺省值由插件提供。

配置支持热重载（见第 4 节），校验失败时会给出字段路径、原因、合法取值与示例。

## 1. 配置分节

`config.toml` 的配置节按用途分为四组（定义在 `src/neobot/core/config_loader.py` 的 `CONFIG_SECTION_GROUPS`，测试会保证所有配置节恰好归属一组）：

| 分组 | 配置节 | 说明 |
|---|---|---|
| `core` 核心 | `bot`、`logging`、`threading`、`image_manager`、`link_cache`、`plugins` | 进程基础行为、日志、线程池、渲染、缓存与插件框架 |
| `platform` 平台 | `napcat_ws`、`discord`、`telegram`、`reverse_ws`、`local_file_server`、`cross_platform`、`mcc_adapter` | 各平台接入与消息转发 |
| `service` 基础设施 | `redis`、`mysql`、`docker`、`code_py` | 数据库、容器与代码沙箱 |
| `plugin` 功能插件 | `daily`、`daily_cp`、`daily_news`、`dice`、`poke`、`poll`、`caption`、`saucenao`、`e926`、`music`、`birthday`、`chatty`、`reminder`、`bilibili`、`douyin`、`jinman`、`ehentai`、`divingfish` | 内置功能插件的参数 |

完整模板见根目录 [config.example.toml](../config.example.toml)。首次启动若 `config.toml` 不存在，会从模板生成并设置权限 `0600`。

### 配置文件路径

- 默认读取当前目录的 `config.toml`；
- 可用环境变量 `NEOBOT_CONFIG_FILE` 指定其他路径；
- 配置中所有相对路径（如插件配置目录）默认相对 `config.toml` 所在目录解析。

## 2. 分文件覆盖：`config.d/`

在 `config.toml` 同级创建 `config.d/` 目录，放入任意 `*.toml` 文件，NeoBot 会按文件名排序依次深度合并（后面的文件覆盖前面的）：

```
config.toml
config.d/
  10-platform.toml     # 只写需要覆盖的平台配置节
  20-plugins.toml      # 只写需要覆盖的功能插件配置节
```

合并优先级（后者覆盖前者）：

```
config.toml  <  config.d/*.toml（按文件名排序）  <  环境变量覆盖
```

示例 `config.d/10-platform.toml`：

```toml
[reverse_ws]
port = 3102

[plugins]
default_isolation = "process"
```

`config.d/` 与 `plugins_config/` 可能包含凭据，已加入 `.gitignore` 与 `.dockerignore`。

## 3. 插件独立配置

### 3.1 目录与文件

每个插件有一份独立 TOML 文件：

```
plugins_config/
  my_plugin.toml
```

- 配置目录默认为 `config.toml` 同级的 `plugins_config/`；
- 可在 `[plugins]` 中修改 `config_dir`，或使用环境变量 `NEOBOT_PLUGIN_CONFIG_DIR`；
- 文件名必须是插件名（`<name>.toml`），插件名需满足 `^[a-zA-Z][a-zA-Z0-9_-]{0,63}$`；
- 用户文件只需写覆盖项，未写的键使用插件声明的默认值；
- 文件权限建议 `chmod 600`，权限过宽时启动/读取会记录告警。

### 3.2 插件读取配置

插件通过 `neobot.plugin_api.plugin_config` 读取：

```python
from neobot.plugin_api import plugin_config

# 方式一：dict 默认值
cfg = plugin_config.get("my_plugin", defaults={"greeting": "你好", "limit": 5})
greeting = cfg["greeting"]

# 方式二：Pydantic 模型（推荐，带类型校验与默认值）
from pydantic import BaseModel

class MyConfig(BaseModel):
    greeting: str = "你好"
    limit: int = 5

cfg = plugin_config.get("my_plugin", model=MyConfig)
greeting = cfg.greeting
```

对应 `plugins_config/my_plugin.toml`：

```toml
greeting = "早上好"
```

未写的 `limit` 使用模型默认值 `5`。

### 3.3 隔离边界

- 外部插件在隔离作用域内**只能读取自身插件名的配置**，读取其他插件配置会抛出 `PluginIsolationError`；
- 进程隔离模式（`isolation = "process"`）下，父进程会把当前插件的独立配置原样下发给子进程，`plugin_config` 仍可在子进程处理器中使用；
- 插件配置文件变更后，主进程会清理缓存；后续 `plugin_config.get()` 按文件 mtime 自动读取新内容，无需重启。

## 4. 配置热重载

运行时 watchdog 会监听以下位置：

- `config.toml`；
- `config.d/*.toml`（目录存在时）；
- 插件独立配置目录 `plugins_config/`。

行为说明：

- **有效变更**：重新解析并校验通过后原子替换内存配置，`global_config.xxx` 之后读取到的都是新值；`[logging]` 变更会立即重挂日志 sink（级别与保留天数）；
- **校验失败 / TOML 语法错误**：保留旧配置继续运行，并输出人性化错误信息，修复文件后会再次自动重载；
- **需要重启才能完全生效的配置节**：`napcat_ws`、`redis`、`mysql`、`docker`、`reverse_ws`、`local_file_server`、`discord`、`telegram`、`mcc_adapter`（涉及连接/端口/客户端生命周期）；变更时日志会列出需要重启的字段，其他配置节热生效；
- **插件配置变更**：清理插件配置缓存并记录日志，下次 `plugin_config.get()` 时自动刷新；
- 也支持通过 Python API 主动触发：

```python
from neobot.core.config_loader import global_config

result = global_config.reload()
# result: {changed, changed_sections, restart_required, warnings}
```

## 5. 校验错误与提示

校验失败时（启动加载或热重载），错误信息会包含字段路径、说明、原因、当前值（密码/Token 等敏感字段自动脱敏为 `***`）、合法取值与示例：

```
配置文件 config.toml 校验失败（共 2 项）:
  - 字段 [logging] level
      说明: 日志级别（全局）
      原因: 日志级别只能是: TRACE / DEBUG / INFO / SUCCESS / WARNING / ERROR / CRITICAL
      当前值: 'LOUD'
      合法取值: TRACE / DEBUG / INFO / SUCCESS / WARNING / ERROR / CRITICAL
      示例: level = "INFO"
  - 字段 [redis] port
      说明: Redis 端口
      原因: 必须 <= 65535
      当前值: 99999
      示例: port = 6379
```

如果配置里写了不存在的配置节或字段（例如 `[loggin]`、`[dice] max_dicee`），加载时会输出告警并给出最接近的合法字段建议。

## 6. 常用环境变量

| 环境变量 | 说明 |
|---|---|
| `NEOBOT_CONFIG_FILE` | 主配置文件路径（默认 `config.toml`） |
| `NEOBOT_PLUGIN_DIRS` | 外部插件包目录（逗号分隔） |
| `NEOBOT_PLUGIN_CONFIG_DIR` | 插件独立配置目录（默认 `plugins_config`） |
| `NEOBOT_PLUGINS_STATE_FILE` | 插件状态文件路径 |
| `NEOBOT_PLUGIN_ISOLATION` | 外部插件默认隔离模式（`inprocess` / `process`） |
| `LOG_LEVEL` / `LOG_FILE_LEVEL` / `LOG_CONSOLE_LEVEL` / `LOG_RETENTION_DAYS` | 日志配置覆盖 |
| `REDIS_*` / `MYSQL_*` / `DISCORD_TOKEN` / `NAPCAT_WS_*` 等 | 敏感配置覆盖，优先级高于 `config.toml` 与 `config.d` |
| `TELEGRAM_ENABLED` / `TELEGRAM_TOKEN` / `TELEGRAM_PROXY` | Telegram 适配器开关（`true/false`）、Bot Token 与代理地址覆盖；启用需 `enabled=true` 且配置 Token |

> 环境变量始终在 `config.toml` 与 `config.d/*.toml` 合并之后应用。
