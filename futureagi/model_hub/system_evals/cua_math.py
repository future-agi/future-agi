"""Pure-Python geometry and trajectory matching helpers for CUA evaluations."""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

BBox = tuple[float, float, float, float]


def _finite_float(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"Invalid numeric value for {label}: {value!r}")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid numeric value for {label}: {value!r}") from exc
    if not math.isfinite(num):
        raise ValueError(f"Non-finite numeric value for {label}: {value!r}")
    return num


def parse_bbox(raw: Any, label: str = "bbox") -> BBox:
    """Normalize [x1, y1, x2, y2], {x1,y1,x2,y2}, or {x,y,width,height} to a BBox."""
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        x1, y1, x2, y2 = (_finite_float(v, label) for v in raw)
    elif isinstance(raw, dict):
        if all(k in raw for k in ("x1", "y1", "x2", "y2")):
            x1 = _finite_float(raw["x1"], f"{label}.x1")
            y1 = _finite_float(raw["y1"], f"{label}.y1")
            x2 = _finite_float(raw["x2"], f"{label}.x2")
            y2 = _finite_float(raw["y2"], f"{label}.y2")
        elif all(k in raw for k in ("x", "y", "width", "height")):
            x1 = _finite_float(raw["x"], f"{label}.x")
            y1 = _finite_float(raw["y"], f"{label}.y")
            w = _finite_float(raw["width"], f"{label}.width")
            h = _finite_float(raw["height"], f"{label}.height")
            if w < 0 or h < 0:
                raise ValueError(f"Malformed {label}: width and height must be >= 0")
            x2 = x1 + w
            y2 = y1 + h
        else:
            raise ValueError(f"Malformed {label}: unsupported dict keys")
    else:
        raise ValueError(f"Malformed {label}: expected 4-element list or bbox dict")

    if x2 < x1 or y2 < y1:
        raise ValueError(f"Malformed {label}: require x2 >= x1 and y2 >= y1")
    return (x1, y1, x2, y2)


def point_in_bbox(point: Any, bbox: Any) -> bool:
    """Return True when (x, y) lies inside or on the boundary of bbox."""
    if isinstance(point, (list, tuple)) and len(point) == 2:
        px = _finite_float(point[0], "point.x")
        py = _finite_float(point[1], "point.y")
    elif isinstance(point, dict) and "x" in point and "y" in point:
        px = _finite_float(point["x"], "point.x")
        py = _finite_float(point["y"], "point.y")
    else:
        raise ValueError("Malformed point: expected [x, y] or {'x': ..., 'y': ...}")

    x1, y1, x2, y2 = parse_bbox(bbox)
    return x1 <= px <= x2 and y1 <= py <= y2


def bbox_iou(pred_bbox: Any, target_bbox: Any) -> float:
    """Compute Intersection-over-Union in [0.0, 1.0] for two bounding boxes."""
    ax1, ay1, ax2, ay2 = parse_bbox(pred_bbox, "pred_bbox")
    bx1, by1, bx2, by2 = parse_bbox(target_bbox, "target_bbox")

    inter_w = max(0.0, min(ax2, bx2) - max(ax1, bx1))
    inter_h = max(0.0, min(ay2, by2) - max(ay1, by1))
    inter_area = inter_w * inter_h
    area_a = (ax2 - ax1) * (ay2 - ay1)
    area_b = (bx2 - bx1) * (by2 - by1)
    union_area = area_a + area_b - inter_area
    if union_area <= 0.0:
        return 0.0
    return max(0.0, min(1.0, inter_area / union_area))


def _tokenize_operation(op: Any, value: Any = None) -> list[str]:
    op_str = str(op or "").strip().lower()
    val_str = "" if value is None else str(value).strip().lower()
    combined = f"{op_str} {val_str}".strip()
    return re.findall(r"\w+", combined)


def operation_f1(
    pred_op: Any,
    expected_op: Any,
    pred_value: Any = None,
    expected_value: Any = None,
) -> float:
    """Compute Mind2Web-style token F1 over (operation, value)."""
    pred_tokens = _tokenize_operation(pred_op, pred_value)
    exp_tokens = _tokenize_operation(expected_op, expected_value)
    if not pred_tokens and not exp_tokens:
        return 1.0
    if not pred_tokens or not exp_tokens:
        return 0.0
    pred_counts = Counter(pred_tokens)
    exp_counts = Counter(exp_tokens)
    overlap = sum((pred_counts & exp_counts).values())
    if overlap == 0:
        return 0.0
    precision = overlap / len(pred_tokens)
    recall = overlap / len(exp_tokens)
    return (2.0 * precision * recall) / (precision + recall)


def _norm_str(val: Any) -> str:
    return "" if val is None else str(val).strip().lower()


def step_match(pred_step: dict[str, Any], expected_step: dict[str, Any]) -> bool:
    """Return True when predicted and expected CUA steps match on op, element, value."""
    pred_op = _norm_str(pred_step.get("op") or pred_step.get("action"))
    exp_op = _norm_str(expected_step.get("op") or expected_step.get("action"))
    if pred_op != exp_op:
        return False

    pred_el = _norm_str(pred_step.get("element") or pred_step.get("element_id"))
    exp_el = _norm_str(expected_step.get("element") or expected_step.get("element_id"))
    if exp_el and pred_el != exp_el:
        return False

    pred_val = _norm_str(pred_step.get("value"))
    exp_val = _norm_str(expected_step.get("value"))
    if exp_val and pred_val != exp_val:
        return False

    return True
