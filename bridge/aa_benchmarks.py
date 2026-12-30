#!/usr/bin/env python3
"""aa_benchmarks.py — Official Artificial Analysis v2 benchmark client & cache.

Fetches paginated model evaluations from the official Artificial Analysis v2
free-tier Data API:
  GET https://artificialanalysis.ai/api/v2/language/models/free?page=N
with header `x-api-key: <ARTIFICIAL_ANALYSIS_API_KEY>`.

Strict honesty rules:
  * Never fabricates or hardcodes AA benchmark scores.
  * Reads `ARTIFICIAL_ANALYSIS_API_KEY` from process env or `proxy.env`
    server-side only; never serializes or returns the key value.
  * Persists a local JSON cache (`~/.local/state/ccp/aa_benchmarks.json`) with
    a 24h TTL so the Cockpit UI stays instant and works offline between syncs.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BRIDGE_DIR = Path(__file__).resolve().parent
REPO_DIR = BRIDGE_DIR.parent

AA_FREE_URL = "https://artificialanalysis.ai/api/v2/language/models/free"
AA_INSIGHTS_URL = "https://artificialanalysis.ai/insights"
AA_API_KEY_ENV = "ARTIFICIAL_ANALYSIS_API_KEY"

PROXY_ENV_DEFAULT = Path.home() / ".config" / "litellm" / "proxy.env"
CACHE_DEFAULT = Path.home() / ".local" / "state" / "ccp" / "aa_benchmarks.json"
DEFAULT_TTL_HOURS = 24.0
MAX_PAGES = 15

# Local / self-hosted provider names (everything else in registry is cloud API).
LOCAL_SELF_HOSTED_PROVIDERS = {"trae", "omp", "dell"}
# Routing-group virtual model names (not physical endpoints).
ROUTING_GROUP_NAMES = {"main", "pro", "flash", "auto"}


def _read_env_value(name: str, path: Path = PROXY_ENV_DEFAULT) -> str:
    """Internal server-side key lookup. Never return or log the value."""
    env_val = os.environ.get(name, "").strip()
    if env_val:
        return env_val
    if not path.is_file():
        return ""
    try:
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == name:
                return v.strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def is_configured(proxy_env_path: Path = PROXY_ENV_DEFAULT) -> bool:
    return bool(_read_env_value(AA_API_KEY_ENV, proxy_env_path))


def _num(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if f == f else None  # guard NaN


def normalize_aa_model(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Defensively normalize a single AA v2 free model record."""
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or raw.get("slug") or "").strip()
    if not name:
        return None
    slug = str(raw.get("slug") or name).strip()
    creator_obj = raw.get("model_creator") if isinstance(raw.get("model_creator"), dict) else {}
    evals = raw.get("evaluations") if isinstance(raw.get("evaluations"), dict) else {}
    perf_v3 = raw.get("performance_v3") if isinstance(raw.get("performance_v3"), dict) else {}
    perf = raw.get("performance") if isinstance(raw.get("performance"), dict) else {}
    pricing = raw.get("pricing") if isinstance(raw.get("pricing"), dict) else {}
    cost_obj = (
        raw.get("artificial_analysis_intelligence_index_cost")
        if isinstance(raw.get("artificial_analysis_intelligence_index_cost"), dict)
        else {}
    )
    cost_per_task_obj = cost_obj.get("cost_per_task") if isinstance(cost_obj.get("cost_per_task"), dict) else {}

    # AA v2.5+ publishes real throughput/latency under `performance_v3.mean_*`.
    # Fall back to legacy `performance.median_*` or top-level fields if present.
    tps = _num(perf_v3.get("mean_output_tokens_per_second"))
    if tps is None:
        tps = _num(perf.get("median_output_tokens_per_second"))
    if tps is None:
        tps = _num(raw.get("median_output_tokens_per_second"))

    ttft_s = _num(perf_v3.get("mean_time_to_first_token_seconds"))
    if ttft_s is None:
        ttft_s = _num(perf.get("median_time_to_first_token_seconds"))
    if ttft_s is None:
        ttft_s = _num(raw.get("median_time_to_first_token_seconds"))

    price_in = _num(pricing.get("price_1m_input_tokens"))
    price_out = _num(pricing.get("price_1m_output_tokens"))
    price_cache = _num(pricing.get("price_1m_cache_hit_tokens"))
    cost_task = _num(cost_per_task_obj.get("total_cost"))
    if cost_task is None:
        cost_task = _num(cost_obj.get("total_cost"))

    intel = _num(evals.get("artificial_analysis_intelligence_index"))
    engineering = _num(evals.get("artificial_analysis_engineering_index"))
    coding = _num(evals.get("artificial_analysis_coding_index"))
    agentic = _num(evals.get("artificial_analysis_agentic_index"))

    # Optional open-weights / deployment flags when AA exposes them.
    open_weights = raw.get("is_open_weights")
    if open_weights is None:
        open_weights = raw.get("open_weights")
    is_open = bool(open_weights) if isinstance(open_weights, bool) else None

    return {
        "id": str(raw.get("id") or slug),
        "slug": slug,
        "name": name,
        "creator": str(creator_obj.get("name") or "").strip(),
        "creator_color": str(creator_obj.get("color") or "").strip() or None,
        "release_date": str(raw.get("release_date") or "").strip() or None,
        "intelligence_index": round(intel, 1) if intel is not None else None,
        "engineering_index": round(engineering, 1) if engineering is not None else None,
        "coding_index": round(coding, 1) if coding is not None else None,
        "agentic_index": round(agentic, 1) if agentic is not None else None,
        "median_tps": round(tps, 1) if tps is not None else None,
        "median_ttft_ms": round(ttft_s * 1000.0, 0) if ttft_s is not None else None,
        "price_in_1m": round(price_in, 3) if price_in is not None else None,
        "price_out_1m": round(price_out, 3) if price_out is not None else None,
        "price_cache_1m": round(price_cache, 3) if price_cache is not None else None,
        "cost_per_task": round(cost_task, 4) if cost_task is not None else None,
        "is_open_weights": is_open,
    }


def _fetch_page(api_key: str, page: int, timeout: float = 15.0) -> dict[str, Any]:
    url = f"{AA_FREE_URL}?page={page}"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "x-api-key": api_key,
            "User-Agent": "claude-code-providers/1.0",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def refresh_cache(
    *,
    proxy_env_path: Path = PROXY_ENV_DEFAULT,
    cache_path: Path = CACHE_DEFAULT,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Fetch all pages from AA v2 free endpoint and save normalized cache."""
    api_key = _read_env_value(AA_API_KEY_ENV, proxy_env_path)
    if not api_key:
        return {
            "ok": False,
            "configured": False,
            "code": 400,
            "error": f"未配置 {AA_API_KEY_ENV}（请在 {proxy_env_path} 中添加后重试）",
        }

    models: list[dict[str, Any]] = []
    index_version: Any = None
    tier = "free"
    page = 1
    try:
        while page <= MAX_PAGES:
            payload = _fetch_page(api_key, page, timeout=timeout)
            if not isinstance(payload, dict):
                break
            if index_version is None and payload.get("intelligence_index_version") is not None:
                index_version = payload.get("intelligence_index_version")
            if payload.get("tier"):
                tier = str(payload["tier"])
            rows = payload.get("data") or []
            if not isinstance(rows, list):
                break
            for r in rows:
                norm = normalize_aa_model(r)
                if norm:
                    models.append(norm)
            pag = payload.get("pagination") if isinstance(payload.get("pagination"), dict) else {}
            if not pag.get("has_more"):
                break
            page += 1
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:200]
            if body:
                detail = f": {body}"
        except Exception:
            pass
        return {
            "ok": False,
            "configured": True,
            "code": 502,
            "error": f"AA API 返回 HTTP {exc.code}（endpoint: {AA_FREE_URL}）{detail}",
        }
    except Exception as exc:
        return {
            "ok": False,
            "configured": True,
            "code": 502,
            "error": f"请求 AA API 失败（{type(exc).__name__}: {exc}）",
        }

    # Deduplicate by slug keeping the record with the most populated fields.
    by_slug: dict[str, dict[str, Any]] = {}
    for m in models:
        prev = by_slug.get(m["slug"])
        if prev is None or (
            sum(v is not None for v in m.values()) > sum(v is not None for v in prev.values())
        ):
            by_slug[m["slug"]] = m
    deduped = list(by_slug.values())

    doc = {
        "source": "artificial-analysis-v2",
        "source_url": AA_FREE_URL,
        "tier": tier,
        "intelligence_index_version": index_version,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "total_models": len(deduped),
        "models": deduped,
    }
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(cache_path)
    return {"ok": True, "configured": True, "total_models": len(deduped), "fetched_at": doc["fetched_at"]}


def load_cache(cache_path: Path = CACHE_DEFAULT) -> dict[str, Any] | None:
    if not cache_path.is_file():
        return None
    try:
        doc = json.loads(cache_path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) and isinstance(doc.get("models"), list) else None
    except Exception:
        return None


def _norm_key(text: str, *, strip_parens: bool = False) -> str:
    """Normalize model IDs for honest conservative matching (strip date suffixes & punctuation)."""
    s = str(text or "").strip().lower()
    s = s.split("/")[-1]
    s = re.sub(r"\[1m\]$", "", s)
    if strip_parens:
        s = re.sub(r"\s*\([^)]*\)\s*", " ", s).strip()
    # Strip trailing release stamps like -1214, -261214, -20261214, -eco, -economy
    s = re.sub(r"-(20\d{6}|\d{6}|\d{4})$", "", s)
    s = re.sub(r"-(eco|economy|free|preview|latest)$", "", s)
    s = re.sub(r"[^a-z0-9]+", "", s)
    return s


def _prefer_aa_record(candidate: dict[str, Any], current: dict[str, Any] | None) -> bool:
    if current is None:
        return True
    c_intel = candidate.get("intelligence_index")
    p_intel = current.get("intelligence_index")
    if (c_intel is not None) != (p_intel is not None):
        return c_intel is not None
    if c_intel is not None and p_intel is not None and c_intel != p_intel:
        return c_intel > p_intel
    c_tps = candidate.get("median_tps")
    p_tps = current.get("median_tps")
    if (c_tps is not None) != (p_tps is not None):
        return c_tps is not None
    return False


def match_local_to_aa(
    local_models: list[str], aa_models: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """Map local model names -> best matching AA official record (conservative)."""
    if not aa_models:
        return {}
    exact_map: dict[str, dict[str, Any]] = {}
    base_map: dict[str, dict[str, Any]] = {}
    for m in aa_models:
        for cand in (m.get("slug"), m.get("name")):
            k = _norm_key(str(cand or ""))
            if k and _prefer_aa_record(m, exact_map.get(k)):
                exact_map[k] = m
        bk = _norm_key(str(m.get("name") or ""), strip_parens=True)
        if bk and _prefer_aa_record(m, base_map.get(bk)):
            base_map[bk] = m

    def _lookup(lk: str) -> dict[str, Any] | None:
        return exact_map.get(lk) or base_map.get(lk)

    out: dict[str, dict[str, Any]] = {}
    for lm in local_models:
        lk = _norm_key(lm)
        if not lk:
            continue
        if (hit := _lookup(lk)) is not None:
            out[lm] = hit
            continue
        # Strip provider prefix like ark-, bailian-, opencode-, trae-
        for pfx in ("ark", "bailian", "opencode", "trae", "minimax", "deepseek", "opendesign", "qpcmqam", "dell"):
            if lk.startswith(pfx) and len(lk) > len(pfx) + 3:
                if (hit := _lookup(lk[len(pfx):])) is not None:
                    out[lm] = hit
                    break
        if lm in out:
            continue
        # Unique substring match only when key is specific enough (>= 8 chars)
        if len(lk) >= 8:
            hits = [m for k, m in exact_map.items() if k.startswith(lk) or lk.startswith(k)]
            if len(hits) == 1:
                out[lm] = hits[0]
    return out


def classify_deployment(provider: str, model: str = "") -> str:
    """Classify a local ledger model as `routing` | `local` | `cloud`."""
    m = str(model or "").strip().lower()
    p = str(provider or "").strip().lower()
    if m in ROUTING_GROUP_NAMES or p == "group":
        return "routing"
    if (
        p in LOCAL_SELF_HOSTED_PROVIDERS
        or p.startswith("omp")
        or m.startswith(("trae-", "dell-", "omp-"))
    ):
        return "local"
    return "cloud"


def _cache_age_hours(fetched_at: str | None) -> float | None:
    if not fetched_at:
        return None
    try:
        dt = datetime.fromisoformat(str(fetched_at).replace("Z", "+00:00"))
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0)
    except Exception:
        return None


def build_benchmarks_payload(
    *,
    local_ranking: list[dict[str, Any]],
    proxy_env_path: Path = PROXY_ENV_DEFAULT,
    cache_path: Path = CACHE_DEFAULT,
    ttl_hours: float = DEFAULT_TTL_HOURS,
) -> dict[str, Any]:
    """Assemble safe API payload combining AA official cache & local telemetry."""
    configured = is_configured(proxy_env_path)
    cache = load_cache(cache_path)
    models = (cache or {}).get("models") or []
    fetched_at = (cache or {}).get("fetched_at")
    age_h = _cache_age_hours(fetched_at)
    stale = bool(age_h is not None and age_h > ttl_hours)

    local_by_name = {str(r.get("model") or ""): r for r in local_ranking if r.get("model")}
    matches = match_local_to_aa(list(local_by_name.keys()), models)

    # Group matched local aliases by AA slug so the same official model is never
    # duplicated across multiple rows (e.g. DeepSeek V4.1 Flash via 3 relays).
    slug_to_channels: dict[str, list[dict[str, Any]]] = {}
    slug_to_aa: dict[str, dict[str, Any]] = {}
    for lm, aa in matches.items():
        lr = local_by_name.get(lm) or {}
        slug = aa["slug"]
        slug_to_aa[slug] = aa
        slug_to_channels.setdefault(slug, []).append(
            {
                "local_model": lm,
                "provider": lr.get("provider") or "",
                "deployment": lr.get("deployment") or classify_deployment(lr.get("provider") or "", lm),
                "local_tps_p50": lr.get("decode_tps_p50"),
                "local_ttft_ms_p50": lr.get("ttft_ms_p50"),
                "local_cache_hit_pct": lr.get("cache_hit_pct"),
                "local_requests": lr.get("requests") or 0,
                "local_ok_rate_pct": lr.get("ok_rate_pct"),
            }
        )

    slug_to_best_local: dict[str, dict[str, Any]] = {}
    matched_local: list[dict[str, Any]] = []
    for slug, channels in slug_to_channels.items():
        channels.sort(key=lambda c: (c["local_tps_p50"] is None, -(c["local_tps_p50"] or 0), -c["local_requests"]))
        best = channels[0]
        slug_to_best_local[slug] = best
        matched_local.append(
            {
                **best,
                "local_channels": channels,
                "aa": slug_to_aa[slug],
            }
        )

    def _enrich(m: dict[str, Any]) -> dict[str, Any]:
        best = slug_to_best_local.get(m["slug"])
        channels = slug_to_channels.get(m["slug"]) or []
        return {
            **m,
            "local_configured": best is not None,
            "local_model": best.get("local_model") if best else None,
            "local_provider": best.get("provider") if best else None,
            "local_tps_p50": best.get("local_tps_p50") if best else None,
            "local_ttft_ms_p50": best.get("local_ttft_ms_p50") if best else None,
            "local_requests": sum(c.get("local_requests") or 0 for c in channels),
            "local_channels": channels,
        }

    top_intelligence = [
        _enrich(m)
        for m in sorted(
            [x for x in models if x.get("intelligence_index") is not None],
            key=lambda x: -(x["intelligence_index"] or 0),
        )[:30]
    ]
    top_engineering = [
        _enrich(m)
        for m in sorted(
            [x for x in models if x.get("engineering_index") is not None],
            key=lambda x: -(x["engineering_index"] or 0),
        )[:30]
    ]
    top_speed = [
        _enrich(m)
        for m in sorted(
            [x for x in models if x.get("median_tps") is not None],
            key=lambda x: -(x["median_tps"] or 0),
        )[:30]
    ]
    top_cloud = [
        _enrich(m)
        for m in sorted(
            [x for x in models if x.get("is_open_weights") is not True],
            key=lambda x: (
                x.get("intelligence_index") is None,
                -(x.get("intelligence_index") or 0),
                -(x.get("median_tps") or 0),
            ),
        )[:30]
    ]
    top_open_weights = [
        _enrich(m)
        for m in sorted(
            [x for x in models if x.get("is_open_weights") is True],
            key=lambda x: (
                x.get("intelligence_index") is None,
                -(x.get("intelligence_index") or 0),
                -(x.get("median_tps") or 0),
            ),
        )[:30]
    ]

    return {
        "api_version": "v1",
        "source": "artificial-analysis-v2",
        "insights_url": AA_INSIGHTS_URL,
        "env_var": AA_API_KEY_ENV,
        "proxy_env_path": str(proxy_env_path),
        "configured": configured,
        "has_cache": bool(models),
        "fetched_at": fetched_at,
        "cache_age_hours": round(age_h, 1) if age_h is not None else None,
        "stale": stale,
        "tier": (cache or {}).get("tier"),
        "intelligence_index_version": (cache or {}).get("intelligence_index_version"),
        "total_models": len(models),
        "has_open_weights_flag": any(x.get("is_open_weights") is not None for x in models),
        "top_intelligence": top_intelligence,
        "top_engineering": top_engineering,
        "top_speed": top_speed,
        "top_cloud": top_cloud,
        "top_open_weights": top_open_weights,
        "matched_local": sorted(
            matched_local,
            key=lambda x: -(x["aa"].get("intelligence_index") or -1),
        ),
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ccp benchmarks", description="Official Artificial Analysis v2 benchmark cache.")
    p.add_argument("action", nargs="?", default="status", choices=("status", "refresh"))
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)

    if args.action == "refresh":
        res = refresh_cache()
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif res.get("ok"):
            print(f"✔ AA v2 cache updated: {res['total_models']} models ({res['fetched_at']})")
        else:
            print(f"✗ {res.get('error')}", file=sys.stderr)
        return 0 if res.get("ok") else 1

    cache = load_cache()
    payload = {
        "configured": is_configured(),
        "env_var": AA_API_KEY_ENV,
        "has_cache": bool(cache and cache.get("models")),
        "fetched_at": (cache or {}).get("fetched_at"),
        "total_models": len((cache or {}).get("models") or []),
        "intelligence_index_version": (cache or {}).get("intelligence_index_version"),
        "cache_path": str(CACHE_DEFAULT),
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        st = "configured" if payload["configured"] else f"not configured (set {AA_API_KEY_ENV} in {PROXY_ENV_DEFAULT})"
        print(f"AA v2 API: {st}")
        if payload["has_cache"]:
            print(f"Cache: {payload['total_models']} models (v{payload['intelligence_index_version']}, {payload['fetched_at']})")
        else:
            print(f"Cache: empty ({payload['cache_path']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
