"""对比两次 L1 或 L2 评测结果，生成 Markdown 对比表。

用法：
    uv run python -m evals.reports.diff_report evals/outputs/base.json evals/outputs/exp1.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def _fmt_delta(base: float | None, exp: float | None, *, pct: bool = False) -> str:
    if base is None or exp is None:
        return "-"
    diff = float(exp) - float(base)
    sign = "+" if diff > 0 else ""
    if pct:
        return f"{sign}{diff * 100:.1f}pp"
    return f"{sign}{diff:.1f}"


def build_l2_diff_markdown(base: dict[str, Any], exp: dict[str, Any]) -> str:
    """生成 L2 两次评测的 Markdown 对比报告。"""
    bs = base.get("summary") or {}
    es = exp.get("summary") or {}
    lines = [
        f"# L2 评测对比：{base.get('tag')} vs {exp.get('tag')}",
        "",
        "| 指标 | 基线 | 实验组 | 变化 |",
        "| --- | --- | --- | --- |",
        f"| Final EX | {bs.get('final_ex', 0):.1%} | {es.get('final_ex', 0):.1%} | {_fmt_delta(bs.get('final_ex'), es.get('final_ex'), pct=True)} |",
        f"| First-Pass EX | {bs.get('first_pass_ex', 0):.1%} | {es.get('first_pass_ex', 0):.1%} | {_fmt_delta(bs.get('first_pass_ex'), es.get('first_pass_ex'), pct=True)} |",
        f"| SQL Valid Rate | {bs.get('sql_valid_rate', 0):.1%} | {es.get('sql_valid_rate', 0):.1%} | {_fmt_delta(bs.get('sql_valid_rate'), es.get('sql_valid_rate'), pct=True)} |",
        f"| Budget Exceeded Rate | {bs.get('budget_exceeded_rate', 0):.1%} | {es.get('budget_exceeded_rate', 0):.1%} | {_fmt_delta(bs.get('budget_exceeded_rate'), es.get('budget_exceeded_rate'), pct=True)} |",
        f"| Avg Total Tokens | {bs.get('avg_total_tokens', 0)} | {es.get('avg_total_tokens', 0)} | {_fmt_delta(bs.get('avg_total_tokens'), es.get('avg_total_tokens'))} |",
        f"| Cache Hit Ratio | {bs.get('cache_hit_ratio', 0):.1%} | {es.get('cache_hit_ratio', 0):.1%} | {_fmt_delta(bs.get('cache_hit_ratio'), es.get('cache_hit_ratio'), pct=True)} |",
        f"| Avg Recall Tokens | {bs.get('avg_recall_payload_tokens', 0)} | {es.get('avg_recall_payload_tokens', 0)} | {_fmt_delta(bs.get('avg_recall_payload_tokens'), es.get('avg_recall_payload_tokens'))} |",
        f"| P95 Latency (s) | {bs.get('p95_latency_s', 0)} | {es.get('p95_latency_s', 0)} | {_fmt_delta(bs.get('p95_latency_s'), es.get('p95_latency_s'))} |",
    ]

    base_cases = {c["case_id"]: c for c in base.get("cases", [])}
    exp_cases = {c["case_id"]: c for c in exp.get("cases", [])}
    changes: list[str] = []
    for cid, bc in base_cases.items():
        ec = exp_cases.get(cid)
        if ec and bc["verdict"] != ec["verdict"]:
            changes.append(f"- `{cid}`: {bc['verdict']} -> {ec['verdict']}")
    if changes:
        lines.extend(["", "## 状态变化明细", *changes])
    return "\n".join(lines)


def build_l1_diff_markdown(base: dict[str, Any], exp: dict[str, Any]) -> str:
    """生成 L1 两次评测的 Markdown 对比报告。"""
    lines = [f"# L1 评测对比：{base.get('tag')} vs {exp.get('tag')}", ""]
    for mode in (base.get("modes") or {}):
        bs = (base["modes"].get(mode) or {}).get("summary") or {}
        es = ((exp.get("modes") or {}).get(mode) or {}).get("summary") or {}
        if not es:
            continue
        lines.extend(
            [
                f"## 模式：{mode}",
                "",
                "| 指标 | 基线 | 实验组 | 变化 |",
                "| --- | --- | --- | --- |",
                f"| Table Full-Hit | {bs.get('table_full_hit_rate', 0):.1%} | {es.get('table_full_hit_rate', 0):.1%} | {_fmt_delta(bs.get('table_full_hit_rate'), es.get('table_full_hit_rate'), pct=True)} |",
                f"| Column Recall | {bs.get('column_recall_mean', 0):.1%} | {es.get('column_recall_mean', 0):.1%} | {_fmt_delta(bs.get('column_recall_mean'), es.get('column_recall_mean'), pct=True)} |",
                f"| Avg Returned Cols | {bs.get('avg_returned_columns', 0)} | {es.get('avg_returned_columns', 0)} | {_fmt_delta(bs.get('avg_returned_columns'), es.get('avg_returned_columns'))} |",
                f"| Bloat Ratio | {bs.get('avg_bloat_ratio', 0)} | {es.get('avg_bloat_ratio', 0)} | {_fmt_delta(bs.get('avg_bloat_ratio'), es.get('avg_bloat_ratio'))} |",
                f"| Avg Est Tokens | {bs.get('avg_payload_est_tokens', 0)} | {es.get('avg_payload_est_tokens', 0)} | {_fmt_delta(bs.get('avg_payload_est_tokens'), es.get('avg_payload_est_tokens'))} |",
                "",
            ]
        )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("experiment", type=Path)
    args = parser.parse_args()

    base = json.loads(args.baseline.read_text(encoding="utf-8"))
    exp = json.loads(args.experiment.read_text(encoding="utf-8"))
    if "modes" in base:
        print(build_l1_diff_markdown(base, exp))
    else:
        print(build_l2_diff_markdown(base, exp))


if __name__ == "__main__":
    main()
