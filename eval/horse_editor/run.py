#!/usr/bin/env python3
"""Run the 3D Horse Editor Three.js benchmark across one or more local LLM profiles.

For each model profile, this script:
  1. Switches the resident local server via the agent wrapper (`bin/<agent>-local <profile>`).
  2. Submits `eval/horse_editor/prompt.txt` to the chosen coding agent in an isolated
     output directory `eval/horse_editor/outputs/<profile>/app/` and waits for completion.
  3. Runs `npm install && npm run build` (if needed) to verify the generated project builds.
  4. Captures a headless-Chrome WebGL screenshot of the default UI to
     `eval/horse_editor/outputs/<profile>/snapshot.png` + `snapshot.json`.
  5. Writes `result.json` per profile and updates `eval/horse_editor/SUMMARY.md`.

Examples:
  python3 eval/horse_editor/run.py cand-flint-40b coder medium
  python3 eval/horse_editor/run.py --agent claude --max-out 32768 cand-flint-40b
  python3 eval/horse_editor/run.py --capture-only cand-flint-40b
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
PROMPT_FILE = HERE / "prompt.txt"
CAPTURE_SCRIPT = HERE / "capture_snapshot.mjs"
OUTPUTS_DIR = HERE / "outputs"
SUMMARY_FILE = HERE / "SUMMARY.md"

DEFAULT_PROFILES = ["medium", "coder", "cand-flint-40b", "cand-nemo35-bolt"]


def agent_command(agent: str, profile: str, prompt: str) -> list[str]:
    if agent == "claude":
        return [str(ROOT / "bin/claude-local"), profile, "-p", prompt, "--dangerously-skip-permissions"]
    if agent == "opencode":
        return [str(ROOT / "bin/opencode-local"), profile, "run", prompt]
    if agent == "copilot":
        return [str(ROOT / "bin/copilot-local"), profile, "-p", prompt, "--allow-all-tools", "--no-ask-user"]
    if agent == "codex":
        return [str(ROOT / "bin/codex-local"), profile, "exec", "--skip-git-repo-check", "-s", "workspace-write", prompt]
    if agent == "qwen":
        return [str(ROOT / "bin/qwen-local"), profile, "--yolo", prompt]
    raise ValueError(f"unsupported agent: {agent}")


def run_cmd(cmd: list[str], cwd: Path, env: dict[str, str], log_path: Path, timeout: int) -> tuple[int, float, bool]:
    t0 = time.monotonic()
    timed_out = False
    with log_path.open("w", encoding="utf-8") as log_f:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdout=log_f,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, 15)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, 9)
                except ProcessLookupError:
                    pass
                proc.wait()
            rc = 124
    return rc, round(time.monotonic() - t0, 2), timed_out


def build_project(app_dir: Path, build_log: Path) -> tuple[bool, int]:
    pkg = app_dir / "package.json"
    if not pkg.exists():
        build_log.write_text("No package.json generated.\n", encoding="utf-8")
        return (app_dir / "index.html").exists(), 0 if (app_dir / "index.html").exists() else 1

    env = os.environ.copy()
    with build_log.open("w", encoding="utf-8") as lf:
        if not (app_dir / "node_modules").exists():
            lf.write("=== npm install ===\n")
            lf.flush()
            r1 = subprocess.run(["npm", "install", "--no-audit", "--no-fund"], cwd=str(app_dir), env=env, stdout=lf, stderr=subprocess.STDOUT)
            if r1.returncode != 0:
                return False, r1.returncode
        try:
            scripts = json.loads(pkg.read_text(encoding="utf-8")).get("scripts", {})
        except Exception:
            scripts = {}
        if "build" in scripts:
            lf.write("\n=== npm run build ===\n")
            lf.flush()
            r2 = subprocess.run(["npm", "run", "build"], cwd=str(app_dir), env=env, stdout=lf, stderr=subprocess.STDOUT)
            return r2.returncode == 0, r2.returncode
    return True, 0


def capture_ui(app_dir: Path, out_png: Path, out_json: Path, wait_ms: int) -> dict:
    proc = subprocess.run(
        ["node", str(CAPTURE_SCRIPT), str(app_dir), str(out_png), str(out_json), "--wait-ms", str(wait_ms)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=90,
    )
    if out_json.exists():
        try:
            return json.loads(out_json.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {
        "ok": False,
        "error": (proc.stderr or proc.stdout or f"capture exited {proc.returncode}").strip()[-1000:],
    }


def write_summary(outputs_dir: Path, summary_file: Path) -> None:
    rows = []
    if outputs_dir.exists():
        for d in sorted(outputs_dir.iterdir()):
            res_file = d / "result.json"
            if not res_file.is_file():
                continue
            r = json.loads(res_file.read_text(encoding="utf-8"))
            snap = r.get("snapshot") or {}
            ui = snap.get("ui") or {}
            shot_rel = f"outputs/{d.name}/snapshot.png" if (d / "snapshot.png").exists() else "-"
            shot_md = f"[snapshot.png]({shot_rel})" if shot_rel != "-" else "-"
            rows.append(
                f"| `{r['profile']}` | {r.get('agent', '-')} | {r.get('agent_exit')} "
                f"{'(timeout)' if r.get('agent_timeout') else ''} | {r.get('agent_seconds', '-')}s | "
                f"{'PASS' if r.get('build_ok') else 'FAIL'} | "
                f"{'PASS' if snap.get('ok') else 'FAIL'} "
                f"(canvas={ui.get('canvasCount', 0)}, controls={ui.get('controlCount', 0)}, "
                f"errs={len(snap.get('pageErrors', [])) + len(snap.get('consoleErrors', []))}) | {shot_md} |"
            )

    lines = [
        "# 3D Horse Editor (Three.js) — Model Comparison",
        "",
        f"Updated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
        "",
        "| Profile | Agent | Exit | Time | Build | Default UI Snapshot | Preview |",
        "|---|---|---|---:|---|---|---|",
        *rows,
        "",
    ]
    summary_file.write_text("\n".join(lines), encoding="utf-8")


def run_profile(
    profile: str,
    agent: str,
    prompt: str,
    timeout: int,
    max_out: int,
    wait_ms: int,
    capture_only: bool,
    clean: bool,
) -> dict:
    out_dir = OUTPUTS_DIR / profile
    app_dir = out_dir / "app"
    out_dir.mkdir(parents=True, exist_ok=True)

    result_path = out_dir / "result.json"
    existing = json.loads(result_path.read_text(encoding="utf-8")) if result_path.exists() else {}

    if not capture_only:
        if clean and app_dir.exists():
            shutil.rmtree(app_dir)
        app_dir.mkdir(parents=True, exist_ok=True)
        print(f"[{profile}] switching server and running {agent} (timeout={timeout}s, max_out={max_out})...", flush=True)
        env = os.environ.copy()
        env["LOCAL_LLM_MAX_OUT"] = str(max_out)
        env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(max_out)
        cmd = agent_command(agent, profile, prompt)
        rc, secs, timed_out = run_cmd(cmd, app_dir, env, out_dir / "agent.log", timeout)
        print(f"[{profile}] agent finished: exit={rc} timed_out={timed_out} ({secs}s)", flush=True)
    else:
        rc = existing.get("agent_exit", 0)
        secs = existing.get("agent_seconds", 0.0)
        timed_out = existing.get("agent_timeout", False)
        if not app_dir.exists():
            raise SystemExit(f"error: {app_dir} does not exist for --capture-only")

    print(f"[{profile}] verifying build...", flush=True)
    build_ok, build_rc = build_project(app_dir, out_dir / "build.log")
    print(f"[{profile}] build={'PASS' if build_ok else 'FAIL'} (exit={build_rc})", flush=True)

    print(f"[{profile}] capturing default UI snapshot...", flush=True)
    snap = capture_ui(app_dir, out_dir / "snapshot.png", out_dir / "snapshot.json", wait_ms) if build_ok else {
        "ok": False,
        "error": "Skipped snapshot because build failed",
    }
    print(f"[{profile}] snapshot={'PASS' if snap.get('ok') else 'FAIL'}", flush=True)

    record = {
        "profile": profile,
        "agent": agent,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "agent_exit": rc,
        "agent_timeout": timed_out,
        "agent_seconds": secs,
        "max_out": max_out,
        "build_ok": build_ok,
        "build_exit": build_rc,
        "snapshot": snap,
    }
    result_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    write_summary(OUTPUTS_DIR, SUMMARY_FILE)
    return record


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("profiles", nargs="*", help=f"Model profiles to test (default: {', '.join(DEFAULT_PROFILES)})")
    p.add_argument("--agent", default="claude", choices=["claude", "opencode", "copilot", "codex", "qwen"],
                   help="Coding agent wrapper to run (default: claude)")
    p.add_argument("--timeout", type=int, default=900, help="Seconds per model before terminating agent (default: 900)")
    p.add_argument("--max-out", type=int, default=32768, help="Output token budget passed via LOCAL_LLM_MAX_OUT (default: 32768)")
    p.add_argument("--wait-ms", type=int, default=2500, help="Milliseconds after page load before capturing UI screenshot (default: 2500)")
    p.add_argument("--capture-only", action="store_true", help="Skip agent run; only rebuild and re-capture UI snapshot")
    p.add_argument("--clean", action="store_true", help="Wipe existing outputs/<profile>/app before running agent")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    profiles = args.profiles or DEFAULT_PROFILES
    prompt = PROMPT_FILE.read_text(encoding="utf-8").strip()

    for prof in profiles:
        run_profile(
            profile=prof,
            agent=args.agent,
            prompt=prompt,
            timeout=args.timeout,
            max_out=args.max_out,
            wait_ms=args.wait_ms,
            capture_only=args.capture_only,
            clean=args.clean,
        )
    print(f"Summary written to {SUMMARY_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
