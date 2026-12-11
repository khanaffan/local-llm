#!/usr/bin/env python3
"""Local web UI server for NVIDIA Cosmos-Reason2-8B (cosmos2 profile).

Serves the static web app in ui/ and proxies OpenAI-compatible API calls to the
local llama-server or router (default http://127.0.0.1:8080), injecting the
local run/api-key when present and streaming SSE responses without buffering.
"""
from __future__ import annotations

import argparse
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any
from urllib.parse import urlparse
import webbrowser

ROOT = Path(__file__).resolve().parent
UI_DIR = ROOT / "ui"
KEYFILE = ROOT / "run" / "api-key"
COSMOS_ALIAS = "local-cosmos2"
COSMOS_PROFILE = "cosmos2"

ALLOWED_STATIC_EXTS = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
}

MAX_UPLOAD_BYTES = 128 * 1024 * 1024  # 128 MiB for multi-frame vision requests


def load_api_key(keyfile: Path = KEYFILE) -> str:
    try:
        if keyfile.is_file():
            return keyfile.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


def parse_upstream(url: str) -> tuple[str, str, int]:
    parsed = urlparse(url)
    scheme = parsed.scheme or "http"
    if scheme not in ("http", "https"):
        raise ValueError(f"unsupported upstream scheme: {scheme!r}")
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if scheme == "https" else 80)
    return scheme, host, port


def make_connection(scheme: str, host: str, port: int, timeout: float) -> http.client.HTTPConnection:
    if scheme == "https":
        return http.client.HTTPSConnection(host, port, timeout=timeout)
    return http.client.HTTPConnection(host, port, timeout=timeout)


class CosmosUIServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        upstream_url: str,
        ui_dir: Path = UI_DIR,
        keyfile: Path = KEYFILE,
        root_dir: Path = ROOT,
    ):
        self.upstream_url = upstream_url
        self.upstream_scheme, self.upstream_host, self.upstream_port = parse_upstream(upstream_url)
        self.ui_dir = ui_dir.resolve()
        self.keyfile = keyfile
        self.root_dir = root_dir.resolve()
        self.switch_lock = threading.Lock()
        super().__init__(server_address, CosmosUIHandler)

    def api_key(self) -> str:
        return load_api_key(self.keyfile)


class CosmosUIHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: CosmosUIServer

    def log_message(self, format: str, *args: Any) -> None:
        sys.stderr.write(f"[cosmos-ui] {self.address_string()} - {format % args}\n")

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, status: int, message: str) -> None:
        self._send_json(status, {"error": {"message": message}})

    def _upstream_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers: dict[str, str] = {}
        key = self.server.api_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        if extra:
            headers.update(extra)
        return headers

    def _query_upstream_models(self) -> tuple[int, dict[str, Any] | None, str | None]:
        conn = make_connection(
            self.server.upstream_scheme,
            self.server.upstream_host,
            self.server.upstream_port,
            timeout=3.0,
        )
        try:
            conn.request("GET", "/v1/models", headers=self._upstream_headers())
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status != 200:
                return resp.status, None, raw.decode("utf-8", errors="replace")[:300]
            return 200, json.loads(raw.decode("utf-8")), None
        except OSError as exc:
            return 0, None, str(exc)
        except json.JSONDecodeError as exc:
            return 502, None, f"invalid JSON from upstream: {exc}"
        finally:
            conn.close()

    def _handle_status(self) -> None:
        status_code, data, err = self._query_upstream_models()
        if status_code != 200 or data is None:
            self._send_json(200, {
                "upstream": self.server.upstream_url,
                "reachable": False,
                "cosmos_ready": False,
                "active_models": [],
                "context_length": None,
                "error": err or f"upstream HTTP {status_code}",
            })
            return

        entries = data.get("data") or []
        active_models = [m.get("id", "") for m in entries if isinstance(m, dict) and m.get("id")]
        cosmos_entry = next(
            (
                m for m in entries
                if isinstance(m, dict)
                and (
                    m.get("id") == COSMOS_ALIAS
                    or COSMOS_ALIAS in (m.get("aliases") or [])
                    or "cosmos" in str(m.get("id", "")).lower()
                )
            ),
            None,
        )
        ctx = None
        if cosmos_entry:
            meta = cosmos_entry.get("meta") or {}
            ctx = meta.get("n_ctx") or cosmos_entry.get("context_length")

        self._send_json(200, {
            "upstream": self.server.upstream_url,
            "reachable": True,
            "cosmos_ready": cosmos_entry is not None,
            "cosmos_model_id": cosmos_entry.get("id") if cosmos_entry else COSMOS_ALIAS,
            "active_models": active_models,
            "context_length": ctx,
            "error": None,
        })

    def _handle_switch_cosmos(self) -> None:
        llm_sh = self.server.root_dir / "llm.sh"
        if not llm_sh.is_file():
            self._send_error_json(500, "llm.sh not found in repository root")
            return
        if not self.server.switch_lock.acquire(blocking=False):
            self._send_error_json(409, "a model switch is already in progress")
            return
        try:
            proc = subprocess.run(
                [str(llm_sh), "switch", COSMOS_PROFILE],
                cwd=str(self.server.root_dir),
                capture_output=True,
                text=True,
                timeout=180,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "switch failed").strip()
                self._send_error_json(502, detail)
                return
            self._send_json(200, {"status": "ready", "output": proc.stdout.strip()})
        except subprocess.TimeoutExpired:
            self._send_error_json(504, "timed out switching to cosmos2")
        except OSError as exc:
            self._send_error_json(500, str(exc))
        finally:
            self.server.switch_lock.release()

    def _proxy_get(self, upstream_path: str) -> None:
        conn = make_connection(
            self.server.upstream_scheme,
            self.server.upstream_host,
            self.server.upstream_port,
            timeout=10.0,
        )
        try:
            conn.request("GET", upstream_path, headers=self._upstream_headers())
            resp = conn.getresponse()
            body = resp.read()
            self.send_response(resp.status)
            self.send_header("Content-Type", resp.getheader("Content-Type", "application/json"))
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except OSError as exc:
            self._send_error_json(502, f"cannot reach upstream {self.server.upstream_url}: {exc}")
        finally:
            conn.close()

    def _proxy_chat_completions(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_error_json(400, "invalid Content-Length")
            return
        if length <= 0:
            self._send_error_json(400, "empty request body")
            return
        if length > MAX_UPLOAD_BYTES:
            self._send_error_json(413, f"request body exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB limit")
            return

        body = self.rfile.read(length)
        conn = make_connection(
            self.server.upstream_scheme,
            self.server.upstream_host,
            self.server.upstream_port,
            timeout=600.0,
        )
        try:
            headers = self._upstream_headers({
                "Content-Type": self.headers.get("Content-Type", "application/json"),
                "Content-Length": str(len(body)),
            })
            conn.request("POST", "/v1/chat/completions", body=body, headers=headers)
            resp = conn.getresponse()
            content_type = resp.getheader("Content-Type", "application/json")
            is_sse = "text/event-stream" in content_type.lower()

            if is_sse and resp.status == 200:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    try:
                        self.wfile.write(line)
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        break
                return

            resp_body = resp.read()
            self.send_response(resp.status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(resp_body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(resp_body)
        except OSError as exc:
            self._send_error_json(502, f"upstream request failed: {exc}")
        finally:
            conn.close()

    def _serve_static(self, req_path: str) -> None:
        rel = "index.html" if req_path in ("", "/") else req_path.lstrip("/")
        target = (self.server.ui_dir / rel).resolve()
        try:
            target.relative_to(self.server.ui_dir)
        except ValueError:
            self._send_error_json(403, "forbidden")
            return
        if not target.is_file():
            self._send_error_json(404, "not found")
            return
        ext = target.suffix.lower()
        content_type = ALLOWED_STATIC_EXTS.get(ext) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/status":
            self._handle_status()
            return
        if path == "/api/v1/models":
            self._proxy_get("/v1/models")
            return
        self._serve_static(path)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/v1/chat/completions":
            self._proxy_chat_completions()
            return
        if path == "/api/switch-cosmos":
            self._handle_switch_cosmos()
            return
        self._send_error_json(404, "not found")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local web UI for NVIDIA Cosmos-Reason2-8B")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8090, help="Bind port (default: 8090)")
    parser.add_argument(
        "--upstream",
        default="http://127.0.0.1:8080",
        help="Upstream local-llm server or router URL (default: http://127.0.0.1:8080)",
    )
    parser.add_argument("--open", action="store_true", help="Open the UI in the default browser")
    args = parser.parse_args(argv)

    server = CosmosUIServer((args.host, args.port), upstream_url=args.upstream)
    url = f"http://{args.host}:{args.port}"
    print(f"Cosmos UI listening at {url} (upstream: {args.upstream})", flush=True)
    if args.open:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Cosmos UI.", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
