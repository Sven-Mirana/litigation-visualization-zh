"""lv4：诉讼可视化 r4 出图引擎（核心层）。

硬规矩：图上每一处文字只能由代码从图用事实表（facts.json）原样取出，或取自固定用语表（styles/chrome.json）；
模型只给排版意图（规则型）或几何（自由型），其中文字一律写成引用。详见 ENGINE.md。
"""
__version__ = "0.3.0"

from .errors import (CheckFailed, ChromeError, FactsError, GeometryError, IntentError, LV4Error,  # noqa: E402
                     Overflow, ProvenanceError, ReconciliationError, RefError, SceneError, SelectionError,
                     StyleError)
from .model import (DateVal, Facts, Record, Selection, View, is_computed_reproducible, load_facts,  # noqa: E402
                    load_selection, parse_ref, title_text, visual_status)
from .measure import Metrics, default_metrics  # noqa: E402
from .style import Style, load_style  # noqa: E402

__all__ = [
    "__version__",
    "CheckFailed", "ChromeError", "FactsError", "GeometryError", "IntentError", "LV4Error", "Overflow",
    "ProvenanceError",
    "ReconciliationError", "RefError", "SceneError", "SelectionError", "StyleError",
    "DateVal", "Facts", "Record", "Selection", "View", "is_computed_reproducible", "load_facts", "load_selection",
    "parse_ref", "title_text", "visual_status", "Metrics", "default_metrics", "Style", "load_style",
]
