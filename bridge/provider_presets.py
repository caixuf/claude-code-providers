"""provider_presets.py — Built-in provider catalog and zero-leak auto-detection.

Gives `ccp` built-in knowledge of common AI providers (protocol, default
endpoint, auth env var, category) and cross-references local config files
(`proxy.env` **key presence only**, `registry/models.yaml`, `profiles.yaml`,
`providers/*.json`, and live local ports) without ever returning a secret value.
"""

from __future__ import annotations

import json
import os
import socket
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

BRIDGE_DIR = Path(__file__).resolve().parent
REPO_DIR = BRIDGE_DIR.parent

PROXY_ENV_DEFAULT = Path.home() / ".config" / "litellm" / "proxy.env"
PROVIDERS_DIR_DEFAULT = Path.home() / ".claude" / "providers"
ARCHIVED_DIR_DEFAULT = REPO_DIR / "providers" / "archived"

# Curated built-in presets. Each entry mirrors standard vendor defaults so the
# UI can auto-recognize env vars in `proxy.env` and show clean setup hints.
BUILTIN_PRESETS: tuple[dict[str, Any], ...] = (
    {"id": "deepseek", "label": "DeepSeek", "api_base": "https://api.deepseek.com/anthropic", "endpoint_kind": "anthropic", "auth_env": "DEEPSEEK_API_KEY", "category": "official"},
    {"id": "minimax", "label": "MiniMax M Plan", "api_base": "https://api.minimax.cn/anthropic", "endpoint_kind": "anthropic", "auth_env": "MINIMAX_PLAN_API_KEY", "alt_envs": ["MINIMAX_API_KEY"], "category": "plan"},
    {"id": "opencode", "label": "OpenCode Go", "api_base": "https://opencode.ai/inference/go/anthropic", "endpoint_kind": "anthropic", "auth_env": "OPENCODE_API_KEY", "category": "plan"},
    {"id": "ark", "label": "Volcano Ark Plan", "api_base": "https://ark.cn-beijing.volces.com/api/plan", "endpoint_kind": "anthropic", "auth_env": "ARK_API_KEY", "category": "plan"},
    {"id": "bailian", "label": "阿里云百炼 Token Plan", "api_base": "https://token-plan.cn-beijing.aliyuncs.com/compatible-mode/v1", "endpoint_kind": "openai", "auth_env": "BAILIAN_API_KEY", "category": "plan"},
    {"id": "aiweber", "label": "AIWeber Claude Relay", "api_base": "https://user-api-01.aiweber.com", "endpoint_kind": "anthropic", "auth_env": "AIWEBER_API_KEY", "category": "relay"},
    {"id": "trae", "label": "Trae CLI Adapter", "api_base": "http://127.0.0.1:4100", "endpoint_kind": "anthropic", "auth_env": "TRAECLI_PERSONAL_ACCESS_TOKEN", "local_port": 4100, "category": "local"},
    {"id": "dell", "label": "Dell Self-Hosted Gateway", "api_base": "", "endpoint_kind": "openai", "auth_env": "DELL_API_KEY", "category": "self-hosted"},
    {"id": "opendesign", "label": "OpenDesign China", "api_base": "https://api.opendesign.cn/v1", "endpoint_kind": "openai", "auth_env": "OPENDESIGN_API_KEY", "category": "relay"},
    {"id": "qpcmqam", "label": "qpcmqam / String AI", "api_base": "https://ai.isijia.cn/v1", "endpoint_kind": "openai", "auth_env": "QPCMQAM_API_KEY", "category": "relay"},
    {"id": "omp", "label": "omp Auth Gateway", "api_base": "http://127.0.0.1:4010/v1", "endpoint_kind": "openai", "auth_env": "OMP_AUTH_GATEWAY_TOKEN", "local_port": 4010, "category": "local"},
    # Popular built-in presets for auto-detection when a user drops a key into proxy.env
    {"id": "anthropic", "label": "Anthropic Official", "api_base": "https://api.anthropic.com", "endpoint_kind": "anthropic", "auth_env": "ANTHROPIC_OFFICIAL_API_KEY", "category": "official"},
    {"id": "openai", "label": "OpenAI Official", "api_base": "https://api.openai.com/v1", "endpoint_kind": "openai", "auth_env": "OPENAI_API_KEY", "category": "official"},
    {"id": "openrouter", "label": "OpenRouter", "api_base": "https://openrouter.ai/api/v1", "endpoint_kind": "openai", "auth_env": "OPENROUTER_API_KEY", "category": "aggregator"},
    {"id": "siliconflow", "label": "SiliconFlow 硅基流动", "api_base": "https://api.siliconflow.cn/v1", "endpoint_kind": "openai", "auth_env": "SILICONFLOW_API_KEY", "category": "aggregator"},
    {"id": "zhipu", "label": "智谱 GLM", "api_base": "https://open.bigmodel.cn/api/paas/v4", "endpoint_kind": "openai", "auth_env": "ZHIPU_API_KEY", "category": "official"},
    {"id": "moonshot", "label": "Moonshot Kimi", "api_base": "https://api.moonshot.cn/v1", "endpoint_kind": "openai", "auth_env": "MOONSHOT_API_KEY", "category": "official"},
    {"id": "gemini", "label": "Google Gemini", "api_base": "https://generativelanguage.googleapis.com/v1beta/openai", "endpoint_kind": "openai", "auth_env": "GEMINI_API_KEY", "category": "official"},
    {"id": "stepfun", "label": "阶跃星辰 StepFun", "api_base": "https://api.stepfun.com/v1", "endpoint_kind": "openai", "auth_env": "STEPFUN_API_KEY", "category": "official"},
    {"id": "qianfan", "label": "百度千帆 Qianfan", "api_base": "https://qianfan.baidubce.com/v2", "endpoint_kind": "openai", "auth_env": "QIANFAN_API_KEY", "category": "official"},
    {"id": "codebuddy", "label": "CodeBuddy", "api_base": "", "endpoint_kind": "openai", "auth_env": "CODEBUDDY_API_KEY", "category": "archived"},
    {"id": "cline", "label": "Cline", "api_base": "", "endpoint_kind": "openai", "auth_env": "CLINE_API_KEY", "category": "archived"},
    {"id": "codex", "label": "Codex", "api_base": "", "endpoint_kind": "openai", "auth_env": "CODEX_API_KEY", "category": "archived"},
    {"id": "cmdc", "label": "CMDC", "api_base": "", "endpoint_kind": "openai", "auth_env": "CMDC_API_KEY", "category": "archived"},
)

_IGNORED_ENV_NAMES = {
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy",
    "ARTIFICIAL_ANALYSIS_API_KEY",
}


def read_env_presence(path: Path = PROXY_ENV_DEFAULT) -> dict[str, bool]:
    """Return `{VAR_NAME: has_non_empty_value}` — NEVER returns secret values."""
    out: dict[str, bool] = {}
    if not path.is_file():
        return out
    try:
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            key = k.strip()
            if not key or key in _IGNORED_ENV_NAMES:
                continue
            val = v.strip().strip('"').strip("'")
            out[key] = bool(val)
    except OSError:
        pass
    return out


def _read_env_value_server_only(name: str, path: Path = PROXY_ENV_DEFAULT) -> str:
    """Internal server-side secret lookup for endpoint probing. Never serialize."""
    if not name:
        return ""
    if os.environ.get(name):
        return os.environ[name]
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


def _port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.25) -> bool:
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


def build_provider_catalog(
    *,
    active: dict[str, Any],
    proxy_env_path: Path = PROXY_ENV_DEFAULT,
    providers_dir: Path = PROVIDERS_DIR_DEFAULT,
    repo_dir: Path = REPO_DIR,
) -> dict[str, Any]:
    """Assemble full provider catalog with auto-detected keys, models, and routing roles."""
    env_present = read_env_presence(proxy_env_path)
    models_doc = _load_yaml_safe(repo_dir / "registry" / "models.yaml")
    profiles_doc = _load_yaml_safe(repo_dir / "registry" / "profiles.yaml")
    presets_by_id = {p["id"]: p for p in BUILTIN_PRESETS}

    # Index registry models by provider name
    reg_providers: dict[str, dict[str, Any]] = {}
    for p in models_doc.get("providers") or []:
        if isinstance(p, dict) and p.get("name"):
            reg_providers[str(p["name"])] = p

    # Index routing group roles by provider (via aliases + direct model lookup)
    alias_to_provider: dict[str, str] = {}
    for alias, spec in (profiles_doc.get("aliases") or {}).items():
        if isinstance(spec, dict) and spec.get("provider"):
            alias_to_provider[str(alias)] = str(spec["provider"])
    for pname, pspec in reg_providers.items():
        for m in pspec.get("models") or []:
            if isinstance(m, dict) and m.get("name"):
                alias_to_provider.setdefault(str(m["name"]), pname)

    group_roles_by_provider: dict[str, list[dict[str, Any]]] = {}
    for gname, gspec in (profiles_doc.get("groups") or {}).items():
        if not isinstance(gspec, dict):
            continue
        chain = [("member", m) for m in (gspec.get("members") or [])] + [
            ("fallback", m) for m in (gspec.get("fallback") or [])
        ]
        for idx, (role, mname) in enumerate(chain):
            prov = alias_to_provider.get(str(mname), "")
            if prov:
                group_roles_by_provider.setdefault(prov, []).append(
                    {"group": str(gname), "role": role, "hop": idx, "model": str(mname)}
                )

    # Installed profile JSONs
    installed: dict[str, dict[str, Any]] = {}
    reg_profiles = profiles_doc.get("profiles") or {}
    if providers_dir.is_dir():
        for fp in sorted(providers_dir.glob("*.json")):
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
            installed[name] = {
                "model": model,
                "base_url": base_url,
                "ctx": int(ctx) if ctx.isdigit() else None,
                "native": native,
                "routing_groups": bool(isinstance(spec, dict) and spec.get("routing_groups")),
                "dynamic": fp.with_suffix(fp.suffix + ".ccp-dynamic").exists(),
                "active": bool(
                    active.get("model")
                    and active["model"] == model
                    and active.get("base_url") == base_url
                ),
            }

    archived_names = set()
    arch_dir = repo_dir / "providers" / "archived"
    if arch_dir.is_dir():
        for fp in arch_dir.glob("*.json.example"):
            archived_names.add(fp.name.split(".json.example")[0].split("-")[0])

    # Build unified list of active/installed providers first
    claimed_envs: set[str] = set()
    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for name, inst in installed.items():
        seen_ids.add(name)
        rp = reg_providers.get(name) or {}
        preset = presets_by_id.get(name) or (
            presets_by_id.get("omp") if name.startswith("omp-") and inst["dynamic"] else {}
        )
        auth_env = str(rp.get("auth_env") or preset.get("auth_env") or "")
        if inst["routing_groups"]:
            key_configured = True
            auth_env = "(bridge local)"
        else:
            key_configured = bool(auth_env and env_present.get(auth_env))
            if auth_env:
                claimed_envs.add(auth_env)
            for alt in preset.get("alt_envs") or []:
                claimed_envs.add(alt)

        models_list = [
            {
                "name": str(m.get("name")),
                "ctx": m.get("ctx"),
                "max_output": m.get("max_output"),
                "vision": bool(m.get("vision")),
                "reasoning_effort": m.get("reasoning_effort"),
            }
            for m in (rp.get("models") or [])
            if isinstance(m, dict) and m.get("name")
        ]
        local_port = preset.get("local_port")
        port_up = _port_open(local_port) if isinstance(local_port, int) else None
        endpoint_kind = str(
            rp.get("endpoint_kind")
            or preset.get("endpoint_kind")
            or ("anthropic" if inst["native"] else "openai")
        )
        items.append(
            {
                "id": name,
                "label": str(preset.get("label") or name),
                "state": "active" if inst["active"] else ("missing_key" if not key_configured else "installed"),
                "category": "group" if inst["routing_groups"] else str(preset.get("category") or "custom"),
                "installed": True,
                "active": inst["active"],
                "native": inst["native"],
                "routing_groups": inst["routing_groups"],
                "dynamic": inst["dynamic"],
                "endpoint_kind": endpoint_kind,
                "default_model": inst["model"],
                "base_url": inst["base_url"],
                "api_base": str(rp.get("api_base") or preset.get("api_base") or ""),
                "ctx": inst["ctx"],
                "auth_env": auth_env,
                "key_configured": key_configured,
                "local_port": local_port,
                "local_port_up": port_up,
                "models": models_list,
                "group_roles": group_roles_by_provider.get(name, []),
                "archived": False,
            }
        )

    # Built-in presets not installed yet (auto-detect keys already sitting in proxy.env!)
    detected: list[dict[str, Any]] = []
    available_presets: list[dict[str, Any]] = []
    for preset in BUILTIN_PRESETS:
        pid = preset["id"]
        if pid in seen_ids:
            continue
        seen_ids.add(pid)
        auth_env = str(preset.get("auth_env") or "")
        key_ok = bool(auth_env and env_present.get(auth_env))
        if auth_env:
            claimed_envs.add(auth_env)
        local_port = preset.get("local_port")
        port_up = _port_open(local_port) if isinstance(local_port, int) else None
        entry = {
            "id": pid,
            "label": preset["label"],
            "state": "detected" if key_ok else "preset",
            "category": preset.get("category") or "official",
            "installed": False,
            "active": False,
            "native": preset["endpoint_kind"] == "anthropic",
            "routing_groups": False,
            "dynamic": False,
            "endpoint_kind": preset["endpoint_kind"],
            "default_model": "",
            "base_url": preset["api_base"],
            "api_base": preset["api_base"],
            "ctx": None,
            "auth_env": auth_env,
            "key_configured": key_ok,
            "local_port": local_port,
            "local_port_up": port_up,
            "models": [],
            "group_roles": group_roles_by_provider.get(pid, []),
            "archived": pid in archived_names or preset.get("category") == "archived",
        }
        if key_ok:
            detected.append(entry)
        else:
            available_presets.append(entry)

    # Any extra *_API_KEY / *_TOKEN variables in proxy.env that match no preset
    unmapped_keys = sorted(
        k for k, present in env_present.items() if present and k not in claimed_envs
    )

    return {
        "api_version": "v1",
        "counts": {
            "installed": len(items),
            "detected": len(detected),
            "presets": len(available_presets),
            "missing_key": sum(1 for x in items if not x["key_configured"]),
            "in_groups": sum(1 for x in items if x["group_roles"]),
            "unmapped_keys": len(unmapped_keys),
        },
        "installed": items,
        "detected": detected,
        "presets": available_presets,
        "unmapped_env_keys": unmapped_keys,
    }


def detect_endpoint(
    *,
    api_base: str = "",
    auth_env: str = "",
    endpoint_kind: str = "",
    timeout: float = 6.0,
    proxy_env_path: Path = PROXY_ENV_DEFAULT,
) -> dict[str, Any]:
    """Read-only probe of `/v1/models` or `/models` to auto-detect protocol & models.

    Uses `auth_env` purely server-side; never echoes or leaks any key value.
    """
    base = api_base.strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        return {"ok": False, "error": "api_base 必须以 http:// 或 https:// 开头"}

    key = _read_env_value_server_only(auth_env.strip(), proxy_env_path) if auth_env else ""
    candidates: list[tuple[str, str]] = []
    if base.endswith("/v1") or base.endswith("/v2") or base.endswith("/v4"):
        candidates.append((f"{base}/models", endpoint_kind or "openai"))
    elif base.endswith("/anthropic"):
        candidates.append((f"{base}/v1/models", "anthropic"))
        candidates.append((f"{base}/models", "anthropic"))
    else:
        if endpoint_kind == "anthropic":
            candidates.append((f"{base}/v1/models", "anthropic"))
            candidates.append((f"{base}/models", "openai"))
        else:
            candidates.append((f"{base}/v1/models", "openai"))
            candidates.append((f"{base}/models", "openai"))

    last_err = ""
    for url, kind in candidates:
        headers = {"Accept": "application/json", "X-CCP-Source": "ccp-detect"}
        if key:
            if kind == "anthropic":
                headers["x-api-key"] = key
                headers["anthropic-version"] = "2023-06-01"
                headers["Authorization"] = f"Bearer {key}"
            else:
                headers["Authorization"] = f"Bearer {key}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = json.loads(r.read().decode("utf-8", errors="replace"))
                rows = raw.get("data") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
                ids = [
                    str(item.get("id") or item.get("name"))
                    for item in (rows or [])
                    if isinstance(item, dict) and (item.get("id") or item.get("name"))
                ]
                return {
                    "ok": True,
                    "endpoint_url": url,
                    "detected_kind": kind,
                    "model_count": len(ids),
                    "models": ids[:80],
                    "key_used": bool(key),
                }
        except urllib.error.HTTPError as exc:
            last_err = f"HTTP {exc.code} at {url}"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"

    return {"ok": False, "error": last_err or "endpoint unreachable", "key_used": bool(key)}
