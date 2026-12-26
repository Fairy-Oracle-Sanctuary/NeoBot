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

**现状**：核心与插件同仓，部分插件单文件体量较大（如 `web_parser`、MCC 系列），文档分散在 `docs/` 与 `docs/` 两处。

**目标**：让新开发者一天内能看懂结构、三十分钟能写出第一个插件。

### 3.1 代码分层重构 [进行中]

- 持续推进"核心 / 适配器 / 插件"三层分离，核心目录 `core/` 保持"非请勿动"的稳定边界
- 拆分过大的单文件插件为包结构（参考 `web_parser/`、`discord_cross/` 的目录化改造）
- 消灭重复逻辑：公共能力（图片、HTTP、数据库访问）收敛到 `core/services/` 或插件公共库

### 3.2 测试与 CI 补强 [规划中]

- 为插件 API 契约建立兼容性测试套件，框架升级时自动验证所有已安装插件
- CI（现有 `docker.yml` 之外）增加：单元测试、ruff 静态检查、manifest 校验
- 建立插件示例仓库 / 模板仓库，新插件从模板生成，自带最小测试

### 3.3 文档体系整合 [已完成]

- ✅ `docs/` 作为唯一文档根：`src/neobot/docs/` 全部迁入根 `docs/`（快速开始 / 项目结构 / 部署 / 开发规范 / 核心概念 / API / 插件开发），旧目录已删
- ✅ 散落文档归档：`DOCS.md`（抖音 API）→ `docs/integrations/douyin-api.md`，`neobot-integration.md`（MCC 对接）→ `docs/integrations/mcc.md`
- ✅ 全库引用更新（README / ROADMAP / 文档内部链接），断链复检全部有效
- ⏳ 插件开发教程继续深化；每个公开 API 的示例代码在 `api-usage-examples.md` 基础上持续扩展

### 3.4 配置治理 [规划中]

- `config.toml` 分节治理：核心 / 平台 / 插件配置分离，插件配置支持独立文件与默认值
- 配置变更热加载（watchdog 已具备监听能力，扩展到配置热生效）
- 配置校验错误信息人性化：指出具体字段、合法取值与示例

---

## 四、平台与生态

### 4.1 平台适配器扩展 [规划中]

- 现有 QQ (OneBot v11) / Discord / CLI / MCC 基础上，按需新增适配器（如 Telegram、微信）
- 适配器接口标准化，新增平台只需实现适配层，插件无需改动即可跨平台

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
| 测试 / CI 补强 | 规划中 | 中 | 无 |
| 文档整合 | 已完成 | 中 | 无 |
| 插件市场页 | 构想中 | 低 | Registry 上线后 |

---

*本 Roadmap 随项目演进持续更新，具体实现细节以对应 Issue / PR 为准。*
