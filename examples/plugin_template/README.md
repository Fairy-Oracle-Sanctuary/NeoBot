# hello_world 插件

一个最小可运行的外部独立插件包模板（`manifest.json` + `plugin.py` + 最小测试）。

## 使用方式

- **直接复制**：把整个目录复制到外部插件目录（默认 `plugins/hello_world/`）；
- **用脚手架生成**（推荐新插件使用）：

```bash
python scripts/new_plugin.py my_plugin --dest plugins
```

生成后会自动替换插件名、指令与清单信息，并附带 `tests/test_plugin.py`。

## 文件说明

| 文件 | 说明 |
|---|---|
| `manifest.json` | 插件清单：名称、版本、接口版本、入口、依赖、信任级别与隔离模式 |
| `plugin.py` | 插件入口，仅从 `neobot.plugin_api` 导入 |
| `tests/test_plugin.py` | 最小测试：清单一致性、契约边界检查、指令处理函数 |

## 插件配置

插件可通过 `neobot.plugin_api.plugin_config` 读取独立配置文件
`plugins_config/<插件名>.toml`（目录可用 `[plugins] config_dir` 覆盖）：

```python
cfg = plugin_config.get("hello_world", defaults={"greeting": "你好！"})
```

用户配置文件只需写覆盖项，未写的键使用 `defaults` / Pydantic 模型的默认值。

## 运行测试

```bash
python -m pytest -q examples/plugin_template/tests
```

## 校验与安装

```bash
python scripts/validate_plugins.py --dir examples --no-builtin
python scripts/plugin_manager.py install ./examples/plugin_template
```
