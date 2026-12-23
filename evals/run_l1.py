"""L1 元数据召回离线评测 CLI。

用法：
    uv run python -m evals.run_l1 --tag v0_baseline
    uv run python -m evals.run_l1 --tag exp1 --mode oracle
"""

from __future__ import annotations

import argparse
from pathlib import Path

from app.shared.async_runtime import run_async
from evals.harness.l1_runner import run_l1_evaluation


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dataset",
        type=Path,
        default=Path("evals/datasets/phase1_smoke.jsonl"),
    )
    parser.add_argument("--tag", default="v0_baseline")
    parser.add_argument(
        "--mode",
        choices=["oracle", "raw", "both"],
        default="both",
    )
    parser.add_argument("--limit-per-type", type=int, default=5)
    args = parser.parse_args()

    result = run_async(
        run_l1_evaluation(
            args.dataset,
            tag=args.tag,
            input_mode=args.mode,
            limit_per_type=args.limit_per_type,
        )
    )
    print(f"\n=== L1 评测完成: {result['eval_run_id']} ===")
    for mode, data in result["modes"].items():
        s = data["summary"]
        print(
            f"[{mode}] TableFull={s['table_full_hit_rate']:.1%} | "
            f"ColRecall={s['column_recall_mean']:.1%} | "
            f"MetricRecall={s['metric_recall_mean']:.1%} | "
            f"AvgCols={s['avg_returned_columns']} (bloat={s['avg_bloat_ratio']}x) | "
            f"EstTokens={s['avg_payload_est_tokens']} | "
            f"P95={s['p95_latency_ms']}ms"
        )
    print(f"结果已保存: {result['output_file']}")


if __name__ == "__main__":
    main()
