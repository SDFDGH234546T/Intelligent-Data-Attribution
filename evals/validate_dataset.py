"""校验评测集元数据引用与远程 Doris 金标 SQL 可用性。

用法：
    uv run python -m evals.validate_dataset --dataset evals/datasets/phase1_smoke.jsonl
    uv run python -m evals.validate_dataset --meta-only   # 仅本地校验 YAML 元数据，不连 Doris
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import text

from app.shared.async_runtime import run_async
from app.shared.clients.doris_client_manager import DorisClientManager
from app.shared.config.app_config import CONFIG_DIR, cfg


def load_dataset(path: Path) -> list[dict[str, Any]]:
    """逐行读取 JSONL 评测集。"""
    cases: list[dict[str, Any]] = []
    for line_no, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            cases.append(json.loads(stripped))
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{line_no} JSON 解析失败: {exc}") from exc
    return cases


def validate_metadata_references(
    cases: list[dict[str, Any]],
    meta_yaml_path: Path,
) -> list[str]:
    """校验每条样本的期望表/列/指标均存在于 conf/meta_config.yaml。"""
    meta = yaml.safe_load(meta_yaml_path.read_text(encoding="utf-8"))
    tables = {t["name"]: t for t in meta.get("tables", [])}
    columns = {
        (t["name"], c["name"])
        for t in meta.get("tables", [])
        for c in t.get("columns", [])
    }
    metrics = {m["name"] for m in meta.get("metrics", [])}

    errors: list[str] = []
    seen_ids: set[str] = set()
    for case in cases:
        cid = str(case.get("case_id") or "<missing>")
        if cid in seen_ids:
            errors.append(f"[{cid}] case_id 重复")
        seen_ids.add(cid)

        recall = case.get("expected_recall") or {}
        for t_name in recall.get("required_tables", []):
            if t_name not in tables:
                errors.append(f"[{cid}] 未知表: {t_name}")
        for pair in recall.get("required_columns", []):
            if len(pair) != 2 or (pair[0], pair[1]) not in columns:
                errors.append(f"[{cid}] 未知列: {pair}")
        for m_name in recall.get("required_metrics", []):
            if m_name not in metrics:
                errors.append(f"[{cid}] 未知指标: {m_name}")
    return errors


async def validate_gold_sqls_on_doris(cases: list[dict[str, Any]]) -> list[str]:
    """在远程 Doris 上逐条试跑 gold_sql，确认无报错且返回非空结果集。"""
    doris = DorisClientManager(cfg.doris)
    errors: list[str] = []
    try:
        async with doris.engine.connect() as conn:
            for case in cases:
                cid = str(case["case_id"])
                sql = str(case["gold_sql"])
                try:
                    result = await conn.execute(text(sql.replace(":", r"\:")))
                    rows = result.mappings().all()
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"[{cid}] Doris 执行失败: {type(exc).__name__}: {exc}")
                    continue
                if not rows:
                    errors.append(f"[{cid}] Doris 返回空结果集（请检查数据月份区间）")
                else:
                    print(f"[OK] {cid}: rows={len(rows)}, sample={dict(rows[0])}")
    finally:
        await doris.close()
    return errors


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dataset",
        type=Path,
        default=Path("evals/datasets/phase1_smoke.jsonl"),
        help="评测集 JSONL 路径",
    )
    parser.add_argument(
        "--meta-only",
        action="store_true",
        help="仅校验 conf/meta_config.yaml 引用，不连接远程 Doris",
    )
    args = parser.parse_args()

    cases = load_dataset(args.dataset)
    print(f"已加载样本 {len(cases)} 条: {args.dataset}")

    meta_errors = validate_metadata_references(cases, CONFIG_DIR / "meta_config.yaml")
    if meta_errors:
        for err in meta_errors:
            print(f"[META ERROR] {err}")
        raise SystemExit(1)
    print("元数据引用校验通过 (0 errors)")

    if args.meta_only:
        return

    doris_errors = run_async(validate_gold_sqls_on_doris(cases))
    if doris_errors:
        for err in doris_errors:
            print(f"[DORIS ERROR] {err}")
        raise SystemExit(1)
    print("全部金标 SQL 在 Doris 上校验通过且返回非空结果")


if __name__ == "__main__":
    main()
