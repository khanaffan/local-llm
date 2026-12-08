"""Model-menu selections and runtime context propagation, without loading real weights."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent


class LlmMenuTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for name in ("llm.sh", "profile.sh", "manifest.json"):
            shutil.copy2(ROOT / name, self.root / name)
        for name in ("profiles", "bin"):
            shutil.copytree(ROOT / name, self.root / name,
                            ignore=shutil.ignore_patterns("*.local.env"))
        manifest = json.loads((self.root / "manifest.json").read_text())
        for entry in manifest.values():
            if entry.get("dir"):
                directory = self.root / "models" / entry["dir"]
                directory.mkdir(parents=True, exist_ok=True)
                (directory / ".verified").touch()
            else:
                for item in entry["files"]:
                    path = self.root / "models" / Path(item["file"]).name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.touch()
        runtime = self.root / "tools/jang/bin/vmlx"
        runtime.parent.mkdir(parents=True)
        runtime.touch(mode=0o755)
        (self.root / "run").mkdir()
        (self.root / "run/api-key").write_text("test-key\n")
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith("LOCAL_LLM_")}

    def shell(self, script, inputs=""):
        return subprocess.run(
            ["bash", "-c", '. "$0" status\n' + script, str(self.root / "llm.sh")],
            input=inputs, capture_output=True, text=True, timeout=15, env=self.env)

    def menu(self, inputs):
        return self.shell("""
cmd_switch() {
  load_profile "$@"
  printf 'selected: %s %s %s\\n' "$1" "$CTX" "$EFFORT_USED"
  printf 'args: %s\\n' "$EXTRA_ARGS"
}
cmd_menu
""", inputs)

    def test_sizes_and_cancel_with_no_arguments(self):
        result = subprocess.run(
            ["bash", self.root / "llm.sh"], input="0\n", text=True,
            capture_output=True, timeout=15, env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("82.0 GB", result.stdout)
        self.assertIn("70.5 GB", result.stdout)
        self.assertIn("cancelled", result.stdout)
        self.assertFalse((self.root / "run/server.pid").exists())

    def test_context_and_effort_are_applied_for_each_backend(self):
        for inputs, expected, argument in (
            ("1\n3\n3\n", "fast 65536 high", "--reasoning-effort high"),
            ("4\n2\n3\n", "coder 32768 xhigh", "--reasoning-effort xhigh"),
            ("8\n2\n1\n", "jang-coder 32768 low", '"reasoning_effort":"low"'),
            ("9\n2\n1\n", "qwen4 32768 low", "--reasoning-effort low"),
        ):
            with self.subTest(expected=expected):
                result = self.menu(inputs)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("selected: " + expected, result.stdout)
                self.assertIn(argument, result.stdout)

    def test_defaults_custom_context_and_models_without_effort(self):
        for inputs, expected in (
            ("1\n\n\n", "fast 131072 profile default"),
            ("1\n0\n48000\n1\n", "fast 48000 low"),
            ("6\n\n", "long 262144 profile default"),
        ):
            with self.subTest(expected=expected):
                result = self.menu(inputs)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("selected: " + expected, result.stdout)

    def test_invalid_inputs_cannot_reach_switch(self):
        for inputs in ("12\n", "abc\n", "1\n0\n999999\n",
                       "1\n0\n18446744073709568000\n", "1\n9\n", "1\n1\n9\n"):
            with self.subTest(inputs=inputs):
                result = self.menu(inputs)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("error:", result.stderr)
                self.assertNotIn("selected:", result.stdout)

    def test_cli_rejects_context_and_effort_before_stopping(self):
        for args in ("fast 262144", "long 65536 high", "fast 65536 xhigh", "qwen4 65536 medium"):
            with self.subTest(args=args):
                result = self.shell(
                    'cmd_stop() { echo STOPPED; }\ncmd_switch ' + args)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("STOPPED", result.stdout)

    def test_profile_local_effort_can_be_overridden(self):
        (self.root / "profiles/fast.local.env").write_text(
            'EXTRA_ARGS="--temp 1 --reasoning-effort low"\n')
        result = self.shell(
            'load_profile fast 65536 high\nprintf "%s\\n" "$EXTRA_ARGS"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--reasoning-effort high", result.stdout)
        self.assertNotIn("--reasoning-effort low", result.stdout)

    def test_wrappers_use_selected_context(self):
        (self.root / "run/server.context").write_text("32768\n")
        result = self.shell("""
export LOCAL_LLM_PRESTARTED=1
curl() { printf '%s\\n' '{"data":[{"id":"local-fast"}]}'; }
. "$ROOT/bin/_common.sh" fast
printf 'limits: %s %s\\n' "$CTX" "$MAX_PROMPT"
""")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("limits: 32768 24576", result.stdout)

    def test_wrappers_allow_max_out_override_and_validate(self):
        (self.root / "run/server.context").write_text("131072\n")
        result = self.shell("""
export LOCAL_LLM_PRESTARTED=1
export LOCAL_LLM_MAX_OUT=32768
curl() { printf '%s\\n' '{"data":[{"id":"local-fast"}]}'; }
. "$ROOT/bin/_common.sh" fast
printf 'limits: %s %s %s\\n' "$CTX" "$MAX_OUT" "$MAX_PROMPT"
""")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("limits: 131072 32768 98304", result.stdout)

        bad = self.shell("""
export LOCAL_LLM_PRESTARTED=1
export LOCAL_LLM_MAX_OUT=131072
curl() { printf '%s\\n' '{"data":[{"id":"local-fast"}]}'; }
. "$ROOT/bin/_common.sh" fast
""")
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("MAX_OUT", bad.stderr)

    def test_start_passes_settings_to_servers_and_records_them(self):
        for profile, effort, context_flag, effort_flag in (
            ("fast", "high", "-c\n32768", "--reasoning-effort\nhigh"),
            ("jang-coder", "low", "--max-prompt-tokens\n24576",
             '{"reasoning_effort":"low"}'),
        ):
            with self.subTest(profile=profile):
                result = self.shell("""
owned_pid() { return 1; }
python3() {
  if [ "${1:-}" = - ] && [ "${2:-}" = "$HOST" ]; then
    cat >/dev/null
  else
    command python3 "$@"
  fi
}
nohup() {
  printf '%s\\n' "$@" >"$ROOT/run/args"
  command sleep 2
}
health() { printf '"%s"\\n' "$ALIAS"; }
cmd_start """ + profile + " 32768 " + effort + """
wait "$(cat "$PIDFILE")"
""")
                self.assertEqual(result.returncode, 0, result.stderr)
                arguments = (self.root / "run/args").read_text()
                self.assertIn(context_flag, arguments)
                self.assertIn(effort_flag, arguments)
                self.assertEqual((self.root / "run/server.context").read_text(), "32768\n")
                self.assertEqual((self.root / "run/server.effort").read_text(), effort + "\n")


if __name__ == "__main__":
    unittest.main()
