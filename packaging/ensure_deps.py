"""校验运行时依赖；缺失时默认只给出显式安装命令，不自动联网安装。

被三处复用，避免各写一套判断：

- ``packaging/table_splitter.spec`` —— 打包前。防止"在缺依赖的机器上打出一个
  悄悄少了功能的 exe"。
- ``packaging/build.bat`` —— 打包流程的第六步。
- ``run.bat`` —— 源码启动前。

行为约定
--------
- 依赖清单**按文件路径加载** ``core/dependency_table.py`` 纯字面量模块，不 import
  项目包（原因见 ``read_registry`` 的文档）；内容仍与应用内"缺少可选依赖"提示同源；
- **默认不自动联网安装**：缺失时打印带版本约束的显式安装命令、推荐优先使用项目
  ``.venv``，并返回失败；
- 只有显式 opt-in 才允许自动安装：命令行 ``--install`` / ``--no-ask`` 或环境变量
  ``UTS_AUTO_INSTALL=1``；不提供交互式提问，避免 CI / 管道卡死；
- 环境变量 ``UTS_NO_AUTO_INSTALL=1`` 优先级最高，完全禁用自动安装，只校验并在
  缺失时失败。CI 与 ``build.bat --no-install`` 用这个保持严格，好让
  ``pyproject.toml`` 漏写依赖这类问题当场暴露，而不是被自动补装掩盖。

退出码：``0`` = 依赖齐全（或被显式要求补齐）；``1`` = 仍有缺失。

直接运行：

    python packaging/ensure_deps.py                    # 只校验并打印安装命令
    python packaging/ensure_deps.py --install          # 显式允许联网安装缺失依赖
    python packaging/ensure_deps.py --skip PySide6     # 不检查界面依赖（纯命令行场景）
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: 依赖清单的唯一事实来源（纯字面量模块，无相对 import，可按路径独立加载）
REGISTRY_SOURCE = PROJECT_ROOT / "universal_table_splitter" / "core" / "dependency_table.py"

#: 依赖版本约束的唯一事实来源
PYPROJECT_SOURCE = PROJECT_ROOT / "pyproject.toml"

#: 设为 1 / true / yes / on 时禁用自动安装，只做校验（优先级最高）
NO_INSTALL_ENV = "UTS_NO_AUTO_INSTALL"

#: 设为 1 / true / yes / on 时允许自动联网安装（显式 opt-in）
AUTO_INSTALL_ENV = "UTS_AUTO_INSTALL"

_TRUTHY = {"1", "true", "yes", "on"}

#: PEP 508 依赖串开头的包名
_REQUIREMENT_NAME = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _load_dependency_table():
    """按文件路径加载共享依赖表，避免触发项目包的导入链。"""
    spec = importlib.util.spec_from_file_location("_uts_dependency_table", REGISTRY_SOURCE)
    if spec is None or spec.loader is None:  # pragma: no cover - 文件一定存在
        raise SystemExit("[ensure_deps] FATAL 无法加载 core/dependency_table.py")  # noqa: TRY003
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_DEPENDENCY_TABLE = _load_dependency_table()
#: 与 ``core.deps`` 共用同一个模块里的类型与探测函数
Dependency = _DEPENDENCY_TABLE.Dependency
is_available = _DEPENDENCY_TABLE.is_available


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUTHY


def auto_install_disabled() -> bool:
    return _env_truthy(NO_INSTALL_ENV)


def auto_install_requested() -> bool:
    return _env_truthy(AUTO_INSTALL_ENV)


def _normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def read_pinned_requirements() -> dict[str, str]:
    """读取 ``pyproject.toml`` 的运行时依赖约束，按规范化包名建索引。

    读不到文件或解析失败时返回空字典，调用方会退回裸包名，不阻塞校验。
    """
    try:
        data = tomllib.loads(PYPROJECT_SOURCE.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    dependencies = data.get("project", {}).get("dependencies", [])
    if not isinstance(dependencies, list):
        return {}
    specs: dict[str, str] = {}
    for requirement in dependencies:
        if not isinstance(requirement, str):
            continue
        match = _REQUIREMENT_NAME.match(requirement)
        if match:
            specs[_normalize_name(match.group(1))] = requirement.strip()
    return specs


def requirement_specs(missing: tuple[Dependency, ...]) -> list[str]:
    """把缺失依赖映射成带版本约束的 pip 参数；无约束时退回包名。"""
    specs = read_pinned_requirements()
    return [specs.get(_normalize_name(dep.package), dep.package) for dep in missing]


def _venv_python() -> Path:
    if os.name == "nt":
        return PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
    return PROJECT_ROOT / ".venv" / "bin" / "python"


def read_registry() -> tuple[Dependency, ...]:
    """读取依赖清单。

    **刻意不 ``import universal_table_splitter.core.deps``**：``core/__init__.py``
    会连带导入 ``job``，而 ``job`` 又 ``import pandas``——"机器上没装 pandas"
    恰恰是本脚本要处理的场景，真去 import 会当场 ModuleNotFoundError，
    形成"为了修缺依赖而必须先有依赖"的死锁（实测在干净 venv 里必现）。
    因此按文件路径加载无相对 import 的 ``core/dependency_table.py``，
    与 ``core.deps`` 读取同一份字面量表，完全没有导入项目包的副作用。
    """
    return _DEPENDENCY_TABLE.DEPENDENCIES


def find_missing(skip: tuple[str, ...] = ()) -> tuple[Dependency, ...]:
    """返回缺失的依赖。``skip`` 里的模块名不参与检查。"""
    return tuple(
        dep for dep in read_registry() if dep.module not in skip and not is_available(dep.module)
    )


def install_packages(packages, *, runner=subprocess.run) -> bool:
    """调用 pip 安装；以 pip 的退出码为准判断成功与否。

    ``runner`` 可注入，便于测试时替换掉真正的网络调用。
    """
    if not packages:
        return True
    command = [sys.executable, "-m", "pip", "install", *packages]
    print(f"[ensure_deps] 正在安装：{' '.join(command)}", flush=True)
    completed = runner(command)
    return completed.returncode == 0


def _print_manual_hint(missing) -> None:
    venv_python = _venv_python()
    requirements = " ".join(f'"{spec}"' for spec in requirement_specs(missing))
    print("[ensure_deps] 默认不自动联网安装；请手动安装（版本约束来自 pyproject.toml）：")
    if not venv_python.exists():
        print("[ensure_deps] 建议先创建项目虚拟环境 .venv（推荐，避免修改全局 Python）：")
        print(f'    "{sys.executable}" -m venv "{PROJECT_ROOT / ".venv"}"')
    print("[ensure_deps] 然后在项目虚拟环境安装缺失依赖：")
    print(f'    "{venv_python}" -m pip install {requirements}')
    print("[ensure_deps] 或一次安装整个项目及其运行时依赖：")
    print(f'    "{venv_python}" -m pip install -e "{PROJECT_ROOT}"')
    print(
        f"[ensure_deps] 仅当显式允许时才自动安装：加 --install / --no-ask，"
        f"或设置 {AUTO_INSTALL_ENV}=1"
    )


def ensure(*, install: bool = False, skip: tuple[str, ...] = ()) -> int:
    """校验（必要时显式安装）运行时依赖。返回 0 表示齐全，1 表示仍有缺失。"""
    missing = find_missing(skip)
    if not missing:
        print("[ensure_deps] runtime dependencies OK")
        return 0

    # 机器可读标记保持纯 ASCII：英文 Windows 控制台是 cp1252，中文会被降级成 ?
    print(
        "[ensure_deps] FATAL missing-runtime-dependencies: " + ", ".join(d.module for d in missing)
    )

    if auto_install_disabled():
        print(f"[ensure_deps] auto-install disabled by {NO_INSTALL_ENV}")
        print(f"[ensure_deps] 已设置 {NO_INSTALL_ENV}，跳过自动安装")
        _print_manual_hint(missing)
        return 1

    if not (install or auto_install_requested()):
        print("[ensure_deps] auto-install is opt-in: skip (no network access)")
        print(
            f"[ensure_deps] 默认不自动联网安装；显式加 --install / --no-ask "
            f"或设置 {AUTO_INSTALL_ENV}=1 才会自动安装"
        )
        _print_manual_hint(missing)
        return 1

    if not install_packages(requirement_specs(missing)):
        print("[ensure_deps] pip 安装失败（网络不通或代理问题？）")
        _print_manual_hint(missing)
        return 1

    # 新装的包在全新的目录里，导入系统的缓存可能还是旧的
    importlib.invalidate_caches()

    remaining = find_missing(skip)
    if remaining:
        print("[ensure_deps] 安装后仍有缺失：" + ", ".join(d.module for d in remaining))
        _print_manual_hint(remaining)
        return 1

    print("[ensure_deps] 依赖已补齐")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="校验运行时依赖；默认不自动联网安装，缺失时打印带版本约束的安装命令。",
    )
    parser.add_argument(
        "--install",
        "--no-ask",
        dest="install",
        action="store_true",
        help="显式允许联网安装缺失依赖（无人值守；默认不自动安装）",
    )
    parser.add_argument(
        "--skip",
        default="",
        help="逗号分隔的模块名，跳过检查（例如纯命令行场景传 PySide6）",
    )
    args = parser.parse_args(argv)

    skip = tuple(name.strip() for name in args.skip.split(",") if name.strip())
    return ensure(install=args.install, skip=skip)


if __name__ == "__main__":
    raise SystemExit(main())
