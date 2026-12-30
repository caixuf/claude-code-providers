#!/usr/bin/env python3
"""ccp_report.py — Daily / Weekly / Monthly quality & speed report.

Compares a target Shanghai-time (UTC+8) period against its baseline:
  * day   (YYYY-MM-DD) vs preceding 7-day window
  * week  (YYYY-Www)   vs preceding ISO week
  * month (YYYY-MM)    vs preceding calendar month

Surfaces availability, error buckets (401/402/429/5xx), fallback rate,
decode tok/s and TTFT p95 regressions (>30%), cache hit drops, caller source
breakdown, daily trend series, and independent Trae (:4100) adapter counts.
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
    SHANGHAI_TZ,
    aggregate,
    filter_records,
    is_error_record,
    load_provider_map,
    normalize_record,
    read_ledger,
    shanghai_day,
    sort_keys,
    stats_summary,
)

DEFAULT_LEDGER = Path.home() / ".local" / "state" / "ccp" / "usage.jsonl"
DEFAULT_TRAE_LEDGER = Path.home() / ".local" / "state" / "ccp" / "usage_trae.jsonl"

_PERIOD_TITLES = {
    "day": "每日质量报告",
    "week": "每周质量报告",
    "month": "每月质量报告",
}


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


def _iso_week_key(d: date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def _parse_week_bounds(key: str) -> tuple[date, date]:
    y_s, w_s = key.split("-W", 1)
    start = date.fromisocalendar(int(y_s), int(w_s), 1)
    return start, start + timedelta(days=6)


def _month_bounds(year: int, month: int) -> tuple[date, date]:
    start = date(year, month, 1)
    if month == 12:
        nxt = date(year + 1, 1, 1)
    else:
        nxt = date(year, month + 1, 1)
    return start, nxt - timedelta(days=1)


def _resolve_period(period: str, key: str | None) -> tuple[str, str, str, str, str, str]:
    """Return (norm_period, cur_key, cur_start, cur_end, base_start, base_end)."""
    p = period if period in ("day", "week", "month") else "day"
    today = datetime.now(SHANGHAI_TZ).date()

    if p == "day":
        try:
            d = date.fromisoformat(key) if key else today
        except ValueError:
            d = today
        b_start = (d - timedelta(days=7)).isoformat()
        b_end = (d - timedelta(days=1)).isoformat()
        return p, d.isoformat(), d.isoformat(), d.isoformat(), b_start, b_end

    if p == "week":
        cur_k = key or _iso_week_key(today)
        try:
            ws, we = _parse_week_bounds(cur_k)
        except Exception:
            cur_k = _iso_week_key(today)
            ws, we = _parse_week_bounds(cur_k)
        bs = ws - timedelta(days=7)
        be = ws - timedelta(days=1)
        return p, cur_k, ws.isoformat(), we.isoformat(), bs.isoformat(), be.isoformat()

    # month
    cur_k = key or today.strftime("%Y-%m")
    try:
        ys, ms = cur_k.split("-", 1)
        y, m = int(ys), int(ms)
        ms_d, me_d = _month_bounds(y, m)
    except Exception:
        y, m = today.year, today.month
        cur_k = today.strftime("%Y-%m")
        ms_d, me_d = _month_bounds(y, m)
    py, pm = (y - 1, 12) if m == 1 else (y, m - 1)
    bs_d, be_d = _month_bounds(py, pm)
    return p, cur_k, ms_d.isoformat(), me_d.isoformat(), bs_d.isoformat(), be_d.isoformat()


def _period_key_of(ts: str, period: str) -> str:
    dstr = shanghai_day(ts)
    if len(dstr) < 10 or dstr == "unknown":
        return ""
    if period == "day":
        return dstr
    if period == "month":
        return dstr[:7]
    try:
        return _iso_week_key(date.fromisoformat(dstr))
    except ValueError:
        return ""


def build_period_report(
    ledger_path: Path | str = DEFAULT_LEDGER,
    *,
    period: str = "day",
    key: str | None = None,
    exclude_probes: bool = True,
    trae_ledger_path: Path | str = DEFAULT_TRAE_LEDGER,
) -> dict[str, Any]:
    norm_p, cur_k, cur_start, cur_end, base_start, base_end = _resolve_period(period, key)

    pmap = load_provider_map()
    all_raw = read_ledger(ledger_path)
    all_norm = filter_records(
        [normalize_record(r, pmap) for r in all_raw],
        exclude_probes=exclude_probes,
    )

    cur_recs = [r for r in all_norm if cur_start <= shanghai_day(r.get("ts") or "") <= cur_end]
    base_recs = [r for r in all_norm if base_start <= shanghai_day(r.get("ts") or "") <= base_end]

    cur_summary = stats_summary(cur_recs, pmap)
    base_summary = stats_summary(base_recs, pmap)

    err_buckets: Counter[str] = Counter()
    err_models: Counter[str] = Counter()
    fb_models: Counter[str] = Counter()
    for r in cur_recs:
        if is_error_record(r):
            err_buckets[_error_bucket(r.get("status"))] += 1
            err_models[f"{r.get('status') or 'err'} {r.get('model') or 'unknown'}"] += 1
        if (r.get("attempted_fallbacks") or 0) > 0:
            fb_models[str(r.get("model") or "unknown")] += 1

    cur_models = aggregate(cur_recs, "model", pmap)
    base_models = aggregate(base_recs, "model", pmap)

    model_rows = []
    findings: list[dict[str, str]] = []
    for m in sort_keys(cur_models, "model"):
        cur = cur_models[m].as_dict()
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
                    "message": f"{m} 的 TTFT p95 较基线变慢 +{ttft_delta:.0f}%（{cur['ttft_ms_p95']:.0f}ms vs {prev['ttft_ms_p95']:.0f}ms）",
                }
            )
        if tps_delta is not None and tps_delta <= -30.0 and cur["tps_sample_count"] >= 3:
            regressed = True
            findings.append(
                {
                    "severity": "warn",
                    "code": "tps_drop",
                    "message": f"{m} 的解码速度 TPS p50 较基线下降 {tps_delta:.0f}%（{cur['decode_tps_p50']:.1f} vs {prev['decode_tps_p50']:.1f} tok/s）",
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
                "message": f"{fm} 本周期触发 {cnt} 次 fallback 降级",
            }
        )
    if cur_summary["requests"] > 0 and base_summary["requests"] >= 5:
        hit_diff = cur_summary["cache_hit_pct"] - base_summary["cache_hit_pct"]
        if hit_diff <= -15.0:
            findings.append(
                {
                    "severity": "warn",
                    "code": "cache_drop",
                    "message": f"缓存命中率较基线下降 {abs(hit_diff):.1f}%（{cur_summary['cache_hit_pct']:.1f}% vs {base_summary['cache_hit_pct']:.1f}%）",
                }
            )

    req_count = cur_summary["requests"]
    err_count = cur_summary["errors"]
    ok_rate_all = round(100.0 * (req_count - err_count) / req_count, 2) if req_count else 100.0
    fb_rate = round(100.0 * cur_summary["fallbacks"] / req_count, 2) if req_count else 0.0

    if req_count == 0:
        grade = "idle"
    elif ok_rate_all < 95.0 or err_count >= 5:
        grade = "degraded"
    elif any(f["severity"] == "warn" for f in findings) or fb_rate >= 5.0:
        grade = "watch"
    else:
        grade = "healthy"

    # Separate Trae adapter ledger (never double-counted with :4000).
    trae_raw = read_ledger(trae_ledger_path)
    trae_cur = [r for r in trae_raw if cur_start <= shanghai_day(r.get("ts") or "") <= cur_end]
    trae_summary = stats_summary(trae_cur, pmap) if trae_cur else None

    by_source = aggregate(cur_recs, "source", pmap)
    by_day = aggregate(cur_recs, "day", pmap)
    available_keys = sorted(
        {pk for r in all_norm if (pk := _period_key_of(r.get("ts") or "", norm_p))},
        reverse=True,
    )[:36]
    if cur_k not in available_keys:
        available_keys.insert(0, cur_k)

    return {
        "api_version": "v1",
        "period": norm_p,
        "key": cur_k,
        "day": cur_k,  # backward-compat alias for callers expecting `day`
        "title": _PERIOD_TITLES[norm_p],
        "window": f"{cur_start} .. {cur_end}" if cur_start != cur_end else cur_start,
        "baseline_window": f"{base_start} .. {base_end}",
        "exclude_probes": exclude_probes,
        "grade": grade,
        "ok_rate_pct": ok_rate_all,
        "fallback_rate_pct": fb_rate,
        "summary": cur_summary,
        "baseline": base_summary,
        "error_buckets": dict(err_buckets),
        "by_day": [{"key": k, **by_day[k].as_dict()} for k in sort_keys(by_day, "day")],
        "models": model_rows,
        "by_source": [{"key": k, **by_source[k].as_dict()} for k in sort_keys(by_source, "source")],
        "findings": findings,
        "trae_adapter": trae_summary,
        "available_keys": available_keys,
        "available_days": available_keys,  # backward-compat alias
    }


def build_daily_report(
    ledger_path: Path | str = DEFAULT_LEDGER,
    *,
    day: str | None = None,
    exclude_probes: bool = True,
    trae_ledger_path: Path | str = DEFAULT_TRAE_LEDGER,
) -> dict[str, Any]:
    return build_period_report(
        ledger_path,
        period="day",
        key=day,
        exclude_probes=exclude_probes,
        trae_ledger_path=trae_ledger_path,
    )


def render_markdown(rep: dict[str, Any]) -> str:
    s = rep["summary"]
    title = rep.get("title") or _PERIOD_TITLES.get(rep.get("period", "day"), "质量报告")
    ttft = s["latency"].get("ttft_ms") or {}
    lines = [
        f"# ccp {title} · {rep.get('key') or rep.get('day')} (UTC+8 上海)",
        "",
        f"- 周期：`{rep.get('window')}` | 基线：`{rep['baseline_window']}` | 过滤探针：`{rep['exclude_probes']}`",
        f"- 状态：**{rep['grade']}** | 请求：**{s['requests']}** | 成功率：**{rep['ok_rate_pct']:.2f}%** | Fallback 率：**{rep['fallback_rate_pct']:.2f}%**",
        f"- Token：Fresh `{s['input_tokens']:,}` / Cache `{s['cache_read_input_tokens']:,}` (`{s['cache_hit_pct']:.1f}%`) / Output `{s['output_tokens']:,}` (reasoning `{s['reasoning_tokens']:,}`)",
        f"- 速度：Decode TPS p50 **`{s['decode_tps_p50'] if s['decode_tps_p50'] is not None else '—'}`** tok/s | TTFT p50/p95 `{ttft.get('p50', '—')}` / `{ttft.get('p95', '—')}` ms",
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
        lines += ["", "## Trae 适配器 (:4100 独立账本)", f"- 本周期 {ts['requests']} 次请求 / {ts['total']:,} tokens（不与 :4000 重复计数）"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ccp report", description="Daily / weekly / monthly quality report.")
    p.add_argument("--path", default=str(DEFAULT_LEDGER), help="bridge ledger path")
    p.add_argument("--trae-path", default=str(DEFAULT_TRAE_LEDGER), help="Trae adapter ledger path")
    p.add_argument("--period", choices=("day", "week", "month"), default="day")
    p.add_argument("--key", default=None, help="target period key (YYYY-MM-DD, YYYY-Www, YYYY-MM)")
    p.add_argument("--day", default=None, help="Shanghai date YYYY-MM-DD (UTC+8)")
    p.add_argument("--yesterday", action="store_true", help="report yesterday (Shanghai time)")
    p.add_argument("--week", nargs="?", const="", default=None, help="weekly report (optional YYYY-Www)")
    p.add_argument("--month", nargs="?", const="", default=None, help="monthly report (optional YYYY-MM)")
    p.add_argument("--include-probes", action="store_true", help="include ccp-ping probe traffic")
    p.add_argument("--json", action="store_true", help="machine-readable JSON")
    p.add_argument("--markdown", action="store_true", help="markdown format")
    args = p.parse_args(argv)

    period = args.period
    key = args.key or args.day
    if args.week is not None:
        period = "week"
        key = args.week or None
    elif args.month is not None:
        period = "month"
        key = args.month or None
    elif args.yesterday:
        period = "day"
        key = (datetime.now(SHANGHAI_TZ).date() - timedelta(days=1)).isoformat()

    rep = build_period_report(
        args.path,
        period=period,
        key=key,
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
