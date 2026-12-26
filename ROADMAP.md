# 未来计划 (Roadmap)

> 本文档记录 Calglau BOT (NEO Bot Framework) 的未来发展方向与规划。
> 状态标记：[已完成] / [进行中] / [规划中] / [构想中]
> 欢迎参与讨论：在 GitHub Issues 提出建议，或直接提交 PR。

---

## 一、插件系统解耦

**现状**：内置插件仍随框架发布在 `src/neobot/plugins/`；框架现已支持从外部目录发现/校验/加载独立插件包（`manifest.json` + 入口），并提供运行期安装、更新、卸载、启用、禁用、回滚、热重载与信任/隔离治理能力（见 `docs/plugin-packages.md`）。现有内置插件可逐步迁移到独立包，也可继续以兼容内置插件方式运行。

**目标**：插件与框架核心彻底解耦，让"写插件"和"改框架"互不干扰。

### 1.1 插件 API 契约化 [已完成]

- ✅ 已建立 `neobot.plugin_api` 契约命名空间(plugin-api-v1):注册装饰器 / 事件模型 / Bot / 权限 / 服务 / 清单统一从该命名空间导入,契约版本见 `plugin_api.API_VERSION`
- ✅ 清单标准化:`define_plugin()` 声明插件名 / 描述 / 用法 / 版本 / 作者 / 契约版本,替代旧 `__plugin_meta__` 字典(旧字典仍兼容)
- ✅ import 边界检查:插件加载时 AST 扫描源码,新式契约插件直接 import `neobot.core.*` / `neobot.adapters.*` 会**拒绝加载**;旧式插件聚合警告,迁移期兼容
- ✅ 契约文档 `docs/plugin-api.md` + 插件开发指南全部按契约写法更新;`echo.py` 已迁移为示范实现
- ✅ 存量插件全部迁移到契约写法:27 个插件入口全部通过契约边界检查(无 core/adapters 导入),20 个入口声明 `plugin_manifest`,7 个刻意低调入口(不进 /help)按设计保留;MCC 适配能力经 `plugin_api.mcc` 契约化导出
- ⏳ 框架升级时保证 v1 向后兼容,不兼容变更提升契约大版本并提供迁移工具

### 1.2 插件独立打包 [已完成]
- ✅ 框架支持从外部插件目录发现并加载独立插件包（`plugins/<name>/manifest.json` + 入口文件），内置插件仍兼容随框架发布
- ✅ 插件包清单规范：插件名、版本、作者、契约版本、许可、依赖（插件依赖 / Python 依赖）、入口；可独立版本化
- ✅ 外部插件强制递归契约边界检查；支持目录 / zip 安装、SHA256 逐文件校验、安全解包（拒绝路径穿越/符号链接/超限）
- ✅ 外部插件目录可通过 `[plugins] dirs` / `NEOBOT_PLUGIN_DIRS` 配置多个来源；默认 `plugins/` 已加入 `.gitignore` 与 Compose 卷

### 1.3 热插拔能力 [已完成]
- ✅ 运行期安装 / 卸载 / 更新 / 启用 / 禁用 / 同步（管理指令 `/plugin ...` + Python API + 离线 CLI `scripts/plugin_manager.py`）
- ✅ 卸载/禁用自动注销命令、事件处理器、生命周期钩子、`sys.modules` 与加载状态，无残留
- ✅ 更新采用 staging + 旧目录备份，新版本校验/导入失败自动回滚到上一版本并恢复旧运行时
- ✅ 禁用状态持久化到 `plugins_state.json`；热重载监听覆盖内置插件目录与外部插件目录

### 1.4 插件隔离 [已完成]

- ✅ manifest 信任分级与能力声明：`trust`（`low` 默认 / `high`）、`permissions`（`network` / `redis` / `database` / `filesystem_read` / `filesystem_write` / `subprocess` / `native` / `plugin_manage` / `secrets`）、`isolation`（`inprocess` / `process`）；低信任插件默认无危险能力，只可读自身包目录并读写专属数据目录
- ✅ 进程内隔离守卫：外部插件处理器/生命周期钩子/模块顶层执行包裹在隔离作用域，Python 审计钩子拦截文件、网络、子进程、数据库、原生扩展与内部模块导入；`plugin_api` 核心服务与全局配置通过能力代理限制访问
- ✅ 进程级隔离：worker 在独立子进程运行插件，使用最小化环境变量（不继承密钥/配置）与 JSON 行协议；限制 CPU/内存/句柄/执行超时，崩溃或超时仅影响插件自身进程；支持回复动作回传，卸载/禁用/更新/回滚自动终止进程
- ✅ 信任治理：`trust="high"` 需 manifest 声明或管理员通过 `/plugin trust <name> <low|high|default>` 提权/降权（状态持久化，热重载生效）；支持 `[plugins] require_trust_approval` 要求显式审批、`default_isolation = "process"` 强制执行进程隔离
- ✅ 文档：`docs/plugin-packages.md` 第 7 节；示例模板 `examples/plugin_template/` 已带隔离字段

---

## 二、自制包管理器

**现状**：插件只能手动拷贝进 `plugins/` 目录，无版本概念，无依赖管理，更新靠人肉替换。

**目标**：像 pip / npm 一样管理插件，一条命令完成安装、更新、卸载。

### 2.1 插件包格式规范 [已完成]

- ✅ 插件以独立目录 + `manifest.json` 组织（插件名 / 描述 / 用法 / 版本 / 作者 / 契约版本 / 许可 / 依赖 / 入口 / 文件清单）
- ✅ 索引文件（`index.json`）为 `{path: sha256}` 映射,支持完整性校验
- ✅ 新插件模板: `NeoBot-Plugins/template/plugin_name/` 复制即用

### 2.2 插件仓库 (Registry) [已完成]

- ✅ 官方插件索引仓库: [Fairy-Oracle-Sanctuary/NeoBot-Plugins](https://github.com/Fairy-Oracle-Sanctuary/NeoBot-Plugins)
- ✅ 插件发布流程: 作者提交 -> CI 自动检查（manifest 校验 / 契约边界 AST 扫描 / ruff / pytest）-> 通过后自动收录进 `index.json`
- ⏳ 私有源: 安装器 CLI 已支持 `--registry` 自定义索引 URL,私有源部署留作后续

### 2.3 安装器 CLI [已完成]

- ✅ 独立 CLI 工具: [neobot-plugins-cli](https://github.com/Fairy-Oracle-Sanctuary/neobot-plugins-cli)（已发布 PyPI,`pip install neobot-plugins-cli`）
- ✅ 命令: `neobot-plugin install|uninstall|update|list|search|info`
- ✅ 依赖声明在 manifest 中,安装时提示缺失依赖;`--yes` 跳过确认

### 2.4 安全与校验 [已完成]

- ✅ 安装时逐文件校验 SHA256 与索引一致,防篡改
- ✅ 安装前展示插件元信息（描述 / 作者 / 许可 / 依赖 / 文件数）并交互确认
- ⏳ 权限清单声明（manifest 声明文件写 / 网络 / 命令执行能力并醒目提示）留作后续增强

---

## 三、可维护性提升

**现状**：核心与插件同仓，已按「核心 / 适配器 / 插件」三层组织，较大的插件（`web_parser`、`discord_cross`、`twitter_parser`、`daily_news`、`ehentai_parser`）已拆分为包结构；插件公共能力沉淀到 `plugin_support/`，文档统一在 `docs/`。

**目标**：让新开发者一天内能看懂结构、三十分钟能写出第一个插件。

### 3.1 代码分层重构 [已完成]

- ✅ 三层边界固化：`core/` 不依赖 `adapters/`、`plugins/`；`adapters/` 可依赖 `core/` 但不依赖 `plugins/`；插件仅使用 `plugin_api` / `models` / `plugin_support`；由 `tests/test_core_plugin_boundary.py` 与 `tests/test_layering.py` 自动校验
- ✅ 大型单文件插件包化：`twitter_parser/`（constants/state/api/formatting/watermark）、`daily_news/`（models/config/feed/digest/state/delivery/scheduler）、`ehentai_parser/`（constants/config/api/pdf/state）完成拆分；入口 `__init__.py` 仅保留清单/注册/兼容导出；新增单文件插件 ~600 行上限约束
- ✅ 消灭重复逻辑：新增插件公共库 `src/neobot/plugin_support/`（`ffmpeg` 可用性探测、VAAPI 检测、`run_ffmpeg` 线程池执行与进程级共享并发限制）；B站/抖音/Twitter 三个解析器统一复用，不再各自探测与直调 `subprocess.run`
- ✅ 文档同步：`docs/project-structure.md`、`docs/development-standards.md` 更新分层规则与包结构约定
- ⏳ 后续新增大插件继续沿用包结构模板；HTTP / 数据库等公共能力按需继续沉淀到 `plugin_support/` 或 `core/services/`

### 3.2 测试与 CI 补强 [已完成]

- ✅ 插件 API 兼容性校验：新增 `src/neobot/core/managers/plugin_compat.py` 与 `scripts/validate_plugins.py`，静态校验内置插件清单/接口版本/契约边界，以及外部插件 manifest、接口版本、插件依赖、Python 依赖与整包契约边界
- ✅ 兼容性测试套件：新增 `tests/test_plugin_api_compat.py`，固化 `plugin_api` 公开面与关键签名，框架升级时自动校验全部内置插件、示例模板与外部插件目录
- ✅ CI 门禁（`.github/workflows/ci.yml`）：新增全仓 `ruff check .`、单元测试 `pytest`、插件 manifest/契约校验（含 `examples/plugin_template` 最小测试）；同时修复全仓存量 ruff 问题
- ✅ 插件模板与脚手架：`examples/plugin_template/` 自带 README 与最小 pytest 测试；`scripts/new_plugin.py` 支持从模板生成新插件（manifest / 入口 / README / 测试）
- ⏳ 后续：增加覆盖率门槛与第三方插件模板仓库的独立维护

### 3.3 文档体系整合 [已完成]

- ✅ `docs/` 作为唯一文档根：`src/neobot/docs/` 全部迁入根 `docs/`（快速开始 / 项目结构 / 部署 / 开发规范 / 核心概念 / API / 插件开发），旧目录已删
- ✅ 散落文档归档：`DOCS.md`（抖音 API）→ `docs/integrations/douyin-api.md`，`neobot-integration.md`（MCC 对接）→ `docs/integrations/mcc.md`
- ✅ 全库引用更新（README / ROADMAP / 文档内部链接），断链复检全部有效
- ⏳ 插件开发教程继续深化；每个公开 API 的示例代码在 `api-usage-examples.md` 基础上持续扩展

### 3.4 配置治理 [已完成]

- ✅ `config.toml` 分节治理：核心 / 平台 / 基础设施 / 功能插件四组配置节（`CONFIG_SECTION_GROUPS`），可选 `config.d/*.toml` 按文件名排序深度合并覆盖，优先级 `config.toml < config.d < 环境变量`
- ✅ 插件独立配置：`plugins_config/<插件名>.toml`（`[plugins] config_dir` / `NEOBOT_PLUGIN_CONFIG_DIR`），`plugin_config.get(name, defaults=..., model=...)` 合并默认值并支持 Pydantic 校验；隔离作用域仅允许读取自身配置，进程隔离 worker 同样支持
- ✅ 配置热重载：`Config.reload()` 原子校验切换，watchdog 监听 `config.toml`、`config.d` 与插件配置目录；日志级别即时生效，连接/端口类变更列出需重启字段，校验失败保留旧配置；插件配置按 mtime 自动刷新
- ✅ 校验错误人性化：`config_validation.py` 输出字段路径、说明、原因、当前值（敏感字段脱敏）、合法取值与示例；未知配置节/字段给出拼写建议；日志 fallback 默认级别统一为 INFO
- ✅ 安全默认值：`local_file_server` 默认关闭且仅监听 `127.0.0.1`，`reverse_ws` 默认监听 `127.0.0.1`
- ✅ 文档：新增 `docs/configuration.md`，同步更新 README/docs 索引与插件开发文档
- ⏳ 后续：配置项级 JSON Schema 导出与 Web 配置面板

---

## 四、平台与生态

### 4.1 平台适配器扩展 [进行中]

- ✅ 适配器接口标准化：新增 `PlatformAdapter` / `AdapterCapabilities` / `OutboundTarget` / `AdapterBot` / `AdapterRegistry`（`core/messaging/adapter.py`、`registry.py`、`conversion.py`），统一生命周期、入站 `dispatch_incoming`、出站 `send_segments`、能力降级与 `adapter_registry.send`
- ✅ 插件无改动跨平台：`@platform_command("*")` / `@platform_message("*")` 通配符适用于所有平台（含未来新增适配器）；31 个跨平台插件已由 `["qq","discord"]` 迁移为 `"*"`；旧式 `@command` 与新平台兼容兜底；旧 `platform_commands["qq"]` 视图自动合并通配符
- ✅ 现有适配器接入：`OneBotAdapter`（QQ）、`DiscordAdapter`、`CLIAdapter` 均实现标准接口并注册；`DiscordAdapter`/`CLIAdapter` 入站改走标准 `dispatch_incoming`；新增平台只需实现适配层（见 `docs/adapter-architecture.md`）
- ✅ 测试：`tests/test_adapter_standardization.py` 覆盖注册表、能力降级、通配符命令/消息处理器在新平台免改动运行、旧 @command 跨平台、OneBot/CLI/Discord 接入
- ✅ 已新增 `TelegramAdapter`（`src/neobot/adapters/telegram_adapter.py`）：基于 `httpx` + Bot API 长轮询实现 `PlatformAdapter` 标准契约，通过 `[telegram] enabled = true`（或 `TELEGRAM_ENABLED=true`）配合 Token（`[telegram] token` 或 `TELEGRAM_TOKEN`）启用，跨平台通配符插件零改动运行
- ⏳ 按需继续新增其它平台适配器（微信等）

### 4.2 插件生态共建 [构想中]

- 插件市场页（`web_static/` 现有静态站点扩展）：浏览、搜索、一键安装指引
- 优质插件收录进官方索引，标注维护状态与兼容框架版本
- 插件作者贡献指南与最佳实践文档

---

## 五、性能与稳定性

- 持续跟进 Python 3.14 JIT 与 mypyc AOT 编译路径的优化（已有基础，继续打磨）
- 插件加载耗时纳入启动日志，慢插件给出警告
- 插件崩溃自动隔离：单个插件异常不影响核心与其它插件（异常捕获与恢复机制补强）

---

## 优先级总览

| 项目 | 状态 | 优先级 | 依赖 |
|---|---|---|---|
| 插件 API 契约化 | 已完成 | 高 | 无，可立即启动 |
| 插件独立打包 / manifest | 已完成 | 高 | 契约化先行 |
| 包管理器 CLI + Registry | 已完成 | 高 | manifest 规范 |
| 热插拔与回滚 | 已完成 | 中 | 独立打包 |
| 插件隔离沙箱 | 已完成 | 中 | 热插拔稳定后 |
| 测试 / CI 补强 | 已完成 | 中 | 无 |
| 配置治理 | 已完成 | 中 | 无 |
| 平台适配器接口标准化 | 已完成 | 中 | 无 |
| 文档整合 | 已完成 | 中 | 无 |
| 插件市场页 | 构想中 | 低 | Registry 上线后 |

---

*本 Roadmap 随项目演进持续更新，具体实现细节以对应 Issue / PR 为准。*
