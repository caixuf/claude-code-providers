"""Read a model's usage out of an Anthropic or OpenAI response and total it.

Two shapes arrive on the bridge:

* **Anthropic streaming** — `message_start` reports the input side (including
  `cache_read_input_tokens` and `cache_creation_input_tokens`), the closing
  `message_delta` reports the running output count. Neither event is the whole
  picture, so they are merged rather than taken from whichever came last.
* **OpenAI / LiteLLM chat** — `prompt_tokens`, `completion_tokens`,
  `prompt_tokens_details.cached_tokens`, `prompt_tokens_details.cache_write_tokens`
  (or `cache_creation_tokens`), and `completion_tokens_details.reasoning_tokens`.
  Some LiteLLM translations emit `cache_read_input_tokens` alongside OpenAI
  `prompt_tokens`/`completion_tokens` while leaving `input_tokens` and
  `output_tokens` at 0; `usage_from_obj` and `normalize_record` reconcile both
  shapes without double-counting.

Everything here is a pure function of bytes/dicts; writing to disk lives in
`UsageLedger`. That split is what lets the parsing be tested against captured
wire traffic instead of a live provider.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ccp web/CLI reports use Shanghai local time (UTC+8; China has no DST).
# Ledger timestamps themselves stay ISO-8601 UTC; conversion happens only when
# bucketing days / formatting the UI.
SHANGHAI_TZ = timezone(timedelta(hours=8), "CST")

_SOURCE_SLUG_RE = re.compile(r"[^a-zA-Z0-9._:/-]+")


LEGACY_HERMES = "hermes:inferred"
LEGACY_UNTRACKED = "legacy:untracked"


def classify_source(
    headers=None, client_ip: str = "", explicit: str = "", endpoint: str = ""
) -> str:
    """Identify the caller behind a bridge request without storing secrets.

    Priority:
      1. Explicit `X-CCP-Source` / `X-Client-Name` header (sanitized slug)
      2. Known client signatures in `User-Agent` / `x-app`
      3. Safe first token of `User-Agent`
      4. `unknown`
    """
    hdrs = {}
    if headers is not None:
        try:
            for k, v in headers.items():
                hdrs[str(k).lower()] = str(v)
        except Exception:
            pass

    raw_exp = explicit or hdrs.get("x-ccp-source") or hdrs.get("x-client-name") or ""
    if raw_exp.strip():
        clean = _SOURCE_SLUG_RE.sub("-", raw_exp.strip()).strip("-")[:64]
        if clean:
            return clean

    ua = hdrs.get("user-agent", "").strip()
    ua_low = ua.lower()
    x_app = hdrs.get("x-app", "").lower()
    for needle, label in (
        ("ccp-ping", "ccp-ping"),
        ("ccp-probe", "ccp-ping"),
        ("claude-cli", "claude-code"),
        ("claude-code", "claude-code"),
        ("hermes", "hermes"),
        ("codex", "codex"),
        ("cursor", "cursor"),
        ("cline", "cline"),
        ("opencode", "opencode-cli"),
        ("openai", "openai-sdk"),
        ("anthropic", "anthropic-sdk"),
        ("curl/", "curl"),
        ("python-httpx", "httpx"),
        ("python-requests", "requests"),
    ):
        if needle in ua_low or needle in x_app:
            # Hermes talks `chat_completions` through the stock OpenAI Python
            # SDK (generic UA). On this loopback bridge that shape is Hermes;
            # Claude Code uses /v1/messages. Its Anthropic route already
            # announces itself as `HermesAgent/x.y`.
            if (
                label == "openai-sdk"
                and endpoint.rstrip("/").endswith("/chat/completions")
                and "python" in ua_low
            ):
                return "hermes"
            return label

    if "cli" in x_app and hdrs.get("anthropic-version"):
        return "claude-code"

    if ua:
        tok = ua.split()[0].split("/")[0]
        clean = _SOURCE_SLUG_RE.sub("-", tok).strip("-").lower()[:32]
        if clean:
            return f"ua:{clean}"

    return "unknown"


def safe_user_agent(headers=None, limit: int = 160) -> str:
    if headers is None:
        return ""
    try:
        for k, v in headers.items():
            if str(k).lower() == "user-agent":
                return str(v).strip()[:limit]
    except Exception:
        pass
    return ""

# The four counters Anthropic defines. Anything else a gateway invents
# (`server_tool_use`, `service_tier`, …) is carried in `extra` so nothing is
# silently dropped, but it never enters a total.
FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)

# OpenAI-style keys that `usage_from_obj` folds into `FIELDS`; kept in `extra`
# only when we want raw provenance preserved.
_OPENAI_KEYS = (
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "prompt_tokens_details",
    "completion_tokens_details",
)


def _as_int(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _as_float(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _reasoning_from_extra(extra: dict | None) -> int:
    if not isinstance(extra, dict):
        return 0
    cd = extra.get("completion_tokens_details")
    if isinstance(cd, dict):
        rt = _as_int(cd.get("reasoning_tokens"))
        if rt > 0:
            return rt
    oc = extra.get("opencode")
    if isinstance(oc, dict):
        toks = oc.get("tokens")
        if isinstance(toks, dict):
            rt = _as_int(toks.get("reasoning"))
            if rt > 0:
                return rt
    return 0


def _allowance_from_extra(extra: dict | None) -> float:
    if not isinstance(extra, dict):
        return 0.0
    oc = extra.get("opencode")
    if isinstance(oc, dict):
        return max(0.0, _as_float(oc.get("allowance")))
    return 0.0


def _reconcile_counters(
    inp: int,
    out: int,
    cache_read: int,
    cache_write: int,
    extra: dict | None,
) -> tuple[int, int, int, int]:
    """Fold OpenAI counters from `extra` into the four canonical counters.

    LiteLLM frequently returns Anthropic `cache_read_input_tokens` alongside
    OpenAI `prompt_tokens` / `completion_tokens`, leaving `input_tokens` and
    `output_tokens` at 0. Reconciling from `extra` recovers the true fresh
    input and output without changing records that already have both.
    """
    if not isinstance(extra, dict):
        return inp, out, cache_read, cache_write

    pd = extra.get("prompt_tokens_details")
    if isinstance(pd, dict):
        if cache_read == 0:
            cache_read = _as_int(pd.get("cached_tokens"))
        if cache_write == 0:
            cache_write = _as_int(
                pd.get("cache_creation_tokens") or pd.get("cache_write_tokens")
            )

    if inp == 0:
        pt = _as_int(extra.get("prompt_tokens"))
        if pt > 0:
            inp = max(0, pt - cache_read - cache_write)

    if out == 0:
        ct = _as_int(extra.get("completion_tokens"))
        if ct > 0:
            out = ct

    return inp, out, cache_read, cache_write


def load_provider_map(profiles_path: str | Path | None = None) -> dict[str, str]:
    """Build a lowercase `name -> provider` lookup from `registry/profiles.yaml`.

    Covers aliases, routing groups (`main`/`pro`/`flash` -> `group`), and
    provider primary model names. Returns `{}` if PyYAML or the file is absent.
    """
    path = (
        Path(profiles_path)
        if profiles_path
        else Path(__file__).resolve().parent.parent / "registry" / "profiles.yaml"
    )
    if not path.is_file():
        return {}
    try:
        import yaml

        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}

    mapping: dict[str, str] = {}
    aliases = data.get("aliases") or {}
    if isinstance(aliases, dict):
        for alias, spec in aliases.items():
            if isinstance(spec, dict) and spec.get("provider"):
                prov = str(spec["provider"])
                mapping[str(alias).lower()] = prov
    profiles = data.get("profiles") or {}
    if isinstance(profiles, dict):
        for pname, spec in profiles.items():
            if not isinstance(spec, dict):
                continue
            prov = str(spec.get("provider") or pname)
            tiers = spec.get("tiers") or {}
            if isinstance(tiers, dict):
                for tspec in tiers.values():
                    if isinstance(tspec, dict) and tspec.get("model"):
                        mkey = str(tspec["model"]).lower()
                        # Don't overwrite an explicit alias or routing group.
                        mapping.setdefault(mkey, prov)
    groups = data.get("groups") or {}
    if isinstance(groups, dict):
        for gname in groups:
            mapping[str(gname).lower()] = "group"
    return mapping


def infer_provider(rec: dict, provider_map: dict[str, str] | None = None) -> str:
    """Resolve the best factual provider name for a ledger record.

    Order: explicit `provider` -> `extra.opencode` -> `provider_map` lookup on
    `model_group`/`requested_model`/`model` -> empty string (never invented).
    """
    explicit = str(rec.get("provider") or "").strip()
    if explicit:
        return explicit
    extra = rec.get("extra")
    if isinstance(extra, dict) and isinstance(extra.get("opencode"), dict):
        return "opencode"
    if provider_map:
        for key in ("model_group", "requested_model", "model"):
            val = str(rec.get(key) or "").strip()
            if not val:
                continue
            norm = val.lower()
            if norm.endswith("[1m]"):
                norm = norm[:-4]
            if norm in provider_map:
                return provider_map[norm]
    return ""


def normalize_record(
    rec: dict, provider_map: dict[str, str] | None = None
) -> dict:
    """Return a view of a ledger record with OpenAI `extra` fields reconciled.

    Never mutates the original file on disk; safe to call repeatedly on both
    historical and newly written rows.
    """
    out_rec = dict(rec)
    extra = rec.get("extra") if isinstance(rec.get("extra"), dict) else None
    inp, out, cr, cw = _reconcile_counters(
        _as_int(rec.get("input_tokens")),
        _as_int(rec.get("output_tokens")),
        _as_int(rec.get("cache_read_input_tokens")),
        _as_int(rec.get("cache_creation_input_tokens")),
        extra,
    )
    out_rec["input_tokens"] = inp
    out_rec["output_tokens"] = out
    out_rec["cache_read_input_tokens"] = cr
    out_rec["cache_creation_input_tokens"] = cw
    billed_input = inp + cr + cw
    out_rec["billed_input"] = billed_input
    out_rec["total"] = billed_input + out
    out_rec["reasoning_tokens"] = max(
        _as_int(rec.get("reasoning_tokens")),
        _reasoning_from_extra(extra),
    )
    out_rec["allowance"] = _allowance_from_extra(extra)
    if not str(rec.get("source") or "").strip():
        # Rows written before caller attribution (2026-12-30) carry no UA /
        # endpoint. OpenAI-shaped `extra` can only come from the
        # /v1/chat/completions face, which on this host is Hermes; anything
        # else stays honestly labelled instead of masquerading as `unknown`.
        is_openai_shape = bool(extra) and any(
            k in extra for k in ("prompt_tokens", "completion_tokens")
        )
        out_rec["source"] = LEGACY_HERMES if is_openai_shape else LEGACY_UNTRACKED
    prov = infer_provider(rec, provider_map)
    if prov:
        out_rec["provider"] = prov
    # Flag records whose numbers were recovered from `extra` so UI/CLI can
    # show provenance cleanly.
    out_rec["recovered_from_extra"] = (
        inp != _as_int(rec.get("input_tokens"))
        or out != _as_int(rec.get("output_tokens"))
        or cr != _as_int(rec.get("cache_read_input_tokens"))
        or cw != _as_int(rec.get("cache_creation_input_tokens"))
    )
    return out_rec


def decode_tps(rec: dict) -> float | None:
    """Output tokens/sec over the streaming decode window (total_ms - ttft_ms).

    Rejects non-streaming calls, short decode windows (< 250ms), and buffered
    single-burst flushes (> 800 tok/s) where upstream emitted the whole answer
    at once — reporting 6,000 tok/s there hides the wait inside ttft_ms.
    """
    if not rec.get("streamed"):
        return None
    out = _as_int(rec.get("output_tokens"))
    total_ms = rec.get("total_ms")
    ttft_ms = rec.get("ttft_ms")
    if out <= 0 or not isinstance(total_ms, (int, float)) or not isinstance(ttft_ms, (int, float)):
        return None
    decode_ms = float(total_ms) - float(ttft_ms)
    if decode_ms < 250.0:
        return None
    tps = out / (decode_ms / 1000.0)
    if tps > 800.0:
        return None
    return tps


def effective_decode_tps(rec: dict) -> float | None:
    """Non-reasoning output tokens/sec over the streaming decode window."""
    if not rec.get("streamed"):
        return None
    out = _as_int(rec.get("output_tokens"))
    think = _as_int(rec.get("reasoning_tokens"))
    visible = out - think
    total_ms = rec.get("total_ms")
    ttft_ms = rec.get("ttft_ms")
    if visible <= 0 or not isinstance(total_ms, (int, float)) or not isinstance(ttft_ms, (int, float)):
        return None
    decode_ms = float(total_ms) - float(ttft_ms)
    if decode_ms < 250.0:
        return None
    tps = visible / (decode_ms / 1000.0)
    if tps > 800.0:
        return None
    return tps


def percentile(values: list[float | int], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * q))))
    return float(s[idx])


def is_error_record(rec: dict) -> bool:
    status = rec.get("status")
    if isinstance(status, int) and status >= 400:
        return True
    return bool(rec.get("error"))


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    reasoning_tokens: int = 0
    extra: dict = field(default_factory=dict)

    def merge(self, other: "Usage") -> "Usage":
        """Take each counter's newest value, which is what `message_delta` means.

        Anthropic's `message_delta.usage` is cumulative, not incremental: the
        last one wins. Merging by max would double-count a model that emits a
        smaller final figure after a retry, and merging by sum counts every
        delta twice. So each non-zero value overwrites.
        """
        for f in FIELDS:
            v = getattr(other, f)
            if v:
                setattr(self, f, v)
        if other.reasoning_tokens:
            self.reasoning_tokens = other.reasoning_tokens
        if other.extra:
            self.extra.update(other.extra)
        return self

    def is_empty(self) -> bool:
        return not any(getattr(self, f) for f in FIELDS)

    @property
    def billed_input(self) -> int:
        """Input the plan charges for: fresh + cache-read + cache-write.

        Anthropic reports the three separately because they are priced
        differently, but a token total that leaves the cache out reads as a
        nearly-free session, which is the opposite of the truth on a long one.
        """
        return (
            self.input_tokens
            + self.cache_read_input_tokens
            + self.cache_creation_input_tokens
        )

    @property
    def total(self) -> int:
        return self.billed_input + self.output_tokens

    def as_dict(self) -> dict:
        out = {f: getattr(self, f) for f in FIELDS}
        out["total"] = self.total
        if self.reasoning_tokens:
            out["reasoning_tokens"] = self.reasoning_tokens
        if self.extra:
            out["extra"] = self.extra
        return out


def usage_from_obj(obj) -> Usage | None:
    """Pull a `usage` mapping off an Anthropic or OpenAI decoded object."""
    if not isinstance(obj, dict):
        return None
    u = obj.get("usage")
    if not isinstance(u, dict):
        return None
    inp = _as_int(u.get("input_tokens"))
    out = _as_int(u.get("output_tokens"))
    cr = _as_int(u.get("cache_read_input_tokens"))
    cw = _as_int(u.get("cache_creation_input_tokens"))
    extra = {k: v for k, v in u.items() if k not in FIELDS}
    inp, out, cr, cw = _reconcile_counters(inp, out, cr, cw, extra)
    reasoning = _reasoning_from_extra(extra)
    us = Usage(
        input_tokens=inp,
        output_tokens=out,
        cache_read_input_tokens=cr,
        cache_creation_input_tokens=cw,
        reasoning_tokens=reasoning,
        extra=extra,
    )
    return None if us.is_empty() else us


def _sse_json_events(buf: bytes):
    """Yield the decoded JSON of every `data:` line in a complete SSE event."""
    for raw in buf.split(b"\n"):
        line = raw.strip()
        if not line.startswith(b"data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == b"[DONE]":
            continue
        try:
            yield json.loads(payload)
        except Exception:
            continue


class UsageTally:
    """Accumulates one request's usage from streamed SSE chunks.

    Fed incrementally by the watchdog, which is already walking the stream to
    decide where to cut it — so this costs no extra buffering. Chunks are split
    on event boundaries by the caller and handed over whole; a partial event
    left over is returned to the caller to prepend to the next one.
    """

    def __init__(self) -> None:
        self.usage = Usage()
        self.model = ""
        self.saw_stream = False
        self.buf = b""

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.saw_stream = True
        data = self.buf + chunk
        # Split on blank lines only; a chunk that ends mid-event must not be
        # parsed, or a truncated `message_delta` reports a partial token count.
        while True:
            idx_lf = data.find(b"\n\n")
            idx_crlf = data.find(b"\r\n\r\n")
            if idx_lf == -1 and idx_crlf == -1:
                break
            if idx_crlf != -1 and (idx_lf == -1 or idx_crlf < idx_lf):
                event, data = data[:idx_crlf], data[idx_crlf + 4 :]
            else:
                event, data = data[:idx_lf], data[idx_lf + 2 :]
            self._absorb(event)
        self.buf = data

    def _absorb(self, event: bytes) -> None:
        for obj in _sse_json_events(event):
            if not isinstance(obj, dict):
                continue
            # message_start carries the model and the input side; message_delta
            # carries the output side. `message_start` nests its payload one
            # level down under "message", so the top-level lookup finds nothing
            # and the input side would silently read as zero.
            inner = (
                obj.get("message")
                if isinstance(obj.get("message"), dict)
                else (obj.get("response") if isinstance(obj.get("response"), dict) else None)
            )
            for src in (obj, inner):
                if not src:
                    continue
                if not self.model:
                    name = src.get("model")
                    if isinstance(name, str) and name:
                        self.model = name
                u = usage_from_obj(src)
                if u is not None:
                    self.usage.merge(u)

    def absorb_json(self, body: bytes) -> None:
        """Non-streaming reply: one JSON object with a whole `usage`."""
        if not body:
            return
        try:
            obj = json.loads(body)
        except Exception:
            return
        if not isinstance(obj, dict):
            return
        name = obj.get("model")
        if isinstance(name, str) and name:
            self.model = name
        u = usage_from_obj(obj)
        if u is not None:
            self.usage.merge(u)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class UsageLedger:
    """Append-only JSONL of finished requests, one line each.

    Appending rather than rewriting a summary is deliberate: a crash mid-write
    loses at most the last line, and `ccp usage` can re-aggregate any window
    (today, this week, one model) without the writer having anticipated it. A
    rewritten total is the shape that goes to zero when the process dies during
    the write — the failure that cost magpie its state files.
    """

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else Path.home() / ".local/state/ccp/usage.jsonl"

    def append(self, record: dict) -> None:
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # One write() of one line under O_APPEND: the kernel makes the line
            # atomic against other writers, so concurrent adapters interleave
            # lines rather than bytes.
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, (line + "\n").encode())
            finally:
                os.close(fd)
        except Exception:
            # Usage is diagnostics, never the request itself: a full disk must
            # not take down the proxy that is carrying the conversation.
            pass

    def record(
        self,
        *,
        provider: str,
        model: str,
        usage: Usage,
        status: int | None = None,
        duration_ms: int | None = None,
        streamed: bool = False,
        ttft_ms: int | None = None,
        queue_ms: int | None = None,
        total_ms: int | None = None,
        upstream_ms: int | None = None,
        overhead_ms: int | None = None,
        requested_model: str = "",
        upstream_model: str = "",
        model_group: str = "",
        attempted_fallbacks: int | None = None,
        attempted_retries: int | None = None,
        source: str = "",
        endpoint: str = "",
        client_ip: str = "",
        user_agent: str = "",
    ) -> None:
        if usage is None or usage.is_empty():
            return
        rec = {
            "ts": _now_iso(),
            "provider": provider,
            "model": model or "unknown",
            "streamed": streamed,
            **usage.as_dict(),
        }
        if status is not None:
            rec["status"] = status
        # Who called and which route actually answered.
        for key, value in (
            ("source", source),
            ("endpoint", endpoint),
            ("client_ip", client_ip),
            ("user_agent", user_agent),
            ("requested_model", requested_model),
            ("upstream_model", upstream_model),
            ("model_group", model_group),
        ):
            if value:
                rec[key] = value
        # Four different clocks, kept apart on purpose. `duration_ms` is the
        # legacy generation-tail number (it starts after the upstream response
        # headers); `queue_ms` is request-entry -> upstream headers, `ttft_ms`
        # is request-entry -> first byte, and `total_ms` is the whole turn.
        # Summing `duration_ms` and calling the remainder "queueing" is exactly
        # the mistake these fields exist to prevent.
        for key, value in (
            ("duration_ms", duration_ms),
            ("ttft_ms", ttft_ms),
            ("queue_ms", queue_ms),
            ("total_ms", total_ms),
            ("upstream_ms", upstream_ms),
            ("overhead_ms", overhead_ms),
            ("attempted_fallbacks", attempted_fallbacks),
            ("attempted_retries", attempted_retries),
        ):
            if value is not None:
                rec[key] = value
        self.append(rec)

    def record_error(
        self,
        *,
        provider: str,
        model: str,
        status: int,
        error: str = "",
        queue_ms: int | None = None,
        total_ms: int | None = None,
        upstream_ms: int | None = None,
        overhead_ms: int | None = None,
        requested_model: str = "",
        upstream_model: str = "",
        model_group: str = "",
        attempted_fallbacks: int | None = None,
        attempted_retries: int | None = None,
        source: str = "",
        endpoint: str = "",
        client_ip: str = "",
        user_agent: str = "",
    ) -> None:
        """Record a failed HTTP >= 400 inference request with zero tokens."""
        rec: dict = {
            "ts": _now_iso(),
            "provider": provider,
            "model": model or requested_model or "unknown",
            "streamed": False,
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "total": 0,
            "status": status,
        }
        if error:
            rec["error"] = error[:240]
        for key, value in (
            ("source", source),
            ("endpoint", endpoint),
            ("client_ip", client_ip),
            ("user_agent", user_agent),
            ("requested_model", requested_model),
            ("upstream_model", upstream_model),
            ("model_group", model_group),
        ):
            if value:
                rec[key] = value
        for key, value in (
            ("queue_ms", queue_ms),
            ("total_ms", total_ms),
            ("upstream_ms", upstream_ms),
            ("overhead_ms", overhead_ms),
            ("attempted_fallbacks", attempted_fallbacks),
            ("attempted_retries", attempted_retries),
        ):
            if value is not None:
                rec[key] = value
        self.append(rec)


def read_ledger(path: str | Path) -> list[dict]:
    """Every readable line. A corrupt line is skipped, never fatal."""
    p = Path(path)
    if not p.is_file():
        return []
    out = []
    try:
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
    except OSError:
        return out
    return out


def to_shanghai(ts: str) -> datetime | None:
    """Parse a ledger timestamp (ISO UTC) into Asia/Shanghai local time."""
    if not isinstance(ts, str) or not ts.strip():
        return None
    try:
        dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(SHANGHAI_TZ)


def shanghai_day(ts: str) -> str:
    """YYYY-MM-DD of a timestamp in Shanghai local time."""
    dt = to_shanghai(ts)
    if dt is not None:
        return dt.date().isoformat()
    return ts[:10] if isinstance(ts, str) and len(ts) >= 10 else "unknown"


def _day_of(rec: dict) -> str:
    return shanghai_day(rec.get("ts") or "")


@dataclass
class Bucket:
    requests: int = 0
    errors: int = 0
    fallbacks: int = 0
    retries: int = 0
    recovered: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    reasoning_tokens: int = 0
    allowance: float = 0.0
    total_ms_samples: list[float] = field(default_factory=list)
    queue_ms_samples: list[float] = field(default_factory=list)
    ttft_ms_samples: list[float] = field(default_factory=list)
    tps_samples: list[float] = field(default_factory=list)
    eff_tps_samples: list[float] = field(default_factory=list)

    def add(self, rec: dict) -> None:
        self.requests += 1
        if is_error_record(rec):
            self.errors += 1
        af = _as_int(rec.get("attempted_fallbacks"))
        if af > 0:
            self.fallbacks += af
        ar = _as_int(rec.get("attempted_retries"))
        if ar > 0:
            self.retries += ar
        if rec.get("recovered_from_extra"):
            self.recovered += 1
        for f in FIELDS:
            v = rec.get(f)
            if isinstance(v, int):
                setattr(self, f, getattr(self, f) + v)
        rt = rec.get("reasoning_tokens")
        if isinstance(rt, int):
            self.reasoning_tokens += rt
        al = rec.get("allowance")
        if isinstance(al, (int, float)):
            self.allowance += float(al)
        for col, target in (
            ("total_ms", self.total_ms_samples),
            ("queue_ms", self.queue_ms_samples),
            ("ttft_ms", self.ttft_ms_samples),
        ):
            v = rec.get(col)
            if isinstance(v, (int, float)):
                target.append(float(v))
        tps = decode_tps(rec)
        if tps is not None:
            self.tps_samples.append(tps)
        etps = effective_decode_tps(rec)
        if etps is not None:
            self.eff_tps_samples.append(etps)

    @property
    def billed_input(self) -> int:
        return (
            self.input_tokens
            + self.cache_read_input_tokens
            + self.cache_creation_input_tokens
        )

    @property
    def total(self) -> int:
        return self.billed_input + self.output_tokens

    @property
    def cache_hit_pct(self) -> float:
        return (100.0 * self.cache_read_input_tokens / self.billed_input) if self.billed_input else 0.0

    def as_dict(self) -> dict:
        return {
            "requests": self.requests,
            "errors": self.errors,
            "fallbacks": self.fallbacks,
            "retries": self.retries,
            "recovered": self.recovered,
            "input_tokens": self.input_tokens,
            "cache_read_input_tokens": self.cache_read_input_tokens,
            "cache_creation_input_tokens": self.cache_creation_input_tokens,
            "billed_input": self.billed_input,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "total": self.total,
            "cache_hit_pct": round(self.cache_hit_pct, 1),
            "allowance": round(self.allowance, 6),
            "total_ms_p50": percentile(self.total_ms_samples, 0.5),
            "total_ms_p95": percentile(self.total_ms_samples, 0.95),
            "queue_ms_p50": percentile(self.queue_ms_samples, 0.5),
            "queue_ms_p95": percentile(self.queue_ms_samples, 0.95),
            "ttft_ms_p50": percentile(self.ttft_ms_samples, 0.5),
            "ttft_ms_p95": percentile(self.ttft_ms_samples, 0.95),
            "decode_tps_p50": round(percentile(self.tps_samples, 0.5), 1) if self.tps_samples else None,
            "decode_tps_p95": round(percentile(self.tps_samples, 0.95), 1) if self.tps_samples else None,
            "effective_tps_p50": round(percentile(self.eff_tps_samples, 0.5), 1) if self.eff_tps_samples else None,
            "tps_sample_count": len(self.tps_samples),
        }


def aggregate(
    records: list[dict],
    key: str,
    provider_map: dict[str, str] | None = None,
) -> dict[str, Bucket]:
    """Group by `key` — 'day', 'model', 'upstream_model', 'provider', 'source', or 'endpoint'."""
    out: dict[str, Bucket] = {}
    for raw in records:
        rec = raw if "billed_input" in raw else normalize_record(raw, provider_map)
        if key == "day":
            k = _day_of(rec)
        elif key == "upstream_model":
            k = str(
                rec.get("upstream_model")
                or rec.get("model")
                or "unknown"
            )
        else:
            k = str(rec.get(key) or "unknown")
        out.setdefault(k, Bucket()).add(rec)
    return out


def filter_records(
    records: list[dict],
    *,
    source: str = "",
    exclude_probes: bool = False,
) -> list[dict]:
    """Filter by caller source and/or hide `ccp-ping` probe traffic."""
    sf = source.strip().lower()
    out = []
    for r in records:
        src = str(r.get("source") or "unknown").lower()
        if exclude_probes and src in ("ccp-ping", "ccp-probe"):
            continue
        if sf and sf not in src:
            continue
        out.append(r)
    return out


def latency_stats(records: list[dict]) -> dict[str, dict[str, float] | None]:
    out: dict[str, dict[str, float] | None] = {}
    for key in ("queue_ms", "ttft_ms", "duration_ms", "total_ms", "upstream_ms", "overhead_ms"):
        vals = sorted(
            float(r[key]) for r in records if isinstance(r.get(key), (int, float))
        )
        if not vals:
            out[key] = None
            continue
        out[key] = {
            "avg": round(sum(vals) / len(vals), 1),
            "p50": round(percentile(vals, 0.5) or 0.0, 1),
            "p95": round(percentile(vals, 0.95) or 0.0, 1),
            "count": len(vals),
        }
    return out


def stats_summary(
    records: list[dict], provider_map: dict[str, str] | None = None
) -> dict:
    """Compute a complete, reconciled summary dict for CLI and web UI."""
    norm = [
        r if "billed_input" in r else normalize_record(r, provider_map)
        for r in records
    ]
    total_b = Bucket()
    for r in norm:
        total_b.add(r)
    return {
        **total_b.as_dict(),
        "latency": latency_stats(norm),
    }


def sort_keys(grouped: dict, key: str) -> list[str]:
    """Days ascending (chronology reads better); models/providers by total."""
    if key == "day":
        return sorted(grouped)
    return sorted(grouped, key=lambda k: (grouped[k].total, grouped[k].requests), reverse=True)
