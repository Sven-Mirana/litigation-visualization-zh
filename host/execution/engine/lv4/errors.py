"""lv4 的全部异常类型。

规矩：引擎遇到不合格输入一律抛错（fail closed），不留半成品、不悄悄截断。
每个异常都带 problems（逐条中文说明），调用方可以原样展示给 root。
"""
from __future__ import annotations

from typing import Iterable


class LV4Error(Exception):
    """所有 lv4 异常的基类。problems 是逐条问题说明（中文）。"""

    def __init__(self, message: str, problems: Iterable[str] = ()):
        self.problems: tuple[str, ...] = tuple(problems)
        detail = "".join(f"\n  - {p}" for p in self.problems)
        super().__init__(message + detail)
        self.message = message


class FactsError(LV4Error):
    """事实表不合格：schema 不过、状态规则不过、引用断链、显示文字与来源原文对不上。"""


class SelectionError(LV4Error):
    """选图清单不合格：schema 不过，或与事实表对不上（记录不存在、版本不符等）。"""


class RefError(LV4Error):
    """引用写错：记录或字段不存在、字段不是字符串、格式化器不认识。"""


class ChromeError(LV4Error):
    """固定用语表的问题：键不存在，或词条里混进了案件事实（数字、案号、当事人名称等）。"""


class ProvenanceError(LV4Error):
    """文字来源不合规：图上文字既没有事实表引用也没有固定用语键，或排版意图/几何里夹带了自由文字。"""


class Overflow(LV4Error):
    """文字放不下（宽度、行数或高度超限）。绝不截断、不缩写、不缩字号，直接报错。"""

    def __init__(self, message: str, problems: Iterable[str] = (), *, text: str = "",
                 width: float | None = None, size: float | None = None,
                 max_lines: int | None = None, needed: float | None = None):
        super().__init__(message, problems)
        self.text = text
        self.width = width
        self.size = size
        self.max_lines = max_lines
        self.needed = needed


class StyleError(LV4Error):
    """风格令牌不合格：缺键、颜色写法不对、事实状态里带了颜色等。"""


class SceneError(LV4Error):
    """场景图元构造不合格（坐标非数、Path 用了不允许的命令、编号重复等）。"""


class IntentError(SceneError):
    """排版意图（模型给的 JSON）不合格：键不认识、取值不对、引用的记录不在本图里等。一律拒收，不留半成品。

    七种规则型排版模块共用（lv4/layouts/*）；是 SceneError 的子类，按 SceneError 捕获的旧代码照常工作。"""


class GeometryError(LV4Error):
    """自由型图的几何校验不过（lv4/free/validate.py 抛出；定义放在这里以便各模块共用）。"""


class ReconciliationError(LV4Error):
    """金额对不上账：各分项之和不等于总数。桑基图不画，建议改用标金额的箭头图（关系图）。"""

    def __init__(self, message: str, problems: Iterable[str] = (), *, suggestion: str = "relation"):
        super().__init__(message, problems)
        self.suggestion = suggestion


class CheckFailed(LV4Error):
    """check_scene 等检查器发现 error 级问题时，由 assert_clean 抛出。findings 为原始结果。"""

    def __init__(self, message: str, problems: Iterable[str] = (), *, findings=()):
        super().__init__(message, problems)
        self.findings = tuple(findings)
