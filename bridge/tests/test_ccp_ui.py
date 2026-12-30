"""Tests for ccp_ui.py loopback API, secret isolation, and origin guard."""

import json
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ccp_ui
import ccp_ui_service


def _make_server(tmp_path):
    ledger = tmp_path / "usage.jsonl"
    rows = [
        {
            "ts": "2026-12-29T12:00:00+00:00",
            "provider": "",
            "model": "main",
            "streamed": True,
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 1000,
            "cache_creation_input_tokens": 0,
            "total": 1000,
            "status": 200,
            "total_ms": 2000,
            "queue_ms": 1800,
            "extra": {
                "prompt_tokens": 1200,
                "completion_tokens": 300,
                "prompt_tokens_details": {"cached_tokens": 1000},
                "completion_tokens_details": {"reasoning_tokens": 50},
            },
        },
        {
            "ts": "2026-12-29T12:01:00+00:00",
            "provider": "ark",
            "model": "ark-deepseek-v4.1-flash",
            "upstream_model": "openai/deepseek-v4.1-flash-1214",
            "streamed": False,
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "total": 0,
            "status": 429,
            "attempted_fallbacks": 1,
            "error": "quota exceeded",
            "total_ms": 400,
        },
    ]
    ledger.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), ccp_ui.make_handler(ledger))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _get(url, timeout=15):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8")


def test_overview_reconciles_openai_extra_and_errors(tmp_path):
    srv, base = _make_server(tmp_path)
    try:
        code, body = _get(f"{base}/api/overview?days=all")
        assert code == 200
        data = json.loads(body)
        s = data["summary"]
        assert s["requests"] == 2
        assert s["errors"] == 1
        assert s["fallbacks"] == 1
        assert s["input_tokens"] == 200
        assert s["cache_read_input_tokens"] == 1000
        assert s["output_tokens"] == 300
        assert s["reasoning_tokens"] == 50
        assert s["total"] == 1500
        assert s["recovered"] == 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_requests_filtering(tmp_path):
    srv, base = _make_server(tmp_path)
    try:
        _, body = _get(f"{base}/api/requests?days=all&status=error")
        err_items = json.loads(body)["items"]
        assert len(err_items) == 1
        assert err_items[0]["status"] == 429

        _, body = _get(f"{base}/api/requests?days=all&status=fallback")
        fb_items = json.loads(body)["items"]
        assert len(fb_items) == 1
        assert fb_items[0]["attempted_fallbacks"] == 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_status_endpoint_and_group_metadata(tmp_path):
    srv, base = _make_server(tmp_path)
    try:
        code, body = _get(f"{base}/api/status")
        assert code == 200
        data = json.loads(body)
        assert "meta" in data and "groups" in data and "profiles" in data
        # Tier-only models like claude-sonnet-5-5 must still resolve provider metadata.
        main_grp = next(g for g in data["groups"] if g["name"] == "main")
        sonnet = next(n for n in main_grp["chain"] if n["name"] == "claude-sonnet-5-5")
        assert sonnet["provider"] == "aiweber"
        assert sonnet["ctx"] == 1000000
    finally:
        srv.shutdown()
        srv.server_close()


def test_index_html_is_served(tmp_path):
    srv, base = _make_server(tmp_path)
    try:
        code, body = _get(f"{base}/")
        assert code == 200
        assert "ccp — Signal Cockpit" in body
    finally:
        srv.shutdown()
        srv.server_close()


def test_post_origin_policy(tmp_path):
    srv, base = _make_server(tmp_path)
    try:
        # Cross-origin from an unrelated site stays blocked.
        req = urllib.request.Request(
            f"{base}/api/switch",
            data=json.dumps({"provider": "groups"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=5)
            raise AssertionError("expected 403")
        except urllib.error.HTTPError as e:
            assert e.code == 403

        # Same-origin LAN requests are allowed just like loopback.
        assert ccp_ui._is_allowed_origin("http://172.100.100.112:4020", "172.100.100.112:4020") is True
        assert ccp_ui._is_allowed_origin("https://evil.example", "172.100.100.112:4020") is False
    finally:
        srv.shutdown()
        srv.server_close()


def test_probe_strips_token_field(tmp_path):
    srv, base = _make_server(tmp_path)
    fake_probe = json.dumps(
        [
            {
                "provider": "group",
                "display_name": "group/flash",
                "wire_name": "flash",
                "token": "sk-secret-do-not-leak",
                "available": True,
                "status": "OK",
                "rounds_passed": 1,
                "rounds_total": 1,
                "ttft_ms": 500.0,
                "tps": 120.0,
                "total_ms": 800.0,
                "error_msg": "",
            }
        ]
    )
    try:
        with patch.object(ccp_ui_service, "run_cmd", return_value=(0, fake_probe, "")) as _:
            with patch.object(ccp_ui, "run_cmd", return_value=(0, fake_probe, "")):
                req = urllib.request.Request(
                    f"{base}/api/v1/probe",
                    data=json.dumps({"target": "flash"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    body = r.read().decode("utf-8")
                    assert r.status == 200
                    assert "sk-secret-do-not-leak" not in body
                    data = json.loads(body)
                    assert data["results"][0]["display_name"] == "group/flash"
                    assert "token" not in data["results"][0]
    finally:
        srv.shutdown()
        srv.server_close()


def test_static_assets_and_source_filtering(tmp_path):
    srv, base = _make_server(tmp_path)
    try:
        for asset in ("/styles.css", "/api.js", "/charts.js", "/app.js"):
            code, body = _get(f"{base}{asset}")
            assert code == 200 and len(body) > 100

        # Non-allowlisted files must 404.
        try:
            _get(f"{base}/../ccp_ui.py")
            raise AssertionError("expected 404")
        except urllib.error.HTTPError as e:
            assert e.code == 404

        # /api/v1/overview exposes by_source & by_endpoint.
        code, body = _get(f"{base}/api/v1/overview?days=all")
        assert code == 200
        data = json.loads(body)
        assert data["api_version"] == "v1"
        assert "by_source" in data and "by_endpoint" in data

        # /api/v1/live exposes real-time series and ranked model leaderboard.
        code, body = _get(f"{base}/api/v1/live?days=all&window=20")
        assert code == 200
        live = json.loads(body)
        assert live["api_version"] == "v1"
        assert len(live["series"]) == 2
        assert isinstance(live["ranking"], list) and len(live["ranking"]) >= 1
        assert "score" in live["ranking"][0] and "rank" in live["ranking"][0]
    finally:
        srv.shutdown()
        srv.server_close()


def test_live_falls_back_to_probes_when_real_traffic_is_stale(tmp_path):
    from datetime import datetime, timedelta, timezone

    def rec(ts, source):
        return {
            "ts": ts,
            "provider": "trae",
            "model": "main",
            "source": source,
            "streamed": True,
            "input_tokens": 10,
            "output_tokens": 100,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "total": 110,
            "status": 200,
            "ttft_ms": 100,
            "total_ms": 1100,
        }

    old_ts = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    new_ts = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()

    stale = tmp_path / "stale.jsonl"
    stale.write_text(
        "\n".join(json.dumps(r) for r in [rec(old_ts, "hermes"), rec(new_ts, "ccp-ping")]) + "\n",
        encoding="utf-8",
    )
    data = ccp_ui_service.build_live_telemetry(stale, days="all", window=48, exclude_probes=True)
    assert data["probe_fallback"] is True
    assert data["series"][-1]["ts"] == new_ts

    fresh = tmp_path / "fresh.jsonl"
    fresh.write_text(
        "\n".join(json.dumps(r) for r in [rec(new_ts, "hermes"), rec(new_ts, "ccp-ping")]) + "\n",
        encoding="utf-8",
    )
    data = ccp_ui_service.build_live_telemetry(fresh, days="all", window=48, exclude_probes=True)
    assert data["probe_fallback"] is False
    assert all(x["source"] == "hermes" for x in data["series"])
