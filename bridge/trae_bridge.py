#!/usr/bin/env python3
"""trae_bridge.py — expose the Trae CLI subscription as an Anthropic endpoint.

TraeCLI (ByteDance's enterprise coding agent) publishes no public API. It
authenticates with a personal access token and then runs every model turn
through one private, streaming RPC:

    POST https://api.enterprise.trae.cn/api/ide/v2/llm_raw_chat

That call is the only way to reach the models the subscription pays for
(GLM-5.3, Kimi-K3, MiniMax-M3, Doubao-Seed, DeepSeek-V4.1…), so this file
replays it and re-shapes the result into the Anthropic Messages API that Claude
Code speaks.

Why an adapter instead of LiteLLM
---------------------------------
Every other provider in ccp is either Anthropic-native or OpenAI-compatible, so
LiteLLM can front it. Trae is neither: the request carries a bespoke ``Extra``
header, ``config_name``/``model_name`` are Trae catalogue ids rather than model
names, and the response is an SSE dialect (``event: output`` carrying a
``tool_calls`` array) that no LiteLLM provider understands. Translating here
keeps LiteLLM out of the path entirely, so this provider needs no bridge, no
:4000 hop, and no change to the running LiteLLM/watchdog deployment.

Protocol notes (all verified against the live service)
-----------------------------------------------------
* Auth is two-step: the PAT in ``TRAECLI_PERSONAL_ACCESS_TOKEN`` is exchanged
  for a JWT via ``/cloudide/api/v3/trae/oauth/ExchangeToken``. The JWT lasts 14
  days; the PAT does not expire, so the exchange just runs at startup and again
  when the JWT is near expiry.
* ``tools[].function.parameters`` must be a **JSON-encoded string**. Trae
  answers a bare HTTP 500 — with the literal body ``Internal Server Error`` and
  nothing else — if you pass an object. This is the single most expensive
  detail in the protocol to rediscover, so it is asserted in the tests.
* Streaming deltas arrive as ``event: output`` holding ``response`` (text),
  ``reasoning_content`` (thinking) and ``tool_calls`` (indexed function calls
  whose ``arguments`` stream in fragments).
* ``event: done`` carries ``finish_reason``; ``event: token_usage`` carries the
  counts; ``event: metadata`` names the real upstream model.
* An empty ``response`` with populated ``reasoning_content`` is normal — Trae
  streams thinking before content.
* A turn that is purely a tool call still carries ``content: " "`` (a single
  space). Reproducing that matters: it is what makes the follow-up tool_result
  turn valid.

Limitations (v1)
----------------
* ``max_tokens`` / ``temperature`` are accepted and ignored: Trae chooses the
  output cap from its own catalogue entry.
* A text-only model still cannot read pixels. When a request carries images
  and the selected model's catalogue row has ``multimodal=False``, the adapter
  first asks ``CCP_TRAE_VISION_MODEL`` (default ``glm-5.3-flash``) to describe
  each unique image, replaces the image blocks with those descriptions, and
  sends the resulting text conversation to the requested model. Descriptions
  are cached in memory by image hash so later turns do not re-parse history.
  A vision-capable model (doubao-seed, glm-5.3-flash, etc.) receives pixels
  directly as before.

Usage:
  python3 trae_bridge.py --check              # validate auth, print identity
  python3 trae_bridge.py --list-models        # what the subscription exposes
  python3 trae_bridge.py --serve [--port N]   # run the Anthropic endpoint
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from usage_ledger import (  # noqa: E402
    Usage,
    UsageLedger,
    classify_source,
    safe_user_agent,
)

DEFAULT_TRAE_LEDGER = Path.home() / ".local" / "state" / "ccp" / "usage_trae.jsonl"

TRAE_HOST = "https://api.enterprise.trae.cn"
DEFAULT_PORT = 4100
# The CLI ships this app id; the gateway rejects requests without it.
TRAE_APP_ID = "7b3f9dc2-8a4e-5c6d-2f1b-9e4a3c5b7df0"
# Trae gates the model catalogue on these client-version headers: the older
# 99.99.99/20260206 pair still answers only the legacy 19-row list (1017
# DeepSeek, no Kimi 3.2). The 0.218.0/20260908 pair matches Trae CLI 0.218 and
# returns the 29-row list including DeepSeek-V4.1-Flash-1214 + kimi-k3.2-flash.
TRAE_IDE_VERSION = "0.218.0"
TRAE_IDE_VERSION_CODE = "20260908"

# Re-exchange the PAT this long before the JWT actually lapses, so a long turn
# never starts on a token that expires mid-stream.
JWT_RENEW_MARGIN_MS = 10 * 60 * 1000

# A bad or slow PAT must not hold the whole bridge at startup. Accounts are
# exchanged in parallel, and this is the per-account ceiling; a slow one is
# skipped (and cooled down) while the healthy ones start serving.
JWT_TIMEOUT_S = 15

# The catalogue changes rarely; TraeCLI itself fetches it once per process.
CATALOGUE_TTL_S = 600

# Image pre-parser for text-only Trae models. Override with an env var if
# the Trae catalogue changes its GLM row or another fast vision model wins.
VISION_PARSER_MODEL = os.environ.get("CCP_TRAE_VISION_MODEL", "glm-5.3-flash")
VISION_PARSER_PROMPT = (
    "请详细解析这张图片，供一个无法直接查看图片的文本编程模型使用。"
    "请保留所有可见文字、代码、报错、表格、数字、界面元素和关键细节，"
    "如为截图请说明其含义和异常点。只输出图片内容的客观描述。"
)
_VISION_CACHE: "OrderedDict[str, str]" = OrderedDict()
_VISION_CACHE_LOCK = threading.Lock()
_VISION_CACHE_MAX = 256


def _opener() -> urllib.request.OpenerDirector:
    """An opener that honours the ambient proxy *and* ``no_proxy``.

    ``build_opener()`` with no arguments installs the default ProxyHandler,
    which reads ``HTTPS_PROXY``/``NO_PROXY`` at construction time and calls
    ``proxy_bypass`` per request. That is exactly what Go's client does for
    TraeCLI, so both agree on how this host is reached.
    """
    return urllib.request.build_opener()


# Rows Trae lists in its own catalogue that are not models the subscription
# serves. `summary` backs Trae's own history compaction and
# `custom_model_placeholder` is the slot for bring-your-own-key models; both
# are hidden from Trae's /model picker. They carry a model_name, so filtering
# on that alone lets them into the registry as if they were pickable.
_TRAE_INTERNAL_ROWS = ("summary", "custom_model_placeholder")


# Trae's catalogue publishes prompt_max_tokens as a per-request cap (168000
# for most rows), not the model's real window. These models were needle-probed
# past that cap; keep this map in sync with discover_models.ctx_measured so
# /v1/models advertises the same window the registry renders.
_CTX_OVERRIDES = {
    "DeepSeek-V4.1-Flash-1214": 1000000,
    "kimi-k3.2-flash": 1000000,
    "glm-5.3-flashx": 1000000,
    "glm-5.3-flash": 1000000,
    "Doubao_1_6": 184000,
}


def _catalogue_from(payload: dict) -> list[dict]:
    """Turn a get_config_list response into the models this subscription serves."""
    out = []
    for entry in payload.get("config_info_list") or []:
        details = (entry.get("model_detail_list") or [{}])[0]
        if not details.get("model_name"):
            continue  # no routable backend behind this row
        if entry["config_name"] in _TRAE_INTERNAL_ROWS:
            continue
        display = entry.get("display_config") or {}
        out.append({
            "config_name": entry["config_name"],
            "model_name": details["model_name"],
            "display_name": display.get("display_name") or entry["config_name"],
            "ctx": _CTX_OVERRIDES.get(
                entry["config_name"],
                details.get("prompt_max_tokens") or 128000,
            ),
            "max_output": details.get("max_tokens") or 8192,
            "vision": bool(display.get("multimodal")),
        })
    return out


class TraeAuth:
    """Owns the PAT -> JWT exchange, its 14-day lifetime, and the catalogue."""

    def __init__(self, pat: str | None = None, verbose: bool = False):
        self.pat = pat or os.environ.get("TRAECLI_PERSONAL_ACCESS_TOKEN", "")
        self.verbose = verbose
        self._jwt: str | None = None
        self._expires_ms = 0
        self._lock = threading.Lock()
        self._catalogue: list[dict] | None = None
        self._catalogue_at = 0.0
        self._opener = _opener()
        self.identity: dict = {}
        if not self.pat:
            raise SystemExit(
                "TRAECLI_PERSONAL_ACCESS_TOKEN is not set.\n"
                "TraeCLI writes it to ~/.bashrc once you have logged in; run\n"
                "  ccp auth trae\n"
                "to copy it into the bridge's secrets file."
            )

    def _log(self, msg: str) -> None:
        if self.verbose:
            print("[trae] " + msg, file=sys.stderr, flush=True)

    @staticmethod
    def logid() -> str:
        return "%019d" % int(time.time() * 1000) + uuid.uuid4().hex

    def _post(self, path: str, body: dict, headers: dict, timeout: int = 300):
        req = urllib.request.Request(TRAE_HOST + path,
                                     data=json.dumps(body).encode(), method="POST")
        req.add_header("Content-Type", "application/json")
        for k, v in headers.items():
            req.add_header(k, v)
        return self._opener.open(req, timeout=timeout)

    def jwt(self, force: bool = False) -> str:
        """Return a valid JWT, exchanging the PAT when needed."""
        with self._lock:
            now = int(time.time() * 1000)
            if not force and self._jwt and now < self._expires_ms - JWT_RENEW_MARGIN_MS:
                return self._jwt
            logid = self.logid()
            try:
                resp = self._post(
                    "/cloudide/api/v3/trae/oauth/ExchangeToken",
                    {"RefreshToken": self.pat},
                    {"X-Client-Request-Id": logid, "X-Tt-Logid": logid},
                    timeout=JWT_TIMEOUT_S,
                )
                payload = json.load(resp)
            except urllib.error.HTTPError as e:
                raise SystemExit(
                    "Trae rejected the personal access token (HTTP %d): %s"
                    % (e.code, e.read()[:300].decode("utf-8", "replace"))) from e
            except Exception as e:
                raise SystemExit(
                    "Trae token exchange failed: %s" % (e,)) from e
            if payload.get("code") != 0:
                raise SystemExit("Trae token exchange failed: %s"
                                 % json.dumps(payload)[:300])
            data = payload["Data"]
            self._jwt = data["Token"]
            self._expires_ms = int(data["TokenExpireAt"])
            self._log("jwt refreshed, valid for %.1fh"
                      % ((self._expires_ms - now) / 3600000))
            if not self.identity:
                self._fetch_identity()
            return self._jwt

    def _fetch_identity(self) -> None:
        """Best-effort: who the subscription belongs to (cosmetic)."""
        try:
            logid = self.logid()
            resp = self._post("/cloudide/api/v3/trae/GetUserInfo", {},
                              {"Authorization": "Cloud-IDE-JWT " + (self._jwt or ""),
                               "X-Cloudide-Token": self._jwt or "",
                               "X-Client-Request-Id": logid, "X-Tt-Logid": logid},
                              timeout=JWT_TIMEOUT_S)
            self.identity = json.load(resp)
        except Exception as e:
            self._log("identity lookup skipped: %r" % (e,))

    def rpc(self, path: str, body: dict, timeout: int = 300):
        """POST a Trae RPC with a fresh JWT and the app-identity headers."""
        tok = self.jwt()
        logid = self.logid()
        return self._post(path, body, {
            "Authorization": "Cloud-IDE-JWT " + tok,
            "X-App-Id": TRAE_APP_ID,
            "X-Client-Request-Id": logid,
            "X-Ide-Version": TRAE_IDE_VERSION,
            "X-Ide-Version-Code": TRAE_IDE_VERSION_CODE,
            "X-Ide-Function": "chat",
            "X-Tt-Logid": logid,
        }, timeout=timeout)

    def catalogue(self, refresh: bool = False) -> list[dict]:
        """The models this subscription may call, with their real limits."""
        with self._lock:
            fresh = (self._catalogue is not None
                     and time.time() - self._catalogue_at < CATALOGUE_TTL_S)
            if fresh and not refresh:
                return self._catalogue
        payload = json.load(self.rpc("/api/ide/v1/cli/get_config_list",
                                     {"function": "chat"}))
        out = _catalogue_from(payload)
        with self._lock:
            self._catalogue = out
            self._catalogue_at = time.time()
        return out


def parse_pats(raw: str | None) -> list[str]:
    """Split a comma/whitespace-separated PAT string into unique tokens."""
    if not raw:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for part in re.split(r"[\s,]+", raw.strip()):
        tok = part.strip().strip('"').strip("'")
        if tok and tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


class TraeAuthPool:
    """Round-robin pool of TraeAuth accounts with per-account cooldowns."""

    def __init__(self, accounts: list[TraeAuth], verbose: bool = False):
        if not accounts:
            raise SystemExit(
                "TRAECLI_PERSONAL_ACCESS_TOKEN is not set.\n"
                "TraeCLI writes it to ~/.bashrc once you have logged in; run\n"
                "  ccp auth trae\n"
                "to copy it into the bridge's secrets file."
            )
        self.accounts = accounts
        self.verbose = verbose
        self._lock = threading.Lock()
        self._cursor = 0
        self._cooldown_until: list[float] = [0.0] * len(accounts)
        self._last_error: list[str] = [""] * len(accounts)

    @classmethod
    def from_env(cls, pat: str | None = None, verbose: bool = False) -> "TraeAuthPool":
        raw = pat if pat is not None else os.environ.get("TRAECLI_PERSONAL_ACCESS_TOKEN", "")
        pats = parse_pats(raw)
        accounts = [TraeAuth(pat=p, verbose=verbose) for p in pats]
        return cls(accounts, verbose=verbose)

    def label(self, idx: int) -> str:
        pat = self.accounts[idx].pat
        suffix = pat[-6:] if len(pat) >= 6 else pat
        return f"#{idx + 1}(...{suffix})"

    def primary(self) -> TraeAuth:
        return self.accounts[0]

    def jwt(self, force: bool = False) -> list[tuple[int, bool, str]]:
        """Exchange PAT->JWT for all accounts in parallel; skip the slow ones.

        A single dead/slow PAT used to hold the whole bridge before it bound
        its port. Each account now has its own timeout, and one failure only
        cools that account down while the healthy ones start serving.
        """
        by_idx: dict[int, tuple[int, bool, str]] = {}
        if not self.accounts:
            return []

        with ThreadPoolExecutor(max_workers=len(self.accounts)) as pool:
            futures = {
                pool.submit(auth.jwt, force=force): idx
                for idx, auth in enumerate(self.accounts)
            }
            for future in as_completed(futures):
                idx = futures[future]
                try:
                    future.result()
                    by_idx[idx] = (idx, True, "")
                except SystemExit as e:
                    msg = str(e)
                    self.mark_cooldown(idx, 300.0, msg)
                    by_idx[idx] = (idx, False, msg)
                    print(f"[trae] WARNING: account {self.label(idx)} auth failed: {msg}",
                          file=sys.stderr, flush=True)
                except Exception as e:  # timeout, DNS, TLS, ...
                    msg = "Trae token exchange failed: %s" % (e,)
                    self.mark_cooldown(idx, 300.0, msg)
                    by_idx[idx] = (idx, False, msg)
                    print(f"[trae] WARNING: account {self.label(idx)} auth failed: {msg}",
                          file=sys.stderr, flush=True)

        results = [by_idx[i] for i in sorted(by_idx)]
        if not any(ok for _, ok, _ in results):
            raise SystemExit(results[0][2] if results else "No valid Trae accounts")
        return results

    def catalogue(self, refresh: bool = False) -> list[dict]:
        """Fetch catalogue from the first healthy account."""
        last_err: Exception | None = None
        for idx in range(len(self.accounts)):
            _, auth = self.pick()
            try:
                return auth.catalogue(refresh=refresh)
            except Exception as e:
                last_err = e
        assert last_err is not None
        raise last_err

    def pick(self, exclude: set[int] | None = None) -> tuple[int, TraeAuth]:
        """Pick the next available account via round-robin, skipping cooled-down ones."""
        now = time.monotonic()
        excluded = exclude or set()
        with self._lock:
            n = len(self.accounts)
            candidates = [i for i in range(n) if i not in excluded]
            if not candidates:
                candidates = list(range(n))

            # Walk in round-robin order starting from _cursor.
            for offset in range(n):
                idx = (self._cursor + offset) % n
                if idx in excluded:
                    continue
                if now >= self._cooldown_until[idx]:
                    self._cursor = (idx + 1) % n
                    return idx, self.accounts[idx]

            # Every candidate is in cooldown; pick the one expiring soonest.
            best = min(candidates, key=lambda i: self._cooldown_until[i])
            self._cursor = (best + 1) % n
            return best, self.accounts[best]

    def mark_cooldown(self, idx: int, seconds: float, reason: str = "") -> None:
        with self._lock:
            self._cooldown_until[idx] = max(
                self._cooldown_until[idx], time.monotonic() + seconds)
            self._last_error[idx] = reason
        if self.verbose:
            print(f"[trae] account {self.label(idx)} cooled down for {seconds:.0f}s: {reason}",
                  file=sys.stderr, flush=True)

    def clear_cooldown(self, idx: int) -> None:
        with self._lock:
            self._cooldown_until[idx] = 0.0
            self._last_error[idx] = ""

    def status(self) -> dict:
        now = time.monotonic()
        with self._lock:
            cooled = sum(1 for t in self._cooldown_until if t > now)
        total = len(self.accounts)
        return {"total": total, "healthy": total - cooled, "cooldown": cooled}


# ── Trae <-> Anthropic translation ────────────────────────────────────────

def _image_block(block: dict) -> dict | None:
    """Anthropic ``image`` block -> Trae's OpenAI-style ``image_url`` block.

    Verified against a captured vision-model turn: Trae takes images exactly as
    OpenAI does, as a data URL on a *user* message:

        {"type": "image_url",
         "image_url": {"url": "data:image/png;base64,..."}}

    Anthropic sends ``{"type": "image", "source": {"type": "base64",
    "media_type": ..., "data": ...}}`` (or a ``url`` source), so this just
    re-wraps the payload. Returns None for a block we cannot translate, so the
    caller can fall back to a text note instead of dropping the turn.
    """
    source = block.get("source") or {}
    stype = source.get("type")
    if stype == "base64" and source.get("data"):
        media = source.get("media_type") or "image/png"
        return {"type": "image_url",
                "image_url": {"url": "data:%s;base64,%s" % (media, source["data"])}}
    if stype == "url" and source.get("url"):
        return {"type": "image_url", "image_url": {"url": source["url"]}}
    return None


def _user_parts(content) -> list[dict]:
    """Anthropic user content -> Trae content parts (text and images).

    Images ride alongside text in one user message, which is what Trae itself
    emits when an image is pasted. A tool_result is NOT handled here — the
    caller splits those into ``role: tool`` messages.
    """
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    parts = []
    for block in content or []:
        if isinstance(block, str):
            parts.append({"type": "text", "text": block})
        elif isinstance(block, dict) and block.get("type") == "image":
            image = _image_block(block)
            if image:
                parts.append(image)
            else:
                # Never silently lose the turn: say so in-band, the same way
                # TraeCLI reports an unreadable image to the model.
                parts.append({"type": "text",
                              "text": "[image omitted: unsupported source]"})
        else:
            parts.append({"type": "text", "text": _text_of([block])})
    return parts


def _text_of(content, images_as_placeholder: bool = True) -> str:
    """Flatten an Anthropic content field (string or block list) to text.

    ``images_as_placeholder=False`` drops image blocks entirely instead of
    noting them — used where the image is being sent separately (a tool_result
    whose pixels travel on the following user turn).
    """
    if isinstance(content, str):
        return content
    parts = []
    for block in content or []:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict):
            btype = block.get("type")
            if btype == "text":
                parts.append(block.get("text") or "")
            elif btype == "tool_result":
                parts.append(_text_of(block.get("content"), images_as_placeholder))
            elif btype == "image" and images_as_placeholder:
                # Real images go through _user_parts, which emits an image_url
                # block; this placeholder only covers text-only contexts (a
                # system prompt, or a flattened tool result).
                parts.append("[image]")
    return "".join(parts)


def _has_image_blocks(messages) -> bool:
    """True when any translatable Anthropic image block is present."""
    def walk(value) -> bool:
        if isinstance(value, dict):
            if value.get("type") == "image" and _image_block(value) is not None:
                return True
            return any(walk(v) for v in value.values())
        if isinstance(value, list):
            return any(walk(v) for v in value)
        return False
    return walk(messages or [])


def _image_key(block: dict) -> str:
    """Stable cache key for an Anthropic image block (never logs the pixels)."""
    source = block.get("source") or {}
    stype = source.get("type")
    if stype == "base64":
        h = hashlib.sha256()
        h.update(VISION_PARSER_MODEL.encode("utf-8"))
        h.update(b"\0")
        h.update(str(source.get("media_type") or "image/png").encode("utf-8"))
        h.update(b"\0")
        h.update(str(source.get("data") or "").encode("utf-8"))
        return h.hexdigest()
    if stype == "url":
        h = hashlib.sha256()
        h.update(VISION_PARSER_MODEL.encode("utf-8"))
        h.update(b"\0")
        h.update(str(source.get("url") or "").encode("utf-8"))
        return h.hexdigest()
    raw = json.dumps(block, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _textualize_images(messages, describe) -> list:
    """Return a copy of messages with image blocks replaced by text.

    ``describe(block) -> str`` is called for each translatable image. Images
    inside ``tool_result`` blocks are rewritten too. Unsupported image sources
    are left alone so the normal translator can emit its in-band placeholder.
    """
    def rewrite(value):
        if isinstance(value, list):
            return [rewrite(item) for item in value]
        if not isinstance(value, dict):
            return value
        if value.get("type") == "image" and _image_block(value) is not None:
            text = describe(value)
            return {
                "type": "text",
                "text": "[图片内容（%s 解析）]\n%s" % (VISION_PARSER_MODEL, text),
            }
        if "content" in value and isinstance(value.get("content"), (list, dict)):
            copied = dict(value)
            copied["content"] = rewrite(value["content"])
            return copied
        return dict(value)

    return rewrite(list(messages or []))


def _describe_image(auth, block: dict, verbose: bool = False) -> str:
    """Ask the vision parser model to describe one image block."""
    messages = [{"role": "user", "content": [
        {"type": "text", "text": VISION_PARSER_PROMPT},
        block,
    ]}]
    stream = TraeStream(
        auth=auth, model=VISION_PARSER_MODEL, messages=messages,
        system=None, tools=None, verbose=verbose, parse_images=False,
    )
    q = stream.start()
    first = q.get()
    if first[0] in ("error", "empty"):
        raise RuntimeError("GLM image parse failed: %s" % first[1])
    parts: list[str] = []
    item = first
    while True:
        kind, data = item
        if kind == "eof":
            break
        if kind == "error":
            raise RuntimeError("GLM image parse failed: %s" % data)
        if kind == "output" and isinstance(data, dict):
            text = data.get("response")
            if text:
                parts.append(str(text))
        item = q.get()
    out = "".join(parts).strip()
    if not out:
        raise RuntimeError("GLM image parse returned an empty description")
    return out


def _describe_image_cached(auth, block: dict, verbose: bool = False) -> str:
    """Describe an image once per hash; later turns reuse the text."""
    key = _image_key(block)
    with _VISION_CACHE_LOCK:
        cached = _VISION_CACHE.get(key)
        if cached is not None:
            _VISION_CACHE.move_to_end(key)
            return cached
    text = _describe_image(auth, block, verbose)
    with _VISION_CACHE_LOCK:
        _VISION_CACHE[key] = text
        _VISION_CACHE.move_to_end(key)
        while len(_VISION_CACHE) > _VISION_CACHE_MAX:
            _VISION_CACHE.popitem(last=False)
    print("[trae] image parsed via %s (%d chars)" % (VISION_PARSER_MODEL, len(text)),
          file=sys.stderr, flush=True)
    return text


def anthropic_to_trae(messages: list[dict], system) -> list[dict]:
    """Anthropic Messages -> Trae's message list.

    Trae takes OpenAI-shaped roles but Anthropic-shaped content: every message
    carries ``content: [{type: text, text: ...}]``. Tool calls ride on the
    assistant turn as ``tool_calls`` (each with ``function_call``, singular)
    and tool output comes back as ``role: tool`` plus ``tool_call_id``.
    """
    out: list[dict] = []
    sys_text = _text_of(system)
    if sys_text.strip():
        out.append({"role": "system", "content": [{"type": "text", "text": sys_text}]})

    for msg in messages or []:
        role, content = msg.get("role"), msg.get("content")

        if role == "assistant":
            texts, calls = [], []
            if isinstance(content, str):
                texts.append(content)
            for block in content or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    texts.append(block.get("text") or "")
                elif block.get("type") == "tool_use":
                    calls.append({
                        "index": len(calls),
                        "id": block.get("id"),
                        "type": "function",
                        "function_call": {
                            "name": block.get("name") or "",
                            "arguments": json.dumps(block.get("input") or {}),
                        },
                    })
            entry: dict = {
                "role": "assistant",
                # Trae sends a single space when a turn is purely a tool call.
                "content": [{"type": "text", "text": "".join(texts) or " "}],
            }
            if calls:
                entry["tool_calls"] = calls
            out.append(entry)

        elif role == "user":
            blocks = content if isinstance(content, list) else [content]
            # Text and images coalesce into ONE user turn, the way Trae itself
            # emits a pasted image. A tool_result is the exception: it becomes a
            # `role: tool` message, and any image it carried follows as its own
            # user turn (an image cannot ride on a tool message).
            pending: list[dict] = []

            def flush() -> None:
                if pending:
                    out.append({"role": "user", "content": list(pending)})
                    pending.clear()

            for block in blocks:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    flush()
                    inner = block.get("content")
                    # Text goes on the tool message without any `[image]`
                    # placeholder — images are sent separately right after.
                    out.append({
                        "role": "tool",
                        "content": [{"type": "text",
                                     "text": _text_of(inner, images_as_placeholder=False)}],
                        "tool_call_id": block.get("tool_use_id"),
                    })
                    images = [p for p in _user_parts(inner)
                              if p.get("type") == "image_url"]
                    if images:
                        out.append({"role": "user", "content": images})
                else:
                    pending.extend(_user_parts([block]))
            flush()

        else:
            out.append({"role": role or "user",
                        "content": [{"type": "text", "text": _text_of(content)}]})
    return out


def anthropic_tools_to_trae(tools) -> list[dict]:
    """Anthropic tool defs -> Trae's OpenAI-style list.

    ``parameters`` MUST be a JSON string. An object makes Trae answer HTTP 500
    with a body-less "Internal Server Error".
    """
    out = []
    for tool in tools or []:
        name = tool.get("name")
        if not name:
            continue
        out.append({
            "type": "function",
            "function": {
                "name": name,
                "description": tool.get("description") or "",
                "parameters": json.dumps(
                    tool.get("input_schema") or {"type": "object", "properties": {}},
                    sort_keys=True,
                ),
            },
        })
    return out


def _stop_reason(finish_reason: str, had_tool_call: bool) -> str:
    if had_tool_call:
        return "tool_use"
    if finish_reason in ("length", "max_tokens"):
        return "max_tokens"
    return "end_turn"


class TraeStream:
    """One llm_raw_chat call, run on a thread and surfaced as an event queue."""

    def __init__(self, auth: TraeAuth, model: str, messages, system, tools,
                 max_tokens=None, temperature=None, metadata=None, verbose=False,
                 parse_images: bool = True):
        self.auth = auth
        self.verbose = verbose
        self.model = model
        self.messages = messages
        self.system = system
        self.tools = tools
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.metadata = metadata or {}
        self.parse_images = parse_images
        self.last_http_status: int | None = None

    def resolve(self) -> dict:
        """Map a requested name onto a catalogue entry."""
        cat = self.auth.catalogue()
        if not cat:
            raise RuntimeError("the Trae subscription returned an empty model list")
        want = (self.model or "").strip()

        # `[1m]` is ccp's marker for "this model has a 1M window". It is a
        # LiteLLM-side spelling — the watchdog strips it there. Trae is native
        # and never sees that layer, so the marker arrives here verbatim and
        # would otherwise miss every catalogue row.
        if want.lower().endswith("[1m]"):
            want = want[:-4].strip()

        for entry in cat:
            if want in (entry["config_name"], entry["model_name"], entry["display_name"]):
                return entry
        lw = want.lower()
        for entry in cat:
            if lw in (entry["config_name"].lower(), entry["display_name"].lower()):
                return entry

        # Unknown name. Falling back silently used to hand back a *different*
        # model than the one requested — `ccp trae qwen3.8-max` with the marker
        # attached quietly answered as DeepSeek-V4.1-Flash, and said nothing
        # unless --verbose was on. A wrong model is worse than a visible error,
        # so this always says so, and names the model it is actually running.
        default = next((e for e in cat if "DeepSeek-V4.1-Flash" in e["config_name"]),
                       cat[0])
        print("[trae] WARNING: %r is not in the Trae catalogue; "
              "falling back to %r. Known models: %s"
              % (self.model, default["config_name"],
                 ", ".join(e["config_name"] for e in cat)),
              file=sys.stderr, flush=True)
        return default

    def start(self) -> "queue.Queue":
        q: queue.Queue = queue.Queue()
        threading.Thread(target=self._run, args=(q,), daemon=True).start()
        return q

    def _run(self, q: queue.Queue) -> None:
        try:
            entry = self.resolve()
            messages = self.messages
            if (self.parse_images and not entry.get("vision")
                    and _has_image_blocks(messages)):
                messages = _textualize_images(
                    messages,
                    lambda block: _describe_image_cached(
                        self.auth, block, self.verbose),
                )
            session_id = (str(self.metadata.get("session_id") or "")
                          or str(self.metadata.get("conversation_id") or "")
                          or str(uuid.uuid4()))
            loop_id = str(uuid.uuid4())
            body = {
                "config_name": entry["config_name"],
                "conversation_id": session_id,
                "messages": anthropic_to_trae(messages, self.system),
                "model_name": entry["model_name"],
                "session_id": session_id,
                "tools": anthropic_tools_to_trae(self.tools),
                "user_input": "",
            }
            tok = self.auth.jwt()
            logid = TraeAuth.logid()
            extra = {
                "agent_loop_id": loop_id,
                "api_host": TRAE_HOST,
                "api_key": tok,
                "base_url": TRAE_HOST + "/trae-cli/api/v1/llm/proxy",
                "config_name": entry["config_name"],
                "config_source": 1,
                "display_name": entry["display_name"],
                "model_name": entry["model_name"],
                "real_api_key": "",
                "real_base_url": "",
                "session_id": session_id,
                "user_prompt_submit_id": loop_id,
            }
            req = urllib.request.Request(
                TRAE_HOST + "/api/ide/v2/llm_raw_chat",
                data=json.dumps(body).encode(), method="POST")
            for k, v in {
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "Authorization": "Cloud-IDE-JWT " + tok,
                "Extra": json.dumps(extra),
                "X-App-Id": TRAE_APP_ID,
                "X-Client-Request-Id": logid,
                "X-Ide-Function": "chat",
                "X-Ide-Version": TRAE_IDE_VERSION,
                "X-Ide-Version-Code": TRAE_IDE_VERSION_CODE,
                "X-Tt-Logid": logid,
            }.items():
                req.add_header(k, v)

            event = None
            for raw in self.auth._opener.open(req, timeout=900):
                line = raw.decode("utf-8", "replace").rstrip("\n")
                if line.startswith("event: "):
                    event = line[7:].strip()
                elif line.startswith("data: "):
                    data = line[6:]
                    if event == "output":
                        try:
                            q.put(("output", json.loads(data)))
                        except json.JSONDecodeError:
                            pass
                    elif event in ("done", "token_usage", "metadata"):
                        q.put((event, data))
            q.put(("eof", None))
        except urllib.error.HTTPError as e:
            self.last_http_status = e.code
            detail = e.read()[:500].decode("utf-8", "replace")
            q.put(("error", "Trae upstream HTTP %d: %s" % (e.code, detail)))
        except Exception as e:
            q.put(("error", "%s: %s" % (type(e).__name__, e)))


# ── HTTP server ───────────────────────────────────────────────────────────

def _json_args_closed(parts: list[str], state: tuple[int, int, bool, bool, bool]) -> tuple[bool, tuple[int, int, bool, bool, bool]]:
    """Incrementally check whether accumulated JSON arguments are structurally closed."""
    done, depth, in_string, escaped, started = state
    if done < len(parts):
        for ch in "".join(parts[done:]):
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
            elif ch == '"':
                in_string = True
            elif ch in "{[":
                depth += 1
                started = True
            elif ch in "}]":
                depth -= 1
        state = (len(parts), depth, in_string, escaped, started)
    return (started and depth == 0 and not in_string), state


def _split_json_objects(raw: str) -> list[tuple[str, dict]] | None:
    """Split concatenated top-level JSON objects into (slice, parsed_dict) pairs."""
    s = raw.strip()
    if not s or not s.startswith("{"):
        return None
    decoder = json.JSONDecoder()
    items: list[tuple[str, dict]] = []
    pos = 0
    n = len(s)
    while pos < n:
        while pos < n and s[pos].isspace():
            pos += 1
        if pos >= n:
            break
        try:
            obj, end = decoder.raw_decode(s, pos)
        except json.JSONDecodeError:
            return None
        if not isinstance(obj, dict):
            return None
        items.append((s[pos:end], obj))
        pos = end
    return items if len(items) >= 2 and pos == n else None


def _matches_tool_schema(obj: dict, schema: dict) -> bool:
    """Return True when obj satisfies schema's required and known property keys."""
    props = set((schema.get("properties") or {}).keys())
    req = set(schema.get("required") or [])
    keys = set(obj.keys())
    if not req.issubset(keys):
        return False
    if not keys:
        return True
    if props:
        return keys.issubset(props)
    return schema.get("additionalProperties") is True or isinstance(
        schema.get("additionalProperties"), dict
    )


def _infer_tool_for_args(
    default_name: str,
    obj: dict,
    tools: list[dict] | None,
    sibling_names: set[str],
) -> str | None:
    """Resolve which declared tool owns obj without guessing across ambiguous schemas."""
    schemas = {
        t.get("name"): (t.get("input_schema") or {})
        for t in (tools or [])
        if isinstance(t, dict) and t.get("name")
    }
    if not schemas:
        return default_name or None
    if default_name in schemas and _matches_tool_schema(obj, schemas[default_name]):
        return default_name
    candidates = [name for name, sch in schemas.items() if _matches_tool_schema(obj, sch)]
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        narrowed = [c for c in candidates if c in sibling_names]
        if len(narrowed) == 1:
            return narrowed[0]
    return None


class _ToolCallSlots:
    """Resolve Trae tool-call chunks into independent Anthropic tool_use slots.

    Trae backends frequently reuse raw ``index=0`` (or omit ``index``) across
    parallel tool calls in a single turn. Re-keying a reused raw index onto a
    new slot when a new call starts keeps distinct tool IDs and arguments
    separated instead of splicing them into one invalid JSON object.
    """

    def __init__(self, tools: list[dict] | None = None) -> None:
        self.slots: list[dict] = []
        self._active_by_raw: dict[int, int] = {}
        self._last_id_by_raw: dict[int, str] = {}
        self._tools = tools

    def feed(self, call: dict) -> tuple[dict | None, dict | None, bool, str]:
        raw_idx = 0 if call.get("index") is None else call.get("index")
        raw_id = call.get("id")
        call_id = str(raw_id) if isinstance(raw_id, int) else (raw_id or "")
        fn = call.get("function_call") or {}
        fn_name = fn.get("name") or ""
        arg_delta = fn.get("arguments") or ""

        if raw_idx not in self._active_by_raw and not call_id and not fn_name and not arg_delta.strip():
            return None, None, False, ""

        superseded: dict | None = None
        if raw_idx not in self._active_by_raw:
            open_new = True
        else:
            cur = self.slots[self._active_by_raw[raw_idx]]
            args_closed, cur["scan"] = _json_args_closed(cur["parts"], cur["scan"])
            last_id = self._last_id_by_raw.get(raw_idx, "")
            if call_id and last_id and call_id != last_id:
                open_new = bool(fn_name) and (
                    (fn_name != cur["name"]) or args_closed or (not cur["parts"])
                )
            else:
                open_new = bool(fn_name) and (
                    (bool(cur["name"]) and fn_name != cur["name"]) or args_closed
                )
            if not open_new and args_closed and arg_delta.lstrip().startswith("{"):
                open_new = True
                fn_name = fn_name or cur["name"]
                call_id = ""
            if open_new:
                superseded = cur

        if open_new:
            slot_idx = len(self.slots)
            slot = {
                "id": call_id or "toolu_trae_%d_%s" % (slot_idx, uuid.uuid4().hex[:12]),
                "name": fn_name,
                "parts": [],
                "scan": (0, 0, False, False, False),
                "closed": False,
                "content_index": None,
            }
            self.slots.append(slot)
            self._active_by_raw[raw_idx] = slot_idx
        else:
            slot = self.slots[self._active_by_raw[raw_idx]]
            if call_id and slot["id"].startswith("toolu_trae_"):
                slot["id"] = call_id
            if fn_name and not slot["name"]:
                slot["name"] = fn_name

        if call_id:
            self._last_id_by_raw[raw_idx] = call_id
        if arg_delta:
            slot["parts"].append(arg_delta)
        return slot, superseded, open_new, arg_delta

    def feed_batch(self, tool_calls: list[dict]) -> list[tuple[dict, dict | None, bool, str]]:
        """Normalize a batch of raw Trae tool_calls, splitting upstream-spliced JSON."""
        sibling_names = {
            ((c.get("function_call") or {}).get("name") or "")
            for c in (tool_calls or [])
        } - {""}
        out: list[tuple[dict, dict | None, bool, str]] = []
        for call in tool_calls or []:
            raw_idx = 0 if call.get("index") is None else call.get("index")
            unclosed = False
            if raw_idx in self._active_by_raw:
                cur = self.slots[self._active_by_raw[raw_idx]]
                args_closed, cur["scan"] = _json_args_closed(cur["parts"], cur["scan"])
                unclosed = bool(cur["parts"]) and (not args_closed)

            fn = call.get("function_call") or {}
            fn_name = fn.get("name") or ""
            arg_delta = fn.get("arguments") or ""
            raw_id = call.get("id")
            orig_id = str(raw_id) if isinstance(raw_id, int) else (raw_id or "")

            if not unclosed:
                pieces = _split_json_objects(arg_delta)
                if pieces is not None:
                    resolved = [
                        (seg, _infer_tool_for_args(fn_name, obj, self._tools, sibling_names))
                        for seg, obj in pieces
                    ]
                    kept = [(seg, name) for seg, name in resolved if name]
                    keep_idx = next(
                        (i for i, (_seg, name) in enumerate(kept) if name == fn_name),
                        0,
                    )
                    for i, (seg, name) in enumerate(kept):
                        piece_id = orig_id if i == keep_idx else (f"{orig_id}_s{i}" if orig_id else "")
                        res = self.feed({
                            "index": raw_idx,
                            "id": piece_id,
                            "function_call": {"name": name, "arguments": seg},
                        })
                        if res[0] is not None:
                            out.append((res[0], res[1], res[2], res[3]))
                    continue

            res = self.feed(call)
            if res[0] is not None:
                out.append((res[0], res[1], res[2], res[3]))
        return out


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "trae-bridge"
    auth: TraeAuth = None
    pool: TraeAuthPool | None = None
    verbose = False
    # Whether the current response body uses chunked framing, so _sse knows
    # whether to prefix each event with its chunk size.
    _chunked = False

    def log_message(self, fmt, *args):
        if self.verbose:
            sys.stderr.write("[trae] " + (fmt % args) + "\n")

    def _json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/")
        if path in ("/health", "/health/liveliness"):
            info = {"status": "ok", "provider": "trae"}
            if self.pool is not None:
                info["accounts"] = self.pool.status()
            self._json(200, info)
        elif path in ("/v1/models", "/models"):
            try:
                source = self.pool if self.pool is not None else self.auth
                cat = source.catalogue()
            except Exception as e:
                self._json(500, {"error": {"message": str(e)}})
                return
            self._json(200, {"data": [
                {"id": e["config_name"], "object": "model", "owned_by": "trae",
                 "display_name": e["display_name"], "context_window": e["ctx"],
                 "max_output": e["max_output"], "vision": e["vision"]}
                for e in cat]})
        else:
            self._json(404, {"error": {"message": "not found"}})

    def do_POST(self):
        path = self.path.split("?")[0].rstrip("/")
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError as e:
            self._json(400, {"type": "error", "error": {
                "type": "invalid_request_error", "message": str(e)}})
            return
        if path == "/v1/messages":
            self._messages(payload)
        elif path == "/v1/messages/count_tokens":
            # Claude Code only uses this to size the context window.
            self._json(200, {"input_tokens": max(1, len(raw) // 4)})
        else:
            self._json(404, {"error": {"message": "not found: " + path}})

    def _end_chunked(self) -> None:
        """Write the terminating zero-length chunk."""
        if self._chunked:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

    def _sse(self, event: str, data: dict) -> None:
        # Emit as one HTTP chunk when chunked framing is in use, so the client
        # can parse each event as it arrives.
        body = ("event: %s\ndata: %s\n\n"
                % (event, json.dumps(data, ensure_ascii=False))).encode()
        if self._chunked:
            self.wfile.write(("%x\r\n" % len(body)).encode() + body + b"\r\n")
        else:
            self.wfile.write(body)
        self.wfile.flush()

    def _run_with_auth(self, auth: TraeAuth, payload: dict):
        runner = TraeStream(
            auth=auth,
            model=payload.get("model") or "",
            messages=payload.get("messages") or [],
            system=payload.get("system"),
            tools=payload.get("tools"),
            max_tokens=payload.get("max_tokens"),
            temperature=payload.get("temperature"),
            metadata=payload.get("metadata"),
            verbose=self.verbose,
        )
        q = runner.start()
        # Peek the first upstream event before committing to a status code, so
        # an upstream failure is still answerable as a normal HTTP error rather
        # than a half-written 200 stream.
        first = q.get()
        if first[0] == "eof":
            # A dead-but-authenticated Trae account answers a successful HTTP
            # request with an empty event stream: no metadata, no output, just
            # EOF. Accepting that as a valid answer shipped a blank assistant
            # turn to Claude Code ("Brewed for 0s") and, because the status was
            # 200, never triggered the group fallback. Treat it as a failed
            # attempt so the pool can try another account, and as a 502 when
            # every account behaves this way.
            return runner, q, ("empty",
                               "Trae upstream returned an empty event stream")
        return runner, q, first

    def _messages(self, payload: dict) -> None:
        if self.pool is None:
            _, q, first = self._run_with_auth(self.auth, payload)
            if first[0] in ("error", "empty"):
                self._json(502, {"type": "error",
                                 "error": {"type": "api_error", "message": first[1]}})
                return
        else:
            tried: set[int] = set()
            last_err = "No Trae accounts available"
            last_status: int | None = None
            q = first = None
            for _ in range(len(self.pool.accounts)):
                idx, auth = self.pool.pick(exclude=tried)
                tried.add(idx)
                runner, q, first = self._run_with_auth(auth, payload)
                if first[0] not in ("error", "empty"):
                    self.pool.clear_cooldown(idx)
                    break
                last_err = first[1]
                if first[0] == "empty":
                    # An empty stream is account-scoped (the other accounts
                    # answered the same request), and retrying it costs one
                    # round-trip, so keep it out of rotation long enough to
                    # stop burning one request in four.
                    last_status = None
                    cooldown = 300.0
                else:
                    last_status = runner.last_http_status
                    # 400 is a malformed client request — switching accounts will not help.
                    if last_status == 400:
                        self._json(400, {"type": "error",
                                         "error": {"type": "invalid_request_error",
                                                   "message": last_err}})
                        return
                    if last_status == 429:
                        cooldown = 60.0
                    elif last_status in (401, 403):
                        cooldown = 300.0
                    else:
                        cooldown = 15.0
                self.pool.mark_cooldown(idx, cooldown, last_err)
                q = first = None
            if first is None:
                http_code = 429 if last_status == 429 else 502
                self._json(http_code, {"type": "error",
                                       "error": {"type": "api_error", "message": last_err}})
                return

        _req_t0 = time.monotonic()
        if payload.get("stream"):
            self._streaming(q, first, payload.get("model") or "", payload.get("tools"), started=_req_t0)
        else:
            self._non_streaming(q, first, payload.get("model") or "", payload.get("tools"), started=_req_t0)

    @staticmethod
    def _drain(q, first):
        """Yield (kind, parsed) for every upstream event, exactly once.

        Both response shapes consume the same stream; keeping the walk in one
        place is deliberate — the two hand-rolled copies this replaces each had
        the same bug, where a `continue` on a non-output event skipped the next
        `q.get()` and silently truncated the turn.
        """
        item = first
        while item is not None:
            kind, data = item
            # Test for the terminator BEFORE pulling the next event: the
            # producer stops after `eof`, so fetching first would block
            # forever on an empty queue. The fetch then sits ahead of the
            # `continue`s below, so no branch can skip it.
            if kind in ("eof", "error"):
                return
            item = q.get()
            if kind == "output":
                yield kind, data
            else:
                try:
                    yield kind, json.loads(data)
                except (json.JSONDecodeError, TypeError):
                    continue

    def _record_usage(
        self,
        model: str,
        usage: dict,
        *,
        status: int,
        streamed: bool,
        started: float,
        ttft_ms: int | None = None,
        error: str = "",
    ) -> None:
        ledger = getattr(self, "ledger", None)
        if ledger is None:
            return
        try:
            total_ms = int((time.monotonic() - started) * 1000)
            hdrs = getattr(self, "headers", None)
            client_ip = self.client_address[0] if getattr(self, "client_address", None) else ""
            src = classify_source(hdrs, client_ip=client_ip)
            if src == "unknown":
                src = "trae-bridge"
            ua = safe_user_agent(hdrs)
            if status >= 400:
                ledger.record_error(
                    provider="trae",
                    model=model,
                    status=status,
                    error=error,
                    total_ms=total_ms,
                    source=src,
                    endpoint="/v1/messages",
                    client_ip=client_ip,
                    user_agent=ua,
                )
            else:
                us = Usage(
                    input_tokens=int(usage.get("input_tokens") or 0),
                    output_tokens=int(usage.get("output_tokens") or 0),
                    cache_read_input_tokens=int(usage.get("cache_read_input_tokens") or 0),
                    cache_creation_input_tokens=int(usage.get("cache_creation_input_tokens") or 0),
                )
                ledger.record(
                    provider="trae",
                    model=model,
                    usage=us,
                    status=status,
                    streamed=streamed,
                    ttft_ms=ttft_ms,
                    total_ms=total_ms,
                    source=src,
                    endpoint="/v1/messages",
                    client_ip=client_ip,
                    user_agent=ua,
                )
        except Exception:
            pass

    def _streaming(self, q, first, model, tools: list[dict] | None = None, started: float | None = None) -> None:
        _t0 = started if started is not None else time.monotonic()
        _ttft_ms: int | None = None
        msg_id = "msg_trae_" + uuid.uuid4().hex[:24]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        # Chunked framing is what lets the client see the end of the body.
        # `Connection: keep-alive` with neither Content-Length nor chunked
        # encoding leaves a strict HTTP/1.1 client (Node's fetch, i.e. Claude
        # Code) waiting for an EOF that never comes: the events arrive but the
        # turn hangs until timeout.
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self._chunked = True

        next_index = 0
        text_index: int | None = None
        tool_slots = _ToolCallSlots(tools=tools)
        usage = {"input_tokens": 0, "output_tokens": 0}
        finish = ""

        def open_text():
            nonlocal next_index, text_index
            if text_index is None:
                text_index = next_index
                next_index += 1
                self._sse("content_block_start", {
                    "type": "content_block_start", "index": text_index,
                    "content_block": {"type": "text", "text": ""}})

        def close_text():
            nonlocal text_index
            if text_index is not None:
                self._sse("content_block_stop", {"type": "content_block_stop",
                                                 "index": text_index})
                text_index = None

        try:
            self._sse("message_start", {"type": "message_start", "message": {
                "id": msg_id, "type": "message", "role": "assistant",
                "model": model, "content": [], "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0}}})

            for kind, data in self._drain(q, first):
                if kind == "token_usage":
                    total_in = data.get("prompt_tokens") or usage["input_tokens"]
                    c_read = data.get("cache_read_input_tokens") or 0
                    c_create = data.get("cache_creation_input_tokens") or 0
                    usage["input_tokens"] = max(0, total_in - c_read - c_create)
                    usage["output_tokens"] = (data.get("completion_tokens")
                                              or usage["output_tokens"])
                    if "cache_read_input_tokens" in data:
                        usage["cache_read_input_tokens"] = c_read
                    if "cache_creation_input_tokens" in data:
                        usage["cache_creation_input_tokens"] = c_create
                    continue
                if kind == "done":
                    finish = data.get("finish_reason") or ""
                    continue
                if kind != "output":
                    continue

                if data.get("response"):
                    if _ttft_ms is None:
                        _ttft_ms = int((time.monotonic() - _t0) * 1000)
                    open_text()
                    self._sse("content_block_delta", {
                        "type": "content_block_delta", "index": text_index,
                        "delta": {"type": "text_delta", "text": data["response"]}})

                for slot, superseded, is_new, arg_delta in tool_slots.feed_batch(data.get("tool_calls") or []):
                    if is_new:
                        close_text()
                        if (superseded is not None and not superseded["closed"]
                                and superseded["content_index"] is not None):
                            self._sse("content_block_stop", {
                                "type": "content_block_stop",
                                "index": superseded["content_index"]})
                            superseded["closed"] = True
                        slot["content_index"] = next_index
                        next_index += 1
                        self._sse("content_block_start", {
                            "type": "content_block_start", "index": slot["content_index"],
                            "content_block": {"type": "tool_use", "id": slot["id"],
                                              "name": slot["name"] or "tool",
                                              "input": {}}})
                    if arg_delta and slot["content_index"] is not None:
                        self._sse("content_block_delta", {
                            "type": "content_block_delta",
                            "index": slot["content_index"],
                            "delta": {"type": "input_json_delta",
                                      "partial_json": arg_delta}})

            close_text()
            for slot in tool_slots.slots:
                if not slot["closed"] and slot["content_index"] is not None:
                    self._sse("content_block_stop", {"type": "content_block_stop",
                                                     "index": slot["content_index"]})
                    slot["closed"] = True
            self._sse("message_delta", {
                "type": "message_delta",
                "delta": {"stop_reason": _stop_reason(finish, bool(tool_slots.slots)),
                          "stop_sequence": None},
                "usage": usage})
            self._sse("message_stop", {"type": "message_stop"})
            self._end_chunked()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self._chunked = False
            self._record_usage(model, usage, status=200, streamed=True, started=_t0, ttft_ms=_ttft_ms)

    def _non_streaming(self, q, first, model, tools: list[dict] | None = None, started: float | None = None) -> None:
        _t0 = started if started is not None else time.monotonic()
        text = ""
        tool_slots = _ToolCallSlots(tools=tools)
        usage = {"input_tokens": 0, "output_tokens": 0}
        finish = ""
        for kind, data in self._drain(q, first):
            if kind == "token_usage":
                total_in = data.get("prompt_tokens") or usage["input_tokens"]
                c_read = data.get("cache_read_input_tokens") or 0
                c_create = data.get("cache_creation_input_tokens") or 0
                usage["input_tokens"] = max(0, total_in - c_read - c_create)
                usage["output_tokens"] = (data.get("completion_tokens")
                                          or usage["output_tokens"])
                if "cache_read_input_tokens" in data:
                    usage["cache_read_input_tokens"] = c_read
                if "cache_creation_input_tokens" in data:
                    usage["cache_creation_input_tokens"] = c_create
            elif kind == "done":
                finish = data.get("finish_reason") or ""
            elif kind == "output":
                text += data.get("response") or ""
                tool_slots.feed_batch(data.get("tool_calls") or [])

        blocks = []
        if text:
            blocks.append({"type": "text", "text": text})
        for slot in tool_slots.slots:
            raw_args = "".join(slot["parts"])
            try:
                parsed = json.loads(raw_args or "{}")
            except json.JSONDecodeError:
                parsed = {}
            blocks.append({"type": "tool_use", "id": slot["id"],
                           "name": slot["name"] or "tool", "input": parsed})
        if not blocks:
            blocks.append({"type": "text", "text": ""})

        self._json(200, {
            "id": "msg_trae_" + uuid.uuid4().hex[:24],
            "type": "message", "role": "assistant", "model": model,
            "content": blocks,
            "stop_reason": _stop_reason(finish, bool(tool_slots.slots)),
            "stop_sequence": None, "usage": usage})
        self._record_usage(model, usage, status=200, streamed=False, started=_t0)


def _load_secrets() -> None:
    """Adopt TRAECLI_PERSONAL_ACCESS_TOKEN from ccp's own secrets files.

    If both the shell environment (e.g. ~/.bashrc from TraeCLI) and proxy.env
    define tokens, merge them so an interactive shell exporting a single PAT
    does not hide the multi-account pool stored in proxy.env.
    """
    merged = parse_pats(os.environ.get("TRAECLI_PERSONAL_ACCESS_TOKEN"))
    seen = set(merged)
    for path in (Path.home() / ".config" / "litellm" / "proxy.env",
                 Path.home() / ".ccp" / "secrets.env",
                 Path.home() / ".env"):
        if not path.is_file():
            continue
        try:
            for line in path.read_text().splitlines():
                line = line.strip()
                if line.startswith("TRAECLI_PERSONAL_ACCESS_TOKEN=") and "=" in line:
                    raw = line.split("=", 1)[1].strip().strip('"').strip("'")
                    for tok in parse_pats(raw):
                        if tok not in seen:
                            seen.add(tok)
                            merged.append(tok)
        except OSError:
            pass
    if merged:
        os.environ["TRAECLI_PERSONAL_ACCESS_TOKEN"] = ",".join(merged)


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--serve", action="store_true", help="run the Anthropic endpoint")
    ap.add_argument("--check", action="store_true", help="validate auth, print identity")
    ap.add_argument("--list-models", action="store_true")
    ap.add_argument("--list-models-json", action="store_true",
                    help="catalogue as JSON on stdout (for ccp discover)")
    ap.add_argument("--verbose", "-v", action="store_true")
    ap.add_argument("--token", help="override TRAECLI_PERSONAL_ACCESS_TOKEN")
    ap.add_argument("--usage-path", default=str(DEFAULT_TRAE_LEDGER),
                    help="separate Trae adapter JSONL ledger (avoids double-counting with :4000)")
    ap.add_argument("--no-usage", action="store_true", help="disable Trae adapter ledger")
    args = ap.parse_args()

    _load_secrets()
    pool = TraeAuthPool.from_env(pat=args.token, verbose=args.verbose)
    jwt_results = pool.jwt()
    auth = pool.primary()

    if args.list_models_json:
        # Machine-readable catalogue; nothing else may pollute stdout.
        print(json.dumps(pool.catalogue()))
        return

    if args.check or args.list_models:
        print("Trae account pool: %d account(s)" % len(pool.accounts))
        for idx, ok, err in jwt_results:
            acc = pool.accounts[idx]
            data = acc.identity.get("Data") or acc.identity.get("data") or {}
            who = (data.get("email") or data.get("Name") or data.get("name")
                   or "(identity unavailable)")
            state = "ok (%s)" % who if ok else "FAILED (%s)" % err
            print("  %s: %s" % (pool.label(idx), state))
        cat = pool.catalogue()
        print("Models available: %d" % len(cat))
        if args.list_models:
            for e in cat:
                print("  %-24s %-24s ctx=%-7d out=%-6d %s"
                      % (e["config_name"], e["display_name"], e["ctx"],
                         e["max_output"], "vision" if e["vision"] else ""))
        if not args.serve:
            return

    if not args.serve:
        ap.print_help()
        return

    Handler.pool = pool
    Handler.auth = auth
    Handler.verbose = args.verbose
    Handler.ledger = None if args.no_usage else UsageLedger(args.usage_path)
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    print("trae bridge: Anthropic endpoint on http://%s:%d (%d account(s))"
          % (args.host, args.port, len(pool.accounts)), file=sys.stderr, flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
