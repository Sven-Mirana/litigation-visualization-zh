"""规则型排版（七种）：每个模块提供 layout(facts, view, intent, style, metrics=None) -> Scene（未收尾）。

  timeline 时间线、gantt 甘特、sequence 时序、waterfall 瀑布、sankey 桑基、trace_matrix 追溯矩阵、orgchart 组织结构

模型只给排版意图（lv4.intent/v0.1 JSON：分组、排序、强调、泳道这类结构，文字一律写引用或记录编号），
代码按数据精确排版。意图不合格抛 IntentError（lv4.errors，SceneError 的子类），夹带自由文字抛 ProvenanceError，
放不下抛 Overflow；不留半成品。

各模块在导入时用 checks.register_proportion 注册本图型的比例（或结构）检查。调用 checks.check_scene 之前必须先导入
对应的排版模块，否则瀑布、桑基、甘特（及按比例的时间线）会报 proportion.missing_checker。命令行流程用 load_all()
一次导入全部七个模块。本包导入时不加载子模块（避免循环导入，各模块也能单独测试）。
"""
from __future__ import annotations

import importlib
import json
from pathlib import Path
from types import ModuleType
from typing import Any

from ..errors import IntentError

INTENT_SCHEMA = "lv4.intent/v0.1"
RULE_TYPES = ("timeline", "gantt", "sequence", "waterfall", "sankey", "trace_matrix", "orgchart")


def layout_module(scene_type: str) -> ModuleType:
    """按图型取排版模块（第一次取时导入，同时注册该图型的比例检查）。"""
    if scene_type not in RULE_TYPES:
        raise IntentError(f"{scene_type!r} 不是规则型图（只有 {', '.join(RULE_TYPES)}）")
    return importlib.import_module(f"{__name__}.{scene_type}")


def load_all() -> tuple[ModuleType, ...]:
    """导入全部七个排版模块（注册全部比例检查）。返回模块元组，顺序同 RULE_TYPES。"""
    return tuple(layout_module(t) for t in RULE_TYPES)


def layout(facts, view, intent: Any, style, metrics=None):
    """按选图清单里这张图的类型分派到对应模块。返回未收尾的场景。"""
    return layout_module(view.type).layout(facts, view, intent, style, metrics)


def load_intent(path: str | Path) -> Any:
    """读排版意图 JSON。文件不存在返回 None（各模块按缺省排）；不是合法的 UTF-8 JSON 抛 IntentError。"""
    p = Path(path)
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise IntentError(f"排版意图 {p.name} 不是合法的 UTF-8 JSON", [str(exc)]) from None


__all__ = ["INTENT_SCHEMA", "RULE_TYPES", "IntentError", "layout", "layout_module", "load_all", "load_intent"]
