import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run as horse_run


class HorseEditorTest(unittest.TestCase):
    def test_agent_command_builds_expected_wrapper(self):
        cmd = horse_run.agent_command("claude", "cand-flint-40b", "hello")
        self.assertTrue(cmd[0].endswith("bin/claude-local"))
        self.assertEqual(cmd[1:4], ["cand-flint-40b", "-p", "hello"])

    def test_write_summary_formats_markdown_table(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "outputs"
            model_dir = out_dir / "cand-flint-40b"
            model_dir.mkdir(parents=True)
            (model_dir / "snapshot.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (model_dir / "result.json").write_text(json.dumps({
                "profile": "cand-flint-40b",
                "agent": "claude",
                "agent_exit": 0,
                "agent_timeout": False,
                "agent_seconds": 120.5,
                "build_ok": True,
                "snapshot": {
                    "ok": True,
                    "ui": {"canvasCount": 1, "controlCount": 14},
                    "consoleErrors": [],
                    "pageErrors": [],
                },
            }), encoding="utf-8")
            summary = Path(td) / "SUMMARY.md"
            horse_run.write_summary(out_dir, summary)
            text = summary.read_text(encoding="utf-8")
            self.assertIn("`cand-flint-40b`", text)
            self.assertIn("outputs/cand-flint-40b/snapshot.png", text)
            self.assertIn("canvas=1, controls=14, errs=0", text)

    def test_capture_snapshot_renders_canvas_and_png(self):
        with tempfile.TemporaryDirectory() as td:
            app_dir = Path(td) / "app"
            app_dir.mkdir()
            (app_dir / "index.html").write_text("""<!doctype html>
<html><body>
  <canvas id="c" width="400" height="300"></canvas>
  <button id="b">Walk</button>
  <script>
    const ctx = document.getElementById('c').getContext('2d');
    ctx.fillStyle = '#4a7c59';
    ctx.fillRect(0, 0, 400, 300);
  </script>
</body></html>
""", encoding="utf-8")
            out_png = Path(td) / "snapshot.png"
            out_json = Path(td) / "snapshot.json"
            proc = subprocess.run(
                ["node", str(horse_run.CAPTURE_SCRIPT), str(app_dir), str(out_png), str(out_json), "--wait-ms", "300"],
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(out_png.exists() and out_png.stat().st_size > 100)
            diag = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertTrue(diag["ok"], diag)
            self.assertEqual(diag["ui"]["canvasCount"], 1)
            self.assertEqual(diag["ui"]["controlCount"], 1)
            self.assertEqual(diag["pageErrors"], [])


if __name__ == "__main__":
    unittest.main()
