#!/usr/bin/env python3
"""ccp_report.py — Daily quality & speed report built from the unified ledger.

Compares a target UTC day against the preceding 7-day baseline to surface:
  * availability, error buckets (401/402/429/5xx), and fallback rate
  * decode tok/s and TTFT p50/p95 regression (>30% worse than baseline)
  * cache hit rate, reasoning share, and caller source breakdown
  * factual Trae (:4100) adapter summary from usage_trae.jsonl (never double-counted)
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BRIDGE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BRIDGE_DIR))

from usage_ledger import (  # noqa: E402
    aggregate,
    filter_records,
    is_error_record,
    load_provider_map,
    normalize_record,
    percentile,
    read_ledger,
    sort_keys,
    stats_summary,
)

DEFAULT_LEDGER = Path.home() / ".local" / "state" / "ccp" / "usage.jsonl"
DEFAULT_TRAE_LEDGER = Path.home() / ".local" / "state" / "ccp" / "usage_trae.jsonl"


def _error_bucket(status: Any) -> str:
    if not isinstance(status, int):
        return "other"
    if status == 401:
        return "401_auth"
    if status == 402:
        return "402_balance"
    if status == 429:
        return "429_quota"
    if 400 <= status < 500:
        return f"{status}_client"
    if status >= 500:
        return "5xx_upstream"
    return "other"


def _delta_pct(cur: float | None, base: float | None) -> float | None:
    if cur is None or base is None or base <= 0:
        return None
    return round(100.0 * (cur - base) / base, 1)


def build_daily_report(
    ledger_path: Path | str = DEFAULT_LEDGER,
    *,
    day: str | None = None,
    exclude_probes: bool = True,
    trae_ledger_path: Path | str = DEFAULT_TRAE_LEDGER,
) -> dict[str, Any]:
    target_day = day or datetime.now(timezone.utc).date().isoformat()
    try:
        target_dt = date.fromisoformat(target_day)
    except ValueError:
        target_dt = datetime.now(timezone.utc).date()
        target_day = target_dt.isoformat()

    base_start = (target_dt - timedelta(days=7)).isoformat()
    base_end = (target_dt - timedelta(days=1)).isoformat()

    pmap = load_provider_map()
    all_raw = read_ledger(ledger_path)
    all_norm = filter_records(
        [normalize_record(r, pmap) for r in all_raw],
        exclude_probes=exclude_probes,
    )

    day_recs = [r for r in all_norm if (r.get("ts") or "")[:10] == target_day]
    base_recs = [r for r in all_norm if base_start <= (r.get("ts") or "")[:10] <= base_end]

    day_summary = stats_summary(day_recs, pmap)
    base_summary = stats_summary(base_recs, pmap)

    err_buckets: Counter[str] = Counter()
    err_models: Counter[str] = Counter()
    fb_models: Counter[str] = Counter()
    for r in day_recs:
        if is_error_record(r):
            err_buckets[_error_bucket(r.get("status"))] += 1
            err_models[f"{r.get('status') or 'err'} {r.get('model') or 'unknown'}"] += 1
        if (r.get("attempted_fallbacks") or 0) > 0:
            fb_models[str(r.get("model") or "unknown")] += 1

    day_models = aggregate(day_recs, "model", pmap)
    base_models = aggregate(base_recs, "model", pmap)

    model_rows = []
    findings: list[dict[str, str]] = []
    for m in sort_keys(day_models, "model"):
        cur = day_models[m].as_dict()
        prev = base_models[m].as_dict() if m in base_models else {}
        ttft_delta = _delta_pct(cur.get("ttft_ms_p95"), prev.get("ttft_ms_p95"))
        tps_delta = _delta_pct(cur.get("decode_tps_p50"), prev.get("decode_tps_p50"))
        ok_rate = (
            round(100.0 * (cur["requests"] - cur["errors"]) / cur["requests"], 1)
            if cur["requests"]
            else 100.0
        )
        regressed = False
        if ttft_delta is not None and ttft_delta >= 30.0 and cur["requests"] >= 3:
            regressed = True
            findings.append(
                {
                    "severity": "warn",
                    "code": "ttft_regression",
                    "message": f"{m} 的 TTFT p95 较近 7 日基线变慢 +{ttft_delta:.0f}%（{cur['ttft_ms_p95']:.0f}ms vs {prev['ttft_ms_p95']:.0f}ms）",
                }
            )
        if tps_delta is not None and tps_delta <= -30.0 and cur["tps_sample_count"] >= 3:
            regressed = True
            findings.append(
                {
                    "severity": "warn",
                    "code": "tps_drop",
                    "message": f"{m} 的解码速度 TPS p50 较近 7 日基线下降 {tps_delta:.0f}%（{cur['decode_tps_p50']:.1f} vs {prev['decode_tps_p50']:.1f} tok/s）",
                }
            )
        model_rows.append(
            {
                "key": m,
                "ok_rate_pct": ok_rate,
                "ttft_p95_delta_pct": ttft_delta,
                "tps_p50_delta_pct": tps_delta,
                "regressed": regressed,
                **cur,
            }
        )

    for ek, cnt in err_models.most_common(5):
        findings.append(
            {
                "severity": "error",
                "code": "http_error",
                "message": f"{ek} 出现 {cnt} 次失败",
            }
        )
    for fm, cnt in fb_models.most_common(5):
        findings.append(
            {
                "severity": "warn",
                "code": "fallback",
                "message": f"{fm} 今日触发 {cnt} 次 fallback 降级",
            }
        )
    if day_summary["requests"] > 0 and base_summary["requests"] >= 5:
        hit_diff = day_summary["cache_hit_pct"] - base_summary["cache_hit_pct"]
        if hit_diff <= -15.0:
            findings.append(
                {
                    "severity": "warn",
                    "code": "cache_drop",
                    "message": f"缓存命中率较基线下降 {abs(hit_diff):.1f}%（{day_summary['cache_hit_pct']:.1f}% vs {base_summary['cache_hit_pct']:.1f}%）",
                }
            )

    req_count = day_summary["requests"]
    err_count = day_summary["errors"]
    ok_rate_all = round(100.0 * (req_count - err_count) / req_count, 2) if req_count else 100.0
    fb_rate = round(100.0 * day_summary["fallbacks"] / req_count, 2) if req_count else 0.0

    # Grade: calm, honest heuristic.
    if req_count == 0:
        grade = "idle"
    elif ok_rate_all < 95.0 or err_count >= 5:
        grade = "degraded"
    elif any(f["severity"] == "warn" for f in findings) or fb_rate >= 5.0:
        grade = "watch"
    else:
        grade = "healthy"

    # Separate Trae adapter ledger (no double-counting with bridge :4000).
    trae_raw = read_ledger(trae_ledger_path)
    trae_day = [r for r in trae_raw if (r.get("ts") or "")[:10] == target_day]
    trae_summary = stats_summary(trae_day, pmap) if trae_day else None

    by_source = aggregate(day_recs, "source", pmap)
    available_days = sorted({(r.get("ts") or "")[:10] for r in all_norm if (r.get("ts") or "")[:10]}, reverse=True)[:30]

    return {
        "api_version": "v1",
        "day": target_day,
        "baseline_window": f"{base_start} .. {base_end}",
        "exclude_probes": exclude_probes,
        "grade": grade,
        "ok_rate_pct": ok_rate_all,
        "fallback_rate_pct": fb_rate,
        "summary": day_summary,
        "baseline": base_summary,
        "error_buckets": dict(err_buckets),
        "models": model_rows,
        "by_source": [{"key": k, **by_source[k].as_dict()} for k in sort_keys(by_source, "source")],
        "findings": findings,
        "trae_adapter": trae_summary,
        "available_days": available_days,
    }


def render_markdown(rep: dict[str, Any]) -> str:
    s = rep["summary"]
    lines = [
        f"# ccp 每日质量报告 · {rep['day']} (UTC)",
        "",
        f"- 状态：**{rep['grade']}** | 请求：**{s['requests']}** | 成功率：**{rep['ok_rate_pct']:.2f}%** | Fallback 率：**{rep['fallback_rate_pct']:.2f}%**",
        f"- Token：Fresh `{s['input_tokens']:,}` / Cache `{s['cache_read_input_tokens']:,}` (`{s['cache_hit_pct']:.1f}%`) / Output `{s['output_tokens']:,}` (reasoning `{s['reasoning_tokens']:,}`)",
        f"- 速度：Decode TPS p50 **`{s['decode_tps_p50'] if s['decode_tps_p50'] is not None else '—'}`** tok/s | TTFT p50/p95 `{(s['latency'].get('ttft_ms') or {}).get('p50', '—')}` / `{(s['latency'].get('ttft_ms') or {}).get('p95', '—')}` ms",
        f"- 基线窗口：`{rep['baseline_window']}` | 过滤探针：`{rep['exclude_probes']}`",
    ]
    if rep["findings"]:
        lines += ["", "## 异常与建议"]
        for f in rep["findings"]:
            mark = "✗" if f["severity"] == "error" else "⚠"
            lines.append(f"- {mark} {f['message']}")
    if rep["models"]:
        lines += ["", "## 模型明细", "", "| 模型 | Req | 成功率 | TTFT p95 | TPS p50 | Cache% | Total |", "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |"]
        for m in rep["models"][:15]:
            t95 = f"{m['ttft_ms_p95']:.0f}ms" if m.get("ttft_ms_p95") is not None else "—"
            tps = f"{m['decode_tps_p50']:.1f}" if m.get("decode_tps_p50") is not None else "—"
            lines.append(f"| `{m['key']}` | {m['requests']} | {m['ok_rate_pct']:.1f}% | {t95} | {tps} | {m['cache_hit_pct']:.0f}% | {m['total']:,} |")
    if rep.get("trae_adapter"):
        ts = rep["trae_adapter"]
        lines += ["", f"## Trae 适配器 (:4100 独立账本)", f"- 今日 {ts['requests']} 次请求 / {ts['total']:,} tokens（不与 :4000 重复计数）"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ccp report", description="Daily quality and speed report.")
    p.add_argument("--path", default=str(DEFAULT_LEDGER), help="bridge ledger path")
    p.add_argument("--trae-path", default=str(DEFAULT_TRAE_LEDGER), help="Trae adapter ledger path")
    p.add_argument("--day", default=None, help="UTC date YYYY-MM-DD (default: today UTC)")
    p.add_argument("--yesterday", action="store_true", help="report yesterday (UTC)")
    p.add_argument("--include-probes", action="store_true", help="include ccp-ping probe traffic")
    p.add_argument("--json", action="store_true", help="machine-readable JSON")
    p.add_argument("--markdown", action="store_true", help="markdown format")
    args = p.parse_args(argv)

    day = args.day
    if args.yesterday:
        day = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()

    rep = build_daily_report(
        args.path,
        day=day,
        exclude_probes=not args.include_probes,
        trae_ledger_path=args.trae_path,
    )
    if args.json:
        print(json.dumps(rep, indent=2, ensure_ascii=False))
        return 0
    print(render_markdown(rep))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
