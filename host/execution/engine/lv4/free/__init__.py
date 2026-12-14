"""自由型图（relation 关系、venn 维恩、flowchart 流程、state 状态、swimlane 泳道）。

模型给几何（lv4.geometry/v0.1：只有坐标和引用，没有文字），代码校验（validate.validate_geometry）；
校验不过（或没给几何）就由代码兜底自动排版（fallback.auto_layout，产出同格式几何再走同一套校验）。

流程里的用法（cli 等）：

    from lv4.free import free_scene, load_geometry
    geo = load_geometry(geometry_dir / f"{view.view_id}.json")      # 没有文件返回 None
    res = free_scene(facts, view, geo, style, metrics)               # res.scene / res.source / res.problems
    scene = legend.finalize(res.scene, facts, view, style, metrics)  # 之后照常 check_scene → 渲染

几何文件约定放在 --geometry-dir 下、按 <view_id>.json 命名（tests/fixtures/synthetic/geometry/ 有样例，
bad/ 子目录里是应被拒的坏几何）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..errors import GeometryError
from .common import FREE_TYPES, GEOMETRY_SCHEMA, SCHEMA_PATH
from .fallback import auto_geometry, auto_layout
from .validate import validate_geometry

__all__ = ["FREE_TYPES", "GEOMETRY_SCHEMA", "SCHEMA_PATH", "FreeResult", "GeometryError", "auto_geometry",
           "auto_layout", "free_scene", "load_geometry", "validate_geometry"]


@dataclass(frozen=True)
class FreeResult:
    scene: Any                     # lv4.scene.Scene（未收尾）
    source: str                    # "geometry"（模型几何通过校验）或 "fallback"（兜底自动排版）
    problems: tuple[str, ...] = ()  # 模型几何被拒的理由（逐条中文），通过时为空


def load_geometry(path: str | Path) -> Any:
    """读几何 JSON。文件不存在返回 None（直接走兜底）；不是合法 JSON 抛 GeometryError。"""
    p = Path(path)
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GeometryError(f"几何文件 {p.name} 不是合法的 UTF-8 JSON", [str(exc)]) from None


def free_scene(facts, view, geometry, style, metrics=None) -> FreeResult:
    """有几何先校验，校验不过或没给几何就兜底自动排版。兜底也排不出来时照常抛错（不出半成品）。"""
    if geometry is not None:
        try:
            return FreeResult(validate_geometry(facts, view, geometry, style, metrics), "geometry", ())
        except GeometryError as exc:
            problems = exc.problems
    else:
        problems = ("没有提供几何，直接兜底自动排版",)
    return FreeResult(auto_layout(facts, view, style, metrics), "fallback", tuple(problems))
