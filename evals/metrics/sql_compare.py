"""SQL 执行结果集规范化比对（Execution Accuracy, EX）。"""

from __future__ import annotations

import itertools
import math
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any


@dataclass(frozen=True, slots=True)
class SqlCompareResult:
    """两条 SQL 执行结果的比对结论。"""

    match: bool
    status: str  # EX_PASS / EX_PASS_COL_REORDERED / WRONG_RESULT
    detail: str
    subset_match: bool = False


def normalize_cell(value: Any) -> Any:
    """将数据库单元格规范化为可哈希且跨类型可比的值。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, Decimal)):
        num = float(value)
        if math.isnan(num):
            return "NaN"
        # 四舍五入到 4 位小数以兼容浮点/Decimal 精度微差
        return round(num, 4)
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace").strip()
    return str(value).strip()


def _cells_equal(a: Any, b: Any, *, abs_tol: float = 1e-4, rel_tol: float = 1e-4) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        if isinstance(a, bool) or isinstance(b, bool):
            return a is b
        return math.isclose(float(a), float(b), rel_tol=rel_tol, abs_tol=abs_tol)
    return a == b


def _rows_match(
    gold_rows: list[tuple[Any, ...]],
    pred_rows: list[tuple[Any, ...]],
    *,
    order_sensitive: bool,
) -> bool:
    if len(gold_rows) != len(pred_rows):
        return False
    if order_sensitive:
        return all(
            len(g_row) == len(p_row)
            and all(_cells_equal(g, p) for g, p in zip(g_row, p_row, strict=True))
            for g_row, p_row in zip(gold_rows, pred_rows, strict=True)
        )
    return Counter(gold_rows) == Counter(pred_rows)


def compare_result_sets(
    gold_cols: tuple[str, ...],
    gold_rows_raw: list[tuple[Any, ...]],
    pred_cols: tuple[str, ...],
    pred_rows_raw: list[tuple[Any, ...]],
    *,
    order_sensitive: bool = False,
) -> SqlCompareResult:
    """分层规范化比对金标 SQL 与预测 SQL 的结果集。"""
    gold_rows = [tuple(normalize_cell(v) for v in row) for row in gold_rows_raw]
    pred_rows = [tuple(normalize_cell(v) for v in row) for row in pred_rows_raw]

    if len(gold_rows) != len(pred_rows):
        return SqlCompareResult(
            match=False,
            status="WRONG_RESULT",
            detail=f"行数不符: gold={len(gold_rows)}, pred={len(pred_rows)}",
        )

    if len(gold_cols) == len(pred_cols):
        if _rows_match(gold_rows, pred_rows, order_sensitive=order_sensitive):
            return SqlCompareResult(
                match=True,
                status="EX_PASS",
                detail="结果集完全一致",
            )
        # 列数较小（<= 6）时尝试按列重排匹配（不强求 SELECT 列顺序一致）
        if 1 < len(gold_cols) <= 6:
            for perm in itertools.permutations(range(len(pred_cols))):
                if perm == tuple(range(len(pred_cols))):
                    continue
                reordered = [tuple(row[i] for i in perm) for row in pred_rows]
                if _rows_match(gold_rows, reordered, order_sensitive=order_sensitive):
                    return SqlCompareResult(
                        match=True,
                        status="EX_PASS_COL_REORDERED",
                        detail="列重排后结果集一致",
                    )
        return SqlCompareResult(
            match=False,
            status="WRONG_RESULT",
            detail=f"列数一致({len(gold_cols)})但数据值或顺序不匹配",
        )

    # 诊断：若预测 SQL 多选了辅助展示列，检查金标列是否为其子集（含列重排）
    subset_match = False
    if len(pred_cols) > len(gold_cols):
        if math.perm(len(pred_cols), len(gold_cols)) <= 5000:
            idx_iter = itertools.permutations(range(len(pred_cols)), len(gold_cols))
        elif math.comb(len(pred_cols), len(gold_cols)) <= 2000:
            idx_iter = itertools.combinations(range(len(pred_cols)), len(gold_cols))
        else:
            idx_iter = ()
        for cols_idx in idx_iter:
            projected = [tuple(row[i] for i in cols_idx) for row in pred_rows]
            if _rows_match(gold_rows, projected, order_sensitive=order_sensitive):
                subset_match = True
                break

    return SqlCompareResult(
        match=False,
        status="WRONG_RESULT",
        detail=f"列数不符: gold={len(gold_cols)}, pred={len(pred_cols)}",
        subset_match=subset_match,
    )
