"""Tests for router.py dynamic model/context/effort switching and HTTP API discovery."""
from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

import router

ROOT = Path(__file__).resolve().parent


class MockBackendHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        if self.path == "/v1/models":
            body = json.dumps({"data": [{"id": self.server.alias}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/slots":
            body = json.dumps([{"id": 0, "is_processing": False}]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        req = json.loads(raw)
        if req.get("drop_mid_stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b'data: {"delta":"partial"}\n\n')
            self.wfile.flush()
            self.connection.close()
            return
        if req.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for token in ("hello", " world"):
                chunk = f'data: {{"model":"{req.get("model")}","delta":"{token}"}}\n\n'.encode()
                self.wfile.write(chunk)
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return
        body = json.dumps({
            "echo_model": req.get("model"),
            "has_num_ctx": "num_ctx" in req,
            "backend_alias": self.server.alias,
            "backend_ctx": self.server.ctx,
            "backend_effort": self.server.effort,
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class FakeProc:
    def __init__(self, pid: int = 99999):
        self.pid = pid
        self.alive = True
        self.returncode = None

    def poll(self):
        return None if self.alive else 0


class FakeBackendManager(router.BackendManager):
    """Spins up an in-process mock HTTP server instead of llama-server/vmlx."""

    def __init__(self, root: Path, api_key: str = "", api_key_file: Path | None = None):
        super().__init__(
            root=root, backend_host="127.0.0.1", backend_port=0,
            api_key=api_key, api_key_file=api_key_file,
        )
        self.starts: list[tuple[str, int, str]] = []
        self.last_cmd: list[str] = []
        self.last_env: dict[str, str] = {}
        self.mock_server: ThreadingHTTPServer | None = None
        self.mock_thread: threading.Thread | None = None

    def _start_backend(self, profile: router.Profile, ctx: int, effort: str) -> router.LoadedBackend:
        cmd, env = self.build_command(profile, ctx, effort)
        assert cmd
        self.last_cmd = cmd
        self.last_env = env
        srv = ThreadingHTTPServer(("127.0.0.1", 0), MockBackendHandler)
        srv.alias = profile.alias
        srv.ctx = ctx
        srv.effort = effort
        self.backend_port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.mock_server = srv
        self.mock_thread = t
        self.starts.append((profile.name, ctx, effort))
        return router.LoadedBackend(
            profile=profile,
            ctx=ctx,
            effort=effort,
            proc=FakeProc(),
            log_handle=None,
            started_at=0.0,
        )

    def _stop_proc(self, backend: router.LoadedBackend | None) -> None:
        if backend is None:
            return
        backend.proc.alive = False
        if self.mock_server is not None:
            self.mock_server.shutdown()
            self.mock_server.server_close()
            self.mock_server = None


class RouterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        shutil.copytree(ROOT / "profiles", self.root / "profiles",
                        ignore=shutil.ignore_patterns("*.local.env"))
        (self.root / "run").mkdir()
        # Create dummy model files for qwen4, fast, medium, and jang-coder
        for rel in (
            "models/Qwen4-35B-A3B-Q8_0-00001-of-00003.gguf",
            "models/gpt-oss-20b-MXFP4.gguf",
            "models/gemma-4-26B-A4B-it-UD-Q6_K.gguf",
            "models/Qwen3.8-Flash-Next-JANG_2L/.verified",
        ):
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.touch()
        vmlx = self.root / "tools/jang/bin/vmlx"
        vmlx.parent.mkdir(parents=True, exist_ok=True)
        vmlx.touch(mode=0o755)

        self.api_key = "secret-test-key"
        self.keyfile = self.root / "run/api-key"
        self.keyfile.write_text(self.api_key + "\n")
        self.manager = FakeBackendManager(self.root, api_key="", api_key_file=None)
        self.srv = router.RouterHTTPServer(("127.0.0.1", 0), self.manager, api_key="")
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._teardown_server)

    def _teardown_server(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.manager.unload()

    def request(self, method: str, path: str, body=None, headers=None, auth=True):
        hdrs = dict(headers or {})
        if auth and "Authorization" not in hdrs and "x-api-key" not in hdrs:
            hdrs["Authorization"] = f"Bearer {self.api_key}"
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=raw, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()

    def test_auth_disabled_by_default_and_optional_when_enabled(self):
        # Default router has auth disabled
        status, _, data = self.request("GET", "/v1/models", auth=False)
        self.assertEqual(status, 200)
        self.assertIn("data", json.loads(data))
        status, _, _ = self.request("POST", "/v1/switch", {"model": "fast"}, auth=False)
        self.assertEqual(status, 200)
        self.assertNotIn("--api-key-file", self.manager.last_cmd)

        # Separate router instance with auth enabled enforces Bearer / x-api-key and passes --api-key-file
        auth_mgr = FakeBackendManager(self.root, api_key=self.api_key, api_key_file=self.keyfile)
        auth_srv = router.RouterHTTPServer(("127.0.0.1", 0), auth_mgr, api_key=self.api_key)
        t = threading.Thread(target=auth_srv.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", auth_srv.server_address[1], timeout=5)
            conn.request("GET", "/health")
            self.assertEqual(conn.getresponse().status, 200)
            conn.close()

            conn = http.client.HTTPConnection("127.0.0.1", auth_srv.server_address[1], timeout=5)
            conn.request("GET", "/v1/models")
            self.assertEqual(conn.getresponse().status, 401)
            conn.close()

            conn = http.client.HTTPConnection("127.0.0.1", auth_srv.server_address[1], timeout=5)
            conn.request("POST", "/v1/switch", body=b'{"model":"fast"}', headers={
                "Content-Type": "application/json", "x-api-key": self.api_key,
            })
            self.assertEqual(conn.getresponse().status, 200)
            conn.close()
            self.assertIn("--api-key-file", auth_mgr.last_cmd)
        finally:
            auth_srv.shutdown()
            auth_srv.server_close()
            auth_mgr.unload()

    def test_qwen4_mtp_flags_conditional_on_draft_file(self):
        # Without MTP draft file, no --spec-draft-model flag
        status, _, _ = self.request("POST", "/v1/switch", {"model": "qwen4"})
        self.assertEqual(status, 200)
        self.assertNotIn("--spec-draft-model", self.manager.last_cmd)

        # Normalized default effort: qwen4 -> high, so qwen4:high reuses without restart
        status, _, _ = self.request("POST", "/v1/chat/completions", {
            "model": "qwen4:high", "messages": [{"role": "user", "content": "hi"}],
        })
        self.assertEqual(status, 200)
        self.assertEqual(len(self.manager.starts), 1)

        # Model-less GET /slots preserves loaded custom ctx/effort without restarting
        status, _, _ = self.request("POST", "/v1/switch", {"model": "qwen4@32768:low"})
        self.assertEqual(status, 200)
        starts_before = len(self.manager.starts)
        status, _, _ = self.request("GET", "/slots")
        self.assertEqual(status, 200)
        self.assertEqual(len(self.manager.starts), starts_before)

    def test_chunked_request_body_and_invalid_content_length(self):
        # Chunked POST body
        payload = json.dumps({"model": "fast", "messages": [{"role": "user", "content": "chunked"}]}).encode()
        chunked = f"{len(payload):x}\r\n".encode() + payload + b"\r\n0\r\n\r\n"
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", "/v1/chat/completions", body=chunked, headers={
            "Content-Type": "application/json",
            "Transfer-Encoding": "chunked",
        })
        resp = conn.getresponse()
        data = json.loads(resp.read())
        conn.close()
        self.assertEqual(resp.status, 200)
        self.assertEqual(data["echo_model"], "local-fast")

        # Invalid Content-Length returns 400 JSON
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", "/v1/chat/completions", headers={
            "Content-Type": "application/json",
            "Content-Length": "abc",
        })
        resp = conn.getresponse()
        body = json.loads(resp.read())
        conn.close()
        self.assertEqual(resp.status, 400)
        self.assertIn("Content-Length", body["error"]["message"])

    def test_mid_stream_drop_does_not_corrupt_with_502(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", "/v1/chat/completions", body=json.dumps({
            "model": "fast", "drop_mid_stream": True, "messages": [],
        }).encode(), headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        self.assertEqual(resp.status, 200)
        self.assertIn(b"partial", raw)
        self.assertNotIn(b"HTTP/1.1 502", raw)

    def test_models_discovery_metadata(self):
        status, _, data = self.request("GET", "/v1/models")
        self.assertEqual(status, 200)
        models = {m["profile"]: m for m in json.loads(data)["data"]}
        self.assertIn("qwen4", models)
        self.assertIn("fast", models)
        self.assertIn("medium", models)
        self.assertNotIn("coder", models)  # not downloaded in temp root

        q4 = models["qwen4"]
        self.assertEqual(q4["id"], "qwen4/qwen4-35b-a3b")
        self.assertEqual(q4["alias"], "local-qwen4")
        self.assertEqual(q4["base_model"], "qwen4-35b-a3b")
        self.assertEqual(q4["display_name"], "qwen4-35b-a3b (qwen4)")
        self.assertEqual(q4["min_context_length"], 16384)
        self.assertEqual(q4["default_context_length"], 131072)
        self.assertEqual(q4["max_context_length"], 262144)
        self.assertEqual(q4["context_options"], [16384, 32768, 65536, 131072, 204800, 262144])
        self.assertEqual(q4["effort_options"], ["low", "high", "xhigh"])
        self.assertEqual(q4["default_effort"], "high")
        self.assertFalse(q4["loaded"])

        # Default qwen4 starts at 131072, while 204800 (200k) is accepted on demand
        status, _, data = self.request("POST", "/v1/switch", {"model": "qwen4/qwen4-35b-a3b"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["context"], 131072)
        status, _, data = self.request("POST", "/v1/switch", {"model": "qwen4/qwen4-35b-a3b@204800"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["context"], 204800)

        # Single model detail endpoint works by profile, tier/base-model, or alias
        for lookup in ("qwen4", "qwen4/qwen4-35b-a3b", "qwen4%2Fqwen4-35b-a3b", "local-qwen4"):
            status, _, detail = self.request("GET", f"/v1/models/{lookup}")
            self.assertEqual(status, 200, lookup)
            self.assertEqual(json.loads(detail)["id"], "qwen4/qwen4-35b-a3b")

    def test_dynamic_switch_on_model_ctx_effort_and_reuse(self):
        # 1. Inline model spec switches backend and rewrites model to alias
        status, hdrs, data = self.request("POST", "/v1/chat/completions", {
            "model": "qwen4@65536:low",
            "messages": [{"role": "user", "content": "hi"}],
        })
        self.assertEqual(status, 200)
        body = json.loads(data)
        self.assertEqual(body["echo_model"], "local-qwen4")
        self.assertEqual(body["backend_ctx"], 65536)
        self.assertEqual(body["backend_effort"], "low")
        self.assertEqual(hdrs["X-Local-LLM-Profile"], "qwen4")
        self.assertEqual(hdrs["X-Local-LLM-Context"], "65536")
        self.assertEqual(hdrs["X-Local-LLM-Effort"], "low")
        self.assertEqual(self.manager.starts, [("qwen4", 65536, "low")])

        # 2. Same config via OpenAI body fields reuses running backend without restart
        status, _, data = self.request("POST", "/v1/chat/completions", {
            "model": "local-qwen4",
            "num_ctx": 65536,
            "reasoning_effort": "low",
            "messages": [{"role": "user", "content": "again"}],
        })
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(data)["has_num_ctx"])
        self.assertEqual(len(self.manager.starts), 1)

        # 3. Changing effort triggers switch
        status, _, _ = self.request("POST", "/v1/responses", {
            "model": "qwen4",
            "reasoning": {"effort": "xhigh"},
            "input": "think hard",
        })
        self.assertEqual(status, 200)
        self.assertEqual(self.manager.starts[-1], ("qwen4", 131072, "xhigh"))

        # 4. Switching model via headers works
        status, _, _ = self.request("POST", "/v1/chat/completions", {
            "model": "fast",
            "messages": [{"role": "user", "content": "quick"}],
        }, headers={"X-Local-LLM-Context": "32768", "X-Local-LLM-Effort": "medium"})
        self.assertEqual(status, 200)
        self.assertEqual(self.manager.starts[-1], ("fast", 32768, "medium"))

        # 5. Switching to vMLX profile preserves JSON double quotes in --chat-template-kwargs
        status, _, _ = self.request("POST", "/v1/switch", {"model": "jang-coder:xhigh"})
        self.assertEqual(status, 200)
        idx = self.manager.last_cmd.index("--chat-template-kwargs")
        self.assertEqual(json.loads(self.manager.last_cmd[idx + 1]), {"reasoning_effort": "xhigh"})

    def test_sse_streaming_and_control_endpoints(self):
        status, _, data = self.request("POST", "/v1/switch", {
            "model": "qwen4", "context": 32768, "effort": "low",
        })
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["context"], 32768)

        status, hdrs, data = self.request("POST", "/v1/chat/completions", {
            "model": "qwen4@32768:low",
            "stream": True,
            "messages": [{"role": "user", "content": "stream"}],
        })
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", hdrs.get("Content-Type", ""))
        text = data.decode("utf-8")
        self.assertIn('"delta":"hello"', text)
        self.assertIn('"delta":" world"', text)
        self.assertIn("data: [DONE]", text)

        status, _, data = self.request("POST", "/v1/unload")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(data)["was_loaded"])

    def test_validation_errors(self):
        status, _, data = self.request("POST", "/v1/chat/completions", {
            "model": "qwen4@999999",
            "messages": [],
        })
        self.assertEqual(status, 400)
        self.assertIn("context must be between", json.loads(data)["error"]["message"])

        status, _, data = self.request("POST", "/v1/chat/completions", {
            "model": "qwen4:medium",
            "messages": [],
        })
        self.assertEqual(status, 400)
        self.assertIn("effort for qwen4", json.loads(data)["error"]["message"])

        # Body reasoning_effort on a model without effort support does not fail
        status, _, _ = self.request("POST", "/v1/chat/completions", {
            "model": "medium",
            "reasoning_effort": "low",
            "messages": [],
        })
        self.assertEqual(status, 200)
        self.assertEqual(self.manager.starts[-1], ("medium", 131072, "default"))


if __name__ == "__main__":
    unittest.main()
