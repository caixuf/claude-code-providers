"""Tests for decode TPS metrics, daily quality report, and /api/v1/report."""

import json
import sys
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ccp_report  # noqa: E402
import ccp_ui  # noqa: E402
from usage_ledger import decode_tps, effective_decode_tps  # noqa: E402


def test_decode_tps_filters_short_and_non_stream():
    assert decode_tps({"streamed": False, "output_tokens": 100, "ttft_ms": 100, "total_ms": 1100}) is None
    assert decode_tps({"streamed": True, "output_tokens": 100, "ttft_ms": 100, "total_ms": 150}) is None
    tps = decode_tps({"streamed": True, "output_tokens": 200, "ttft_ms": 500, "total_ms": 2500})
    assert abs(tps - 100.0) < 0.01
    etps = effective_decode_tps(
        {"streamed": True, "output_tokens": 200, "reasoning_tokens": 100, "ttft_ms": 500, "total_ms": 2500}
    )
    assert abs(etps - 50.0) < 0.01


def test_daily_report_detects_regression_and_separates_trae(tmp_path):
    ledger = tmp_path / "usage.jsonl"
    trae_ledger = tmp_path / "usage_trae.jsonl"
    rows = []
    # Baseline: 2026-12-25..27 fast & clean
    for d in ("2026-12-25", "2026-12-26", "2026-12-27"):
        for _ in range(3):
            rows.append(
                {
                    "ts": f"{d}T10:00:00+00:00",
                    "model": "main",
                    "source": "claude-code",
                    "streamed": True,
                    "input_tokens": 100,
                    "cache_read_input_tokens": 900,
                    "output_tokens": 200,
                    "total": 1200,
                    "status": 200,
                    "ttft_ms": 500,
                    "total_ms": 1500,
                }
            )
    # Target day: slower TTFT + slower TPS + 1 error + 1 probe (excluded)
    for _ in range(3):
        rows.append(
            {
                "ts": "2026-12-29T10:00:00+00:00",
                "model": "main",
                "source": "claude-code",
                "streamed": True,
                "input_tokens": 500,
                "cache_read_input_tokens": 500,
                "output_tokens": 100,
                "total": 1100,
                "status": 200,
                "ttft_ms": 1500,
                "total_ms": 3500,
            }
        )
    rows.append(
        {
            "ts": "2026-12-29T10:05:00+00:00",
            "model": "ark-deepseek-v4.1-flash",
            "source": "claude-code",
            "streamed": False,
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "total": 0,
            "status": 429,
            "error": "quota",
        }
    )
    rows.append(
        {
            "ts": "2026-12-29T10:06:00+00:00",
            "model": "flash",
            "source": "ccp-ping",
            "streamed": True,
            "input_tokens": 10,
            "output_tokens": 10,
            "total": 20,
            "status": 200,
            "ttft_ms": 200,
            "total_ms": 400,
        }
    )
    ledger.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    trae_ledger.write_text(
        json.dumps(
            {
                "ts": "2026-12-29T11:00:00+00:00",
                "provider": "trae",
                "model": "DeepSeek-V4.1-Flash",
                "input_tokens": 50,
                "output_tokens": 30,
                "total": 80,
                "status": 200,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    rep = ccp_report.build_daily_report(
        ledger, day="2026-12-29", exclude_probes=True, trae_ledger_path=trae_ledger
    )
    assert rep["summary"]["requests"] == 4  # probe excluded
    assert rep["error_buckets"] == {"429_quota": 1}
    assert rep["trae_adapter"]["requests"] == 1
    codes = {f["code"] for f in rep["findings"]}
    assert "ttft_regression" in codes
    assert "tps_drop" in codes
    assert "http_error" in codes
    md = ccp_report.render_markdown(rep)
    assert "2026-12-29" in md


def test_api_v1_report_endpoint(tmp_path):
    ledger = tmp_path / "usage.jsonl"
    ledger.write_text(
        json.dumps(
            {
                "ts": "2026-12-29T10:00:00+00:00",
                "model": "main",
                "input_tokens": 10,
                "output_tokens": 20,
                "total": 30,
                "status": 200,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    srv = ThreadingHTTPServer(("127.0.0.1", 0), ccp_ui.make_handler(ledger))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{srv.server_address[1]}/api/v1/report?day=2026-12-29", timeout=5
        ) as r:
            assert r.status == 200
            data = json.loads(r.read().decode("utf-8"))
            assert data["day"] == "2026-12-29"
            assert data["summary"]["requests"] == 1
        with urllib.request.urlopen(
            f"http://127.0.0.1:{srv.server_address[1]}/api/v1/report?period=week&key=2026-W53", timeout=5
        ) as r:
            data = json.loads(r.read().decode("utf-8"))
            assert data["period"] == "week"
            assert data["key"] == "2026-W53"
            assert data["summary"]["requests"] == 1
            assert len(data["by_day"]) == 1
        with urllib.request.urlopen(
            f"http://127.0.0.1:{srv.server_address[1]}/api/v1/report?period=month&key=2026-12", timeout=5
        ) as r:
            data = json.loads(r.read().decode("utf-8"))
            assert data["period"] == "month"
            assert data["key"] == "2026-12"
            assert data["summary"]["requests"] == 1
    finally:
        srv.shutdown()
        srv.server_close()
