"""Tests for cosmos_ui.py web UI server and OpenAI streaming proxy."""
from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest

import cosmos_ui

ROOT = Path(__file__).resolve().parent


class MockUpstreamHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        self.server.last_auth = self.headers.get("Authorization")
        if self.path == "/v1/models":
            body = json.dumps(self.server.models_payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        self.server.last_auth = self.headers.get("Authorization")
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        req = json.loads(raw.decode("utf-8"))
        if req.get("fail_status"):
            err = json.dumps({"error": {"message": "upstream boom"}}).encode("utf-8")
            self.send_response(req["fail_status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err)))
            self.end_headers()
            self.wfile.write(err)
            return
        if req.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            chunks = [
                {"choices": [{"delta": {"content": "<think>checking</think>"}}]},
                {"choices": [{"delta": {"content": "Hello from Cosmos"}}]},
            ]
            for c in chunks:
                self.wfile.write(f"data: {json.dumps(c)}\n\n".encode("utf-8"))
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return
        body = json.dumps({"choices": [{"message": {"content": "non-stream"}}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class CosmosUITest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.keyfile = Path(self.tmpdir.name) / "api-key"
        self.keyfile.write_text("test-secret-key\n", encoding="utf-8")

        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstreamHandler)
        self.upstream.last_auth = None
        self.upstream.models_payload = {
            "data": [{"id": "local-cosmos2", "meta": {"n_ctx": 65536}}]
        }
        self.upstream_port = self.upstream.server_address[1]
        self.upstream_thread = threading.Thread(target=self.upstream.serve_forever, daemon=True)
        self.upstream_thread.start()

        self.ui_server = cosmos_ui.CosmosUIServer(
            ("127.0.0.1", 0),
            upstream_url=f"http://127.0.0.1:{self.upstream_port}",
            ui_dir=ROOT / "ui",
            keyfile=self.keyfile,
            root_dir=ROOT,
        )
        self.ui_port = self.ui_server.server_address[1]
        self.ui_thread = threading.Thread(target=self.ui_server.serve_forever, daemon=True)
        self.ui_thread.start()

    def tearDown(self):
        self.ui_server.shutdown()
        self.ui_server.server_close()
        self.upstream.shutdown()
        self.upstream.server_close()
        self.tmpdir.cleanup()

    def _request(self, method: str, path: str, body: bytes | None = None) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.ui_port, timeout=5)
        try:
            headers = {"Content-Type": "application/json"} if body is not None else {}
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()

    def test_static_serving_and_traversal_blocked(self):
        status, headers, data = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        self.assertIn(b"Cosmos-Reason2 Studio", data)

        status, _, _ = self._request("GET", "/../router.py")
        self.assertEqual(status, 403)

    def test_status_reports_cosmos_and_other_model(self):
        status, _, data = self._request("GET", "/api/status")
        self.assertEqual(status, 200)
        payload = json.loads(data)
        self.assertTrue(payload["reachable"])
        self.assertTrue(payload["cosmos_ready"])
        self.assertEqual(payload["context_length"], 65536)
        self.assertEqual(self.upstream.last_auth, "Bearer test-secret-key")

        self.upstream.models_payload = {"data": [{"id": "local-fast"}]}
        status, _, data = self._request("GET", "/api/status")
        payload = json.loads(data)
        self.assertTrue(payload["reachable"])
        self.assertFalse(payload["cosmos_ready"])
        self.assertEqual(payload["active_models"], ["local-fast"])

    def test_streaming_chat_proxy_and_error_propagation(self):
        req = json.dumps({"model": "local-cosmos2", "stream": True, "messages": []}).encode("utf-8")
        status, headers, data = self._request("POST", "/api/v1/chat/completions", body=req)
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", headers.get("Content-Type", ""))
        self.assertIn(b"Hello from Cosmos", data)
        self.assertIn(b"data: [DONE]", data)
        self.assertEqual(self.upstream.last_auth, "Bearer test-secret-key")

        fail_req = json.dumps({"fail_status": 400}).encode("utf-8")
        status, _, data = self._request("POST", "/api/v1/chat/completions", body=fail_req)
        self.assertEqual(status, 400)
        self.assertIn(b"upstream boom", data)

    def test_unreachable_upstream_reported_honestly(self):
        self.upstream.shutdown()
        self.upstream.server_close()
        status, _, data = self._request("GET", "/api/status")
        self.assertEqual(status, 200)
        payload = json.loads(data)
        self.assertFalse(payload["reachable"])
        self.assertFalse(payload["cosmos_ready"])
        self.assertTrue(payload["error"])


if __name__ == "__main__":
    unittest.main()
