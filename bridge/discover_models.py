#!/usr/bin/env python3
"""Auto-discover model capabilities from providers and emit registry/models.yaml.

Instead of hand-filling context window / vision / output caps for every model,
this pulls them from, in priority order:

  1. The provider's own ``GET .../models`` endpoint (authoritative when present):
       - DeepSeek    : standard OpenAI /v1/models shape
       - MiniMax     : ids only, still listing the legacy M2 rungs — the
                       allow-list and per-model ``hints`` carry the facts
       - Trae        : no /models at all — trae_bridge.py's own catalogue RPC
   2. LiteLLM's bundled cost map (``litellm.model_cost``, ~4500 entries) for
      max_input_tokens / max_output_tokens / supports_vision.
   3. A tiny built-in defaults table for the few facts neither source knows.

Only the providers ccp currently keeps are registered here. Adding a provider
means putting its entry back and re-running discovery.

Output is a *generated but committed* ``registry/models.yaml`` that a human can
still hand-edit; re-running merges (never clobbers manual ``aliases``/``tiers``).

Usage:
  python3 discover_models.py                  # refresh all providers into registry
  python3 discover_models.py --provider opencode # just one
  python3 discover_models.py --dry-run        # print, don't write
  python3 discover_models.py --diff           # show what changed vs current file
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path

BRIDGE_DIR = Path(__file__).resolve().parent
REPO_DIR = BRIDGE_DIR.parent
REGISTRY_PATH = REPO_DIR / "registry" / "models.yaml"

sys.path.insert(0, str(BRIDGE_DIR))
from loopback import ensure_loopback_bypass  # noqa: E402

# Provider definitions. ``auth_file`` points at the deployed litellm config or
# env so we can read the token without hard-coding secrets here.
PROVIDERS = {
    # Native Anthropic-compatible endpoints (no bridge). Rich metadata where
    # the provider exposes it (DeepSeek gives context_window + input_modalities).
    "deepseek": {
        "models_url": "https://api.deepseek.com/models",
        "api_base": "https://api.deepseek.com/anthropic",
        "endpoint_kind": "anthropic",
        "auth_env": "DEEPSEEK_API_KEY",

        # One model on purpose: the DeepSeek Flash. The catalogue
        # still lists the other families this provider sells, and a
        # per-token account should not be able to reach them by accident.
        "only_models": [
            "deepseek-flash",
        ],
        "profile_file": "~/.claude/providers/deepseek.json",
        "max_output_default": 393216,
    },
    # MiniMax keeps two ids on purpose: DeepSeek-Flash (its self-deployed
    # DeepSeek V4.1 Flash) is the profile's main model and the Hermes
    # assistants' model; M4 is the selectable heavyweight. M3.1-Flash/M3 are
    # gone, so ``only_models`` keeps a refresh from re-introducing them.
    #
    # Two properties of this endpoint shape the discovery entry:
    #   * ``GET /v1/models`` returns ids and nothing else — no context window, no
    #     output cap, no modality flag — and it still lists the whole M2/M3
    #     family. Read online, it would re-introduce every legacy rung.
    #   * because the catalogue carries no facts, the ones the registry needs
    #     cannot come from it either. ``hints`` pins the measured values.
    #
    # The endpoint does not reject a name it does not serve: asking for a
    # retired name returns 200 and a completion from a different model.
    # `ccp_pick verify` is what catches that, by reading the `model` field the
    # response carries back.
    #
    # Measured 2026-12-03 against https://api.minimax.cn/anthropic:
    #   * ctx 1M, matching the documented 1,000,000.
    #   * max_output 262144 — `max_tokens=262144` answers 200, 262145 answers
    #     `400 … does not support max tokens > 262144`.
    #   * vision — a 64x64 PNG pasted as an image block is read back correctly.
    #   * base URL is the host MiniMax's own Anthropic-SDK page prints.
    "minimax": {
        "models_url": "https://api.minimax.cn/v1/models",
        "api_base": "https://api.minimax.cn/anthropic",
        "endpoint_kind": "anthropic",
        # The M Plan subscription key is what this account actually runs on —
        # it is the one the profile and proxy.env carry. It already serves M4;
        # no plan upgrade was needed for the 2026-12-03 rollout.
        "auth_env": "MINIMAX_PLAN_API_KEY",
        "profile_file": "~/.claude/providers/minimax.json",
        "only_models": [
            "MiniMax-M4",
            "DeepSeek-Flash",
        ],
        # Per-model facts the catalogue does not publish. `hints` is the
        # discovery mechanism for exactly this shape: a value here survives a
        # refresh instead of being re-derived (and lost) from an empty entry.
        "hints": {
            "MiniMax-M4": {"ctx": 1000000, "max_output": 262144, "vision": True},
            # DeepSeek's official catalogue facts for the same weights; the
            # MiniMax catalogue publishes none. Confirmed 2026-12-15: the
            # Anthropic face answers 200 and accepts max_tokens=393216, and
            # the OpenAI face processes an image input (200).
            "DeepSeek-Flash": {"ctx": 1048576, "max_output": 393216, "vision": True},
        },
        "max_output_default": None,
    },
    "aiweber": {
        # A hand-curated Anthropic-native relay. Its /v1/models is not a
        # usable catalogue, so `manual: true` preserves registry/models.yaml
        # across `ccp discover` instead of wiping the provider.
        "api_base": "https://user-api-01.aiweber.com",
        "endpoint_kind": "anthropic",
        "auth_env": "AIWEBER_API_KEY",
        "manual": True,
    },
    "ark": {
        # Volcano Ark Agent Plan. The Anthropic endpoint is /api/plan; the
        # catalogue is OpenAI-shaped at /api/plan/v3/models and carries no
        # context/vision facts, so keep the curated rows.
        "api_base": "https://ark.cn-beijing.volces.com/api/plan",
        "endpoint_kind": "anthropic",
        "auth_env": "ARK_API_KEY",
        "manual": True,
    },
    # ── OpenCode Go (opencode.ai) ───────────────────────────────────────
    # A flat $10/month subscription with per-model request limits, not a
    # per-token gateway: DeepSeek V4.1 Flash alone gets 34,670 requests per
    # 5 hours and 69,330 per month. That is the "near-unlimited cheap model"
    # case, the same shape as MiniMax's plan — a provider that can be kept
    # in the picker without the spend question coming up.
    #
    # The API is OpenAI-compatible at /inference/openai/v1 and authenticates
    # with a plain bearer token (OPENCODE_API_KEY in the client's own
    # provider registry). The catalogue at models.opencode.ai publishes
    # ids, context windows and output caps for every model without a key, so
    # only the modality and the tool behaviour have to be measured.
    #
    # The model ids carry the vendor's own capitalisation (`DeepSeek-V4.1-
    # Flash`, not `deepseek-v4.1-flash`), and that spelling is what the
    # upstream expects — the same trap Trae's adapter has.
    "opencode": {
        "models_url": "https://models.opencode.ai/experimental/v2.0/api.json",
        "models_json_path": ("opencode-go", "models"),
        # The console publishes one endpoint per family (chat/completions,
        # responses, anthropic/v1/messages, google/v1beta) and every text
        # model is reachable through all of them.
        #
        # This one is the Anthropic surface, and that is the reason it is a
        # *native* provider rather than a bridged one: the gateway refuses a
        # request without a conversation id ("Request is missing
        # x-opencode-session and cannot be routed efficiently"), and the id
        # it wants is the header Claude Code already sends
        # (`x-claude-code-session-id`). Going through LiteLLM would drop that
        # header — LiteLLM only forwards client headers globally, and that
        # would push `anthropic-beta` at every gateway in the fleet. Talking
        # to the vendor directly lets the client's own headers arrive
        # untouched, which is also what the console asks for: "your client
        # should send typical coding agent traffic".
        # No trailing /v1: Claude Code appends "/v1/messages" to the base
        # verbatim, so a base that already ends in /v1 asks for
        # /v1/v1/messages and the gateway answers 404. Every other native
        # provider here is written the same way (deepseek, minimax), and
        # LiteLLM's anthropic provider appends the same suffix to the base it
        # is given.
        "api_base": "https://opencode.ai/inference/go/anthropic",
        # Go asks a client to identify itself rather than arrive as a generic
        # HTTP library: "Your client should send typical coding agent traffic"
        # and carry its own user agent. LiteLLM's default is python-httpx,
        # which is exactly the shape the docs call out.
        "extra_headers": {
            "User-Agent": "claude-code-providers/1.0 (+https://github.com/caixuf/claude-code-providers)",
            # The gateway refuses a request without a conversation id. Claude
            # Code sends one of its own (`x-claude-code-session-id`) and the
            # gateway accepts that name — but LiteLLM drops client headers it
            # does not know, so a request that comes through the bridge
            # arrives with nothing. A fixed id is enough: the gateway wants
            # something stable to route on, and a request that carries no
            # client traffic of its own is not a conversation worth routing
            # apart.
            "x-opencode-session": "ccp-opencode-go",
        },
        "endpoint_kind": "anthropic",
        "auth_env": "OPENCODE_API_KEY",
        # Both are inside the subscription. DeepSeek stays the profile
        # default; Muse Ember 1.1 is the paid rung (its free variant was
        # deprecated upstream 2026-12-23, HTTP 410) and sits in the group
        # fallbacks. Beam Free was removed the same day (HTTP 400, no
        # longer included in Go).
        "only_models": [
            "deepseek-v4.1-flash",
            "muse-ember-1.1",
        ],
        "hints": {
            # ctx 1000000 / max_output 384000 and the image modalities come from
            # the catalogue (models.opencode.ai), which publishes the limits
            # and the modality list for every model without a key. The model
            # id is lower-case here — the capitalised `DeepSeek-V4.1-Flash`
            # belongs to the Zen catalogue, a different endpoint.
            "deepseek-v4.1-flash": {"ctx": 1000000, "max_output": 384000, "vision": True},
            "muse-ember-1.1": {"ctx": 1048576, "max_output": 270000, "vision": True},
        },
        "max_output_default": None,
    },
    # ── qpcmqam / String AI relay (ai.isijia.cn) ─────────────────────────
    # A personal OpenAI-compatible relay. The old ai.qpcmqam.cn host 301s to
    # ai.isijia.cn; following that redirect drops Authorization across the
    # host change, so LiteLLM answers 401. Use the final host directly.
    # Its catalogue is OpenAI-shaped but the published context is not the
    # billable one for the 6.1 family, so the measured 272k ceiling and the
    # relay-only gemini values are pinned as hints. Keeping it here means a
    # full `ccp discover` does not drop the provider the `pro` group still
    # reaches through.
    "qpcmqam": {
        "models_url": "https://ai.isijia.cn/v1/models",
        "api_base": "https://ai.isijia.cn/v1",
        "endpoint_kind": "openai",
        "litellm_prefix": "openai/",
        "auth_env": "QPCMQAM_API_KEY",
        "auth_file": "~/.config/litellm/proxy.env",
        "only_models": [
            "gemini-4-argon",
            "gpt-6.3-astra",
            "gpt-6.2-astra",
            "gpt-6.2-sol",
            "gpt-6.1-terra",
            "gpt-6.1-sol",
        ],
        "hints": {
            "gemini-4-argon": {"ctx": 1048576, "max_output": 65536, "vision": True},
            # Needle-probed 2026-12-08: 915,088 prompt tokens retrieved the
            # needle from the far end, 920,051 was refused (502 upstream
            # "exceeds the context window"). max_tokens=65537 is accepted
            # without complaint, so the cap is not enforced by the relay;
            # 65536 stays the registered output ceiling, matching 6.1.
            # A 1x1 PNG sent as an image_url block was processed (no 400),
            # same evidence standard as the 6.1 rows.
            "gpt-6.2-astra": {"ctx": 915000, "max_output": 65536, "vision": True},
            "gpt-6.2-sol": {"ctx": 910000, "max_output": 65536, "vision": True},
            # Relay's 2026-12-14 addition. Same window/cap as 6.2 astra until
            # a needle probe proves otherwise.
            "gpt-6.3-astra": {"ctx": 915000, "max_output": 65536, "vision": True},
            "gpt-6.1-terra": {"ctx": 272000, "max_output": 65536, "vision": True},
            "gpt-6.1-sol": {"ctx": 272000, "max_output": 65536, "vision": True},
        },
        "max_output_default": None,
    },
    # ── Alibaba Bailian Token Plan (token-plan.cn-beijing) ────────────
    # An sk-sp provisioned key. It only works on the Token Plan endpoint:
    # the general compatible-mode endpoint answers 401 invalid_api_key,
    # and the Coding Plan endpoint lists models but rejects chat with
    # "invalid access token or token expired" (measured 2026-12-23).
    # /models there is the Token Plan catalogue; chat eligibility is
    # per-model (glm-5 from the Coding Plan catalogue is denied 403).
    "bailian": {
        "models_url": "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/models",
        "api_base": "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
        "endpoint_kind": "openai",
        "litellm_prefix": "openai/",
        "auth_env": "BAILIAN_API_KEY",
        "auth_file": "~/.config/litellm/proxy.env",
        # Curated short list (2026-12-23): the Token Plan /models page lists
        # 25 rows, but only the Flash rungs are cheap enough to reach for by
        # accident. Prices are Credits-weighted by list price: qwen3.8-flash
        # is ¥0.8/¥2.7 per M tokens, the DeepSeek Flash pair busy $0.3/$1.2
        # and half that off-peak. Everything else stays unregistered.
        "only_models": [
            "deepseek-v4.1-flash-1214",
            "qwen3.8-flash",
        ],
        "hints": {
            # Facts from the alibaba-token-plan-cn catalogue (2026-12-23);
            # chat eligibility measured the same day (all HTTP 200).
            "deepseek-v4.1-flash-1214": {"ctx": 1000000, "max_output": 384000, "vision": True},
            "qwen3.8-flash": {"ctx": 1000000, "max_output": 131072, "vision": True},
        },
        "max_output_default": None,
    },
    # ── Dell Precision (self-hosted New API gateway, Tailscale Funnel) ──
    # The user's own New API instance. Its /v1/models lists four models
    # (measured 2026-12-23); only glm-5.3-flash is registered. The gateway's
    # deepseek-v4-flash hung with no response when sent an image (vision
    # probe past its 120s timeout), while glm-5.3-flash identified a solid
    # red test image correctly in 4.1s. kimi-k3.1-pro is far too slow
    # (12.9s on a 5-token reply) and glm-5.4 is not registered.
    "dell": {
        "models_url": "https://dell-precision-7560-1.tail616524.ts.net/v1/models",
        "api_base": "https://dell-precision-7560-1.tail616524.ts.net/v1",
        "endpoint_kind": "openai",
        "litellm_prefix": "openai/",
        "auth_env": "DELL_API_KEY",
        "auth_file": "~/.config/litellm/proxy.env",
        "only_models": [
            "glm-5.3-flash",
        ],
        "hints": {
            # Catalogue facts for glm-5.3 (alibaba token-plan rows are
            # 1M/131072); the gateway answers as glm-5-3-flash-260828.
            # Vision measured on this gateway 2026-12-23 (red image -> "Red").
            "glm-5.3-flash": {"ctx": 1000000, "max_output": 131072, "vision": True},
        },
        "max_output_default": None,
    },
    # ── OpenDesign China (api.opendesign.cn/v1) ──────────────────────
    # A new subscription (sk-amr key) with its own /v1/models catalogue
    # (35 rows, 2026-12-25): chat, image and video models with cost
    # metadata. Only the two cheapest DeepSeek Flash rungs are registered
    # — no GLM, no high-cost families — measured 1.0s/1.1s on a live
    # chat turn the same day.
    "opendesign": {
        "models_url": "https://api.opendesign.cn/v1/models",
        "api_base": "https://api.opendesign.cn/v1",
        "endpoint_kind": "openai",
        "litellm_prefix": "openai/",
        "auth_env": "OPENDESIGN_API_KEY",
        "auth_file": "~/.config/litellm/proxy.env",
        "only_models": [
            "deepseek-v4.1-flash-eco",
            "deepseek-v4.1-flash-1214",
        ],
        "hints": {
            # Facts come straight from the site's /models metadata
            # (context_length / max_completion_tokens / input_modalities).
            "deepseek-v4.1-flash-eco": {"ctx": 1048000, "max_output": 128000, "vision": True},
            "deepseek-v4.1-flash-1214": {"ctx": 1048000, "max_output": 32000, "vision": True},
        },
        "max_output_default": None,
    },
    # ── Doubao web reverse proxy (doubao2api on loopback :8800) ──────────
    # Local FastAPI gateway wrapping doubao.com's web protocol, exposing an
    # OpenAI-compatible /v1 surface with a prompt-bridge tool layer. This is a
    # probe profile only — not in any routing group. Curated to three cheap
    # rungs measured 2026-12-29:
    #   * deepseek-v4-flash — DeepSeek V4.1 Flash (1214), fastest of the set,
    #     first text 2s / ~30 tok/s, 300k window.
    #   * kimi-k3.2-flash — 300k window, tool bridge works, ~6s per reply.
    #   * doubao-2.2-turbo — Doubao's own 2.2 Turbo (0.05x), ~6s per reply,
    #     tool bridge works.
    # doubao-2.1-pro was dropped: 0.65x, slowest, and ignored the tool bridge.
    # Vision was measured on a red PNG for all three (answered "红色").
    # Upstream max output is not enforced by the gateway (it truncates the
    # output stream client-side), so 32768 is a deliberately conservative cap.
    "doubao": {
        "models_url": "http://127.0.0.1:8800/v1/models",
        "api_base": "http://127.0.0.1:8800/v1",
        "endpoint_kind": "openai",
        "litellm_prefix": "openai/",
        "auth_env": "DOUBAO2API_API_KEY",
        "auth_file": "~/.config/litellm/proxy.env",
        "only_models": [
            "deepseek-v4-flash",
            "kimi-k3.2-flash",
            "doubao-2.2-turbo",
        ],
        "hints": {
            "deepseek-v4-flash": {"ctx": 300000, "max_output": 32768, "vision": True},
            "kimi-k3.2-flash": {"ctx": 300000, "max_output": 32768, "vision": True},
            "doubao-2.2-turbo": {"ctx": 256000, "max_output": 32768, "vision": True},
        },
        "max_output_default": None,
    },
    "trae": {
        "models_url": None,
        "api_base": "http://127.0.0.1:4100",
        "endpoint_kind": "anthropic",
        "auth_env": "TRAECLI_PERSONAL_ACCESS_TOKEN",

        # DeepSeek-V4.1-Flash stays the default tier; the two Doubao rungs
        # and glm-5.3-flash (restored 2026-12-28 as the second link in every
        # group: multimodal, 32k output) are the extras we keep selectable.
        # Every other family the catalogue lists is still excluded, so a
        # slot cannot drift onto a model this account was not meant to
        # spend on.
        "only_models": [
            "DeepSeek-V4.1-Flash",
            "Doubao-Seed-2.1-pro",
            "Doubao-Seed-Evolving",
            "glm-5.3-flash",
            "mimo-v2.6-pro",
        ],
        "catalogue_command": ["trae_bridge.py", "--list-models-json"],
        # Everything the Trae catalogue publishes (ctx / max_output / vision)
        # is taken automatically. The one exception is the model that was
        # needle-probed: 333k / 555k / 888k all retrieved a code placed at the
        # very end of the context, while 1.25M returned an empty 200. That
        # measured 1M wins over the catalogue's 168k for this model only;
        # every other model keeps the catalogue value until it is probed.
        "ctx_measured": {
            "DeepSeek-V4.1-Flash": 1000000,
            # 570k passed, 580k failed (needle-in-a-haystack, 2026-11-13).
            "Doubao-Seed-2.1-pro": 570000,
            # Official MiMo-V2.6-Pro window is 1048576; Trae's catalogue
            # only reports prompt_max_tokens 168000 (2026-12-28).
            "mimo-v2.6-pro": 1048576,
            # GLM-5.3-Flash official window 1M (catalogue prompt_max 168k).
            "glm-5.3-flash": 1000000,
        },
        "max_output_default": None,
    },
}


def read_token(provider: dict) -> str | None:
    tok = os.environ.get(provider["auth_env"])
    if tok:
        return tok
    # 1. the secrets env file (where ccp render now stores keys)
    env_file = Path(os.path.expanduser("~/.config/litellm/proxy.env"))
    if env_file.is_file():
        for line in env_file.read_text().splitlines():
            if line.startswith(provider["auth_env"] + "="):
                return line.split("=", 1)[1].strip().strip("'\"")
    # 1b. the deployed native profile (keys live here for native providers)
    if provider.get("profile_file"):
        pf = Path(os.path.expanduser(provider["profile_file"]))
        if pf.is_file():
            try:
                import json as _j

                doc = _j.loads(pf.read_text())
                env = doc.get("env") or {}
                t = env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY")
                if t and "YOUR_" not in t:
                    return t
            except Exception:
                pass
    # 2. a legacy hand-edited config.yaml with a literal api_key
    fp = Path(os.path.expanduser(provider.get("auth_file", "")))
    if not fp.is_file():
        return None
    try:
        text = fp.read_text()
    except Exception:
        return None
    marker = provider.get("auth_grep")
    if not marker:
        return None
    idx = text.find(marker)
    if idx == -1:
        return None
    tail = text[idx:]
    for line in tail.splitlines()[1:]:
        s = line.strip()
        if s.startswith("api_key:"):
            val = s.split("api_key:", 1)[1].strip().strip("'\"")
            if not val.startswith("os.environ/"):
                return val
        if s.startswith("- model_name:") or s.startswith("api_base:"):
            if "api_key:" in s:
                val = s.split("api_key:", 1)[1].strip().strip("'\"")
                if not val.startswith("os.environ/"):
                    return val
    return None


def fetch_catalogue(command: list[str]) -> list[dict]:
    """Ask a provider's own adapter for its model list.

    Used by providers with no HTTP /models endpoint (Trae). The adapter owns the
    auth handshake, so discovery never needs the credential itself — it just
    runs the sibling script and reads JSON from stdout.
    """
    import subprocess

    script = BRIDGE_DIR / command[0]
    proc = subprocess.run(
        [sys.executable, str(script), *command[1:]],
        capture_output=True, text=True, timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "no output").strip()[:300])
    return json.loads(proc.stdout)


def fetch_models(url: str, token: str | None, json_path: tuple[str, ...] | None = None) -> list[dict]:
    req = urllib.request.Request(url)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/json")
    # Some gateways (CommandCode) sit behind Cloudflare and 403 a bare
    # urllib agent; present a normal client UA.
    req.add_header("User-Agent", "ccp-discover/1.0 (+https://github.com/caixuf/claude-code-providers)")
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if json_path:
        # REST-envelope providers (CodeBuddy): {"data": {"models": [...]}}
        cur = data
        for key in json_path:
            if not isinstance(cur, dict) or key not in cur:
                return []
            cur = cur[key]
        if isinstance(cur, list):
            return cur
        # models.dev publishes a provider's models as an object keyed by id
        # ("deepseek-v4.1-flash": {...}), not as a list. Turn it into one,
        # keeping the key as the id: the entry's own "id" is the catalogue's
        # name for it, which is not always the id the API accepts.
        if isinstance(cur, dict):
            out = []
            for key, entry in cur.items():
                if not isinstance(entry, dict):
                    continue
                item = dict(entry)
                item.setdefault("id", key)
                out.append(item)
            return out
        return []
    if isinstance(data, dict) and "data" in data:
        return data["data"]
    if isinstance(data, list):
        return data
    return []


def litellm_cost_map() -> dict:
    """Load LiteLLM's bundled capability map (best-effort, may be absent)."""
    try:
        sys.path.insert(0, str(Path.home() / ".local/share/litellm-venv/lib/python3.12/site-packages"))
        import litellm  # type: ignore

        return litellm.model_cost or {}
    except Exception:
        return {}


def build_suffix_index(cmap: dict) -> dict:
    """Map each trailing 1-2 segment path to a cost entry (first wins)."""
    idx: dict[str, dict] = {}
    for k, e in cmap.items():
        segs = k.split("/")
        for n in (1, 2):
            if len(segs) >= n:
                tail = "/".join(segs[-n:])
                idx.setdefault(tail, e)
    return idx


def cost_lookup(cmap: dict, candidates: list[str], suffix_idx: dict | None = None) -> dict:
    """Try several key spellings against the cost map, then fall back to a
    suffix match so e.g. ``deepseek/deepseek-v4.1-flash`` is found under
    LiteLLM's ``openrouter/deepseek/deepseek-v4.1-flash`` entry."""
    for key in candidates:
        e = cmap.get(key)
        if e:
            return _cost_fields(e)
    idx = suffix_idx if suffix_idx is not None else build_suffix_index(cmap)
    for cand in candidates:
        segs = cand.split("/")
        for n in (2, 1):
            if len(segs) >= n:
                e = idx.get("/".join(segs[-n:]))
                if e:
                    return _cost_fields(e)
    return {}


def _cost_fields(e: dict) -> dict:
    return {
        "ctx": e.get("max_input_tokens") or e.get("max_tokens"),
        "max_output": e.get("max_output_tokens") or e.get("max_tokens"),
        "vision": e.get("supports_vision"),
    }


def norm_deepseek(entry: dict, provider: dict, cmap: dict, idx: dict | None = None) -> dict:
    """Official DeepSeek exposes context_window / max_output_tokens /
    input_modalities (["text","image"] -> vision)."""
    mid = entry.get("id", "")
    mods = entry.get("input_modalities") or []
    info = cost_lookup(cmap, [mid, f"deepseek/{mid}"], idx)
    vision = "image" in mods if mods else info.get("vision")
    return {
        "name": mid,
        "ctx": entry.get("context_window") or info.get("ctx"),
        "max_output": entry.get("max_output_tokens") or provider["max_output_default"] or info.get("max_output"),
        "vision": vision,
        "endpoint_kind": "anthropic",
    }


def norm_generic(entry: dict, provider: dict, cmap: dict, idx: dict | None = None) -> dict:
    mid = entry.get("id", "")
    info = cost_lookup(cmap, [mid, f"openai/{mid}", mid.split("/", 1)[-1]], idx)
    return {
        "name": mid,
        "ctx": entry.get("context_length") or entry.get("max_input_tokens") or info.get("ctx"),
        "max_output": entry.get("max_output_tokens") or provider["max_output_default"] or info.get("max_output"),
        "vision": info.get("vision"),
        "endpoint_kind": provider["endpoint_kind"],
    }


def _guess_vision(mid: str) -> bool | None:
    m = mid.lower()
    if any(w in m for w in ("vision", "-vl", "omni", "gemini", "gpt-4o", "gpt-5", "claude-", "grok")):
        return True
    return None


def norm_trae(entry: dict, provider: dict, cmap: dict, idx: dict | None = None) -> dict:
    """TraeCLI's subscription catalogue.

    Trae publishes no /models endpoint; ``trae_bridge.py`` calls its private
    ``get_config_list`` RPC through the PAT and hands us one dict per model
    with ctx / max_output / vision already resolved from the catalogue's own
    ``prompt_max_tokens`` / ``max_tokens`` / ``multimodal`` fields.

    ``prompt_max_tokens`` is NOT the model's window — it is what Trae's own CLI
    is willing to put in one request. Every model reports 96k–184k that way,
    and taking it at face value cost us 5/6 of the real window: the same
    DeepSeek-V4.1-Flash answers a 333k-token prompt and finds a needle placed at
    its very end, and still answers at 888k tokens, while 1.25M returns HTTP 200
    with empty content and zero usage — a silent failure, not an error.

    So ``ctx`` follows the catalogue for every model unless that model has a
    needle-probed value in ``ctx_measured`` (the DeepSeek Flash, currently 1M).
    Re-probe by moving the needle: a request that succeeds is not proof, only
    one that answers correctly from the far end of the context is.
    """
    name = entry.get("config_name") or entry.get("id")
    measured = (provider.get("ctx_measured") or {}).get(name)
    return {
        "name": name,
        # Catalogue values by default; a needle-probed measurement wins where
        # one exists, because Trae reports prompt_max_tokens, not the window.
        "ctx": measured or entry.get("ctx") or provider.get("ctx_default"),
        "max_output": entry.get("max_output"),
        "vision": entry.get("vision"),
        "endpoint_kind": "anthropic",
    }


NORMALIZERS = {
    "deepseek": norm_deepseek,
    "minimax": norm_generic,
    # The OpenCode catalogue publishes ids only, so the generic normalizer
    # finds nothing and the measured facts come from its `hints` instead.
    "opencode": norm_generic,
    # Same shape as opencode: the relay's /v1/models lists bare ids, the
    # measured ctx/max_output/vision live in the per-provider `hints`.
    "qpcmqam": norm_generic,
    # Same shape again: Bailian's /models lists bare ids, facts in `hints`.
    "bailian": norm_generic,
    "dell": norm_generic,
    # Same OpenAI shape: /models publishes ctx, max_output and modalities.
    "opendesign": norm_generic,
    # Doubao web bridge (loopback :8800): /v1/models is the curated catalogue.
    "doubao": norm_generic,
    "trae": norm_trae,
}

# Speed-tier variants that share every fact with their base model. Neither the
# provider endpoint nor LiteLLM's cost map names these, so a bare normalizer
# leaves ctx/max_output/vision null (e.g. MiniMax's "-highspeed" SKUs). We
# inherit from the base model instead of shipping — and testing — a null tail.
VARIANT_SUFFIXES = ("-highspeed",)


def fill_variant_siblings(models: list[dict]) -> None:
    """Mutate ``models`` in place: a ``<base><suffix>`` variant with no ctx
    inherits ctx/max_output/vision from ``<base>`` in the same provider."""
    by_name = {m["name"]: m for m in models}
    for m in models:
        if m.get("ctx"):
            continue
        for suffix in VARIANT_SUFFIXES:
            if not m["name"].endswith(suffix):
                continue
            base = by_name.get(m["name"][: -len(suffix)])
            if base and base.get("ctx"):
                for field in ("ctx", "max_output", "vision", "system_array"):
                    if m.get(field) is None:
                        m[field] = base.get(field)
            break


def load_existing() -> dict:
    """Load current registry (manual aliases/tiers preserved across refreshes)."""
    if not REGISTRY_PATH.is_file():
        return {}
    try:
        import yaml  # type: ignore
    except Exception:
        return {}
    try:
        doc = yaml.safe_load(REGISTRY_PATH.read_text()) or {}
    except Exception:
        return {}
    out = {}
    for prov in doc.get("providers", []):
        for m in (prov.get("models") or []):
            out[(prov["name"], m["name"])] = m
    return out


def load_existing_by_provider() -> dict:
    """provider name -> its model list from the current registry file."""
    if not REGISTRY_PATH.is_file():
        return {}
    try:
        import yaml  # type: ignore
    except Exception:
        return {}
    try:
        doc = yaml.safe_load(REGISTRY_PATH.read_text()) or {}
    except Exception:
        return {}
    return {p["name"]: (p.get("models") or []) for p in doc.get("providers", [])}


def build(only: str | None) -> dict:
    cmap = litellm_cost_map()
    cidx = build_suffix_index(cmap)
    existing = load_existing()
    existing_by_prov = load_existing_by_provider()

    def provider_block(pname: str, pdef: dict, models: list) -> dict:
        block = {
            "name": pname,
            "api_base": pdef["api_base"],
            "endpoint_kind": pdef["endpoint_kind"],
            "auth_env": pdef["auth_env"],
            "models": models,
        }
        # Headers every request to this gateway must carry, whatever the model.
        # They belong to the provider, not to a model, so they travel with the
        # block and `ccp render` puts them on every deployment.
        if pdef.get("extra_headers"):
            block["extra_headers"] = pdef["extra_headers"]
        return block

    # Seed from the current registry so `--provider X` never drops the others.
    #
    # Only providers this file still registers are seeded. A provider removed
    # from PROVIDERS (an archived one) must disappear from the registry on the
    # next refresh, not live on as an unreachable block with an empty api_base
    # and auth_env — that stale block is what a profile would then try to use.
    by_prov: dict[str, dict] = {}
    for pname, models in existing_by_prov.items():
        pdef = PROVIDERS.get(pname)
        if pdef is None:
            print(
                f"  - {pname}: in the registry but no longer in PROVIDERS; dropping it",
                file=sys.stderr,
            )
            continue
        by_prov[pname] = provider_block(pname, pdef, models)

    for pname, pdef in PROVIDERS.items():
        if only and pname != only:
            continue
        if pdef.get("manual"):
            # The relay's /v1/models is not an entitlement list (it answers
            # "hiService Unavailable"); keep the hand-curated rows in
            # registry/models.yaml instead of probing it.
            by_prov[pname] = provider_block(
                pname, pdef, existing_by_prov.get(pname) or []
            )
            continue
        token = read_token(pdef)
        raw = None
        try:
            if pdef.get("catalogue_command"):
                raw = fetch_catalogue(pdef["catalogue_command"])
            else:
                raw = fetch_models(pdef["models_url"], token, pdef.get("models_json_path"))
        except Exception as e:
            print(f"  ! {pname}: fetch failed ({e}); keeping existing entries", file=sys.stderr)
        if raw is None:
            # keep the previously discovered models verbatim (don't lose data
            # just because a key is temporarily missing/rate-limited)
            prior_models = existing_by_prov.get(pname) or []
            by_prov[pname] = provider_block(pname, pdef, prior_models)
            continue
        # ids the gateway routes but this account's catalogue omits
        raw = list(raw) + list(pdef.get("extra_models") or [])
        # Some providers publish a catalogue wider than what is current or
        # reachable: MiniMax's
        # /v1/models still lists the whole legacy M2 family. ``only_models``
        # narrows the registry to the curated set, so an unusable or retired id
        # never reaches a profile where it would fail at request time. It is
        # also what keeps a refresh from re-introducing a rung that was dropped
        # on purpose.
        if pdef.get("only_models"):
            wanted = set(pdef["only_models"])
            # `name` covers the already-normalized ``extra_models`` entries,
            # which carry no `id`/`config_name`; without it an allow-listed id
            # supplied there would be silently dropped by the narrow step.
            raw = [e for e in raw
                   if (e.get("id") or e.get("config_name") or e.get("name")) in wanted]
        models = []
        seen: set[str] = set()
        for entry in raw:
            norm = NORMALIZERS[pname](entry, pdef, cmap, cidx)
            if not norm or not norm.get("name") or norm["name"] in seen:
                continue
            seen.add(norm["name"])
            prior = existing.get((pname, norm["name"]), {})
            # preserve human edits
            norm["aliases"] = prior.get("aliases", [])
            norm["tiers"] = prior.get("tiers", [])
            # A catalogue can omit a fact entirely, and the fallbacks can hold
            # a number that is simply wrong: MiniMax's /v1/models publishes no
            # window, no output cap and no modality, while LiteLLM's cost map
            # knows M3's 1M window but insists its output cap is 128000 — the
            # endpoint rejects anything over 524288. So ``hints`` is not just a
            # "don't say I don't know" fallback: for the fields it names it is
            # the authority, because those numbers were measured against the
            # live endpoint instead of read out of someone else's table.
            #
            # Two sources, one precedence: a hint declared on the provider in
            # this file (code, reviewable) wins over one carried in the
            # registry (data, hand-editable), and both win over discovery.
            hints = dict(prior.get("hints") or {})
            hints.update((pdef.get("hints") or {}).get(norm["name"]) or {})
            for field in ("ctx", "max_output", "vision", "system_array", "unsupported_fields"):
                if hints.get(field) is not None:
                    norm[field] = hints[field]
            if hints:
                norm["hints"] = hints
            models.append(norm)
        models.sort(key=lambda m: m["name"])
        fill_variant_siblings(models)
        by_prov[pname] = provider_block(pname, pdef, models)

    # stable provider order: as declared in PROVIDERS
    doc = {"version": 1, "providers": [by_prov[p] for p in PROVIDERS if p in by_prov]}
    return doc


def _yaml_scalar(v) -> str:
    if v is True:
        return "true"
    if v is False:
        return "false"
    return str(v)


def to_yaml(doc: dict) -> str:
    """Emit YAML without requiring pyyaml (deterministic ordering)."""
    lines = [f"version: {doc['version']}", "providers:"]
    for p in doc["providers"]:
        lines.append(f"  - name: {p['name']}")
        lines.append(f"    api_base: {p['api_base']}")
        lines.append(f"    endpoint_kind: {p['endpoint_kind']}")
        lines.append(f"    auth_env: {p['auth_env']}")
        # Headers that belong to the provider (WorkBuddy's channel check).
        # They must survive the round trip, or a refresh would silently drop
        # them from the config and every request would be refused again.
        eh = p.get("extra_headers") or {}
        if eh:
            lines.append("    extra_headers:")
            for k in eh:
                lines.append(f"      {k}: {_yaml_scalar(eh[k])}")
        lines.append("    models:")
        if not p["models"]:
            lines[-1] = "    models: []"
            continue
        for m in p["models"]:
            lines.append(f"      - name: {m['name']}")
            lines.append(f"        ctx: {m.get('ctx') if m.get('ctx') is not None else 'null'}")
            lines.append(
                f"        max_output: {m.get('max_output') if m.get('max_output') is not None else 'null'}"
            )
            v = m.get("vision")
            lines.append(f"        vision: {'true' if v is True else ('false' if v is False else 'null')}")
            sa = m.get("system_array")
            lines.append(
                f"        system_array: {'true' if sa is True else ('false' if sa is False else 'null')}"
            )
            uf = m.get("unsupported_fields")
            if uf:
                lines.append("        unsupported_fields: [" + ", ".join(str(u) for u in uf) + "]")
            lines.append(f"        endpoint_kind: {m.get('endpoint_kind', p['endpoint_kind'])}")
            al = m.get("aliases") or []
            lines.append("        aliases: [" + ", ".join(al) + "]")
            ti = m.get("tiers") or []
            lines.append("        tiers: [" + ", ".join(ti) + "]")
            # Emit the hints so they survive a round trip. Dropping them here
            # would make every refresh re-derive the values from a catalogue
            # that does not carry them, i.e. silently undo the pin.
            hints = m.get("hints") or {}
            if hints:
                lines.append("        hints: {" + ", ".join(
                    f"{k}: {_yaml_scalar(hints[k])}" for k in sorted(hints)
                ) + "}")
    return "\n".join(lines) + "\n"


def main() -> None:
    # One provider's api_base is the loopback Trae bridge, and a proxy
    # answering for 127.0.0.1 replies 502 with an empty body — an empty
    # catalogue, silently. Keep the loopback out of the proxy.
    ensure_loopback_bypass()

    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--diff", action="store_true")
    args = ap.parse_args()

    doc = build(args.provider)
    text = to_yaml(doc)
    total = sum(len(p["models"]) for p in doc["providers"])
    print(f"Discovered {total} models across {len(doc['providers'])} provider(s).")

    if args.dry_run or args.diff:
        if args.diff and REGISTRY_PATH.is_file():
            old = REGISTRY_PATH.read_text().splitlines()
            new = text.splitlines()
            import difflib

            for line in difflib.unified_diff(old, new, "current", "discovered", lineterm=""):
                print(line)
        else:
            print(text)
        return

    REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
    REGISTRY_PATH.write_text(text)
    print(f"Wrote {REGISTRY_PATH}")


if __name__ == "__main__":
    main()
