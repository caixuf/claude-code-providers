"""Tests for official Artificial Analysis v2 client, cache, matching & API."""

import json
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aa_benchmarks
import ccp_ui
import ccp_ui_service
import provider_presets


def _sample_aa_page1():
    return {
        "tier": "free",
        "intelligence_index_version": 5.1,
        "pagination": {"page": 1, "page_size": 2, "total_pages": 2, "has_more": True},
        "data": [
            {
                "id": "m1",
                "slug": "claude-sonnet-5-5",
                "name": "Claude Sonnet 5.5",
                "release_date": "2026-11-01",
                "model_creator": {"id": "anthropic", "name": "Anthropic"},
                "evaluations": {
                    "artificial_analysis_intelligence_index": 71.4,
                    "artificial_analysis_coding_index": 68.2,
                    "artificial_analysis_agentic_index": 64.9,
                },
                "artificial_analysis_intelligence_index_cost": {
                    "cost_per_task": {"total_cost": 0.42}
                },
                "pricing": {
                    "price_1m_input_tokens": 3.0,
                    "price_1m_output_tokens": 15.0,
                },
                "performance": {
                    "median_output_tokens_per_second": 92.3,
                    "median_time_to_first_token_seconds": 0.85,
                },
                "is_open_weights": False,
            }
        ],
    }


def _sample_aa_page2():
    return {
        "tier": "free",
        "intelligence_index_version": 5.1,
        "pagination": {"page": 2, "page_size": 2, "total_pages": 2, "has_more": False},
        "data": [
            {
                "id": "m2",
                "slug": "deepseek-v4-1-flash",
                "name": "DeepSeek V4.1 Flash",
                "model_creator": {"id": "deepseek", "name": "DeepSeek"},
                "evaluations": {
                    "artificial_analysis_intelligence_index": 61.8,
                    "artificial_analysis_engineering_index": 59.4,
                    "artificial_analysis_coding_index": None,
                    "artificial_analysis_agentic_index": None,
                },
                "pricing": {
                    "price_1m_input_tokens": 0.3,
                    "price_1m_output_tokens": 1.2,
                },
                "performance": {
                    "median_output_tokens_per_second": None,
                    "median_time_to_first_token_seconds": None,
                },
                "performance_v3": {
                    "mean_output_tokens_per_second": 148.5,
                    "mean_time_to_first_token_seconds": 0.42,
                },
                "is_open_weights": True,
            }
        ],
    }


def test_refresh_cache_paginates_and_never_leaks_key(tmp_path, monkeypatch):
    monkeypatch.delenv("ARTIFICIAL_ANALYSIS_API_KEY", raising=False)
    env_file = tmp_path / "proxy.env"
    env_file.write_text("ARTIFICIAL_ANALYSIS_API_KEY=aa-secret-value-123\n", encoding="utf-8")
    cache_file = tmp_path / "aa_benchmarks.json"

    def fake_fetch(api_key, page, timeout=15.0):
        assert api_key == "aa-secret-value-123"
        return _sample_aa_page1() if page == 1 else _sample_aa_page2()

    with patch.object(aa_benchmarks, "_fetch_page", side_effect=fake_fetch):
        res = aa_benchmarks.refresh_cache(proxy_env_path=env_file, cache_path=cache_file)
    assert res["ok"] is True
    assert res["total_models"] == 2
    assert "aa-secret-value-123" not in cache_file.read_text(encoding="utf-8")

    payload = aa_benchmarks.build_benchmarks_payload(
        local_ranking=[
            {
                "model": "ark-deepseek-v4.1-flash-1214",
                "provider": "ark",
                "decode_tps_p50": 112.0,
                "ttft_ms_p50": 950.0,
                "cache_hit_pct": 80.0,
                "requests": 10,
                "ok_rate_pct": 100.0,
            }
        ],
        proxy_env_path=env_file,
        cache_path=cache_file,
    )
    assert payload["configured"] is True
    assert payload["has_cache"] is True
    assert payload["intelligence_index_version"] == 5.1
    assert "aa-secret-value-123" not in json.dumps(payload)
    assert payload["top_intelligence"][0]["slug"] == "claude-sonnet-5-5"
    assert payload["top_speed"][0]["slug"] == "deepseek-v4-1-flash"
    assert len(payload["top_cloud"]) == 1
    assert len(payload["top_open_weights"]) == 1
    assert len(payload["matched_local"]) == 1
    assert payload["matched_local"][0]["local_tps_p50"] == 112.0
    assert payload["matched_local"][0]["aa"]["intelligence_index"] == 61.8


def test_unconfigured_returns_honest_empty_state(tmp_path, monkeypatch):
    monkeypatch.delenv("ARTIFICIAL_ANALYSIS_API_KEY", raising=False)
    env_file = tmp_path / "proxy.env"
    env_file.write_text("# empty\n", encoding="utf-8")
    cache_file = tmp_path / "missing.json"

    res = aa_benchmarks.refresh_cache(proxy_env_path=env_file, cache_path=cache_file)
    assert res["ok"] is False
    assert res["configured"] is False
    assert res["code"] == 400

    payload = aa_benchmarks.build_benchmarks_payload(
        local_ranking=[],
        proxy_env_path=env_file,
        cache_path=cache_file,
    )
    assert payload["configured"] is False
    assert payload["has_cache"] is False
    assert payload["top_intelligence"] == []
    assert payload["top_speed"] == []


def test_deployment_classification_and_ignored_env():
    assert aa_benchmarks.classify_deployment("trae", "mimo-v2.6-pro") == "local"
    assert aa_benchmarks.classify_deployment("", "trae-mimo-v2.6-pro") == "local"
    assert aa_benchmarks.classify_deployment("dell", "glm-5.3-flash") == "local"
    assert aa_benchmarks.classify_deployment("omp-opencode", "foo") == "local"
    assert aa_benchmarks.classify_deployment("group", "main") == "routing"
    assert aa_benchmarks.classify_deployment("opencode", "main") == "routing"
    assert aa_benchmarks.classify_deployment("opencode", "muse-ember-1.1") == "cloud"
    assert "ARTIFICIAL_ANALYSIS_API_KEY" in provider_presets._IGNORED_ENV_NAMES


def test_ui_benchmarks_endpoint_and_refresh_error(tmp_path, monkeypatch):
    monkeypatch.delenv("ARTIFICIAL_ANALYSIS_API_KEY", raising=False)
    ledger = tmp_path / "usage.jsonl"
    ledger.write_text(
        json.dumps(
            {
                "ts": "2026-12-30T01:00:00+00:00",
                "provider": "trae",
                "model": "mimo-v2.6-pro",
                "streamed": True,
                "input_tokens": 500,
                "output_tokens": 120,
                "total": 620,
                "status": 200,
                "queue_ms": 900,
                "total_ms": 2100,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    srv = ThreadingHTTPServer(("127.0.0.1", 0), ccp_ui.make_handler(ledger))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        with patch.object(
            ccp_ui_service,
            "build_benchmarks_payload",
            return_value={
                "api_version": "v1",
                "configured": False,
                "has_cache": False,
                "top_intelligence": [],
            },
        ):
            with urllib.request.urlopen(f"{base}/api/v1/benchmarks?days=all", timeout=5) as r:
                assert r.status == 200
                data = json.loads(r.read().decode("utf-8"))
                assert data["has_cache"] is False
                assert data["local_ranking"][0]["deployment"] == "local"

        with patch.object(
            ccp_ui,
            "refresh_aa_benchmarks",
            return_value={"ok": False, "configured": False, "code": 400, "error": "missing key"},
        ):
            req = urllib.request.Request(
                f"{base}/api/v1/benchmarks/refresh",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                urllib.request.urlopen(req, timeout=5)
                raise AssertionError("expected 400")
            except urllib.error.HTTPError as e:
                assert e.code == 400
    finally:
        srv.shutdown()
        srv.server_close()
