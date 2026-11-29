#!/usr/bin/env python3
"""Compare an isolated, pinned JANG coder with llama.cpp; restore the resident profile."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import signal
import statistics
import subprocess
import time
import urllib.error
import urllib.request

import run as harness

ROOT = harness.ROOT
HERE = harness.HERE
REPO = "OsaurusAI/Qwen3.8-Flash-Next-JANG_2L"
REVISION = "c58e138449a3cd1afc3f5511e8a88f75ecb47040"
MODEL = ROOT / "models/Qwen3.8-Flash-Next-JANG_2L"
VENV = ROOT / "tools/jang"
OUT = HERE / "jang-results/qwen38fn-2l"
PIDFILE = ROOT / "run/jang-server.pid"
CONTEXT = 131072
EXCLUDED = {".DS_Store", ".gitattributes"}


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def pin_and_verify(download):
    from huggingface_hub import HfApi, snapshot_download

    info = HfApi().model_info(REPO, revision=REVISION, files_metadata=True)
    if info.sha != REVISION:
        raise RuntimeError("model revision did not resolve to the pinned commit")
    if download:
        snapshot_download(REPO, revision=REVISION, local_dir=MODEL,
                          ignore_patterns=["*.png", *EXCLUDED])
    files = []
    for entry in info.siblings:
        if entry.rfilename in EXCLUDED or entry.rfilename.endswith(".png"):
            continue
        path = MODEL / entry.rfilename
        if not path.is_file() or path.stat().st_size != entry.size:
            raise RuntimeError(f"missing/incomplete model file: {path}; rerun with --download")
        sha = digest(path)
        if entry.lfs and sha != entry.lfs.sha256:
            raise RuntimeError(f"SHA-256 mismatch: {path}")
        files.append({"file": entry.rfilename, "bytes": entry.size, "sha256": sha})
    return {"repo": REPO, "revision": REVISION, "files": files,
            "bytes": sum(entry["bytes"] for entry in files)}


def stream_sample(client, messages, max_tokens):
    body = {"model": client.alias, "messages": messages, "max_tokens": max_tokens,
            "temperature": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0,
            "reasoning_effort": "medium", "stream": True,
            "stream_options": {"include_usage": True}, "cache_prompt": False}
    start = time.monotonic()
    first = last = None
    usage = timings = finish = None
    done = False
    text = ""
    with urllib.request.urlopen(client.request("/v1/chat/completions", body), timeout=900) as response:
        for raw in response:
            line = raw.decode().strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                done = True
                break
            event = json.loads(data)
            if "error" in event:
                raise RuntimeError(f"stream error: {event['error']}")
            usage = event.get("usage") or usage
            timings = event.get("timings") or timings
            for choice in event.get("choices", []):
                delta = choice.get("delta", {})
                content = delta.get("content") or ""
                reasoning = delta.get("reasoning_content") or delta.get("reasoning") or ""
                if content or reasoning:
                    now = time.monotonic()
                    first = now if first is None else first
                    last = now
                    text += content
                finish = choice.get("finish_reason") or finish
    if not done or not usage or not finish or first is None:
        raise RuntimeError("stream missing DONE, usage, finish reason, or generated text")
    elapsed = time.monotonic() - start
    tokens = usage["completion_tokens"]
    return {"wall_secs": elapsed, "ttft_secs": first - start,
            "end_to_end_tps": tokens / elapsed,
            "stream_decode_tps_estimate": (tokens - 1) / (last - first)
            if tokens > 1 and last > first else None,
            "usage": usage, "timings": timings, "finish": finish, "answer": text}


def prompts():
    from tokenizers import Tokenizer

    tokenizer = Tokenizer.from_file(str(MODEL / "tokenizer.json"))
    rng = random.Random(7)
    words = "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu".split()
    source = " ".join(f"{rng.choice(words)}{rng.randint(0, 9999)}" for _ in range(60000))
    tokens = tokenizer.encode(source, add_special_tokens=False).ids
    result = {}
    for size in (512, 8192, 30000):
        result[str(size)] = [
            {"role": "user", "content": (
                f"Benchmark input {size}. Read this document:\n"
                + tokenizer.decode(tokens[:size - 100])
                + "\nWrite Python functions for parsing, sorting and deduplicating records. "
                  "Continue writing code until the output limit.")}
        ]
    facts = ["7391-QX", "BLUE HERON", "48213"]
    pieces = [tokenizer.decode(tokens[a:b]) for a, b in
              ((0, 10020), (10020, 50050), (50050, 90090), (90090, 100128))]
    result["long"] = [{"role": "user", "content": (
        "Document:\n" + pieces[0] + "\nIMPORTANT: vault code is 7391-QX.\n"
        + pieces[1] + "\nIMPORTANT: project codename is BLUE HERON.\n"
        + pieces[2] + "\nIMPORTANT: server port is 48213.\n" + pieces[3]
        + "\nList the vault code, project codename and server port in one line.")}]
    return result, facts


def measure(label, client, inputs, facts, out):
    out.mkdir(exist_ok=True)
    samples = []
    for size in ("512", "8192", "30000"):
        for repetition in range(3):
            # A distinct leading token sequence avoids benchmarking a reused prefix.
            messages = [{"role": "user", "content":
                         f"Run {repetition} / {size}:\n" + inputs[size][0]["content"]}]
            sample = stream_sample(client, messages, 256)
            sample.update(target_prompt_tokens=int(size), repetition=repetition)
            samples.append(sample)
            harness.save(out / "http-bench.json", samples)
            print(f"{label}: pp{size} repeat {repetition + 1}: "
                  f"{sample['wall_secs']:.2f}s, {sample['usage']}", flush=True)
    runs = []
    for mode in ("cold", "repeat"):
        sample = stream_sample(client, inputs["long"], 8192)
        sample.update(mode=mode, recall=sum(f.lower() in sample["answer"].lower() for f in facts))
        runs.append(sample)
        harness.save(out / "long.json", runs)
        print(f"{label}: long {mode}: {sample['wall_secs']:.2f}s, "
              f"recall {sample['recall']}/3", flush=True)
    return {"bench_samples": len(samples), "long_recall": [r["recall"] for r in runs]}


def server_args():
    return [str(VENV / "bin/vmlx"), "serve", str(MODEL),
            "--served-model-name", "local-coder", "--host", "127.0.0.1", "--port", "8080",
            "--max-num-seqs", "1", "--max-tokens", "8192",
            "--max-prompt-tokens", str(CONTEXT - 8192),
            "--kv-cache-quantization", "none", "--disable-native-mtp",
            "--no-bundled-dflash2", "--dspark", "off",
            "--enable-auto-tool-choice", "--tool-call-parser", "qwen",
            "--reasoning-parser", "qwen3",
            "--default-temperature", "1.0", "--default-top-p", "0.95",
            "--default-top-k", "20", "--default-min-p", "0",
            "--chat-template-kwargs", '{"reasoning_effort":"medium"}',
            "--cache-memory-mb", "4096", "--disable-prefix-cache",
            "--disable-block-disk-cache", "--no-paged-cache",
            "--timeout", "900"]


def wait_ready(proc, client):
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"vmlx exited {proc.returncode}; see vmlx-server.log")
        try:
            request = urllib.request.Request(
                "http://127.0.0.1:8080/v1/models",
                headers={"Authorization": "Bearer " + client.key})
            with urllib.request.urlopen(request, timeout=2) as response:
                if client.alias in [item["id"] for item in json.load(response)["data"]]:
                    request = client.request("/v1/chat/completions", {
                        "model": client.alias, "messages": [{"role": "user", "content": "READY"}],
                        "max_tokens": 1})
                    request.remove_header("Authorization")
                    try:
                        with urllib.request.urlopen(request, timeout=10):
                            raise RuntimeError("vmlx accepted an unauthenticated inference request")
                    except urllib.error.HTTPError as exc:
                        if exc.code not in (401, 403):
                            raise RuntimeError(f"unexpected unauthenticated response: HTTP {exc.code}") from exc
                    return
        except (urllib.error.URLError, TimeoutError):
            time.sleep(2)
    raise RuntimeError("vmlx readiness timeout; see vmlx-server.log")


def compare():
    result = {}
    for backend in ("llamacpp", "jang"):
        samples = json.loads((OUT / backend / "http-bench.json").read_text())
        memory = json.loads((OUT / (backend + "-memory.json")).read_text())
        result[backend] = {
            "peak_rss_gib": memory["peak"]["rss_mib"] / 1024,
            "swap_growth_mib": memory["swap_growth_mib"],
            "memory_qualified": memory["qualified"],
            "http_bench": {
                str(size): {
                    "median_end_to_end_tps": statistics.median(
                        row["end_to_end_tps"] for row in samples
                        if row["target_prompt_tokens"] == size),
                    "median_ttft_secs": statistics.median(
                        row["ttft_secs"] for row in samples
                        if row["target_prompt_tokens"] == size)}
                for size in (512, 8192, 30000)}}
    harness.save(OUT / "comparison.json", result)


def interrupt(signum, frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download", action="store_true")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--humaneval-limit", type=int, default=164)
    parser.add_argument("--skip-agents", action="store_true")
    parser.add_argument("--reuse-baseline", type=Path,
                        help="Reuse a prior matched llama.cpp run after validating its inputs")
    args = parser.parse_args()
    if not 1 <= args.humaneval_limit <= 164:
        parser.error("--humaneval-limit must be between 1 and 164")
    if os.geteuid() == 0:
        parser.error("do not run as root")
    signal.signal(signal.SIGTERM, interrupt)
    OUT.mkdir(parents=True, exist_ok=True)
    with (ROOT / "run/candidates.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        harness.checked([VENV / "bin/python", "-c", "import vmlx_engine.server"],
                        OUT / "runtime-preflight.log", timeout=120)
        model = pin_and_verify(args.download)
        harness.save(OUT / "model.json", model)
        if args.prepare_only:
            return
        if (OUT / "run.json").exists():
            parser.error(f"{OUT}/run.json already exists; archive that run before rerunning")
        inputs, facts = prompts()
        harness.save(OUT / "prompts.json", inputs)
        client = harness.Client("local-coder")
        status = subprocess.check_output([ROOT / "llm.sh", "status"], text=True)
        previous = (ROOT / "run/server.profile").read_text().strip() if status.startswith("running:") else None
        if previous:
            request = urllib.request.Request("http://127.0.0.1:8080/slots",
                                             headers={"Authorization": "Bearer " + client.key})
            with urllib.request.urlopen(request, timeout=5) as response:
                if any(slot["is_processing"] for slot in json.load(response)):
                    parser.error("current server is busy; refusing to interrupt it")
        provenance = {"model": model, "context": CONTEXT, "output_budget": 8192,
                      "speculation": False, "reasoning_effort": "medium",
                      "prefix_cache": False, "previous_profile": previous,
                      "server_args": server_args(), "humaneval_limit": args.humaneval_limit,
                      "source_sha256": {str(p.relative_to(ROOT)): digest(p) for p in
                                        (Path(__file__), HERE / "run.py",
                                         HERE / "jang-requirements.txt", ROOT / "profiles/coder.env",
                                         ROOT / "llm.sh",
                                         ROOT / "eval/run_humaneval.py", ROOT / "tools/package-lock.json",
                                         *(ROOT / "bin").glob("*"),
                                         *(ROOT / "profiles").glob("coder.local.env"))},
                      "packages": subprocess.check_output(
                          ["uv", "pip", "freeze", "--python", VENV / "bin/python"], text=True),
                      "llamacpp_version": subprocess.check_output(
                          ["llama-server", "--version"], text=True, stderr=subprocess.STDOUT)}
        harness.save(OUT / "run.json", provenance)
        summary = {"status": "running", "stages": {}}
        if args.reuse_baseline:
            baseline = args.reuse_baseline.resolve()
            old = json.loads((baseline / "run.json").read_text())
            if (json.loads((baseline / "prompts.json").read_text()) != inputs
                    or old["llamacpp_version"] != provenance["llamacpp_version"]
                    or old["context"] != CONTEXT):
                parser.error("reused baseline has different prompts, context or llama.cpp build")
            for path in ("profiles/coder.env", "llm.sh", "profiles/coder.local.env"):
                if old["source_sha256"].get(path) != provenance["source_sha256"].get(path):
                    parser.error(f"reused baseline has different {path}")
            old_summary = json.loads((baseline / "summary.json").read_text())
            for stage in ("llamacpp_gate", "llamacpp"):
                summary["stages"][stage] = old_summary["stages"][stage]
            shutil.copytree(baseline / "llamacpp", OUT / "llamacpp")
            shutil.copyfile(baseline / "llamacpp-memory.json", OUT / "llamacpp-memory.json")
            shutil.copyfile(baseline / "run.json", OUT / "baseline-run.json")
            summary["baseline_reused_from"] = str(baseline.relative_to(ROOT))
        harness.save(OUT / "summary.json", summary)
        proc = None
        try:
            if not args.reuse_baseline:
                harness.checked([ROOT / "llm.sh", "switch", "coder"], OUT / "baseline-server.log")
                with harness.MemoryMonitor(OUT / "llamacpp-memory.json"):
                    summary["stages"]["llamacpp_gate"] = harness.gate(client)
                    harness.save(OUT / "llamacpp-gate.responses.json", client.gate_trace)
                    client.gate_trace = []
                    summary["stages"]["llamacpp"] = measure(
                        "llama.cpp", client, inputs, facts, OUT / "llamacpp")
            harness.save(OUT / "summary.json", summary)
            harness.checked([ROOT / "llm.sh", "stop"], OUT / "baseline-server.log")
            env = dict(os.environ, VLLM_API_KEY=client.key, HF_HUB_OFFLINE="1",
                       TRANSFORMERS_OFFLINE="1")
            with (OUT / "vmlx-server.log").open("w") as log:
                with harness.MemoryMonitor(OUT / "jang-memory.json", PIDFILE):
                    proc = subprocess.Popen(server_args(), env=env, stdout=log,
                                            stderr=subprocess.STDOUT, start_new_session=True)
                    PIDFILE.write_text(str(proc.pid))
                    wait_ready(proc, client)
                    harness.save(OUT / "ready.json", {"pid": proc.pid, "alias": client.alias})
                    try:
                        summary["stages"]["gate"] = harness.gate(client)
                    except harness.GateFailure as exc:
                        summary["stages"]["gate"] = {"passed": False, "error": str(exc)}
                    finally:
                        harness.save(OUT / "gate.responses.json", client.gate_trace)
                    harness.save(OUT / "summary.json", summary)
                    summary["stages"]["jang"] = measure(
                        "JANG", client, inputs, facts, OUT / "jang")
                    harness.save(OUT / "summary.json", summary)
                    if not args.skip_agents and summary["stages"]["gate"]["passed"]:
                        (ROOT / "eval/tmp").mkdir(parents=True, exist_ok=True)
                        summary["stages"]["smoke"] = harness.agents("coder", {}, OUT)
                        summary["stages"]["fixtures"] = harness.agents("coder", {}, OUT, True)
                        harness.save(OUT / "summary.json", summary)
                    harness.checked(
                        [VENV / "bin/python", ROOT / "eval/run_humaneval.py", "coder",
                         str(args.humaneval_limit), "--output", OUT / "humaneval.jsonl"],
                        OUT / "humaneval.log", timeout=24 * 3600)
                    rows = [json.loads(line) for line in (OUT / "humaneval.jsonl").read_text().splitlines()]
                    summary["stages"]["humaneval"] = {
                        "total": len(rows), "passed": sum(row["passed"] for row in rows),
                        "errors": sum(row["finish"] == "error" for row in rows),
                        "median_secs": statistics.median(row["secs"] for row in rows)}
            summary["status"] = (
                "incomplete" if summary["stages"]["humaneval"]["errors"]
                else "measured" if summary["stages"]["gate"]["passed"] else "rejected-tools")
            compare()
        except KeyboardInterrupt:
            summary.update(status="interrupted")
            raise
        except (OSError, ValueError, KeyError, RuntimeError, urllib.error.URLError,
                subprocess.SubprocessError) as exc:
            summary.update(status="blocked", error=str(exc), error_type=type(exc).__name__)
            if isinstance(exc, urllib.error.HTTPError):
                summary["response"] = exc.read().decode(errors="replace")[:8000]
            raise
        finally:
            try:
                if proc is not None:
                    if proc.poll() is None:
                        os.killpg(proc.pid, signal.SIGTERM)
                        try:
                            proc.wait(timeout=30)
                        except subprocess.TimeoutExpired:
                            os.killpg(proc.pid, signal.SIGKILL)
                            proc.wait()
                    PIDFILE.unlink(missing_ok=True)
                harness.checked([ROOT / "llm.sh", "stop"], OUT / "restore.log")
                if previous:
                    harness.checked([ROOT / "llm.sh", "start", previous],
                                    OUT / "restore.log", timeout=660)
                summary["restored_profile"] = previous
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                summary.update(status="restore-failed", restore_error=str(exc))
                raise
            finally:
                harness.save(OUT / "summary.json", summary)


if __name__ == "__main__":
    main()
