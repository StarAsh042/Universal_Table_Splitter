"""``packaging/ensure_deps.py`` 的单元测试。

这个脚本同时被打包（``table_splitter.spec``）和源码启动（``run.bat`` / ``build.bat``）
复用，它判断错了会导致两种**相反**的灾难：

- 该装的不装 → 用户拿到一个悄悄少了功能的 exe；
- 不该装的装了 → 构建过程静默联网下载几十 MB。

所以下面把两条路径都钉死：默认只校验并给出带版本约束的显式安装命令，只有显式
opt-in（``--install`` / ``--no-ask`` / ``UTS_AUTO_INSTALL=1``）才联网安装，
且 ``UTS_NO_AUTO_INSTALL=1`` 优先级最高。
"""

from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENSURE_PATH = PROJECT_ROOT / "packaging" / "ensure_deps.py"
TABLE_PATH = PROJECT_ROOT / "universal_table_splitter" / "core" / "dependency_table.py"


def _load_module():
    """按文件路径加载——``packaging/`` 不在包内，普通 import 找不到。"""
    spec = importlib.util.spec_from_file_location("_test_ensure_deps", ENSURE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ensure_deps = _load_module()


@pytest.fixture(autouse=True)
def clean_install_env(monkeypatch):
    """确保开发者本机设置的自动安装环境变量不会影响测试。"""
    monkeypatch.delenv(ensure_deps.NO_INSTALL_ENV, raising=False)
    monkeypatch.delenv(ensure_deps.AUTO_INSTALL_ENV, raising=False)


def install_registry(monkeypatch, available: set, modules: tuple[str, ...]) -> set:
    """换成可控的假注册表；返回可变的 ``available`` 集合，测试里可以中途改。"""
    registry = tuple(ensure_deps.Dependency(name, name) for name in modules)

    monkeypatch.setattr(ensure_deps, "read_registry", lambda: registry)
    monkeypatch.setattr(ensure_deps, "is_available", lambda name: name in available)
    return available


def record_installs(monkeypatch, *, succeed: bool = True, on_install=None) -> list:
    """替换 install_packages，记录被安装的包（默认不真的联网）。"""
    calls: list[list[str]] = []

    def fake_install(packages, **kwargs):
        calls.append(list(packages))
        if succeed and on_install is not None:
            on_install(packages)
        return succeed

    monkeypatch.setattr(ensure_deps, "install_packages", fake_install)
    return calls


# --------------------------------------------------------------------- 清单来源


def test_ensure_deps_never_imports_the_project_package():
    """脚本必须能在"连 pandas 都没装"的机器上跑起来，所以不能 import 自己的包。

    ``universal_table_splitter/core/__init__.py`` 会连带导入 ``job``，而 ``job``
    又 ``import pandas``——一旦 import 就当场 ModuleNotFoundError，形成
    "为了修缺依赖而必须先有依赖"的死锁。这个坑在干净 venv 里实测必现，
    所以用静态检查把"读源码、不导入"这条约定钉死。
    """
    tree = ast.parse(ENSURE_PATH.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("universal_table_splitter"), node.module
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("universal_table_splitter"), alias.name


def test_registry_matches_the_real_module():
    """按路径加载的共享表必须和 ``core.deps`` 里真实的对象逐条一致。

    本测试环境里 pandas 是装好的，可以安全导入真实模块做对照。
    """
    from universal_table_splitter.core.deps import DEPENDENCIES

    loaded = [(d.module, d.package) for d in ensure_deps.read_registry()]
    actual = [(d.module, d.package) for d in DEPENDENCIES]
    assert loaded == actual


def test_registry_is_not_empty():
    assert len(ensure_deps.read_registry()) >= 3


def _registry_literal(tree: ast.Module) -> ast.expr | None:
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            if any(getattr(target, "id", "") == "DEPENDENCIES" for target in node.targets):
                return node.value
        elif isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == "DEPENDENCIES":
            return node.value
    return None


def test_dependency_table_has_no_relative_or_project_imports():
    """共享表模块必须能被干净环境按路径独立加载，不能依赖项目包或第三方库。"""
    tree = ast.parse(TABLE_PATH.read_text(encoding="utf-8"))
    allowed_roots = {"__future__", "dataclasses", "importlib", "typing"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0, "dependency_table.py 不能使用相对 import"
            assert node.module, "ImportFrom 缺少模块名"
            root = node.module.split(".")[0]
            assert root in allowed_roots, node.module
            assert not node.module.startswith("universal_table_splitter")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in allowed_roots, alias.name
                assert not alias.name.startswith("universal_table_splitter")


def test_dependency_table_is_a_literal_tuple_of_dependency_calls():
    """DEPENDENCIES 必须保持纯字面量写法，避免再出现 AST 契约静默失效。"""
    tree = ast.parse(TABLE_PATH.read_text(encoding="utf-8"))
    value = _registry_literal(tree)
    assert isinstance(value, ast.Tuple)
    assert value.elts
    for element in value.elts:
        assert isinstance(element, ast.Call)
        assert len(element.args) >= 3
        assert all(isinstance(ast.literal_eval(arg), str) for arg in element.args)
        for keyword in element.keywords:
            assert keyword.arg == "required"
            assert isinstance(ast.literal_eval(keyword.value), bool)


def test_read_pinned_requirements_covers_registry_with_constraints():
    """显式安装命令必须带版本约束，且约束来自 pyproject.toml 这份唯一事实源。"""
    specs = ensure_deps.read_pinned_requirements()
    assert specs, "应能从 pyproject.toml 读到运行时依赖约束"
    for dep in ensure_deps.read_registry():
        spec = specs.get(ensure_deps._normalize_name(dep.package))
        assert spec is not None, f"pyproject.toml 缺少 {dep.package} 的运行时依赖声明"
        assert any(op in spec for op in (">=", "==", "~=", "<=")), (dep.package, spec)


def test_requirement_specs_fall_back_to_package_names_when_pyproject_missing(monkeypatch):
    monkeypatch.setattr(ensure_deps, "PYPROJECT_SOURCE", PROJECT_ROOT / "missing-pyproject.toml")
    missing = (ensure_deps.Dependency("xlrd", "xlrd"),)
    assert ensure_deps.requirement_specs(missing) == ["xlrd"]


# --------------------------------------------------------------------- 查找缺失


def test_find_missing_is_empty_when_everything_is_installed(monkeypatch):
    install_registry(monkeypatch, {"pandas", "xlrd"}, ("pandas", "xlrd"))
    assert ensure_deps.find_missing() == ()


def test_find_missing_lists_absent_modules(monkeypatch):
    install_registry(monkeypatch, {"pandas"}, ("pandas", "xlrd"))
    missing = ensure_deps.find_missing()
    assert [d.module for d in missing] == ["xlrd"]


def test_find_missing_honours_skip(monkeypatch):
    """纯命令行场景不需要 PySide6，用 --skip 把它排除掉。"""
    install_registry(monkeypatch, set(), ("pandas", "PySide6"))
    missing = ensure_deps.find_missing(skip=("PySide6",))
    assert [d.module for d in missing] == ["pandas"]


def test_find_missing_reports_everything_in_a_clean_environment(monkeypatch):
    """干净环境（什么都没装）时要把四项全列出来，而不是只报第一个。"""
    install_registry(monkeypatch, set(), ("pandas", "PySide6", "openpyxl", "xlrd"))
    assert len(ensure_deps.find_missing()) == 4


def test_is_available_handles_unimportable_parent(monkeypatch):
    """``find_spec`` 对父包缺失的模块会抛 ImportError，必须当成"不可用"。"""

    def boom(name, *args, **kwargs):
        raise ImportError("no parent package")  # noqa: TRY003

    monkeypatch.setattr(ensure_deps.importlib.util, "find_spec", boom)
    assert ensure_deps.is_available("pandas") is False


# --------------------------------------------------------------------- 校验主流程


def test_ensure_succeeds_without_touching_the_network(monkeypatch, capsys):
    install_registry(monkeypatch, {"pandas"}, ("pandas",))
    calls = record_installs(monkeypatch)

    assert ensure_deps.ensure() == 0
    assert calls == []  # 什么都不缺，绝不该联网
    assert "runtime dependencies OK" in capsys.readouterr().out


def test_ensure_does_not_install_by_default(monkeypatch, capsys):
    """默认只校验并打印显式安装命令，不提问也不联网。"""
    install_registry(monkeypatch, set(), ("pandas", "xlrd"))
    calls = record_installs(monkeypatch)

    assert ensure_deps.ensure() == 1
    assert calls == []
    output = capsys.readouterr().out
    assert "auto-install is opt-in: skip" in output
    assert ensure_deps.AUTO_INSTALL_ENV in output
    assert "pandas>=2.0.3,<4.0" in output
    assert "xlrd>=2.0.1,<3" in output
    assert "pip install" in output
    assert str(ensure_deps._venv_python()) in output


def test_ensure_never_prompts_for_input(monkeypatch):
    """无论是否交互，都不能用 input() 阻塞构建或启动脚本。"""

    def boom(prompt=""):  # pragma: no cover - 不应被调用
        raise AssertionError("ensure_deps 不应交互提问")  # noqa: TRY003

    monkeypatch.setattr("builtins.input", boom)
    install_registry(monkeypatch, set(), ("pandas",))
    record_installs(monkeypatch)

    assert ensure_deps.ensure() == 1


def test_ensure_fails_when_auto_install_is_disabled(monkeypatch, capsys):
    """CI 走这条路：缺依赖就失败，让 pyproject.toml 的问题当场暴露。"""
    monkeypatch.setenv(ensure_deps.NO_INSTALL_ENV, "1")
    install_registry(monkeypatch, set(), ("pandas",))
    calls = record_installs(monkeypatch)

    assert ensure_deps.ensure() == 1
    assert calls == []  # 被禁用就不许装
    output = capsys.readouterr().out
    assert "auto-install disabled" in output
    assert "pandas>=2.0.3,<4.0" in output


def test_ensure_no_install_env_beats_explicit_install(monkeypatch, capsys):
    """禁用变量优先级最高：即使调用方显式要求安装，CI 也不会联网。"""
    monkeypatch.setenv(ensure_deps.NO_INSTALL_ENV, "1")
    monkeypatch.setenv(ensure_deps.AUTO_INSTALL_ENV, "1")
    install_registry(monkeypatch, set(), ("pandas",))
    calls = record_installs(monkeypatch)

    assert ensure_deps.ensure(install=True) == 1
    assert calls == []
    assert "auto-install disabled" in capsys.readouterr().out


def test_ensure_installs_after_explicit_install(monkeypatch, capsys):
    available = install_registry(monkeypatch, set(), ("pandas", "xlrd"))
    calls = record_installs(
        monkeypatch, on_install=lambda packages: available.update({"pandas", "xlrd"})
    )

    assert ensure_deps.ensure(install=True) == 0
    assert calls == [["pandas>=2.0.3,<4.0", "xlrd>=2.0.1,<3"]]  # 一次装完，且带版本约束
    assert "依赖已补齐" in capsys.readouterr().out


def test_ensure_installs_when_auto_install_env_is_enabled(monkeypatch, capsys):
    monkeypatch.setenv(ensure_deps.AUTO_INSTALL_ENV, "1")
    available = install_registry(monkeypatch, set(), ("pandas",))
    calls = record_installs(monkeypatch, on_install=lambda packages: available.update({"pandas"}))

    assert ensure_deps.ensure() == 0
    assert calls == [["pandas>=2.0.3,<4.0"]]
    assert "依赖已补齐" in capsys.readouterr().out


def test_ensure_fails_when_pip_fails(monkeypatch, capsys):
    install_registry(monkeypatch, set(), ("pandas",))
    record_installs(monkeypatch, succeed=False)

    assert ensure_deps.ensure(install=True) == 1
    assert "pip 安装失败" in capsys.readouterr().out


def test_ensure_fails_when_the_module_is_still_missing_after_install(monkeypatch, capsys):
    """pip 返回 0 但模块还是导不进来（装错解释器、装了空壳包）——不能当成功。"""
    install_registry(monkeypatch, set(), ("pandas",))
    record_installs(monkeypatch)  # 不更新 available，模拟"装了却没用"

    assert ensure_deps.ensure(install=True) == 1
    assert "安装后仍有缺失" in capsys.readouterr().out


# --------------------------------------------------------------------- 安装命令


def test_install_packages_targets_the_running_interpreter(capsys):
    """必须用当前解释器的 ``-m pip``，不能靠 PATH 上的 ``pip``。

    PATH 上的 pip 可能属于另一个 Python（本机就有两个），装完等于没装。
    """
    recorded: list[list[str]] = []

    class Completed:
        returncode = 0

    def runner(command):
        recorded.append(command)
        return Completed()

    assert ensure_deps.install_packages(["pandas", "xlrd"], runner=runner) is True
    assert recorded == [[sys.executable, "-m", "pip", "install", "pandas", "xlrd"]]


def test_install_packages_with_nothing_to_do_skips_pip():
    def runner(command):  # pragma: no cover - 不该被调用
        raise AssertionError("空列表不该调用 pip")  # noqa: TRY003

    assert ensure_deps.install_packages([], runner=runner) is True


# --------------------------------------------------------------------- 环境变量


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on", " 1 "])
def test_auto_install_disabled_reads_truthy_values(monkeypatch, value):
    monkeypatch.setenv(ensure_deps.NO_INSTALL_ENV, value)
    assert ensure_deps.auto_install_disabled() is True


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off"])
def test_auto_install_disabled_ignores_falsy_values(monkeypatch, value):
    monkeypatch.setenv(ensure_deps.NO_INSTALL_ENV, value)
    assert ensure_deps.auto_install_disabled() is False


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on", " 1 "])
def test_auto_install_requested_reads_truthy_values(monkeypatch, value):
    monkeypatch.setenv(ensure_deps.AUTO_INSTALL_ENV, value)
    assert ensure_deps.auto_install_requested() is True


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off"])
def test_auto_install_requested_ignores_falsy_values(monkeypatch, value):
    monkeypatch.setenv(ensure_deps.AUTO_INSTALL_ENV, value)
    assert ensure_deps.auto_install_requested() is False


# --------------------------------------------------------------------- 命令行入口


def test_main_defaults_to_no_install(monkeypatch):
    seen: dict = {}

    def fake_ensure(*, install=False, skip=()):
        seen["install"] = install
        seen["skip"] = skip
        return 0

    monkeypatch.setattr(ensure_deps, "ensure", fake_ensure)

    assert ensure_deps.main(["--skip", "PySide6,pandas"]) == 0
    assert seen == {"install": False, "skip": ("PySide6", "pandas")}


def test_main_no_ask_flag_requests_install(monkeypatch):
    seen: dict = {}

    def fake_ensure(*, install=False, skip=()):
        seen["install"] = install
        return 0

    monkeypatch.setattr(ensure_deps, "ensure", fake_ensure)

    assert ensure_deps.main(["--no-ask"]) == 0
    assert seen["install"] is True


def test_main_install_flag_requests_install(monkeypatch):
    seen: dict = {}

    def fake_ensure(*, install=False, skip=()):
        seen["install"] = install
        return 0

    monkeypatch.setattr(ensure_deps, "ensure", fake_ensure)

    assert ensure_deps.main(["--install"]) == 0
    assert seen["install"] is True
