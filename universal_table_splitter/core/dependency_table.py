"""运行时依赖清单的唯一事实来源。

本模块只含标准库导入与纯字面量数据，**不能**使用相对 import 或导入项目内模块：
``packaging/ensure_deps.py`` 会按文件路径直接加载它，以便在没装 pandas 的干净环境里
仍能校验依赖；``core/deps.py`` 则正常相对导入并复用同一份表与 ``is_available``。
"""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass


@dataclass(frozen=True)
class Dependency:
    module: str
    package: str
    feature_key: str = ""
    required: bool = False


DEPENDENCIES: tuple[Dependency, ...] = (
    Dependency("pandas", "pandas", "dep.pandas", required=True),
    Dependency("openpyxl", "openpyxl", "dep.openpyxl"),
    Dependency("xlrd", "xlrd", "dep.xlrd"),
    # 界面层用 PySide6：样式由 ui/theme.py 的全局 QSS 提供，拖放用 Qt 原生能力，
    # 因此不需要 ttkbootstrap / tkinterdnd2 这类第三方运行库。
    # 注意这里**不能**标成 required：cli.py 会调用 ensure_required()，
    # 标了会让"没装 PySide6 的纯命令行用户"直接跑不起来。
    Dependency("PySide6", "PySide6", "dep.pyside6"),
)


def is_available(module: str) -> bool:
    """不执行导入即可判断模块是否可用（避免引入导入副作用）。"""
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):  # 父包缺失等异常情况
        return False
