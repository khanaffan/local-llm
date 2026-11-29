"""Offline tests for the JANG comparison's stream validation and process monitoring."""
from io import BytesIO, StringIO
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import jang_compare as jang


class ComparisonTests(unittest.TestCase):
    def test_invalid_humaneval_limits_fail_before_preparing_or_loading(self):
        for limit in ("0", "-1", "165"):
            with self.subTest(limit=limit):
                with patch.object(sys, "argv", ["jang_compare.py", "--humaneval-limit", limit]):
                    with patch.object(sys, "stderr", StringIO()):
                        with self.assertRaises(SystemExit) as result:
                            jang.main()
                self.assertEqual(result.exception.code, 2)

    def events(self, *, done=True, usage=True, reasoning=False):
        events = [
            {"choices": [{"delta": {"reasoning_content" if reasoning else "content": "first"}}]},
            {"choices": [{"delta": {"content": "second"}, "finish_reason": "length"}]},
        ]
        if usage:
            events.append({"choices": [], "usage": {"prompt_tokens": 500, "completion_tokens": 8}})
        data = "".join("data: " + json.dumps(event) + "\n\n" for event in events)
        if done:
            data += "data: [DONE]\n\n"
        return BytesIO(data.encode())

    def test_stream_preserves_terminal_usage_after_finish(self):
        client = Mock(alias="local-coder")
        with patch.object(jang.urllib.request, "urlopen", return_value=self.events(reasoning=True)):
            result = jang.stream_sample(client, [{"role": "user", "content": "test"}], 256)
        self.assertEqual(result["usage"]["completion_tokens"], 8)
        self.assertEqual(result["finish"], "length")
        self.assertEqual(result["answer"], "second")
        self.assertGreater(result["end_to_end_tps"], 0)

    def test_incomplete_streams_never_produce_measurements(self):
        for kwargs in ({"done": False}, {"usage": False}):
            with self.subTest(kwargs=kwargs):
                with patch.object(jang.urllib.request, "urlopen", return_value=self.events(**kwargs)):
                    with self.assertRaisesRegex(RuntimeError, "stream missing"):
                        jang.stream_sample(Mock(alias="local-coder"), [], 256)

    def test_stream_error_surfaces(self):
        event = BytesIO(b'data: {"error": {"message": "out of memory"}}\n\n')
        with patch.object(jang.urllib.request, "urlopen", return_value=event):
            with self.assertRaisesRegex(RuntimeError, "out of memory"):
                jang.stream_sample(Mock(alias="local-coder"), [], 256)

    def test_readiness_fails_immediately_if_server_exits(self):
        with self.assertRaisesRegex(RuntimeError, "vmlx exited 1"):
            jang.wait_ready(Mock(poll=Mock(return_value=1), returncode=1), Mock())

    def test_memory_monitor_uses_experimental_pidfile(self):
        sample = {"swap_mib": 0, "pressure": 1, "rss_mib": 500}
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / "jang.pid"
            with patch.object(jang.harness, "sample_memory", return_value=sample) as sampler:
                with jang.harness.MemoryMonitor(Path(tmp) / "memory.json", pidfile):
                    pass
            self.assertTrue(all(call.args == (pidfile,) for call in sampler.call_args_list))
            self.assertTrue(json.loads((Path(tmp) / "memory.json").read_text())["qualified"])

    def test_bind_check_distinguishes_wildcard_from_exact_listener(self):
        for family, host, blocked in ((socket.AF_INET, "127.0.0.1", True),
                                       (socket.AF_INET6, "::", False)):
            with self.subTest(host=host), socket.socket(family, socket.SOCK_STREAM) as listener:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if family == socket.AF_INET6:
                    listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                listener.bind((host, 0))
                listener.listen(1)
                port = listener.getsockname()[1]
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    script = (jang.ROOT / "llm.sh").read_text().replace("PORT=8080", f"PORT={port}")
                    (root / "llm.sh").write_text(script)
                    shutil.copyfile(jang.ROOT / "profile.sh", root / "profile.sh")
                    result = subprocess.run(["bash", root / "llm.sh", "start", "unknown"],
                                            capture_output=True, text=True, timeout=10)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("cannot listen" if blocked else "unknown profile", result.stderr)


if __name__ == "__main__":
    unittest.main()
