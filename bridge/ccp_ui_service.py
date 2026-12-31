"""ccp_ui_service.py — Pure data/aggregation service for the ccp web UI.

Keeps HTTP routing (ccp_ui.py) cleanly separated from ledger aggregation,
registry metadata resolution, structured doctor/quota checks, and safe
credential-free projections.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BRIDGE_DIR = Path(__file__).resolve().parent
REPO_DIR = BRIDGE_DIR.parent
CCP_BIN = REPO_DIR / "bin" / "ccp"

_SETTINGS_PATH = Path.home() / ".claude" / "settings.json"
_PROVIDERS_DIR = Path.home() / ".claude" / "providers"
LEDGER_DEFAULT = Path.home() / ".local" / "state" / "ccp" / "usage.jsonl"

CORE_PORTS = (4000, 4001, 4100)

sys.path.insert(0, str(BRIDGE_DIR))

from usage_ledger import (  # noqa: E402
    SHANGHAI_TZ,
    aggregate,
    decode_tps,
    effective_decode_tps,
    filter_records,
    is_error_record,
    load_provider_map,
    normalize_record,
    read_ledger,
    shanghai_day,
    sort_keys,
    stats_summary,
)
from ccp_report import DEFAULT_TRAE_LEDGER, build_daily_report, build_period_report  # noqa: E402
from provider_presets import build_provider_catalog, detect_endpoint  # noqa: E402
from aa_benchmarks import (  # noqa: E402
    build_benchmarks_payload,
    classify_deployment,
    refresh_cache as refresh_aa_benchmarks,
)

_CACHE_LOCK = threading.Lock()
_LEDGER_CACHE: dict[str, Any] = {
    "path": "",
    "mtime": -1.0,
    "size": -1,
    "loaded_at": 0.0,
    "records": [],
}
_LEDGER_MIN_RELOAD_S = 5.0

_STATUS_CACHE_LOCK = threading.Lock()
_STATUS_SUB_CACHE: dict[str, Any] = {
    "doctor_at": 0.0,
    "doctor": None,
    "quota_at": 0.0,
    "quota": None,
}
_STATUS_TTL_S = 30.0


def load_records_cached(path: Path, provider_map: dict[str, str]) -> list[dict]:
    """Read & normalize ledger records, single-flight cached by (path, mtime, size).

    Drops raw `extra` dicts after normalization to keep RAM bounded on large
    ledgers, and coalesces concurrent refreshes during heavy append traffic.
    """
    key = str(path)
    try:
        st = path.stat()
        mtime, size = st.st_mtime, st.st_size
    except OSError:
        return []
    now = time.monotonic()
    with _CACHE_LOCK:
        same_path = _LEDGER_CACHE["path"] == key
        if same_path and _LEDGER_CACHE["mtime"] == mtime and _LEDGER_CACHE["size"] == size:
            return _LEDGER_CACHE["records"]
        if (
            same_path
            and _LEDGER_CACHE["records"]
            and (now - _LEDGER_CACHE["loaded_at"]) < _LEDGER_MIN_RELOAD_S
        ):
            return _LEDGER_CACHE["records"]
        raw = read_ledger(path)
        records: list[dict] = []
        for r in raw:
            nr = normalize_record(r, provider_map)
            nr.pop("extra", None)
            records.append(nr)
        _LEDGER_CACHE.update(
            {
                "path": key,
                "mtime": mtime,
                "size": size,
                "loaded_at": time.monotonic(),
                "records": records,
            }
        )
        return records


def filter_days(records: list[dict], days_param: str) -> list[dict]:
    if not days_param or days_param == "all":
        return records
    try:
        days = max(1, int(days_param))
    except ValueError:
        days = 7
    cutoff = (datetime.now(SHANGHAI_TZ) - timedelta(days=days - 1)).date().isoformat()
    return [r for r in records if shanghai_day(r.get("ts") or "") >= cutoff]


def port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _load_yaml_safe(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        import yaml

        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def model_meta_map() -> tuple[dict[str, dict], dict[str, str]]:
    """Return (alias_or_model -> meta, alias_or_model -> provider)."""
    models_doc = _load_yaml_safe(REPO_DIR / "registry" / "models.yaml")
    profiles_doc = _load_yaml_safe(REPO_DIR / "registry" / "profiles.yaml")
    provider_model_meta: dict[tuple[str, str], dict] = {}
    out: dict[str, dict] = {}
    alias_prov: dict[str, str] = {}

    for p in models_doc.get("providers") or []:
        if not isinstance(p, dict):
            continue
        pname = str(p.get("name") or "")
        for m in p.get("models") or []:
            if not isinstance(m, dict):
                continue
            mname = str(m.get("name") or "")
            meta = {
                "provider": pname,
                "upstream_id": mname,
                "ctx": m.get("ctx"),
                "max_output": m.get("max_output"),
                "vision": bool(m.get("vision")),
                "endpoint_kind": m.get("endpoint_kind") or p.get("endpoint_kind"),
            }
            provider_model_meta[(pname, mname)] = meta
            out.setdefault(mname, meta)
            alias_prov.setdefault(mname, pname)

    for alias, spec in (profiles_doc.get("aliases") or {}).items():
        if not isinstance(spec, dict):
            continue
        prov = str(spec.get("provider") or "")
        mid = str(spec.get("model") or alias)
        alias_prov[str(alias)] = prov
        meta = dict(provider_model_meta.get((prov, mid)) or {})
        meta.update({"provider": prov, "upstream_id": mid})
        out[str(alias)] = meta

    for pname, spec in (profiles_doc.get("providers") or {}).items():
        if not isinstance(spec, dict):
            continue
        for mid, mmeta in (spec.get("model_defaults") or {}).items():
            if isinstance(mmeta, dict):
                provider_model_meta[(str(pname), str(mid))] = dict(mmeta)
    return out, alias_prov


def active_settings() -> dict[str, Any]:
    """Read ONLY non-secret routing fields from ~/.claude/settings.json."""
    if not _SETTINGS_PATH.is_file():
        return {"model": "", "bare_model": "", "is_1m": False, "base_url": "", "mode": "unknown"}
    try:
        data = json.loads(_SETTINGS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"model": "", "bare_model": "", "is_1m": False, "base_url": "", "mode": "unknown"}
    env = data.get("env") if isinstance(data, dict) else {}
    if not isinstance(env, dict):
        env = {}
    model = str(env.get("ANTHROPIC_MODEL") or data.get("model") or "")
    is_1m = model.lower().endswith("[1m]")
    bare_model = model[:-4] if is_1m else model
    base_url = str(env.get("ANTHROPIC_BASE_URL") or "")
    mode = (
        "bridged" if ":4000" in base_url
        else ("trae" if ":4100" in base_url else ("omp" if ":4010" in base_url else "native"))
    )
    return {
        "model": model,
        "bare_model": bare_model,
        "is_1m": is_1m,
        "base_url": base_url,
        "mode": mode,
    }


def profiles_list(active: dict[str, Any]) -> list[dict]:
    profiles_doc = _load_yaml_safe(REPO_DIR / "registry" / "profiles.yaml")
    reg_profiles = profiles_doc.get("profiles") or {}
    items: list[dict] = []
    if _PROVIDERS_DIR.is_dir():
        for fp in sorted(_PROVIDERS_DIR.glob("*.json")):
            name = fp.stem
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
            except Exception:
                continue
            env = data.get("env") if isinstance(data, dict) else {}
            if not isinstance(env, dict):
                env = {}
            base_url = str(env.get("ANTHROPIC_BASE_URL") or "")
            model = str(env.get("ANTHROPIC_MODEL") or data.get("model") or "")
            ctx = str(env.get("CLAUDE_CODE_MAX_CONTEXT_TOKENS") or "")
            spec = reg_profiles.get(name) if isinstance(reg_profiles, dict) else None
            native = bool(spec.get("native")) if isinstance(spec, dict) else (":4000" not in base_url)
            is_active = bool(
                active.get("model")
                and active["model"] == model
                and active.get("base_url") == base_url
            )
            items.append(
                {
                    "name": name,
                    "model": model,
                    "base_url": base_url,
                    "ctx": int(ctx) if ctx.isdigit() else None,
                    "native": native,
                    "routing_groups": bool(isinstance(spec, dict) and spec.get("routing_groups")),
                    "dynamic": fp.with_suffix(fp.suffix + ".ccp-dynamic").exists(),
                    "active": is_active,
                    "tiers": {
                        "opus": str(env.get("ANTHROPIC_DEFAULT_OPUS_MODEL") or ""),
                        "sonnet": str(env.get("ANTHROPIC_DEFAULT_SONNET_MODEL") or ""),
                        "haiku": str(env.get("ANTHROPIC_DEFAULT_HAIKU_MODEL") or ""),
                    },
                }
            )
    return items


def groups_view() -> list[dict]:
    profiles_doc = _load_yaml_safe(REPO_DIR / "registry" / "profiles.yaml")
    meta_map, alias_prov = model_meta_map()
    out: list[dict] = []
    for gname, gspec in (profiles_doc.get("groups") or {}).items():
        if not isinstance(gspec, dict):
            continue
        members = [str(m) for m in (gspec.get("members") or [])]
        fallbacks = [str(m) for m in (gspec.get("fallback") or [])]

        def _entry(name: str, role: str) -> dict:
            m = meta_map.get(name) or {}
            return {
                "name": name,
                "role": role,
                "provider": m.get("provider") or alias_prov.get(name, ""),
                "upstream_id": m.get("upstream_id") or name,
                "ctx": m.get("ctx"),
                "max_output": m.get("max_output"),
                "vision": m.get("vision"),
            }

        chain = [_entry(m, "member") for m in members] + [_entry(m, "fallback") for m in fallbacks]
        out.append({"name": str(gname), "chain": chain})
    return out


def run_cmd(cmd: list[str], timeout: float = 20.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=str(REPO_DIR),
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "command timed out"
    except Exception as exc:
        return 1, "", str(exc)


def _doctor_structured() -> dict[str, Any]:
    """Use `ccp_doctor.py --json` directly instead of scraping human text."""
    rc, out, err = run_cmd(
        [sys.executable, str(BRIDGE_DIR / "ccp_doctor.py"), "--json"], timeout=8.0
    )
    parsed: dict[str, Any] = {}
    if out.strip():
        try:
            raw = json.loads(out)
            if isinstance(raw, dict):
                parsed = raw
        except Exception:
            pass
    problems = [str(x) for x in (parsed.get("problems") or [])]
    warnings = [str(x) for x in (parsed.get("warnings") or [])]
    if not parsed and rc != 0:
        problems.append((err or out or "doctor failed").strip()[:300])
    # Format a clean readable summary line block from the structured fields.
    lines = []
    if parsed:
        lines.append(f"the bridge serves {parsed.get('served', 0)} model names")
        profs = parsed.get("profiles") or []
        dead = [p for p in profs if isinstance(p, dict) and p.get("missing")]
        lines.append(f"installed profiles: {len(profs)} ({len(dead)} dead)")
        lines.append(f"active profile model: {parsed.get('active_model') or '(unset)'}")
        for bot in parsed.get("bots") or []:
            if isinstance(bot, dict):
                miss = bot.get("missing") or []
                st = "ok" if not miss else f"dead: {', '.join(miss)}"
                lines.append(
                    f"hermes bot: {bot.get('config')} -> {', '.join(bot.get('models') or []) or '(none)'} [{st}]"
                )
        proxy = parsed.get("proxy") or {}
        if proxy.get("detail"):
            lines.append(f"proxy: {proxy['detail']}")
        for w in warnings:
            lines.append(f"⚠ {w}")
        for p in problems:
            lines.append(f"✗ {p}")
        if not problems and not warnings:
            lines.append("✔ everything installed still points at a model the bridge serves")
    else:
        lines.append((err or out or "no output").strip())
    return {
        "ok": rc == 0 and not problems,
        "problems": problems,
        "warnings": warnings,
        "issue_count": len(problems) + len(warnings),
        "issues": problems + warnings,
        "served": parsed.get("served"),
        "output": "\n".join(lines),
    }


def _quota_structured() -> dict[str, Any]:
    quota_data: dict[str, Any] = {"available": False, "lowest_remaining_pct": None, "windows": []}
    qrc, qout, _ = run_cmd(
        [sys.executable, str(BRIDGE_DIR / "ccp_quota.py"), "--json"], timeout=5.0
    )
    if qrc == 0 and qout.strip():
        try:
            raw_q = json.loads(qout)
            if isinstance(raw_q, list):
                pcts: list[float] = []
                flat_windows: list[dict] = []
                for entry in raw_q:
                    if not isinstance(entry, dict):
                        continue
                    for w in entry.get("windows") or []:
                        if not isinstance(w, dict):
                            continue
                        total = float(w.get("total") or 0)
                        used = float(w.get("used") or 0)
                        if total > 0:
                            rem = max(0.0, min(100.0, 100.0 * (total - used) / total))
                            pcts.append(rem)
                            flat_windows.append(
                                {
                                    "provider": str(entry.get("provider") or ""),
                                    "name": str(w.get("name") or ""),
                                    "remaining_pct": round(rem, 1),
                                }
                            )
                if pcts:
                    quota_data = {
                        "available": True,
                        "lowest_remaining_pct": round(min(pcts), 1),
                        "windows": flat_windows,
                    }
        except Exception:
            pass
    return quota_data


def build_overview(
    ledger_path: Path,
    days: str,
    *,
    source: str = "",
    exclude_probes: bool = False,
) -> dict:
    pmap = load_provider_map()
    all_records = load_records_cached(ledger_path, pmap)
    records = filter_records(
        filter_days(all_records, days),
        source=source,
        exclude_probes=exclude_probes,
    )
    summary = stats_summary(records, pmap)

    def _rows(key: str) -> list[dict]:
        grouped = aggregate(records, key, pmap)
        return [{"key": k, **grouped[k].as_dict()} for k in sort_keys(grouped, key)]

    err_counts: dict[str, int] = {}
    for r in records:
        if is_error_record(r):
            ek = f"{r.get('status') or 'err'} {r.get('model') or 'unknown'}"
            err_counts[ek] = err_counts.get(ek, 0) + 1
    top_errors = [
        {"key": k, "count": v}
        for k, v in sorted(err_counts.items(), key=lambda kv: -kv[1])[:8]
    ]

    return {
        "api_version": "v1",
        "scope": "bridge (:4000) traffic only; native direct endpoints and Trae :4100 are not metered here.",
        "days": days,
        "filters": {"source": source, "exclude_probes": exclude_probes},
        "ledger_total_records": len(all_records),
        "ledger_range": {
            "first": all_records[0].get("ts") if all_records else None,
            "last": all_records[-1].get("ts") if all_records else None,
        },
        "summary": summary,
        "by_day": _rows("day"),
        "by_model": _rows("model"),
        "by_upstream": _rows("upstream_model"),
        "by_provider": _rows("provider"),
        "by_source": _rows("source"),
        "by_endpoint": _rows("endpoint"),
        "top_errors": top_errors,
    }


def build_requests(
    ledger_path: Path,
    days: str,
    limit: int,
    model_filter: str,
    status_filter: str,
    query: str,
    *,
    source: str = "",
    exclude_probes: bool = False,
) -> dict:
    pmap = load_provider_map()
    all_records = load_records_cached(ledger_path, pmap)
    records = filter_records(
        filter_days(all_records, days),
        source=source,
        exclude_probes=exclude_probes,
    )
    mf = model_filter.strip().lower()
    qf = query.strip().lower()
    sf = status_filter.strip().lower()

    matched: list[dict] = []
    for r in reversed(records):
        if mf:
            hay = " ".join(
                str(r.get(k) or "") for k in ("model", "requested_model", "upstream_model", "provider")
            ).lower()
            if mf not in hay:
                continue
        if sf == "error" and not is_error_record(r):
            continue
        if sf == "fallback" and not (r.get("attempted_fallbacks") or 0):
            continue
        if sf == "ok" and is_error_record(r):
            continue
        if qf:
            hay = " ".join(
                str(r.get(k) or "")
                for k in (
                    "ts", "source", "endpoint", "client_ip",
                    "model", "requested_model", "upstream_model",
                    "provider", "error", "status",
                )
            ).lower()
            if qf not in hay:
                continue
        matched.append(
            {
                "ts": r.get("ts"),
                "source": r.get("source") or "unknown",
                "endpoint": r.get("endpoint") or "",
                "client_ip": r.get("client_ip") or "",
                "user_agent": r.get("user_agent") or "",
                "provider": r.get("provider") or "",
                "model": r.get("model") or "unknown",
                "requested_model": r.get("requested_model") or "",
                "upstream_model": r.get("upstream_model") or "",
                "model_group": r.get("model_group") or "",
                "status": r.get("status"),
                "streamed": bool(r.get("streamed")),
                "input_tokens": r.get("input_tokens") or 0,
                "cache_read_input_tokens": r.get("cache_read_input_tokens") or 0,
                "cache_creation_input_tokens": r.get("cache_creation_input_tokens") or 0,
                "output_tokens": r.get("output_tokens") or 0,
                "reasoning_tokens": r.get("reasoning_tokens") or 0,
                "billed_input": r.get("billed_input") or 0,
                "total": r.get("total") or 0,
                "allowance": r.get("allowance") or 0.0,
                "queue_ms": r.get("queue_ms"),
                "ttft_ms": r.get("ttft_ms"),
                "duration_ms": r.get("duration_ms"),
                "total_ms": r.get("total_ms"),
                "upstream_ms": r.get("upstream_ms"),
                "overhead_ms": r.get("overhead_ms"),
                "decode_tps": round(dtps, 1) if (dtps := decode_tps(r)) is not None else None,
                "effective_tps": round(etps, 1) if (etps := effective_decode_tps(r)) is not None else None,
                "attempted_fallbacks": r.get("attempted_fallbacks"),
                "attempted_retries": r.get("attempted_retries"),
                "recovered_from_extra": bool(r.get("recovered_from_extra")),
                "error": r.get("error") or "",
            }
        )
        if len(matched) >= limit:
            break

    return {"api_version": "v1", "count": len(matched), "limit": limit, "items": matched}


def _cached_doctor() -> dict[str, Any]:
    now = time.monotonic()
    with _STATUS_CACHE_LOCK:
        if _STATUS_SUB_CACHE["doctor"] is not None and (now - _STATUS_SUB_CACHE["doctor_at"]) < _STATUS_TTL_S:
            return _STATUS_SUB_CACHE["doctor"]
    res = _doctor_structured()
    with _STATUS_CACHE_LOCK:
        _STATUS_SUB_CACHE["doctor"] = res
        _STATUS_SUB_CACHE["doctor_at"] = time.monotonic()
    return res


def _cached_quota() -> dict[str, Any]:
    now = time.monotonic()
    with _STATUS_CACHE_LOCK:
        if _STATUS_SUB_CACHE["quota"] is not None and (now - _STATUS_SUB_CACHE["quota_at"]) < _STATUS_TTL_S:
            return _STATUS_SUB_CACHE["quota"]
    res = _quota_structured()
    with _STATUS_CACHE_LOCK:
        _STATUS_SUB_CACHE["quota"] = res
        _STATUS_SUB_CACHE["quota_at"] = time.monotonic()
    return res


def build_status() -> dict:
    active = active_settings()
    services = [
        {"name": "Watchdog", "port": 4000, "core": True, "up": port_open(4000), "role": "重写 / 账本 / SSE 收尾"},
        {"name": "LiteLLM", "port": 4001, "core": True, "up": port_open(4001), "role": "路由组 / Fallback / 转换"},
        {"name": "Trae", "port": 4100, "core": True, "up": port_open(4100), "role": "本地订阅适配器"},
        {"name": "omp Gateway", "port": 4010, "core": False, "up": port_open(4010), "role": "多账号 OAuth 网关"},
    ]
    _, ghash, _ = run_cmd(["git", "rev-parse", "--short", "HEAD"], timeout=2.0)
    _, gdate, _ = run_cmd(["git", "log", "-1", "--format=%cs"], timeout=2.0)
    trae_recs = read_ledger(DEFAULT_TRAE_LEDGER)
    trae_summary = stats_summary(trae_recs[-500:]) if trae_recs else None
    return {
        "api_version": "v1",
        "meta": {
            "git_commit": ghash.strip() or "unknown",
            "git_date": gdate.strip() or "",
            "host": socket.gethostname(),
            "ledger_path": str(LEDGER_DEFAULT),
            "trae_ledger_path": str(DEFAULT_TRAE_LEDGER),
            "core_ports": list(CORE_PORTS),
        },
        "services": services,
        "active": active,
        "profiles": profiles_list(active),
        "groups": groups_view(),
        "doctor": _cached_doctor(),
        "quota": _cached_quota(),
        "trae_adapter": trae_summary,
    }


def build_providers() -> dict[str, Any]:
    return build_provider_catalog(active=active_settings())


def _compute_model_ranking(
    records: list[dict], pmap: dict[str, str]
) -> list[dict[str, Any]]:
    """Transparent 0–100 composite ranking over real ledger traffic.

    Weights: availability 35% + TTFT speed 30% + decode TPS 25% + cache hit 10%.
    Models missing decode TPS samples have their score re-normalized over the
    available dimensions so they are not unfairly zeroed out.
    """
    grouped = aggregate(records, "model", pmap)
    _, alias_prov = model_meta_map()
    raw_rows: list[dict[str, Any]] = []
    for key in sort_keys(grouped, "model"):
        d = grouped[key].as_dict()
        # Guess best provider for display (fall back to registry provider/alias maps)
        prov = ""
        for r in reversed(records):
            if str(r.get("model") or "unknown") == key and r.get("provider"):
                prov = str(r["provider"])
                break
        if not prov:
            prov = pmap.get(key) or pmap.get(key.lower()) or alias_prov.get(key) or alias_prov.get(key.lower()) or ""
        ok_rate = (
            100.0 * (d["requests"] - d["errors"]) / d["requests"]
            if d["requests"]
            else 100.0
        )
        raw_rows.append(
            {
                "model": key,
                "provider": prov,
                "deployment": classify_deployment(prov, key),
                "ok_rate_pct": round(ok_rate, 1),
                **d,
            }
        )

    ttfts = [r["ttft_ms_p50"] for r in raw_rows if isinstance(r.get("ttft_ms_p50"), (int, float))]
    tps_vals = [r["decode_tps_p50"] for r in raw_rows if isinstance(r.get("decode_tps_p50"), (int, float))]
    min_ttft = min(ttfts) if ttfts else 500.0
    max_ttft = max(ttfts) if ttfts else 5000.0
    max_tps = max(tps_vals) if tps_vals else 200.0

    for r in raw_rows:
        num = 0.0
        den = 0.0
        # 1. Availability (35)
        num += 35.0 * (r["ok_rate_pct"] / 100.0)
        den += 35.0
        # 2. TTFT speed (30, lower is better, log-like curve via min/max clamp)
        ttft = r.get("ttft_ms_p50")
        if isinstance(ttft, (int, float)) and ttft > 0:
            if max_ttft > min_ttft:
                s_ttft = max(0.0, min(1.0, (max_ttft - ttft) / (max_ttft - min_ttft)))
            else:
                s_ttft = 1.0
            # Blend with an absolute reference (<=1s great, >=10s poor)
            s_abs = max(0.0, min(1.0, (10000.0 - ttft) / 9000.0))
            num += 30.0 * (0.5 * s_ttft + 0.5 * s_abs)
            den += 30.0
        # 3. Decode TPS (25, higher is better)
        tps = r.get("decode_tps_p50")
        if isinstance(tps, (int, float)) and tps > 0:
            s_tps = max(0.0, min(1.0, tps / max(max_tps, 1.0)))
            num += 25.0 * s_tps
            den += 25.0
        # 4. Cache hit (10)
        num += 10.0 * (min(100.0, float(r.get("cache_hit_pct") or 0.0)) / 100.0)
        den += 10.0
        has_speed = isinstance(ttft, (int, float)) or isinstance(tps, (int, float))
        r["has_speed"] = has_speed
        r["score"] = round(100.0 * num / den, 1) if den > 0 else 0.0

    # Never let a non-streaming row with zero latency/TPS telemetry steal #1.
    raw_rows.sort(
        key=lambda r: (r["has_speed"], r["requests"] >= 2, r["score"], r["requests"]),
        reverse=True,
    )
    for idx, r in enumerate(raw_rows, start=1):
        r["rank"] = idx
    return raw_rows


def build_live_telemetry(
    ledger_path: Path,
    *,
    days: str = "7",
    window: int = 48,
    exclude_probes: bool = False,
) -> dict[str, Any]:
    """Fast real-time telemetry feed for the Cockpit oscilloscope & ranking."""
    pmap = load_provider_map()
    all_records = load_records_cached(ledger_path, pmap)
    filtered_all = filter_records(all_records, exclude_probes=exclude_probes)
    period_recs = filter_days(filtered_all, days)

    tail = filtered_all[-max(10, min(120, window)):]
    # The cockpit oscilloscope is a "live" view. When hiding probes leaves no
    # TPS-bearing traffic in the last 15 minutes (a quiet machine), fall back
    # to the unfiltered tail so the chart shows current bridge activity
    # instead of stale samples from hours ago.
    probe_fallback = False
    if exclude_probes:
        limit = max(10, min(120, window))
        recent_cut = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
        if not any(
            (r.get("ts") or "") >= recent_cut and decode_tps(r) is not None
            for r in tail
        ):
            unfiltered = filter_records(all_records, exclude_probes=False)[-limit:]
            if unfiltered and any(decode_tps(r) is not None for r in unfiltered):
                tail = unfiltered
                probe_fallback = True
    series: list[dict[str, Any]] = []
    for r in tail:
        dtps = decode_tps(r)
        series.append(
            {
                "ts": r.get("ts"),
                "model": r.get("requested_model") or r.get("model") or "unknown",
                "upstream_model": r.get("upstream_model") or "",
                "provider": r.get("provider") or "",
                "source": r.get("source") or "unknown",
                "status": r.get("status"),
                "error": bool(is_error_record(r)),
                "tps": round(dtps, 1) if dtps is not None else None,
                "ttft_ms": r.get("ttft_ms"),
                "total_ms": r.get("total_ms"),
                "queue_ms": r.get("queue_ms"),
                "overhead_ms": r.get("overhead_ms"),
                "output_tokens": r.get("output_tokens") or 0,
                "total": r.get("total") or 0,
            }
        )

    latest = series[-1] if series else None
    tps_samples = [x["tps"] for x in series if isinstance(x["tps"], (int, float))]
    ttft_samples = [x["ttft_ms"] for x in series if isinstance(x["ttft_ms"], (int, float))]
    total_samples = [x["total_ms"] for x in series if isinstance(x["total_ms"], (int, float))]

    def _med(vals: list[float]) -> float | None:
        if not vals:
            return None
        s = sorted(vals)
        return round(float(s[len(s) // 2]), 1)

    ranking = _compute_model_ranking(period_recs, pmap)
    return {
        "api_version": "v1",
        "days": days,
        "exclude_probes": exclude_probes,
        "probe_fallback": probe_fallback,
        "latest": latest,
        "pulse": {
            "count": len(series),
            "tps_median": _med(tps_samples),
            "tps_peak": round(max(tps_samples), 1) if tps_samples else None,
            "ttft_median": _med(ttft_samples),
            "total_median": _med(total_samples),
        },
        "series": series,
        "ranking": ranking[:12],
        "ranking_all": ranking[:40],
        "ledger_total_records": len(all_records),
    }


def build_benchmarks(
    ledger_path: Path,
    *,
    days: str = "7",
    exclude_probes: bool = False,
) -> dict[str, Any]:
    """Combine official Artificial Analysis v2 cache with local telemetry."""
    pmap = load_provider_map()
    all_records = load_records_cached(ledger_path, pmap)
    period_recs = filter_days(
        filter_records(all_records, exclude_probes=exclude_probes),
        days,
    )
    ranking = _compute_model_ranking(period_recs, pmap)
    payload = build_benchmarks_payload(local_ranking=ranking)
    payload["local_ranking"] = ranking[:40]
    payload["days"] = days
    return payload


def sanitize_probe_results(raw_results: Any) -> list[dict]:
    """Strip secrets (`token`, `endpoint`) before sending probe output to browsers."""
    if not isinstance(raw_results, list):
        return []
    return [
        {
            "provider": str(x.get("provider") or ""),
            "display_name": str(x.get("display_name") or ""),
            "wire_name": str(x.get("wire_name") or ""),
            "available": bool(x.get("available")),
            "status": str(x.get("status") or ""),
            "rounds_passed": x.get("rounds_passed"),
            "rounds_total": x.get("rounds_total"),
            "ttft_ms": x.get("ttft_ms"),
            "think_ms": x.get("think_ms"),
            "tps": x.get("tps"),
            "total_ms": x.get("total_ms"),
            "ctx": x.get("ctx"),
            "vision": bool(x.get("vision")),
            "error_msg": str(x.get("error_msg") or ""),
        }
        for x in raw_results
        if isinstance(x, dict)
    ]
