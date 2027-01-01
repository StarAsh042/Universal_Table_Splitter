"""打包配置（``packaging/table_splitter.spec``）的回归测试。

spec 在 PyInstaller 里就是一段被执行的普通 Python。它打印的中文只要控制台装不下
就会抛 ``UnicodeEncodeError`` —— GitHub 的 ``windows-latest`` 正是英文环境（cp1252），
自动打包正是在这一步失败（``character maps to <undefined>``）。

这里用桩替换 PyInstaller 注入的名字，直接在 cp1252 环境下执行 spec，
既复现了那个环境，又不需要真正安装 PyInstaller。

spec 里不包含 tkinter / ttkbootstrap / tkinterdnd2 相关的逻辑。下面除了
"能在窄编码控制台下跑完"之外，还有一组**静态检查**：确保 tk 那一套被排除、
PySide6 没有被整体 collect_all（那会让产物体积翻倍），以及 openpyxl 的收集没被误删。
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from pathlib import Path

from universal_table_splitter import __version__

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SPEC_PATH = PROJECT_ROOT / "packaging" / "table_splitter.spec"
INIT_PATH = PROJECT_ROOT / "universal_table_splitter" / "__init__.py"
CI_WORKFLOW = PROJECT_ROOT / ".github" / "workflows" / "ci.yml"

#: 只保留"读版本 + 生成版本资源 + 打印"这条链路，PyInstaller 的构建函数用桩替代
_RUNNER = """
import pathlib

SPEC = pathlib.Path({spec!r})

{prelude}


class Dummy:
    def __getattr__(self, name):
        return Dummy()

    def __call__(self, *args, **kwargs):
        return Dummy()

    def __getitem__(self, key):
        return Dummy()


namespace = {{
    "SPECPATH": str(SPEC.parent),
    "DISTPATH": str(pathlib.Path("dist").resolve()),
    "HOMEPATH": str(pathlib.Path(".").resolve()),
    "WARNFILE": str(pathlib.Path("build/warn.txt").resolve()),
}}
for _name in ("Analysis", "PYZ", "EXE", "COLLECT"):
    namespace[_name] = Dummy()

exec(compile(SPEC.read_text(encoding="utf-8"), str(SPEC), "exec"), namespace)
print("SPEC_EXEC_OK", namespace["APP_VERSION"])
print("VERSION_FILE", namespace["VERSION_FILE"])
"""


def _run_spec(
    tmp_path: Path,
    io_encoding: str,
    prelude: str = "",
    env_overrides: dict | None = None,
) -> subprocess.CompletedProcess:
    """在指定标准流编码下执行 spec（cp1252 即英文 Windows / GitHub runner 的环境）。

    ``prelude`` 会在执行 spec **之前**运行，用来模拟"没装某个依赖"这类环境。

    ``stdin=DEVNULL`` 模拟 CI / 管道：spec 默认只校验并打印显式安装命令，不会等待输入；
    测试保留它作为兜底。
    """
    runner = tmp_path / "run_spec.py"
    runner.write_text(_RUNNER.format(spec=str(SPEC_PATH), prelude=prelude), encoding="utf-8")
    env = {**os.environ, "PYTHONIOENCODING": io_encoding}
    env.update(env_overrides or {})
    return subprocess.run(  # noqa: S603 - 固定解释器运行测试替身
        [sys.executable, str(runner)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
    )


def test_spec_runs_on_cp1252_console(tmp_path):
    """英文 Windows（cp1252）下 spec 必须能跑完——中文输出最容易在这里挂掉。"""
    result = _run_spec(tmp_path, "cp1252")

    assert result.returncode == 0, result.stderr
    assert "UnicodeEncodeError" not in result.stderr
    assert "SPEC_EXEC_OK" in result.stdout


def test_spec_reports_the_package_version(tmp_path):
    """spec 打印/写入的版本号必须直接来自包内 ``__version__``（唯一事实来源）。"""
    result = _run_spec(tmp_path, "cp1252")

    package_version = re.search(
        r'^__version__\s*=\s*["\']([^"\']+)["\']', INIT_PATH.read_text(encoding="utf-8"), re.M
    ).group(1)
    reported = re.search(r"SPEC_EXEC_OK (\S+)", result.stdout).group(1)
    assert reported == package_version


def test_version_resource_is_written_as_utf8(tmp_path):
    """版本资源含中文名称，必须以 UTF-8(BOM) 落盘，exe 属性里才不会乱码。"""
    result = _run_spec(tmp_path, "cp1252")

    resource = Path(re.search(r"VERSION_FILE (.+)", result.stdout).group(1).strip())
    version = re.search(r"SPEC_EXEC_OK (\S+)", result.stdout).group(1)

    assert resource.exists()
    raw = resource.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")  # BOM：PyInstaller 据此判定编码
    text = raw.decode("utf-8-sig")
    assert f"filevers=({version.replace('.', ', ')}" in text
    if not os.environ.get("UTS_APP_NAME"):  # 未用环境变量覆盖时才校验默认中文名
        assert "表格分割器" in text


def test_version_resource_uses_a_unique_temp_file(tmp_path):
    """并发/连续构建不能共享固定临时文件名而互相覆盖版本资源。"""
    first = _run_spec(tmp_path, "cp1252")
    second = _run_spec(tmp_path, "cp1252")

    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    first_path = Path(re.search(r"VERSION_FILE (.+)", first.stdout).group(1).strip())
    second_path = Path(re.search(r"VERSION_FILE (.+)", second.stdout).group(1).strip())
    try:
        assert first_path != second_path
        assert first_path.exists()
        assert second_path.exists()
    finally:
        first_path.unlink(missing_ok=True)
        second_path.unlink(missing_ok=True)


def _analysis_kwargs() -> dict:
    """静态解析 spec 里 ``Analysis(...)`` 的关键字参数。

    比在子进程里跑一遍再想办法把参数捞出来简单得多，而且能精确断言 excludes。
    非字面量的值（``binaries=binaries`` 这种 Name 节点）解析不出来，直接跳过。
    """
    tree = ast.parse(SPEC_PATH.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "Analysis":
            resolved: dict = {}
            for keyword in node.keywords:
                if not keyword.arg:
                    continue
                try:
                    resolved[keyword.arg] = ast.literal_eval(keyword.value)
                except ValueError:
                    continue
            return resolved
    raise AssertionError("spec 里找不到 Analysis(...) 调用")  # noqa: TRY003


def _collected_packages() -> list[str]:
    """解析 ``for package in (...): collect_all(package)`` 里的包名列表。"""
    tree = ast.parse(SPEC_PATH.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.For) or not isinstance(node.iter, (ast.Tuple, ast.List)):
            continue
        try:
            names = [ast.literal_eval(element) for element in node.iter.elts]
        except ValueError:
            continue  # 不是字面量列表（例如 sys.stdout / sys.stderr 那种属性访问）
        if "openpyxl" in names:
            return names
    raise AssertionError("spec 里找不到 collect_all 的目标包列表")  # noqa: TRY003


def _exe_kwargs() -> dict:
    """静态解析 spec 里 ``EXE(...)`` 的字面量关键字参数。"""
    tree = ast.parse(SPEC_PATH.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "EXE":
            resolved: dict = {}
            for keyword in node.keywords:
                if not keyword.arg:
                    continue
                try:
                    resolved[keyword.arg] = ast.literal_eval(keyword.value)
                except ValueError:
                    continue
            return resolved
    raise AssertionError("spec 里找不到 EXE(...) 调用")  # noqa: TRY003


def test_spec_disables_upx():
    """默认不启用 UPX：构建机不依赖 UPX，也避免压缩产物误报。"""
    assert _exe_kwargs()["upx"] is False


def test_spec_excludes_the_tkinter_stack():
    """界面用 Qt，tk 相关的一切都不该被打进包里（省下 tcl/tk 运行库）。"""
    excludes = set(_analysis_kwargs()["excludes"])

    assert {"tkinter", "ttkbootstrap", "tkinterdnd2", "pandastable"} <= excludes


def test_spec_excludes_heavy_qt_modules():
    """PySide6 自带上百 MB 的模块，用不到的必须显式挡掉。"""
    excludes = set(_analysis_kwargs()["excludes"])

    assert "PySide6.QtWebEngineCore" in excludes
    assert "PySide6.QtQuick" in excludes
    assert "PySide6.QtMultimedia" in excludes


def test_spec_does_not_collect_all_of_pyside6():
    """``collect_all("PySide6")`` 会把整个 Qt 拖进来，产物直接翻倍。

    PyInstaller 自带的 PySide6 hook 会按实际 import 精确收集，不需要手动 collect_all。
    （注意：不能直接搜源码字符串——spec 的文档注释里就写着这行代码作为反例。）
    """
    packages = _collected_packages()

    assert "openpyxl" in packages  # openpyxl 仍然要整体收集
    assert not any(name.startswith("PySide6") for name in packages)


# --------------------------------------------------------- 运行时依赖完整性守卫

#: 让 ``is_available("xlrd")`` 返回 False，模拟"打包机上没装 xlrd"
_MISSING_XLRD = """
import importlib.util

_real_find_spec = importlib.util.find_spec


def _fake_find_spec(name, *args, **kwargs):
    if name == "xlrd":
        return None
    return _real_find_spec(name, *args, **kwargs)


importlib.util.find_spec = _fake_find_spec
"""


def test_spec_reports_runtime_dependencies_are_ok(tmp_path):
    """依赖齐全时构建正常通过，并留下可核对的记录。"""
    result = _run_spec(tmp_path, "cp1252", env_overrides={"UTS_NO_AUTO_INSTALL": "1"})

    assert result.returncode == 0, result.stderr
    assert "runtime dependencies OK" in result.stdout


def test_spec_aborts_when_a_runtime_dependency_is_missing(tmp_path):
    """缺运行时依赖、又不许自动安装时，必须让构建失败。

    一旦 spec 对缺失的依赖静默跳过，发布版就会少一块功能而无人察觉
    （比如漏掉 xlrd 就读不了 .xls）。

    CI 走的就是这条路径（``UTS_NO_AUTO_INSTALL=1``），好让 ``pyproject.toml``
    漏写依赖当场暴露，而不是被自动补装掩盖。
    """
    result = _run_spec(
        tmp_path,
        "cp1252",
        prelude=_MISSING_XLRD,
        env_overrides={"UTS_NO_AUTO_INSTALL": "1"},
    )
    output = result.stdout + result.stderr

    assert result.returncode != 0, "缺依赖时构建不应该成功"
    assert "FATAL missing-runtime-dependencies" in output
    assert "xlrd" in output
    assert "auto-install disabled" in output
    assert "xlrd>=2.0.1,<3" in output  # 报错要带版本约束，能直接照着修
    assert "pip install" in output
    assert "SPEC_EXEC_OK" not in result.stdout  # 没走到最后的 Analysis


def test_spec_does_not_hang_when_dependency_is_missing(tmp_path):
    """缺依赖时默认只提示显式安装命令并立刻失败，既不联网也不等待输入。

    构建脚本卡在 ``input()`` 上是很难排查的故障：CI 会一直等到超时。
    """
    result = _run_spec(tmp_path, "cp1252", prelude=_MISSING_XLRD)

    assert result.returncode != 0
    assert "auto-install is opt-in: skip" in result.stdout
    assert "xlrd>=2.0.1,<3" in result.stdout  # 走到了"给出带约束安装命令"这一步


def test_spec_delegates_the_dependency_check_to_ensure_deps():
    """守卫逻辑必须复用 packaging/ensure_deps.py，不能自己再写一套。

    run.bat / build.bat 用的是同一个脚本，三处判断才能保证一致。
    """
    source = SPEC_PATH.read_text(encoding="utf-8")

    assert "def verify_runtime_dependencies" in source
    assert "verify_runtime_dependencies()" in source
    assert "ensure_deps.py" in source


def test_ensure_deps_reads_the_apps_own_dependency_registry():
    """清单必须来自共享的 ``core/dependency_table.py``，不能另写一份。

    注意它是**按文件路径加载**而不是 import 项目包：``core/__init__.py`` 会连带
    导入 pandas，真去 import 会在"没装 pandas 的机器"上当场崩掉（那正是它要处理的
    场景）。加载结果与真实对象的一致性由 tests/test_ensure_deps.py 的对照用例保证。
    """
    source = (PROJECT_ROOT / "packaging" / "ensure_deps.py").read_text(encoding="utf-8")

    assert "REGISTRY_SOURCE" in source
    assert "core" in source and "dependency_table.py" in source


# --------------------------------------------------------- 发布工作流与启动脚本

RELEASE_WORKFLOW = PROJECT_ROOT / ".github" / "workflows" / "release.yml"
RELEASE_LOCK = PROJECT_ROOT / "requirements-release.txt"
RUN_BAT = PROJECT_ROOT / "run.bat"
BUILD_BAT = PROJECT_ROOT / "packaging" / "build.bat"


def _read_bat(path: Path) -> str:
    """批处理文件必须是 GBK(cp936) + CRLF，且不能有 UTF-8 BOM。"""
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{path.name} 不应带 UTF-8 BOM"
    assert b"\r\n" in raw, f"{path.name} 应为 CRLF"
    assert b"\n" not in raw.replace(b"\r\n", b""), f"{path.name} 混入了 LF"
    return raw.decode("gbk")


def test_release_workflow_pins_every_action_to_a_full_commit_sha():
    text = RELEASE_WORKFLOW.read_text(encoding="utf-8")
    refs = re.findall(r"uses:\s*([^\s#]+)", text)
    assert refs
    for ref in refs:
        if ref.startswith("./"):
            continue
        assert re.search(r"@[0-9a-f]{40}$", ref), f"action 未固定到 40 位 SHA: {ref}"


def test_release_workflow_installs_only_hash_locked_dependencies():
    text = RELEASE_WORKFLOW.read_text(encoding="utf-8")
    lock = RELEASE_LOCK.read_text(encoding="utf-8")

    assert "--require-hashes" in text
    assert "--no-deps" in text
    assert "requirements-release.txt" in text
    assert "pip install . pyinstaller" not in text
    assert "--upgrade pip" not in text
    assert "--no-isolation" in text
    assert "--hash=sha256:" in lock
    for pin in ("pip==26.3.1", "build==1.6.1", "pyinstaller==6.22.3", "pandas==2.3.3"):
        assert pin in lock, f"锁文件缺少固定版本 {pin}"


def test_ci_workflow_covers_pandas_2_and_3_matrix():
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    assert 'pandas-version: ["2.3.3", "3.1.2"]' in text
    assert 'python -m pip install -e ".[dev]" "pandas==${{ matrix.pandas-version }}"' in text


def test_release_workflow_is_idempotent_and_never_clobbers_assets():
    text = RELEASE_WORKFLOW.read_text(encoding="utf-8")

    assert "--clobber" not in text
    assert "--verify-tag" in text
    assert "release upload" in text
    assert "assets" in text and "Get-FileHash" in text


def test_release_workflow_uses_minimal_token_with_fallback_and_logs_source():
    text = RELEASE_WORKFLOW.read_text(encoding="utf-8")

    assert "GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}" in text
    assert "FALLBACK_GH_TOKEN: ${{ secrets.Splitter }}" in text
    assert "secrets.Splitter || secrets.GITHUB_TOKEN" not in text
    assert "TOKEN_SOURCE" not in text  # 实际来源必须运行时打印，不能在派发时假定
    assert "TokenSource" in text
    assert "Switch-Fallback" in text


def test_release_workflow_smokes_the_exe_before_publishing():
    text = RELEASE_WORKFLOW.read_text(encoding="utf-8")

    assert "QT_QPA_PLATFORM" in text
    assert "LOCALAPPDATA" in text
    assert "--version" in text
    assert "Start-Process" in text


def test_splitter_entrypoint_routes_version_flag_to_cli():
    result = subprocess.run(  # noqa: S603 - 固定解释器运行仓库内脚本
        [sys.executable, str(PROJECT_ROOT / "splitter.py"), "--version"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == __version__


def test_release_workflow_covers_asset_validation_and_smoke_steps():
    text = RELEASE_WORKFLOW.read_text(encoding="utf-8")

    assert "release-assets" in text
    assert "SHA256SUMS.txt" in text
    assert "期望 5 个发布产物" in text
    assert "校验本地发布资产" in text
    assert "发布并校验线上资产" in text


def test_batch_scripts_stay_gbk_crlf():
    for path in (RUN_BAT, BUILD_BAT):
        _read_bat(path)


def test_launchers_require_python_312_and_prefer_project_venv():
    run = _read_bat(RUN_BAT)
    build = _read_bat(BUILD_BAT)

    for text in (run, build):
        assert "sys.version_info >= (3, 12)" in text
        assert "Python 3.9" not in text
        assert ".venv\\Scripts\\python.exe" in text
        assert "VIRTUAL_ENV" in text
        assert 'pip install -e "%ROOT%"' in text
    assert "pip install --upgrade pyinstaller" not in build
    assert "pyinstaller==6.22.3" in build
    assert "本文件必须保存为 UTF-8" not in build
    assert "GBK(cp936)" in build


def test_batch_launchers_default_to_not_auto_installing():
    run = _read_bat(RUN_BAT)
    build = _read_bat(BUILD_BAT)

    assert "--install-deps" in run
    assert "--install-deps" in build
    assert "--no-install" in build
    assert "UTS_NO_AUTO_INSTALL=1" in build
    assert "UTS_AUTO_INSTALL=1" in build
    # 旧的“缺依赖就询问/直接 pip 安装”的说明不应再残留
    assert "缺失时询问后自动从网络安装" not in run
    assert "缺失时询问是否安装" not in build
    assert "缺少 PyInstaller，是否现在安装" not in build
