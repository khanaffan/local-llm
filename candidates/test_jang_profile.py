"""Production jang-coder support: model-directory downloads, launcher checks, agent gating."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent


def scratch_root(directory):
    root = Path(directory)
    for name in ("download.sh", "llm.sh", "profile.sh"):
        shutil.copy2(ROOT / name, root / name)
    shutil.copytree(ROOT / "profiles", root / "profiles",
                    ignore=shutil.ignore_patterns("*.local.env"))
    shutil.copytree(ROOT / "bin", root / "bin")
    (root / "run").mkdir()
    (root / "run/api-key").write_text("test-key\n")
    return root


class JangProfileTests(unittest.TestCase):
    def test_download_keeps_directory_layout_and_marks_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = scratch_root(tmp)
            payload = b"weights"
            sha = hashlib.sha256(payload).hexdigest()
            nested = root / "models/model-dir/sub/w.bin"
            nested.parent.mkdir(parents=True)
            nested.write_bytes(payload)  # already complete, so no network access is needed
            (root / "manifest.json").write_text(json.dumps({"jang-coder": {
                "repo": "o/r", "revision": "abc", "dir": "model-dir",
                "files": [{"file": "sub/w.bin", "bytes": len(payload), "sha256": sha}]}}))
            result = subprocess.run(["bash", root / "download.sh", "jang-coder"],
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / "models/model-dir/sub/.w.bin.sha256").read_text().strip(), sha)
            self.assertEqual((root / "models/model-dir/.verified").read_text().strip(), "abc")

    def test_download_rejects_paths_outside_the_model_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = scratch_root(tmp)
            (root / "manifest.json").write_text(json.dumps({"jang-coder": {
                "repo": "o/r", "revision": "abc", "dir": "model-dir",
                "files": [{"file": "../escape", "bytes": 1, "sha256": "0" * 64}]}}))
            result = subprocess.run(["bash", root / "download.sh", "jang-coder"],
                                    capture_output=True, text=True, timeout=60)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("unsafe manifest path", result.stderr)
            self.assertFalse((root / "escape").exists())

    def test_start_requires_verified_model_then_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = scratch_root(tmp)
            # Skip the port probe: the real server may already hold 8080.
            script = (root / "llm.sh").read_text().replace(
                'python3 - "$HOST" "$PORT" <<\'PY\' ||', 'true <<\'PY\' ||')
            (root / "llm.sh").write_text(script)
            run = lambda: subprocess.run(["bash", root / "llm.sh", "start", "jang-coder"],
                                         capture_output=True, text=True, timeout=30)
            self.assertIn("model not downloaded/verified", run().stderr)
            model = root / "models/Qwen3.8-Flash-Next-JANG_2L"
            model.mkdir(parents=True)
            (model / ".verified").write_text("rev\n")
            self.assertIn("vMLX runtime missing", run().stderr)
            self.assertFalse((root / "run/server.pid").exists())

    def test_wrappers_refuse_unsupported_agents_before_loading(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = scratch_root(tmp)
            env = {k: v for k, v in os.environ.items() if not k.startswith("LOCAL_LLM_")}
            env["LOCAL_LLM_PRESTARTED"] = "1"
            for agent in ("claude", "opencode"):
                result = subprocess.run([root / "bin" / (agent + "-local"), "jang-coder"],
                                        capture_output=True, text=True, timeout=30, env=env)
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"{agent}-local is not supported with profile 'jang-coder'", result.stderr)
            # Supported agents pass the gate (then fail only because no test server is running).
            result = subprocess.run([root / "bin/codex-local", "jang-coder"], capture_output=True,
                                    text=True, timeout=30, env={**env, "LOCAL_LLM_RUN_DIR": tmp})
            self.assertNotIn("is not supported", result.stderr)


if __name__ == "__main__":
    unittest.main()
