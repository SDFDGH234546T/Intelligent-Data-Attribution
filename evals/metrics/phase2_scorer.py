"""Phase 2 分析与可视化全链路确定性评分器。

3 层确定性校验（零 LLM Judge 噪声）：
1. 交付与产物完整性：Delivered、HTML 自包含校验 / 单图合法性校验、预算健康度；
2. 数值与结论事实对齐：基于 Doris 实查真值锚点（实体、数值多单位容差、方向词）；
3. 5 档最终判定：FULL_PASS / DEGRADED_PASS / ARTIFACT_FAIL / FACT_FAIL / RUNTIME_ERROR。
"""

from __future__ import annotations

import re
from typing import Any

_ARTIFACT_TAG_RE = re.compile(r"\[\[DATAAGENT_ARTIFACT:([^\]]+)\]\]")
_EXTERNAL_URL_RE = re.compile(
    r"""(?:src|href)\s*=\s*["']https?://""", re.IGNORECASE
)
_SCRIPT_TAG_RE = re.compile(r"<\s*script\b", re.IGNORECASE)
_PLACEHOLDER_RE = re.compile(r"\{\{[^{}]+\}\}")
_INTERNAL_PATH_RE = re.compile(r"/data/[0-9a-fA-F-]{8,}/")
_EMBEDDED_IMAGE_RE = re.compile(
    r"""(?:data:image/(?:png|jpeg|jpg|webp|svg\+xml);base64,|<\s*svg\b)""",
    re.IGNORECASE,
)
_PNG_HEADER = b"\x89PNG\r\n\x1a\n"
_NUMBER_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])([+-]?\d{1,3}(?:,\d{3})*(?:\.\d+)?|[+-]?\d+(?:\.\d+)?)\s*(亿|千万|百万|万|千|%)?"
)
_UNIT_MULTIPLIER: dict[str, float] = {
    "": 1.0,
    "千": 1_000.0,
    "万": 10_000.0,
    "百万": 1_000_000.0,
    "千万": 10_000_000.0,
    "亿": 100_000_000.0,
}


def extract_artifact_tags(text: str) -> list[str]:
    """提取最终回复中显式声明的 [[DATAAGENT_ARTIFACT:...]] 路径。"""
    return [m.group(1).strip() for m in _ARTIFACT_TAG_RE.finditer(text or "")]


def strip_html_for_fact_check(html: str) -> str:
    """去除 style 与 base64 图片负载，提取可读正文用于事实锚点匹配。"""
    cleaned = re.sub(r"<style\b[^>]*>.*?</style>", " ", html, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"data:image/[^;\"']+;base64,[A-Za-z0-9+/=\s]+", " ", cleaned)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def validate_html_artifact(html: str) -> dict[str, Any]:
    """对自包含 HTML 报告做静态确定性校验。"""
    issues: list[str] = []
    if not html or len(html.strip()) < 200:
        issues.append("html_empty_or_too_short")
    if not _EMBEDDED_IMAGE_RE.search(html):
        issues.append("missing_embedded_chart")
    if _EXTERNAL_URL_RE.search(html):
        issues.append("contains_external_resource_url")
    if _SCRIPT_TAG_RE.search(html):
        issues.append("contains_script_tag")
    if _PLACEHOLDER_RE.search(html):
        issues.append("contains_unreplaced_placeholder")
    visible_text = strip_html_for_fact_check(html)
    if _INTERNAL_PATH_RE.search(visible_text):
        issues.append("leaks_internal_data_path")
    return {
        "valid": len(issues) == 0,
        "issues": issues,
        "bytes": len(html.encode("utf-8")),
        "has_embedded_chart": bool(_EMBEDDED_IMAGE_RE.search(html)),
    }


def validate_chart_artifact(filename: str, content: bytes) -> dict[str, Any]:
    """校验单图产物（PNG 或 SVG）是否合法非空。"""
    issues: list[str] = []
    lower = filename.lower()
    if not content:
        issues.append("chart_file_empty")
    elif lower.endswith(".png"):
        if not content.startswith(_PNG_HEADER) or len(content) < 1024:
            issues.append("invalid_or_tiny_png")
    elif lower.endswith(".svg"):
        text = content.decode("utf-8", errors="ignore")
        if "<svg" not in text.lower():
            issues.append("invalid_svg")
    else:
        issues.append("unsupported_chart_format")
    return {
        "valid": len(issues) == 0,
        "issues": issues,
        "bytes": len(content),
        "filename": filename,
    }


def extract_numeric_values(text: str) -> list[float]:
    """从中文/数字混合文本中提取数值候选（自动处理千分位与万/亿等单位）。"""
    values: list[float] = []
    for match in _NUMBER_TOKEN_RE.finditer(text or ""):
        raw_num = match.group(1).replace(",", "")
        unit = match.group(2) or ""
        try:
            num = float(raw_num)
        except ValueError:
            continue
        if unit == "%":
            values.append(num)
            values.append(num / 100.0)
        else:
            values.append(num * _UNIT_MULTIPLIER.get(unit, 1.0))
    return values


def check_fact_anchors(
    corpus: str, fact_anchors: dict[str, Any]
) -> dict[str, Any]:
    """核对实体、数值（多单位容差）与方向词锚点。"""
    entities = fact_anchors.get("required_entities") or []
    numerics = fact_anchors.get("numeric_anchors") or []
    directions = fact_anchors.get("direction_anchors") or []

    details: list[dict[str, Any]] = []
    passed = 0
    total = 0

    for ent in entities:
        total += 1
        hit = ent in corpus
        if hit:
            passed += 1
        details.append({"type": "entity", "name": ent, "passed": hit})

    extracted_nums = extract_numeric_values(corpus)
    for item in numerics:
        total += 1
        target = float(item["value"])
        rel_tol = float(item.get("rel_tol", 0.01))
        abs_tol = float(item.get("abs_tol", max(1.0, abs(target) * rel_tol)))
        hit = any(
            abs(val - target) <= max(abs_tol, abs(target) * rel_tol)
            for val in extracted_nums
        )
        if hit:
            passed += 1
        details.append(
            {
                "type": "numeric",
                "name": item.get("name", str(target)),
                "target": target,
                "passed": hit,
            }
        )

    for item in directions:
        total += 1
        candidates = item.get("any_of") or []
        hit = any(token in corpus for token in candidates)
        if hit:
            passed += 1
        details.append(
            {
                "type": "direction",
                "name": item.get("name", "direction"),
                "passed": hit,
            }
        )

    recall = (passed / total) if total > 0 else 1.0
    return {
        "passed": passed,
        "total": total,
        "recall": round(recall, 4),
        "all_passed": passed == total,
        "details": details,
    }


def score_phase2_case(
    *,
    case: dict[str, Any],
    run_status: str,
    final_text: str,
    html_files: dict[str, str],
    chart_files: dict[str, bytes],
    budget_exceeded_agents: list[str],
) -> dict[str, Any]:
    """综合 3 层确定性指标，输出单题 5 档判定结果。"""
    expected = case.get("expected_artifact", "html")
    delivered = run_status == "ok" and bool((final_text or "").strip())
    artifact_tags = extract_artifact_tags(final_text)

    # 产物校验
    artifact_issues: list[str] = []
    artifact_pass = False
    primary_html_text = ""

    if expected == "html":
        if not html_files:
            artifact_issues.append("missing_html_file")
        else:
            # 优先校验在回复中引用的 HTML，否则取体积最大的 HTML
            chosen_name = next(
                (
                    name
                    for name in html_files
                    if any(name in tag or tag.endswith(name) for tag in artifact_tags)
                ),
                max(html_files.keys(), key=lambda k: len(html_files[k])),
            )
            primary_html_text = html_files[chosen_name]
            html_check = validate_html_artifact(primary_html_text)
            artifact_pass = html_check["valid"]
            artifact_issues.extend(html_check["issues"])
    elif expected == "chart":
        if not chart_files:
            artifact_issues.append("missing_chart_file")
        else:
            valid_charts = [
                validate_chart_artifact(name, data)
                for name, data in chart_files.items()
            ]
            if not any(c["valid"] for c in valid_charts):
                artifact_issues.append("no_valid_chart_file")
            if html_files:
                artifact_issues.append("unexpected_html_for_chart_only_task")
            artifact_pass = len(artifact_issues) == 0

    # 事实锚点校验（合并最终文字与 HTML 可见正文）
    corpus = (final_text or "") + "\n" + strip_html_for_fact_check(primary_html_text)
    facts = check_fact_anchors(corpus, case.get("fact_anchors") or {})
    has_budget_exceeded = len(budget_exceeded_agents) > 0

    # 5 档最终判定
    if not delivered:
        verdict = "RUNTIME_ERROR"
    elif not facts["all_passed"]:
        verdict = "FACT_FAIL"
    elif artifact_pass and not has_budget_exceeded:
        verdict = "FULL_PASS"
    elif (
        (expected == "html" and not html_files)
        or (expected == "chart" and not chart_files)
        or has_budget_exceeded
    ):
        # 事实全对，但因预算降级或漏产目标文件导致不完整
        verdict = "DEGRADED_PASS" if (artifact_pass or not html_files and not chart_files or has_budget_exceeded) else "ARTIFACT_FAIL"
        if not artifact_pass and (
            (expected == "html" and html_files)
            or (expected == "chart" and chart_files)
        ):
            verdict = "ARTIFACT_FAIL"
    else:
        verdict = "ARTIFACT_FAIL"

    return {
        "verdict": verdict,
        "delivered": delivered,
        "artifact_pass": artifact_pass,
        "artifact_issues": artifact_issues,
        "artifact_tags": artifact_tags,
        "html_file_count": len(html_files),
        "chart_file_count": len(chart_files),
        "budget_exceeded_agents": budget_exceeded_agents,
        "facts": facts,
    }
