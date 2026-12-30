#!/usr/bin/env python3
"""HTTP reverse proxy in front of LiteLLM: close Anthropic SSE after message_stop.

LiteLLM stays on 127.0.0.1:4001. This process listens on 127.0.0.1:4000
(the URL Claude Code already uses).
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import time
import sys
from pathlib import Path
from typing import AsyncIterator

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

_BRIDGE_DIR = Path(__file__).resolve().parent
if str(_BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(_BRIDGE_DIR))

from sse_finalize import (  # noqa: E402
    SseCutState,
    clamp_max_tokens,
    downgrade_media,
    flatten_system,
    event_is_ping,
    norm_model_key,
    sanitize_channel_markers,
    strip_1m_beta,
    strip_reasoning,
    strip_1m_model,
    strip_unsupported_tools,
)
from bridge_auth import load_master_key, normalize_auth  # noqa: E402
from model_remap import remap_model, serves  # noqa: E402
from loopback import ensure_loopback_bypass, loopback_mounts  # noqa: E402
from usage_ledger import (  # noqa: E402
    UsageLedger,
    UsageTally,
    classify_source,
    infer_provider,
    load_provider_map,
    safe_user_agent,
)
from native_responses import litellm_alias_for, resolve_native_responses  # noqa: E402

HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "content-encoding",
}


def _fwd_headers(
    request: Request, master_key: str | None = None
) -> tuple[dict[str, str], str]:
    out = {}
    for k, v in request.headers.items():
        lk = k.lower()
        if lk in HOP or lk in ("x-ccp-source", "x-client-name"):
            continue
        # Drop the 1M-context beta token: [1m] markers add it, but the
        # OpenAI-protocol gateways behind the bridge don't understand it and
        # a strict one can 400. The 1M window is a property of the model here,
        # not of this Anthropic beta.
        if k.lower() == "anthropic-beta":
            v = strip_1m_beta(v)
            if not v:
                continue
        out[k] = v
    # LiteLLM accepts one credential: the master key in the config it was
    # started with. A client that carries a stale one gets "No connected
    # db." 400, and a client that carries none gets a 500 out of LiteLLM's
    # own error handler. Both are the client's mistake, and neither may stop
    # a call: the bridge forwards the key LiteLLM actually accepts.
    out, note = normalize_auth(out, master_key)
    return out, note


RESPONSES_PATHS = ("/v1/responses", "/responses")

# The Responses API has no terminator event: a stream ends after
# `response.completed` / `response.failed` / `response.incomplete` / `error`.
# `data: [DONE]` is the Chat Completions marker, and a client that parses the
# Responses wire format rejects it as a JSON syntax error *before* it can look
# at the real terminal event, so the user sees "stream disconnected" instead of
# the failure reason.
_DONE_MARKS = (
    b"data: [DONE]\r\n\r\n",
    b"data: [DONE]\n\n",
    b"data: [DONE]\r\n",
    b"data: [DONE]\n",
    b"data: [DONE]",
)
# Hold back enough bytes that a marker split across two chunks is still whole
# when the stream ends. Only the tail is delayed, so no event is buffered.
_DONE_HOLD = max(len(m) for m in _DONE_MARKS)


def strip_trailing_done(tail: bytes) -> bytes:
    for mark in _DONE_MARKS:
        if tail.endswith(mark):
            return tail[: -len(mark)]
    return tail


class ResponsesDoneFilter:
    """Drop the Chat Completions `[DONE]` marker from a Responses stream."""

    def __init__(self) -> None:
        self.carry = b""

    def feed(self, chunk: bytes) -> bytes:
        self.carry += chunk
        if len(self.carry) <= _DONE_HOLD:
            return b""
        out, self.carry = self.carry[:-_DONE_HOLD], self.carry[-_DONE_HOLD:]
        return out

    def flush(self) -> bytes:
        out, self.carry = self.carry, b""
        return strip_trailing_done(out)


_TOOL_CALL_TYPES = {
    "function_call": "arguments",
    "custom_tool_call": "input",
}
_TOOL_OUTPUT_TYPES = {"function_call_output", "custom_tool_call_output"}


def _json_text_ok(value: object) -> bool:
    if not isinstance(value, str):
        return True
    if not value.strip():
        return True
    try:
        json.loads(value)
    except ValueError:
        return False
    return True


def sanitize_broken_tool_args(body: bytes) -> tuple[bytes, list[str]]:
    """Drop history items whose tool-call arguments are not valid JSON.

    An upstream that splices two parallel tool calls into one buffer leaves a
    client with an `arguments` string that no longer parses. The client replays
    that item in every later request, and the upstream answers the whole turn
    with a bare "Invalid Argument" — one corrupt turn bricks the conversation.
    Dropping the call together with its output keeps the remaining history
    consistent, so the conversation continues from the next step.
    """
    if not body:
        return body, []
    try:
        doc = json.loads(body)
    except ValueError:
        return body, []
    if not isinstance(doc, dict):
        return body, []
    items = doc.get("input")
    if not isinstance(items, list):
        return body, []

    broken: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        field = _TOOL_CALL_TYPES.get(item.get("type"))
        if not field:
            continue
        call_id = item.get("call_id")
        if isinstance(call_id, str) and not _json_text_ok(item.get(field)):
            broken.add(call_id)
    if not broken:
        return body, []

    kept = []
    for item in items:
        if isinstance(item, dict) and item.get("call_id") in broken:
            kind = item.get("type")
            if kind in _TOOL_CALL_TYPES or kind in _TOOL_OUTPUT_TYPES:
                continue
        kept.append(item)
    doc["input"] = kept
    return json.dumps(doc).encode("utf-8"), sorted(broken)


async def _drain_upstream(aiter, resp: httpx.Response) -> None:
    try:
        async for _ in aiter:
            pass
    except Exception:
        pass
    finally:
        try:
            await resp.aclose()
        except Exception:
            pass


async def _sse_body(
    resp: httpx.Response,
    *,
    ping_idle_s: float,
    first_byte_s: float,
    on_close=None,
    responses_api: bool = False,
    request_started: float | None = None,
    headers_at: float | None = None,
) -> AsyncIterator[bytes]:
    import time as _time

    st = SseCutState(ping_idle_s=ping_idle_s, first_byte_s=first_byte_s)
    done_filter = ResponsesDoneFilter() if responses_api else None
    # The tally rides along on the same chunk walk the cut logic already does,
    # so usage costs no extra buffering and survives a cut: the events that
    # carry the counts (`message_start`, `message_delta`) arrive before
    # `message_stop`, which is where we stop forwarding.
    tally = UsageTally()
    body_started = _time.monotonic()
    # `started` is the request's entry into the watchdog, not the body walk.
    # Without it `duration_ms` is only the generation tail and a 2s provider
    # wait looks like a 100ms call.
    started = request_started if request_started is not None else body_started
    ttft_ms: int | None = None
    aiter = resp.aiter_bytes()
    handed_off = False
    try:
        while True:
            try:
                chunk = await asyncio.wait_for(aiter.__anext__(), timeout=st.wait_budget())
            except StopAsyncIteration:
                break
            except asyncio.TimeoutError:
                break
            if not chunk:
                break
            tally.feed(chunk)
            if ttft_ms is None and not event_is_ping(chunk):
                ttft_ms = int((_time.monotonic() - started) * 1000)
            out, done = st.feed(chunk)
            if done_filter is not None:
                out = done_filter.feed(out) if out else b""
            if out:
                yield out
            if done:
                asyncio.create_task(_drain_upstream(aiter, resp))
                handed_off = True
                break
        if done_filter is not None:
            tail = done_filter.flush()
            if tail:
                yield tail
    finally:
        if not handed_off:
            await resp.aclose()
        # Records even on a cut or a client disconnect: the tokens were billed
        # upstream whether or not the rest of the stream was read.
        if on_close is not None:
            try:
                now = _time.monotonic()
                on_close(
                    tally,
                    ttft_ms,
                    int((now - body_started) * 1000),
                    int((headers_at - started) * 1000) if headers_at is not None else None,
                    int((now - started) * 1000),
                )
            except Exception:
                pass


# How often the served set is re-read from the upstream, and the floor between
# two on-demand refreshes. The list only changes when `ccp render` runs, so this
# is a cheap poll, not a per-request lookup.
SERVED_REFRESH_S = 120.0
SERVED_MISS_COOLDOWN_S = 10.0


def _model_info_map(payload: dict) -> dict[str, dict[str, int]]:
    """model_name -> window fields from LiteLLM's ``/v1/model/info``.

    LiteLLM publishes ``max_input_tokens`` on its admin model-info endpoint,
    not on the OpenAI-standard ``/v1/models``. A routing group can have more
    than one deployment (and a fallback router), so advertise the *smallest*
    window in the group: the largest would be a false-safe ceiling.
    """
    out: dict[str, dict[str, int]] = {}
    data = payload.get("data") if isinstance(payload, dict) else None
    for entry in data or []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("model_name") or entry.get("model") or entry.get("id")
        if not isinstance(name, str) or not name:
            continue
        params = entry.get("litellm_params")
        info = params.get("model_info") if isinstance(params, dict) else None
        if not isinstance(info, dict):
            info = entry.get("model_info") if isinstance(entry.get("model_info"), dict) else {}
        for key in ("max_input_tokens", "max_output_tokens"):
            value = info.get(key)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                continue
            current = out.setdefault(name, {})
            current[key] = min(value, current.get(key, value))
    return out


async def refresh_served(app) -> set[str]:
    """Ask the upstream which model names it serves, and remember the catalog.

    The names drive remapping. The same poll also reads LiteLLM's
    ``/v1/model/info`` so ``/v1/models`` can advertise the context window;
    without it clients that only know the standard endpoint fall back to 256K.
    """
    upstream = app.state.upstream
    headers = {}
    if app.state.master_key:
        headers["authorization"] = f"Bearer {app.state.master_key}"
    try:
        r = await app.state.client.get(f"{upstream}/v1/models", headers=headers, timeout=5.0)
        if r.status_code == 200:
            data = r.json()
            names = {
                m.get("id")
                for m in (data.get("data") or [])
                if isinstance(m, dict) and isinstance(m.get("id"), str)
            }
            names.discard(None)
            if names:
                app.state.served = names
            if isinstance(data, dict) and isinstance(data.get("data"), list):
                app.state.models_payload = data
    except Exception:
        # An upstream that cannot answer keeps the previous list: a stale set
        # remaps no worse than no set at all.
        pass
    try:
        r = await app.state.client.get(f"{upstream}/v1/model/info", headers=headers, timeout=5.0)
        if r.status_code == 200:
            info = _model_info_map(r.json())
            if info:
                app.state.model_info = info
    except Exception:
        # Keep the previous map: a stale window is better than none, and the
        # next poll retries.
        pass
    app.state.served_at = time.monotonic()
    return app.state.served


async def models_catalog(request: Request) -> Response:
    """Serve ``/v1/models`` with the context window the upstream already knows.

    Standard clients (Hermes included) probe ``/v1/models`` and treat a missing
    window as unknown. Merge the catalog LiteLLM publishes on
    ``/v1/model/info`` so the standard endpoint tells the truth.
    """
    app = request.app
    if not app.state.models_payload or time.monotonic() - app.state.served_at >= SERVED_REFRESH_S:
        await refresh_served(app)
    payload = app.state.models_payload
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        # No cached list yet: let the normal proxy answer unchanged.
        return await proxy(request)
    merged = dict(payload)
    data = []
    for entry in payload["data"]:
        if isinstance(entry, dict):
            entry = dict(entry)
            name = entry.get("id")
            info = app.state.model_info.get(name) if isinstance(name, str) else None
            if info:
                for key, value in info.items():
                    entry.setdefault(key, value)
        data.append(entry)
    merged["data"] = data
    return JSONResponse(merged)


async def _remap_body(request: Request, forward_body: bytes) -> tuple[bytes, str | None]:
    """Point a request at the served name when the client asked for an old one."""
    app = request.app
    try:
        import json as _j
        doc = _j.loads(forward_body)
    except Exception:
        return forward_body, None
    if not isinstance(doc, dict) or not isinstance(doc.get("model"), str):
        return forward_body, None
    asked = doc["model"]
    served = app.state.served or set()
    if not serves(asked, served):
        # The name may be new (rendered a moment ago) or genuinely wrong. One
        # rate-limited refresh decides which, at the cost of a local call.
        now = time.monotonic()
        if now - app.state.served_at >= SERVED_MISS_COOLDOWN_S:
            served = await refresh_served(app)
    if not served or serves(asked, served):
        return forward_body, None
    model, note = remap_model(asked, served)
    if note is None:
        return forward_body, None
    doc["model"] = model
    import json as _j
    return _j.dumps(doc).encode("utf-8"), note


async def _served_loop(app) -> None:
    while True:
        await asyncio.sleep(SERVED_REFRESH_S)
        await refresh_served(app)


async def proxy(request: Request) -> Response:
    request_started = time.monotonic()
    upstream = request.app.state.upstream
    url = f"{upstream}{request.url.path}"
    if request.url.query:
        url = f"{url}?{request.url.query}"
    body = await request.body()
    forward_body, stripped_model = strip_1m_model(body)
    clamp_map = getattr(request.app.state, "clamp_map", {}) or {}
    # A client's model list is a copy of the bridge's, taken when it was
    # configured. When the curation narrows, the copy keeps asking for a name
    # LiteLLM no longer has and the answer is "Invalid model name passed in
    # model=..." - naming the model, and telling a configured client to look
    # elsewhere. The name is resolved before any rule looks at it, so the media
    # and clamp rules keyed on the served spelling still apply.
    remap_note: str | None = None
    if body:
        forward_body, remap_note = await _remap_body(request, forward_body)
    clamp_fallback = getattr(request.app.state, "clamp_fallback", None)
    rules = getattr(request.app.state, "request_rules", None) or {}
    sanitize_models = rules.get("sanitize_channel") or frozenset()
    text_only_models = rules.get("media_downgrade") or frozenset()
    string_system_models = rules.get("system_as_string") or frozenset()
    strip_reasoning_models = rules.get("strip_reasoning") or frozenset()
    try:
        import json as _j
        _sent_model = (_j.loads(forward_body) or {}).get("model", "") if forward_body else ""
    except Exception:
        _sent_model = ""
    channel_rewrites: list[str] = []
    if sanitize_models and norm_model_key(_sent_model) in sanitize_models:
        forward_body, channel_rewrites = sanitize_channel_markers(forward_body)
    # A text-only upstream refuses the whole request when it meets an image
    # (Qianfan: 400 "image_url is only supported by certain models"), and the
    # image is already in the durable history, so every later turn of that
    # session would fail the same way. Replacing the pixels with a marker keeps
    # the session alive; which models need it comes from the registry's
    # discovered `vision` flag via bridge/request_rules.json.
    media_dropped = 0
    if text_only_models and norm_model_key(_sent_model) in text_only_models:
        forward_body, media_dropped = downgrade_media(forward_body, _sent_model)
    # Some upstreams take only the string form of the system prompt. The
    # rewrite is per-model because the gateway that refuses it accepts the
    # block list from another model on the same connection.
    if _sent_model in string_system_models:
        forward_body, _sys_flattened = flatten_system(forward_body, _sent_model)
    # LiteLLM ignores use_chat_completions_url_for_anthropic_messages when the
    # request carries `thinking`, and rewrites the model to <p>/responses/<m>
    # (litellm#23841 bug 4). An upstream with no /responses front door answers
    # 404. Which models need this comes from bridge/request_rules.json.
    reasoning_stripped = False
    if strip_reasoning_models and norm_model_key(_sent_model) in strip_reasoning_models:
        forward_body, reasoning_stripped = strip_reasoning(forward_body)
    forward_body, tools_dropped = strip_unsupported_tools(forward_body, _sent_model)
    forward_body, clamped = clamp_max_tokens(forward_body, clamp_map, fallback=clamp_fallback)
    responses_api = request.url.path.rstrip("/") in RESPONSES_PATHS
    dropped_calls: list[str] = []
    if responses_api and request.method == "POST":
        forward_body, dropped_calls = sanitize_broken_tool_args(forward_body)
        if dropped_calls:
            print(
                f"[WATCHDOG] Dropped {len(dropped_calls)} history tool call(s) with "
                f"unparseable arguments: {', '.join(dropped_calls)}",
                flush=True,
            )
    fwd_headers, auth_note = _fwd_headers(
        request, getattr(request.app.state, "master_key", None)
    )
    native_route = resolve_native_responses(_sent_model, request.url.path)
    if native_route:
        target_url, native_token, real_model = native_route
        url = target_url
        if request.url.query:
            url = f"{url}?{request.url.query}"
        fwd_headers["authorization"] = f"Bearer {native_token}"
        try:
            import json as _j
            _doc = _j.loads(forward_body)
            _doc["model"] = real_model
            forward_body = _j.dumps(_doc).encode("utf-8")
        except Exception:
            pass
        auth_note = f"native-responses->{real_model}"
    try:
        import json as _j
        _b = _j.loads(forward_body) if forward_body else {}
        if stripped_model:
            print(f"[WATCHDOG] Stripped 1M suffix: {stripped_model} -> {_b.get('model')}", flush=True)
        if remap_note:
            print(f"[WATCHDOG] Model not served, resolved: {remap_note}", flush=True)
        if channel_rewrites:
            print(f"[WATCHDOG] Channel rewrites ({', '.join(channel_rewrites)}) for model={_b.get('model')}", flush=True)
        if media_dropped:
            print(f"[WATCHDOG] Dropped {media_dropped} media block(s) for text-only model={_b.get('model')}", flush=True)
        if tools_dropped:
            print(f"[WATCHDOG] Dropped {tools_dropped} unsupported tool(s) (web_search) for model={_b.get('model')}", flush=True)
        if reasoning_stripped:
            print(f"[WATCHDOG] Stripped thinking for model={_b.get('model')} (no /responses upstream)", flush=True)
        if clamped is not None:
            print(f"[WATCHDOG] Clamped max_tokens -> {clamped} for model={_b.get('model')}", flush=True)
        auth_bit = f" auth={auth_note}" if auth_note else ""
        print(f"[WATCHDOG] Request: path={request.url.path} model={_b.get('model')} thinking={_b.get('thinking')} max_tokens={_b.get('max_tokens')} body_bytes={len(forward_body)}{auth_bit}", flush=True)
    except Exception:
        pass
    timeout = httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0)
    client: httpx.AsyncClient = request.app.state.client
    # The channel's three conversation headers are a deployment-level
    # `extra_headers` in the registry, which LiteLLM adds — not the watchdog's
    # job. See registry/models.yaml and render_config.py.
    req = client.build_request(
        request.method,
        url,
        headers=fwd_headers,
        content=forward_body or None,
        timeout=timeout,
    )
    def fallback_request():
        """Retry through LiteLLM when the native /responses door is down.

        The body carries the upstream id (``gpt-6.1-sol``); LiteLLM only
        answers to the deployment it was rendered with
        (``qpcmqam-gpt-6.1-sol``). Sending it unchanged turned a transient 502
        into a 400 "Invalid model name", which names neither the outage nor
        the fix.
        """
        fb_body = body
        alias = litellm_alias_for(_sent_model) if native_route else None
        if alias:
            try:
                doc = json.loads(body)
                doc["model"] = alias
                fb_body = json.dumps(doc).encode("utf-8")
                print(
                    f"[WATCHDOG] Native fallback: model {_sent_model} -> {alias}",
                    flush=True,
                )
            except (ValueError, TypeError):
                pass
        fallback_url = f"{upstream}{request.url.path}"
        if request.url.query:
            fallback_url = f"{fallback_url}?{request.url.query}"
        fallback_headers, _ = _fwd_headers(
            request, getattr(request.app.state, "master_key", None)
        )
        return client.build_request(
            request.method,
            fallback_url,
            headers=fallback_headers,
            content=fb_body or None,
            timeout=timeout,
        )

    r = None
    for attempt in range(4):
        try:
            r = await client.send(req, stream=True)
            if native_route and r.status_code >= 500:
                print(f"[WATCHDOG] Native /responses returned {r.status_code}, falling back to LiteLLM", flush=True)
                await r.aclose()
                r = await client.send(fallback_request(), stream=True)
            break
        except httpx.ConnectError:
            if attempt == 3:
                if native_route:
                    print("[WATCHDOG] Native /responses connection failed, falling back to LiteLLM", flush=True)
                    r = await client.send(fallback_request(), stream=True)
                    break
                raise
            await asyncio.sleep(0.5)
    headers_at = time.monotonic()
    ctype = (r.headers.get("content-type") or "").lower()
    out_headers = {
        k: v
        for k, v in r.headers.items()
        if k.lower() not in HOP and k.lower() != "content-type"
    }
    ledger = getattr(request.app.state, "ledger", None)
    sent_model = _sent_model or "unknown"
    provider_map = getattr(request.app.state, "provider_map", None) or {}
    upstream_model = (r.headers.get("x-litellm-model-name") or "").strip()
    model_group = (r.headers.get("x-litellm-model-group") or "").strip()
    req_endpoint = request.url.path.rstrip("/") or "/"
    client_ip = request.client.host if request.client else ""
    req_source = classify_source(request.headers, client_ip=client_ip, endpoint=req_endpoint)
    req_ua = safe_user_agent(request.headers)
    _is_inference_path = req_endpoint in (
        "/v1/messages",
        "/messages",
        "/v1/chat/completions",
        "/chat/completions",
        "/v1/responses",
        "/responses",
    )

    def _header_ms(name: str) -> int | None:
        try:
            return int(float(r.headers.get(name, "")))
        except (TypeError, ValueError):
            return None

    def _resolve_provider(extra: dict | None = None) -> str:
        explicit = getattr(request.app.state, "provider", "") or ""
        if explicit:
            return explicit
        return infer_provider(
            {
                "model_group": model_group,
                "requested_model": sent_model,
                "model": sent_model,
                "extra": extra or {},
            },
            provider_map,
        )

    def _record(tally, ttft_ms, duration_ms, status, streamed, queue_ms=None, total_ms=None):
        if ledger is None:
            return
        try:
            ledger.record(
                provider=_resolve_provider(tally.usage.extra),
                model=tally.model or sent_model,
                usage=tally.usage,
                status=status,
                duration_ms=duration_ms,
                streamed=streamed,
                ttft_ms=ttft_ms,
                queue_ms=queue_ms,
                total_ms=total_ms,
                upstream_ms=_header_ms("x-litellm-response-duration-ms"),
                overhead_ms=_header_ms("x-litellm-overhead-duration-ms"),
                requested_model=sent_model,
                upstream_model=upstream_model,
                model_group=model_group,
                attempted_fallbacks=_header_ms("x-litellm-attempted-fallbacks"),
                attempted_retries=_header_ms("x-litellm-attempted-retries"),
                source=req_source,
                endpoint=req_endpoint,
                client_ip=client_ip,
                user_agent=req_ua,
            )
        except Exception:
            pass

    if "text/event-stream" in ctype:
        return StreamingResponse(
            _sse_body(
                r,
                ping_idle_s=request.app.state.ping_idle_s,
                first_byte_s=request.app.state.first_byte_s,
                on_close=lambda tally, ttft, dur, queue, total: _record(
                    tally, ttft, dur, r.status_code, True, queue, total
                ),
                responses_api=responses_api,
                request_started=request_started,
                headers_at=headers_at,
            ),
            status_code=r.status_code,
            media_type="text/event-stream",
            headers=out_headers,
        )

    data = await r.aread()
    now = time.monotonic()
    await r.aclose()
    if r.status_code < 400:
        # `/health`, `/v1/models` and friends share this port and carry no
        # usage; only a body that actually has counters is a billed request.
        tally = UsageTally()
        tally.absorb_json(data)
        if not tally.usage.is_empty():
            _record(
                tally,
                None,
                int((now - headers_at) * 1000),
                r.status_code,
                False,
                queue_ms=int((headers_at - request_started) * 1000),
                total_ms=int((now - request_started) * 1000),
            )
    elif ledger is not None and _is_inference_path:
        try:
            err_text = ""
            if data:
                try:
                    err_obj = json.loads(data)
                    if isinstance(err_obj, dict):
                        ev = err_obj.get("error")
                        err_text = (
                            ev.get("message", "") if isinstance(ev, dict) else str(ev or "")
                        )
                except Exception:
                    err_text = data.decode("utf-8", errors="replace").strip()
            ledger.record_error(
                provider=_resolve_provider(),
                model=sent_model,
                status=r.status_code,
                error=err_text[:240],
                queue_ms=int((headers_at - request_started) * 1000),
                total_ms=int((now - request_started) * 1000),
                upstream_ms=_header_ms("x-litellm-response-duration-ms"),
                overhead_ms=_header_ms("x-litellm-overhead-duration-ms"),
                requested_model=sent_model,
                upstream_model=upstream_model,
                model_group=model_group,
                attempted_fallbacks=_header_ms("x-litellm-attempted-fallbacks"),
                attempted_retries=_header_ms("x-litellm-attempted-retries"),
                source=req_source,
                endpoint=req_endpoint,
                client_ip=client_ip,
                user_agent=req_ua,
            )
        except Exception:
            pass
    return Response(
        content=data,
        status_code=r.status_code,
        headers=out_headers,
        media_type=r.headers.get("content-type"),
    )


def load_request_rules(path: str | None) -> dict[str, set[str]]:
    """Load per-model request rewrites from ``bridge/request_rules.json``.

    Shape: ``{"sanitize_channel": ["codebuddy", "codebuddy-glm", ...]}``.
    Model names are normalized (``[1m]`` stripped, lower-cased) on both sides so
    a rule written once covers the bracketed spelling the client actually sends.
    A missing or malformed file yields ``{}`` — rules are an optimisation for
    picky gateways, never a precondition for proxying.
    """
    import json
    from pathlib import Path

    candidates = [path] if path else []
    candidates.append(str(_BRIDGE_DIR / "request_rules.json"))
    for cand in candidates:
        if not cand:
            continue
        fp = Path(cand)
        if not fp.is_file():
            continue
        try:
            raw = json.loads(fp.read_text())
        except Exception:
            continue
        if not isinstance(raw, dict):
            continue
        out: dict[str, set[str]] = {}
        for rule, names in raw.items():
            if isinstance(names, list):
                out[str(rule)] = {norm_model_key(n) for n in names if isinstance(n, str)}
        return out
    return {}


def load_clamp_map(path: str | None) -> tuple[dict[str, int], int | None]:
    """Load {model: max_output} from a JSON file. Returns ({}, None) if missing.

    The fallback cap is the minimum across all models, so an unknown model is
    still clamped to the most conservative known output limit.
    """
    import json
    from pathlib import Path

    candidates = [path] if path else []
    candidates.append(str(_BRIDGE_DIR / "clamp_map.json"))
    for cand in candidates:
        if not cand:
            continue
        fp = Path(cand)
        if not fp.is_file():
            continue
        try:
            raw = json.loads(fp.read_text())
        except Exception:
            continue
        if not isinstance(raw, dict):
            continue
        clean = {str(k): int(v) for k, v in raw.items() if isinstance(v, (int, float))}
        fallback = clean.pop("__fallback__", None)
        if fallback is None and clean:
            fallback = min(clean.values())
        return clean, fallback
    return {}, None


def build_app(
    upstream: str,
    ping_idle_s: float,
    first_byte_s: float = 90.0,
    usage_path: str | None = None,
    clamp_map: dict[str, int] | None = None,
    clamp_fallback: int | None = None,
    request_rules: dict[str, set[str]] | None = None,
    master_key: str | None = None,
) -> Starlette:
    methods = ["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"]
    app = Starlette(
        routes=[
            # The model list is the one GET we answer ourselves: it carries the
            # context window LiteLLM only publishes on /v1/model/info. Keep it
            # ahead of the catch-all proxy so the standard endpoint is honest.
            Route("/v1/models", models_catalog, methods=["GET"]),
            Route("/models", models_catalog, methods=["GET"]),
            Route("/", proxy, methods=methods),
            Route("/{path:path}", proxy, methods=methods),
        ]
    )
    app.state.upstream = upstream.rstrip("/")
    app.state.ping_idle_s = ping_idle_s
    app.state.first_byte_s = first_byte_s
    app.state.clamp_map = clamp_map or {}
    app.state.clamp_fallback = clamp_fallback
    app.state.request_rules = request_rules or {}
    # The credential the bridge forwards: LiteLLM accepts only this one.
    app.state.master_key = master_key
    # The names the upstream serves, refreshed on a timer; empty until the
    # first successful read, and an empty set disables the remap entirely.
    app.state.served = set()
    app.state.served_at = 0.0
    # The raw /v1/models payload plus the window fields from /v1/model/info.
    # Both are refreshed by the same 120s poll; an empty map just means the
    # catalog has no window to advertise yet.
    app.state.models_payload = {}
    app.state.model_info = {}
    # The ledger is optional: --no-usage keeps the proxy byte-identical to what
    # it was, for anyone who would rather not write a file per request.
    app.state.ledger = UsageLedger(usage_path) if usage_path else None
    app.state.provider_map = load_provider_map()
    # The upstream is LiteLLM on this machine. A request to 127.0.0.1 that
    # the HTTP proxy answers for comes back 502 with an empty body, and the
    # bridge then looks broken while both processes are perfectly healthy.
    # The proxy env a service inherits is not the one a shell has, so the
    # bypass is enforced here.
    ensure_loopback_bypass()
    app.state.client = httpx.AsyncClient(timeout=None, mounts=loopback_mounts())

    @asynccontextmanager
    async def _lifespan(_app):
        # Starlette 1.x dropped `add_event_handler`, and the served set has to
        # be read once the client exists - which is after build_app returns.
        await refresh_served(app)
        print(
            f"[WATCHDOG] served models: {len(app.state.served)} names from {app.state.upstream}",
            flush=True,
        )
        task = asyncio.create_task(_served_loop(app))
        try:
            yield
        finally:
            task.cancel()

    app.router.lifespan_context = _lifespan
    return app


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=4000)
    p.add_argument("--upstream", default="http://127.0.0.1:4001")
    p.add_argument("--idle-seconds", type=float, default=0.0, help="0=never idle-cut (required for long Explore/tool turns)")
    p.add_argument("--first-byte-seconds", type=float, default=90.0)
    p.add_argument("--clamp-map", default=None, help="Path to clamp_map.json (default: bridge/clamp_map.json)")
    p.add_argument("--request-rules", default=None, help="Path to request_rules.json (default: bridge/request_rules.json)")
    p.add_argument("--no-clamp", action="store_true", help="Disable max_tokens clamping")
    p.add_argument(
        "--litellm-config",
        default=None,
        help="the LiteLLM config the bridge credential is read from (default: ~/.config/litellm/config.yaml)",
    )
    p.add_argument(
        "--usage-path",
        default=str(Path.home() / ".local/state/ccp/usage.jsonl"),
        help="Per-request token ledger (default: ~/.local/state/ccp/usage.jsonl)",
    )
    p.add_argument("--no-usage", action="store_true", help="Do not record token usage")
    args = p.parse_args()
    import uvicorn

    if args.no_clamp:
        cmap, cfallback = {}, None
    else:
        cmap, cfallback = load_clamp_map(args.clamp_map)
    rules = load_request_rules(args.request_rules)
    master_key, key_source = load_master_key(args.litellm_config)
    print(f"[WATCHDOG] bridge credential: read from {key_source}", flush=True)
    print(f"[WATCHDOG] max_tokens clamp: {len(cmap)} models, fallback={cfallback}", flush=True)
    print(
        "[WATCHDOG] request rules: "
        + (", ".join(f"{k}={len(v)} models" for k, v in sorted(rules.items())) or "none"),
        flush=True,
    )

    usage_path = None if args.no_usage else args.usage_path
    print(
        f"[WATCHDOG] usage ledger: {usage_path or 'off'}",
        flush=True,
    )

    uvicorn.run(
        build_app(
            args.upstream,
            args.idle_seconds,
            args.first_byte_seconds,
            usage_path=usage_path,
            clamp_map=cmap,
            clamp_fallback=cfallback,
            request_rules=rules,
            master_key=master_key,
        ),
        host=args.host,
        port=args.port,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
