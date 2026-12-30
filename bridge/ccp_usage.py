#!/usr/bin/env python3
"""`ccp usage` — reconciled token usage, cache rate, latency and upstream attribution.

Reads the JSONL ledger written by sse_watchdog (:4000). Historical rows whose
OpenAI counters (`prompt_tokens`, `completion_tokens`, `reasoning_tokens`) were
stored under `extra` are reconciled on read without mutating the file on disk.

No prices are baked in here. Every plan prices cache reads, cache writes and
fresh input differently; OpenCode's reported `allowance` is displayed when the
provider supplies it.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from usage_ledger import (  # noqa: E402
    aggregate,
    filter_records,
    load_provider_map,
    normalize_record,
    read_ledger,
    sort_keys,
    stats_summary,
)

BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
RESET = "\033[0m"


def _n(v: int | float) -> str:
    """Compact token counts for quick scanning."""
    v = int(v)
    if v >= 1_000_000:
        return f"{v / 1_000_000:.2f}M"
    if v >= 10_000:
        return f"{v / 1000:.1f}k"
    return str(v)


def _ms(v: float | None) -> str:
    return f"{v:.0f}" if isinstance(v, (int, float)) else "-"


def _default_path() -> Path:
    return Path.home() / ".local/state/ccp/usage.jsonl"


def _since(records: list[dict], args) -> list[dict]:
    if args.all:
        return records
    days = args.days
    if days is None:
        days = 1 if args.today else 7
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
    return [r for r in records if (r.get("ts") or "")[:10] >= cutoff]


def _table(headers: list[str], rows: list[list[str]], aligns: str = "") -> str:
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    out = []
    head = "  ".join(
        (h.rjust(widths[i]) if aligns[i : i + 1] == "r" else h.ljust(widths[i]))
        for i, h in enumerate(headers)
    )
    out.append(BOLD + head + RESET)
    for row in rows:
        out.append(
            "  ".join(
                (c.rjust(widths[i]) if aligns[i : i + 1] == "r" else c.ljust(widths[i]))
                for i, c in enumerate(row)
            )
        )
    return "\n".join(out)


def _print_scope_note(recovered: int) -> None:
    print()
    print(
        f"{DIM}scope: bridge (:4000) traffic only; native direct endpoints and "
        f"Trae :4100 are not metered here.{RESET}"
    )
    if recovered:
        print(
            f"{DIM}reconciled: {recovered} record(s) recovered OpenAI token counts "
            f"from extra (ledger file unchanged).{RESET}"
        )


def cmd_summary(records: list[dict], args) -> int:
    if not records:
        print(f"{YELLOW}No usage recorded yet.{RESET}")
        print(f"{DIM}The bridge writes it to {args.path}{RESET}")
        print(f"{DIM}Requests reach the ledger only while the watchdog is running:{RESET}")
        print("  ccp bridge status")
        return 0

    s = stats_summary(records)
    print(f"{BOLD}Usage{RESET} {DIM}({s['requests']} requests"
          + (f", {s['errors']} errors" if s["errors"] else "")
          + (f", {s['fallbacks']} fallbacks" if s["fallbacks"] else "")
          + f"){RESET}")
    print()
    print(f"  fresh input   {_n(s['input_tokens']):>8}")
    print(f"  cache read    {_n(s['cache_read_input_tokens']):>8}  {DIM}({s['cache_hit_pct']:.1f}% of input){RESET}")
    print(f"  cache write   {_n(s['cache_creation_input_tokens']):>8}")
    print(f"  {BOLD}input total   {_n(s['billed_input']):>8}{RESET}")
    print(f"  output        {_n(s['output_tokens']):>8}"
          + (f"  {DIM}(incl. {_n(s['reasoning_tokens'])} reasoning){RESET}" if s["reasoning_tokens"] else ""))
    if s.get("decode_tps_p50") is not None:
        print(f"  decode speed  {s['decode_tps_p50']:>6.1f}/s  {DIM}(p95 {s['decode_tps_p95']:.1f} tok/s, {s['tps_sample_count']} streamed){RESET}")
    print(f"  {BOLD}{GREEN}grand total   {_n(s['total']):>8}{RESET}")
    if s["allowance"]:
        print(f"  opencode alw  {s['allowance']:>8.4f}  {DIM}(reported allowance units){RESET}")

    lat = s["latency"]
    if lat.get("total_ms"):
        print()
        print(f"  {BOLD}latency{RESET} {DIM}(avg / p50 / p95 per request){RESET}")
        for label, key in (
            ("provider wait", "queue_ms"),
            ("first token", "ttft_ms"),
            ("generation", "duration_ms"),
            ("end to end", "total_ms"),
            ("upstream reported", "upstream_ms"),
            ("bridge overhead", "overhead_ms"),
        ):
            st = lat.get(key)
            if st is not None:
                print(
                    f"  {label:<18} {st['avg']:>8.0f} / {st['p50']:>7.0f} / {st['p95']:>7.0f} ms"
                )

    by_day = aggregate(records, "day")
    keys = sort_keys(by_day, "day")
    rows = []
    for k in keys:
        b = by_day[k]
        rows.append(
            [
                k,
                str(b.requests),
                str(b.errors) if b.errors else "-",
                _n(b.input_tokens),
                _n(b.cache_read_input_tokens),
                _n(b.output_tokens),
                f"{b.cache_hit_pct:.0f}%",
                _n(b.total),
            ]
        )
    print()
    print(_table(["day", "req", "err", "fresh", "cache", "output", "hit", "total"], rows, "lrrrrrrr"))
    _print_scope_note(s["recovered"])
    return 0


def cmd_group(records: list[dict], args, key: str) -> int:
    if not records:
        print(f"{YELLOW}No usage recorded yet.{RESET}")
        return 0
    grouped = aggregate(records, key)
    keys = sort_keys(grouped, key)
    if args.limit:
        keys = keys[: args.limit]
    rows = []
    recovered = sum(grouped[k].recovered for k in grouped)
    for k in keys:
        b = grouped[k]
        d = b.as_dict()
        rows.append(
            [
                k,
                str(b.requests),
                str(b.errors) if b.errors else "-",
                _n(b.input_tokens),
                _n(b.cache_read_input_tokens),
                _n(b.output_tokens),
                _n(b.reasoning_tokens) if b.reasoning_tokens else "-",
                f"{b.cache_hit_pct:.0f}%",
                _ms(d["total_ms_p50"]),
                _ms(d["total_ms_p95"]),
                f"{d['decode_tps_p50']:.0f}" if d.get("decode_tps_p50") is not None else "-",
                _n(b.total),
            ]
        )
    label = {
        "model": "model",
        "upstream_model": "upstream",
        "provider": "provider",
        "source": "source",
        "endpoint": "endpoint",
    }[key]
    print(
        _table(
            [label, "req", "err", "fresh", "cache", "output", "think", "hit", "p50ms", "p95ms", "tps", "total"],
            rows,
            "lrrrrrrrrrrr",
        )
    )
    _print_scope_note(recovered)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="ccp usage",
        description="Reconciled token usage recorded by the bridge (:4000).",
    )
    p.add_argument("--path", default=str(_default_path()), help="ledger file")
    p.add_argument("--today", action="store_true", help="today only (UTC days)")
    p.add_argument("--days", type=int, default=None, help="last N days (default 7)")
    p.add_argument("--all", action="store_true", help="everything in the ledger")
    p.add_argument("--by-model", action="store_true", help="group by requested/reported model")
    p.add_argument("--by-upstream", action="store_true", help="group by actual upstream model header")
    p.add_argument("--by-provider", action="store_true", help="group by provider")
    p.add_argument("--by-source", action="store_true", help="group by caller source (X-CCP-Source / User-Agent)")
    p.add_argument("--by-endpoint", action="store_true", help="group by API endpoint path")
    p.add_argument("--source", default="", help="filter to callers matching this source substring")
    p.add_argument("--no-probes", action="store_true", help="exclude ccp-ping probe traffic")
    p.add_argument("--limit", type=int, default=0, help="show at most N groups")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    args = p.parse_args(argv)

    provider_map = load_provider_map()
    raw_records = _since(read_ledger(args.path), args)
    records = [normalize_record(r, provider_map) for r in raw_records]
    records = filter_records(records, source=args.source, exclude_probes=args.no_probes)

    if args.json:
        summary = stats_summary(records)
        out = {
            "scope": "bridge (:4000) only",
            "summary": summary,
        }
        for key in ("day", "model", "upstream_model", "provider", "source", "endpoint"):
            grouped = aggregate(records, key)
            out[key] = {k: grouped[k].as_dict() for k in sort_keys(grouped, key)}
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    if args.by_model:
        return cmd_group(records, args, "model")
    if args.by_upstream:
        return cmd_group(records, args, "upstream_model")
    if args.by_provider:
        return cmd_group(records, args, "provider")
    if args.by_source:
        return cmd_group(records, args, "source")
    if args.by_endpoint:
        return cmd_group(records, args, "endpoint")
    return cmd_summary(records, args)


if __name__ == "__main__":
    raise SystemExit(main())
