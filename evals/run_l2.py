"""L2 端到端 Text-to-SQL 评测 CLI（Planner ≤ 1, Explorer ≤ 5，最多 3 次纠错重试）。

用法：
    uv run python -m evals.run_l2 --tag v0_baseline
    uv run python -m evals.run_l2 --tag exp1 --limit 5
"""

from __future__ import annotations

import argparse
from pathlib import Path

from app.shared.async_runtime import run_async
from evals.harness.l2_runner import run_l2_evaluation


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dataset",
        type=Path,
        default=Path("evals/datasets/phase1_smoke.jsonl"),
    )
    parser.add_argument("--tag", default="v0_baseline")
    parser.add_argument("--explorer-max-calls", type=int, default=5)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument(
        "--resume",
        type=Path,
        default=None,
        help="从已有 L2 输出 JSON 断点续跑（跳过无 run_error 的已完成题）",
    )
    args = parser.parse_args()

    result = run_async(
        run_l2_evaluation(
            args.dataset,
            tag=args.tag,
            explorer_max_calls=args.explorer_max_calls,
            limit=args.limit,
            resume_from=args.resume,
        )
    )
    s = result["summary"]
    print(f"\n=== L2 评测完成: {result['eval_run_id']} ===")
    print(
        f"StrictEX={s['final_ex']:.1%} | "
        f"CleanPass={s.get('clean_pass_rate', 0.0):.1%} | "
        f"Delivered={s.get('delivered_rate', 0.0):.1%} | "
        f"EarlyStop={s.get('early_stop_rate', 0.0):.1%} | "
        f"FirstPass={s['first_pass_ex']:.1%} | Retry={s['retry_pass_rate']:.1%} | "
        f"ValidSQL={s['sql_valid_rate']:.1%} | "
        f"NoSQLBudget={s.get('budget_exceeded_no_sql_rate', s['budget_exceeded_rate']):.1%} | "
        f"AvgTokens={s['avg_total_tokens']} (cache={s['cache_hit_ratio']:.1%}) | "
        f"AvgRounds={s['avg_llm_rounds']} | "
        f"P95={s['p95_latency_s']}s"
    )
    print(f"结果已保存: {result['output_file']}")


if __name__ == "__main__":
    main()
