"""插件 API 契约兼容性测试套件（ROADMAP 3.2）。

框架升级时自动校验：
- plugin_api 公开契约面与关键函数签名未意外破坏；
- 仓库内全部内置插件通过清单/接口版本/契约边界校验；
- 示例模板与通过脚手架生成的外部插件包通过 manifest/契约校验；
- 校验工具对非法 manifest、接口版本、依赖与契约违规能正确报错；
- CI 工作流包含单元测试、ruff 全量检查与 manifest 校验门禁。
"""
from __future__ import annotations

import inspect
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from neobot import plugin_api
from neobot.core.managers.plugin_compat import (
    check_builtin_plugins,
    check_external_plugins,
    check_installed_plugins,
    plugin_api_surface,
)
from neobot.plugin_api.manifest import API_VERSION

ROOT = Path(__file__).resolve().parents[1]
VALIDATE_SCRIPT = ROOT / "scripts" / "validate_plugins.py"
NEW_PLUGIN_SCRIPT = ROOT / "scripts" / "new_plugin.py"

# plugin-api-v1 的最小公开面：任何一项缺失都视为破坏兼容性
REQUIRED_PUBLIC_NAMES = {
    "API_VERSION",
    "__version__",
    "PluginManifest",
    "PluginManifestError",
    "define_plugin",
    "resolve_manifest",
    "command",
    "platform_command",
    "on_message",
    "platform_message",
    "on_notice",
    "on_request",
    "on_startup",
    "on_shutdown",
    "MessageSegment",
    "PlatformMessage",
    "PlatformSegment",
    "Bot",
    "Permission",
    "Sender",
    "Plugin",
    "SimplePlugin",
    "redis_manager",
    "image_manager",
    "bot_manager",
    "plugin_manager",
    "permission_manager",
    "require_admin",
    "message_bus",
    "download_to_local",
    "get_local_file_server",
    "run_in_thread_pool",
    "input_validator",
    "InputValidator",
    "global_config",
    "plugin_config",
    "logger",
    "ModuleLogger",
    "MessageEvent",
    "PrivateMessageEvent",
    "GroupMessageEvent",
    "NoticeEvent",
    "RequestEvent",
    "OneBotEvent",
}

REQUIRED_SIGNATURE_PARAMS = {
    "define_plugin": {"name", "description", "usage", "version", "author", "api_version", "dependencies"},
    "command": {"names", "permission", "override_permission_check"},
    "platform_command": {"platforms", "names", "permission", "override_permission_check"},
    "on_message": {"kwargs"},
    "platform_message": {"platforms", "kwargs"},
    "on_notice": {"notice_type"},
    "on_request": {"request_type"},
}


def _run_script(script: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        env=full_env,
        timeout=120,
    )


def _write_plugin(
    root: Path,
    name: str,
    *,
    manifest_overrides: dict | None = None,
    source: str | None = None,
    with_manifest: bool = True,
) -> Path:
    plugin_dir = root / name
    plugin_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "name": name,
        "version": "1.0.0",
        "api_version": API_VERSION,
        "entry": "plugin.py",
        "description": "test plugin",
        "usage": f"/{name}",
        "author": "tester",
        "license": "MIT",
        "dependencies": [],
        "python_dependencies": [],
        "trust": "low",
        "isolation": "process",
    }
    if manifest_overrides:
        manifest.update(manifest_overrides)
    if with_manifest:
        (plugin_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    if source is None:
        source = (
            "from neobot.plugin_api import define_plugin\n\n"
            f'plugin_manifest = define_plugin(name="{name}")\n'
        )
    (plugin_dir / "plugin.py").write_text(source, encoding="utf-8")
    return plugin_dir


# ── 1. 公开契约面与签名 ────────────────────────────────────────


def test_plugin_api_public_surface_is_backward_compatible():
    assert API_VERSION == "1"
    assert re.match(r"^\d+\.\d+\.\d+$", plugin_api.__version__)
    missing = sorted(name for name in REQUIRED_PUBLIC_NAMES if name not in plugin_api.__all__)
    assert missing == []
    unresolved = sorted(name for name in plugin_api.__all__ if not hasattr(plugin_api, name))
    assert unresolved == []
    surface = plugin_api_surface()
    assert surface["api_version"] == API_VERSION
    assert surface["names"] == sorted(plugin_api.__all__)


@pytest.mark.parametrize("func_name, expected_params", sorted(REQUIRED_SIGNATURE_PARAMS.items()))
def test_plugin_api_signatures_keep_required_parameters(func_name, expected_params):
    func = getattr(plugin_api, func_name)
    params = set(inspect.signature(func).parameters)
    assert expected_params <= params


def test_plugin_manifest_roundtrip():
    manifest = plugin_api.define_plugin(
        name="compat_demo",
        description="d",
        usage="/compat_demo",
        version="1.2.3",
        author="tester",
        dependencies=["other"],
    )
    assert manifest.api_version == API_VERSION
    assert manifest.to_dict()["dependencies"] == ["other"]
    with pytest.raises(plugin_api.PluginManifestError):
        plugin_api.define_plugin(name="compat_demo", api_version="999")


# ── 2. 内置插件与示例模板 ────────────────────────────────────


def test_all_builtin_plugins_pass_compat_check():
    report = check_builtin_plugins()
    assert report.ok, [issue.to_dict() for issue in report.errors]
    assert report.checked >= 50
    warning_codes = {issue.code for issue in report.warnings}
    assert warning_codes <= {"manifest_missing", "manifest_dynamic"}


def test_example_template_passes_external_plugin_validation():
    report = check_external_plugins([ROOT / "examples"], check_python_deps=True)
    assert report.ok, [issue.to_dict() for issue in report.errors]
    assert report.checked == 1


def test_check_installed_plugins_combines_builtin_and_examples():
    report = check_installed_plugins([], include_builtin=True, include_examples=True)
    assert report.ok, [issue.to_dict() for issue in report.errors]
    assert report.checked >= 51


def test_builtin_static_manifest_validation(tmp_path):
    (tmp_path / "valid_one.py").write_text(
        'from neobot.plugin_api import define_plugin\n'
        'plugin_manifest = define_plugin(name="valid_one")\n',
        encoding="utf-8",
    )
    (tmp_path / "bad_one.py").write_text(
        "import neobot.core.bot\n"
        'plugin_manifest = define_plugin(name="1bad", version="1.2", api_version="2")\n',
        encoding="utf-8",
    )
    (tmp_path / "no_meta.py").write_text("x = 1\n", encoding="utf-8")

    report = check_builtin_plugins(tmp_path)
    assert report.checked == 3
    bad_codes = {issue.code for issue in report.errors if issue.plugin == "bad_one"}
    assert {
        "contract_violation",
        "manifest_invalid_name",
        "manifest_invalid_version",
        "api_version_mismatch",
    } <= bad_codes
    assert not any(issue.plugin == "valid_one" for issue in report.errors)
    assert any(
        issue.plugin == "no_meta" and issue.code == "manifest_missing" and issue.severity == "warning"
        for issue in report.issues
    )

    strict = check_builtin_plugins(tmp_path, require_manifest=True)
    assert any(
        issue.plugin == "no_meta" and issue.code == "manifest_missing" and issue.severity == "error"
        for issue in strict.errors
    )

    empty_report = check_builtin_plugins(tmp_path / "missing")
    assert not empty_report.ok
    assert empty_report.errors[0].code == "plugin_dir_missing"


# ── 3. 外部插件包校验 ────────────────────────────────────────


def test_external_plugin_validation_reports_manifest_and_contract_errors(tmp_path):
    root = tmp_path / "plugins"
    _write_plugin(root, "good_plugin")
    _write_plugin(root, "bad_api", manifest_overrides={"api_version": "999"})
    _write_plugin(
        root,
        "bad_import",
        source="import neobot.core.bot\nplugin_manifest = None\n",
    )
    _write_plugin(root, "no_manifest", with_manifest=False)
    _write_plugin(root, "missing_dep", manifest_overrides={"dependencies": ["absent_dep"]})
    _write_plugin(
        root,
        "bad_py_dep",
        manifest_overrides={"python_dependencies": ["neobot-nonexistent-dist-xyz"]},
    )

    report = check_external_plugins([root], check_python_deps=True)
    assert not report.ok
    codes = {(issue.plugin, issue.code) for issue in report.errors}
    assert ("bad_api", "package_invalid") in codes
    assert ("bad_import", "contract_violation") in codes
    assert ("no_manifest", "manifest_missing") in codes
    assert ("missing_dep", "dependency_missing") in codes
    assert ("bad_py_dep", "python_dependency_missing") in codes
    assert not any(issue.plugin == "good_plugin" for issue in report.errors)


def test_external_plugin_validation_checks_name_conflict_and_missing_dirs(tmp_path):
    root = tmp_path / "plugins"
    _write_plugin(root, "echo")
    report = check_external_plugins([root], available_plugins={"echo"}, check_python_deps=False)
    assert any(issue.code == "name_conflict" for issue in report.errors)

    missing = tmp_path / "not_here"
    relaxed = check_external_plugins([missing], check_python_deps=False)
    assert relaxed.ok
    strict = check_external_plugins(
        [missing], check_python_deps=False, allow_missing_dirs=False
    )
    assert not strict.ok
    assert strict.errors[0].code == "plugin_dir_missing"


# ── 4. CLI：manifest 校验脚本与脚手架 ────────────────────────


def test_validate_plugins_cli_valid_and_invalid(tmp_path):
    valid_root = tmp_path / "valid"
    _write_plugin(valid_root, "ok_plugin")
    result = _run_script(
        VALIDATE_SCRIPT,
        "--no-builtin",
        "--no-examples",
        "--dir",
        str(valid_root),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[OK]" in result.stdout

    invalid_root = tmp_path / "invalid"
    _write_plugin(invalid_root, "bad_plugin", manifest_overrides={"api_version": "0"})
    failed = _run_script(
        VALIDATE_SCRIPT,
        "--no-builtin",
        "--no-examples",
        "--dir",
        str(invalid_root),
    )
    assert failed.returncode == 1
    assert "[FAILED]" in failed.stdout

    json_result = _run_script(
        VALIDATE_SCRIPT,
        "--no-builtin",
        "--no-examples",
        "--dir",
        str(valid_root),
        "--json",
    )
    assert json_result.returncode == 0
    payload = json.loads(json_result.stdout)
    assert payload["ok"] is True
    assert payload["checked"] == 1


def test_new_plugin_scaffold_creates_valid_plugin_with_tests(tmp_path):
    dest = tmp_path / "plugins"
    result = _run_script(
        NEW_PLUGIN_SCRIPT,
        "demo_plugin",
        "--dest",
        str(dest),
        "--command",
        "demo",
        "--author",
        "tester",
        "--description",
        "演示插件",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    target = dest / "demo_plugin"
    for rel in ("manifest.json", "plugin.py", "README.md", "tests/test_plugin.py"):
        assert (target / rel).is_file(), rel

    manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "demo_plugin"
    assert manifest["version"] == "0.1.0"
    assert manifest["api_version"] == API_VERSION
    assert manifest["description"] == "演示插件"
    assert manifest["usage"] == "/demo - demo_plugin"
    assert manifest["author"] == "tester"
    plugin_source = (target / "plugin.py").read_text(encoding="utf-8")
    assert 'name="demo_plugin"' in plugin_source
    assert '@platform_command("*", "demo")' in plugin_source

    report = check_external_plugins(
        [dest], available_plugins=set(), check_python_deps=True
    )
    assert report.ok, [issue.to_dict() for issue in report.errors]

    generated_test = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", str(target / "tests")],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        env={**os.environ, "NEOBOT_ROOT": str(ROOT)},
        timeout=120,
    )
    assert generated_test.returncode == 0, generated_test.stdout + generated_test.stderr

    # 已存在目录时拒绝覆盖
    again = _run_script(NEW_PLUGIN_SCRIPT, "demo_plugin", "--dest", str(dest))
    assert again.returncode != 0
    assert "拒绝覆盖" in again.stderr or "目标已存在" in again.stderr


@pytest.mark.parametrize("bad_name", ["1bad", "有中文", "has space"])
def test_new_plugin_rejects_invalid_names(tmp_path, bad_name):
    dest = tmp_path / "plugins"
    result = _run_script(NEW_PLUGIN_SCRIPT, bad_name, "--dest", str(dest))
    assert result.returncode != 0
    assert not (dest / bad_name).exists()


# ── 5. CI 门禁配置 ────────────────────────────────────────────


def test_ci_workflow_has_unit_test_lint_and_manifest_validation_gates():
    content = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "permissions:" in content
    assert "contents: read" in content
    assert "python -m pytest" in content
    assert "ruff check ." in content
    assert "scripts/validate_plugins.py" in content
    assert "examples/plugin_template/tests" in content
