"""Tests for provider_presets.py auto-detection and zero secret leakage."""

import json
import sys
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ccp_ui  # noqa: E402
from provider_presets import build_provider_catalog, read_env_presence  # noqa: E402


def test_read_env_presence_never_returns_values(tmp_path):
    env_file = tmp_path / "proxy.env"
    env_file.write_text(
        "OPENAI_API_KEY=sk-super-secret-value\nEMPTY_KEY=\nHTTP_PROXY=http://127.0.0.1:7899\n",
        encoding="utf-8",
    )
    pres = read_env_presence(env_file)
    assert pres == {"OPENAI_API_KEY": True, "EMPTY_KEY": False}
    assert "sk-super-secret-value" not in json.dumps(pres)


def test_build_provider_catalog_detects_env_keys_and_groups(tmp_path):
    env_file = tmp_path / "proxy.env"
    env_file.write_text(
        "DEEPSEEK_API_KEY=sk-ds-secret\nOPENROUTER_API_KEY=sk-or-secret\nCUSTOM_FOO_KEY=sk-foo\n",
        encoding="utf-8",
    )
    pdir = tmp_path / "providers"
    pdir.mkdir()
    (pdir / "deepseek.json").write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
                    "ANTHROPIC_MODEL": "deepseek-flash",
                    "CLAUDE_CODE_MAX_CONTEXT_TOKENS": "1048576",
                }
            }
        ),
        encoding="utf-8",
    )
    cat = build_provider_catalog(
        active={"model": "deepseek-flash", "base_url": "https://api.deepseek.com/anthropic"},
        proxy_env_path=env_file,
        providers_dir=pdir,
    )
    dump = json.dumps(cat)
    assert "sk-ds-secret" not in dump
    assert "sk-or-secret" not in dump
    assert "sk-foo" not in dump
    ds = next(x for x in cat["installed"] if x["id"] == "deepseek")
    assert ds["active"] is True
    assert ds["key_configured"] is True
    det_ids = {x["id"] for x in cat["detected"]}
    assert "openrouter" in det_ids
    assert "CUSTOM_FOO_KEY" in cat["unmapped_env_keys"]


def test_api_v1_providers_endpoint(tmp_path):
    ledger = tmp_path / "usage.jsonl"
    ledger.write_text("", encoding="utf-8")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), ccp_ui.make_handler(ledger))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{srv.server_address[1]}/api/v1/providers", timeout=10
        ) as r:
            assert r.status == 200
            data = json.loads(r.read().decode("utf-8"))
            assert data["api_version"] == "v1"
            assert data["counts"]["installed"] >= 1
            assert isinstance(data["detected"], list)
            assert isinstance(data["presets"], list)
    finally:
        srv.shutdown()
        srv.server_close()
