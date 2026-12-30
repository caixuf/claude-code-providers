#!/usr/bin/env python3
"""ccp_ui.py — Thin loopback HTTP + static asset server for ccp (:4020).

All data aggregation, registry metadata, structured doctor/quota parsing, and
credential stripping live in `ccp_ui_service.py`. Static frontend modules are
served from `bridge/ui/` via a strict allowlist (zero build step required).
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

BRIDGE_DIR = Path(__file__).resolve().parent
UI_DIR = BRIDGE_DIR / "ui"

sys.path.insert(0, str(BRIDGE_DIR))

from ccp_ui_service import (  # noqa: E402
    CCP_BIN,
    LEDGER_DEFAULT,
    active_settings,
    build_benchmarks,
    build_daily_report,
    build_live_telemetry,
    build_overview,
    build_period_report,
    build_providers,
    build_requests,
    build_status,
    detect_endpoint,
    profiles_list,
    refresh_aa_benchmarks,
    run_cmd,
    sanitize_probe_results,
)

# Strict static allowlist — no directory traversal or unexpected file exposure.
_STATIC_FILES: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/api.js": ("api.js", "text/javascript; charset=utf-8"),
    "/charts.js": ("charts.js", "text/javascript; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}

_PROBE_STATE_LOCK = threading.Lock()
_PROBE_ACTIVE: set[str] = set()


def _is_allowed_origin(origin: str, host_header: str = "") -> bool:
    """Allow no Origin, loopback Origins, or same-origin LAN requests."""
    if not origin:
        return True
    try:
        parsed = urllib.parse.urlparse(origin)
        if parsed.hostname in ("127.0.0.1", "localhost", "::1"):
            return True
        if host_header and parsed.netloc and parsed.netloc.lower() == host_header.strip().lower():
            return True
        return False
    except Exception:
        return False


def _norm_api_path(path: str) -> str:
    """Support canonical `/api/v1/*` and keep `/api/*` as a compatible alias."""
    if path.startswith("/api/v1/"):
        return "/api/" + path[len("/api/v1/"):]
    return path


def _bool_param(qs: dict[str, list[str]], name: str) -> bool:
    val = (qs.get(name) or [""])[0].strip().lower()
    return val in ("1", "true", "yes", "on")


def make_handler(ledger_path: Path):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_static(self, filename: str, ctype: str) -> None:
            target = (UI_DIR / filename).resolve()
            if target.parent != UI_DIR.resolve() or not target.is_file():
                self._send_json(404, {"error": f"asset missing: {filename}"})
                return
            body = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0 or length > 65536:
                return {}
            try:
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path in _STATIC_FILES:
                fname, ctype = _STATIC_FILES[parsed.path]
                self._send_static(fname, ctype)
                return

            qs = urllib.parse.parse_qs(parsed.query)
            api = _norm_api_path(parsed.path)
            if api == "/api/health":
                self._send_json(200, {"ok": True, "api_version": "v1"})
                return
            if api == "/api/overview":
                days = (qs.get("days") or ["7"])[0]
                source = (qs.get("source") or [""])[0]
                no_probes = _bool_param(qs, "exclude_probes")
                self._send_json(
                    200,
                    build_overview(
                        ledger_path,
                        days,
                        source=source,
                        exclude_probes=no_probes,
                    ),
                )
                return
            if api == "/api/requests":
                days = (qs.get("days") or ["7"])[0]
                try:
                    limit = max(1, min(500, int((qs.get("limit") or ["150"])[0])))
                except ValueError:
                    limit = 150
                model = (qs.get("model") or [""])[0]
                status = (qs.get("status") or [""])[0]
                q = (qs.get("q") or [""])[0]
                source = (qs.get("source") or [""])[0]
                no_probes = _bool_param(qs, "exclude_probes")
                self._send_json(
                    200,
                    build_requests(
                        ledger_path,
                        days,
                        limit,
                        model,
                        status,
                        q,
                        source=source,
                        exclude_probes=no_probes,
                    ),
                )
                return
            if api == "/api/status":
                self._send_json(200, build_status())
                return
            if api == "/api/providers":
                self._send_json(200, build_providers())
                return
            if api == "/api/live":
                days = (qs.get("days") or ["7"])[0]
                try:
                    window = max(10, min(120, int((qs.get("window") or ["48"])[0])))
                except ValueError:
                    window = 48
                no_probes = _bool_param(qs, "exclude_probes")
                self._send_json(
                    200,
                    build_live_telemetry(
                        ledger_path,
                        days=days,
                        window=window,
                        exclude_probes=no_probes,
                    ),
                )
                return
            if api == "/api/benchmarks":
                days = (qs.get("days") or ["7"])[0]
                no_probes = _bool_param(qs, "exclude_probes")
                self._send_json(
                    200,
                    build_benchmarks(
                        ledger_path,
                        days=days,
                        exclude_probes=no_probes,
                    ),
                )
                return
            if api == "/api/report":
                period = (qs.get("period") or ["day"])[0]
                key = (qs.get("key") or qs.get("day") or [""])[0] or None
                inc_probes = _bool_param(qs, "include_probes")
                self._send_json(
                    200,
                    build_period_report(
                        ledger_path,
                        period=period,
                        key=key,
                        exclude_probes=not inc_probes,
                    ),
                )
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            origin = self.headers.get("Origin") or ""
            host_hdr = self.headers.get("Host") or ""
            if not _is_allowed_origin(origin, host_hdr):
                self._send_json(403, {"error": "cross-origin POST blocked"})
                return
            api = _norm_api_path(urllib.parse.urlparse(self.path).path)
            body = self._read_json_body()

            if api == "/api/probe":
                target = str(body.get("target") or "").strip()
                lock_key = target.lower() or "__all__"
                with _PROBE_STATE_LOCK:
                    if lock_key in _PROBE_ACTIVE:
                        self._send_json(409, {"error": f"{target or '全部主模型'} 正在测速中，请稍候"})
                        return
                    _PROBE_ACTIVE.add(lock_key)
                try:
                    cmd = [sys.executable, str(BRIDGE_DIR / "ccp_probe.py"), "-q", "--json"]
                    if target:
                        cmd.append(target)
                    timeout_s = 90.0 if not target else 45.0
                    rc, out, err = run_cmd(cmd, timeout=timeout_s)
                    if out.strip():
                        try:
                            raw = json.loads(out)
                            if isinstance(raw, list):
                                self._send_json(
                                    200,
                                    {
                                        "ok": True,
                                        "api_version": "v1",
                                        "results": sanitize_probe_results(raw),
                                    },
                                )
                                return
                        except Exception:
                            pass
                    detail = (err or out).strip()[:400]
                    if "No models found matching target" in detail:
                        self._send_json(
                            400,
                            {"ok": False, "error": f"未找到可测速目标「{target}」（动态网关或未注册模型）"},
                        )
                        return
                    if rc == 124:
                        self._send_json(
                            504,
                            {"ok": False, "error": f"测速「{target or '全部主模型'}」超时（>{int(timeout_s)}s），上游响应过慢"},
                        )
                        return
                    self._send_json(
                        502 if rc != 0 else 200,
                        {"ok": rc == 0, "error": detail},
                    )
                finally:
                    with _PROBE_STATE_LOCK:
                        _PROBE_ACTIVE.discard(lock_key)
                return

            if api == "/api/benchmarks/refresh":
                res = refresh_aa_benchmarks()
                code = 200 if res.get("ok") else int(res.get("code") or 502)
                res.pop("code", None)
                self._send_json(code, {"api_version": "v1", **res})
                return

            if api == "/api/providers/detect":
                api_base = str(body.get("api_base") or "").strip()
                auth_env = str(body.get("auth_env") or "").strip()
                kind = str(body.get("endpoint_kind") or "").strip()
                res = detect_endpoint(
                    api_base=api_base,
                    auth_env=auth_env,
                    endpoint_kind=kind,
                )
                self._send_json(200 if res.get("ok") else 502, res)
                return

            if api == "/api/switch":
                provider = str(body.get("provider") or "").strip()
                model = str(body.get("model") or "").strip()
                if not provider or "/" in provider or ".." in provider:
                    self._send_json(400, {"error": "invalid provider"})
                    return
                valid = {p["name"] for p in profiles_list(active_settings())}
                if provider not in valid:
                    self._send_json(404, {"error": f"profile not found: {provider}"})
                    return
                cmd = [str(CCP_BIN), provider]
                if model:
                    cmd.append(model)
                rc, out, err = run_cmd(cmd, timeout=15.0)
                if rc != 0:
                    self._send_json(500, {"ok": False, "error": (err or out).strip()})
                    return
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "api_version": "v1",
                        "output": out.strip(),
                        "active": active_settings(),
                    },
                )
                return

            self._send_json(404, {"error": "not found"})

    return Handler


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ccp ui", description="Local web UI for ccp.")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=4020)
    p.add_argument("--ledger", default=str(LEDGER_DEFAULT))
    p.add_argument("--open", action="store_true", help="open browser after start")
    args = p.parse_args(argv)

    ledger_path = Path(args.ledger)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(ledger_path))
    url = f"http://{args.host}:{args.port}/"
    print(f"ccp web UI listening on {url} (ledger: {ledger_path})", flush=True)
    if args.open:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
