"""可选依赖自检。

在启动时一次性探测，缺失的能力在 UI 上提前说明——而不是等用户跑到一半才
因缺少 openpyxl 之类的依赖报错。
"""

from __future__ import annotations

from ..errors import DependencyError
from .dependency_table import DEPENDENCIES, Dependency, is_available

__all__ = ["DEPENDENCIES", "Dependency", "ensure_required", "is_available", "missing_dependencies"]


def missing_dependencies() -> tuple[Dependency, ...]:
    return tuple(dep for dep in DEPENDENCIES if not is_available(dep.module))


def ensure_required() -> None:
    """核心依赖缺失时立即给出可操作的提示。"""
    for dep in DEPENDENCIES:
        if dep.required and not is_available(dep.module):
            raise DependencyError(name=dep.module, hint=dep.package)
