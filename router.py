#!/usr/bin/env python3
"""OpenAI/Anthropic-compatible router that dynamically switches local LLM backends.

Listens on 127.0.0.1:8080 (default) and manages a single resident llama-server or vmlx
backend on an internal port (default 127.0.0.1:8081). Clients select the model, context
window, and reasoning effort directly in API requests:

  - Inline model syntax: "qwen4@65536:low" or "local-qwen4@65536:low"
  - OpenAI body fields:  "reasoning_effort", "reasoning": {"effort": ...}, "num_ctx" / "context_length"
  - Request headers:     "X-Local-LLM-Context", "X-Local-LLM-Effort"
  - Control endpoints:   GET /v1/models, POST /v1/switch, POST /v1/unload, GET /health
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent

EFFORT_OPTIONS: dict[str, tuple[str, ...]] = {
    "fast": ("low", "medium", "high"),
    "smart": ("low", "medium", "high"),
    "qwen4": ("low", "high", "xhigh"),
    "coder": ("low", "medium", "xhigh"),
    "jang-coder": ("low", "medium", "xhigh"),
}

MIN_CTX = 16384
HOP_BY_HOP_HEADERS = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
})

MODEL_SPEC_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9._/-]+?)"
    r"(?:(?:@(?P<ctx1>\d+)(?::(?P<eff1>[a-z]+))?)|(?::(?P<eff2>[a-z]+)(?:@(?P<ctx2>\d+))?))?$"
)


class RequestError(Exception):
    def __init__(self, status: int, message: str, error_type: str = "invalid_request_error"):
        super().__init__(message)
        self.status = status
        self.message = message
        self.error_type = error_type


@dataclass(frozen=True)
class Profile:
    name: str
    backend: str
    alias: str
    base_model: str
    default_ctx: int
    max_ctx: int
    model_file: str
    model_dir: str
    chat_template: str
    cache_k: str
    cache_v: str
    extra_args: str
    desc: str
    available: bool

    @property
    def model_id(self) -> str:
        return f"{self.name}/{self.base_model}" if self.base_model else self.alias


@dataclass
class LoadedBackend:
    profile: Profile
    ctx: int
    effort: str
    proc: subprocess.Popen[Any]
    log_handle: Any
    started_at: float


def load_profiles(root: Path) -> dict[str, Profile]:
    """Load all profiles/*.env (plus optional *.local.env) via bash for exact parity with llm.sh."""
    profiles_dir = root / "profiles"
    if not profiles_dir.is_dir():
        return {}
    names = sorted(
        p.stem for p in profiles_dir.glob("*.env")
        if not p.name.endswith(".local.env")
    )
    if not names:
        return {}

    script = r'''
ROOT="$1"; shift
for p in "$@"; do
  BACKEND=llama.cpp; MODEL_FILE=; MODEL_DIR=; CHAT_TEMPLATE=; EXTRA_ARGS=
  CTX=; MAX_CTX=; ALIAS=; BASE_MODEL=; DESC=; CACHE_K=f16; CACHE_V=f16
  . "$ROOT/profiles/$p.env"
  [ ! -f "$ROOT/profiles/$p.local.env" ] || . "$ROOT/profiles/$p.local.env"
  printf '%s\0%s\0%s\0%s\0%s\0%s\0%s\0%s\0%s\0%s\0%s\0%s\0%s\0' \
    "$p" "$BACKEND" "$ALIAS" "$BASE_MODEL" "$CTX" "${MAX_CTX:-$CTX}" "$MODEL_FILE" "$MODEL_DIR" \
    "$CHAT_TEMPLATE" "$CACHE_K" "$CACHE_V" "$EXTRA_ARGS" "$DESC"
done
'''
    proc = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script, "load_profiles", str(root), *names],
        capture_output=True, check=True, timeout=15,
    )
    fields = proc.stdout.decode("utf-8").split("\0")
    # Trailing NUL produces one empty element at the end
    if fields and fields[-1] == "":
        fields.pop()
    result: dict[str, Profile] = {}
    for i in range(0, len(fields), 13):
        name, backend, alias, base_model, ctx_s, max_ctx_s, model_file, model_dir, chat_tmpl, cache_k, cache_v, extra_args, desc = fields[i:i + 13]
        default_ctx = int(ctx_s)
        max_ctx = max(default_ctx, int(max_ctx_s))
        result[name] = Profile(
            name=name,
            backend=backend,
            alias=alias,
            base_model=base_model,
            default_ctx=default_ctx,
            max_ctx=max_ctx,
            model_file=model_file,
            model_dir=model_dir,
            chat_template=chat_tmpl,
            cache_k=cache_k,
            cache_v=cache_v,
            extra_args=extra_args,
            desc=desc,
            available=_is_profile_available(root, backend, model_file, model_dir),
        )
    return result


def _is_profile_available(root: Path, backend: str, model_file: str, model_dir: str) -> bool:
    if backend == "vmlx":
        return (root / model_dir / ".verified").is_file() and os.access(root / "tools/jang/bin/vmlx", os.X_OK)
    return bool(model_file) and (root / model_file).is_file()


def parse_model_spec(model: str) -> tuple[str, int | None, str | None]:
    """Parse 'qwen4@65536:low', 'local-qwen4:low@65536', 'qwen4', etc."""
    m = MODEL_SPEC_RE.match(model.strip())
    if not m:
        raise RequestError(400, f"invalid model specification: {model!r}")
    name = m.group("name")
    ctx_s = m.group("ctx1") or m.group("ctx2")
    eff = m.group("eff1") or m.group("eff2")
    ctx = int(ctx_s) if ctx_s is not None else None
    return name, ctx, eff


def profile_default_effort(profile: Profile) -> str | None:
    if profile.name not in EFFORT_OPTIONS:
        return None
    m = re.search(r"--reasoning-effort\s+([a-z]+)", profile.extra_args)
    if m:
        return m.group(1)
    m = re.search(r'"reasoning_effort"\s*:\s*"([a-z]+)"', profile.extra_args)
    if m:
        return m.group(1)
    if profile.name == "qwen4":
        return "high"
    return "default"


def context_options_for(max_ctx: int) -> list[int]:
    opts = [c for c in (16384, 32768, 65536, 131072, 204800, 262144) if c <= max_ctx]
    if max_ctx not in opts:
        opts.append(max_ctx)
    return opts


def find_profile(profiles: dict[str, Profile], key: str) -> Profile | None:
    if key in profiles:
        return profiles[key]
    for p in profiles.values():
        if key in (p.model_id, p.alias):
            return p
    matches = [p for p in profiles.values() if p.base_model and p.base_model == key]
    return matches[0] if len(matches) == 1 else None


def model_object(p: Profile, loaded: dict[str, Any] | None) -> dict[str, Any]:
    is_loaded = bool(loaded and loaded["profile"] == p.name)
    return {
        "id": p.model_id,
        "object": "model",
        "owned_by": "local-llm",
        "profile": p.name,
        "alias": p.alias,
        "base_model": p.base_model or None,
        "display_name": f"{p.base_model} ({p.name})" if p.base_model else p.alias,
        "backend": p.backend,
        "description": p.desc,
        "min_context_length": MIN_CTX,
        "default_context_length": p.default_ctx,
        "max_context_length": p.max_ctx,
        "context_options": context_options_for(p.max_ctx),
        "effort_options": list(EFFORT_OPTIONS.get(p.name, ())),
        "default_effort": profile_default_effort(p),
        "loaded": is_loaded,
        "active_context": loaded["context"] if is_loaded else None,
        "active_effort": loaded["effort"] if is_loaded else None,
    }


def apply_effort_args(profile: Profile, effort: str) -> list[str]:
    # Match llm.sh's unquoted $EXTRA_ARGS word splitting so JSON double quotes
    # in --chat-template-kwargs {"reasoning_effort":"medium"} are preserved.
    args = profile.extra_args.split()
    if effort == "default":
        return args
    if profile.name == "jang-coder":
        updated = False
        new_args: list[str] = []
        for token in args:
            replaced, count = re.subn(
                r'("reasoning_effort"\s*:\s*")[^"]*(")',
                lambda match: match.group(1) + effort + match.group(2),
                token,
            )
            if count:
                updated = True
                new_args.append(replaced)
            else:
                new_args.append(token)
        if not updated:
            raise RequestError(500, "expected reasoning_effort in jang-coder profile", "server_error")
        return new_args

    for i, token in enumerate(args):
        if token == "--reasoning-effort":
            if i + 1 >= len(args):
                raise RequestError(500, f"profile {profile.name} has incomplete --reasoning-effort", "server_error")
            args[i + 1] = effort
            return args
    args.extend(["--reasoning-effort", effort])
    return args


class BackendManager:
    """Manages a single resident llama-server or vmlx process on an internal port."""

    def __init__(
        self,
        root: Path,
        backend_host: str = "127.0.0.1",
        backend_port: int = 8081,
        api_key: str = "",
        api_key_file: Path | None = None,
        startup_timeout: float = 600.0,
    ):
        self.root = root
        self.backend_host = backend_host
        self.backend_port = backend_port
        self.api_key = api_key
        self.api_key_file = api_key_file
        self.startup_timeout = startup_timeout
        self.cond = threading.Condition()
        self.loaded: LoadedBackend | None = None
        self.active_requests = 0
        self.switching = False
        self.log_path = root / "run/backend.log"
        self.profile_file = root / "run/server.profile"
        self.context_file = root / "run/server.context"
        self.effort_file = root / "run/server.effort"
        self._profile_cache_lock = threading.Lock()
        self._profile_cache_sig: tuple[tuple[str, int], ...] | None = None
        self._profile_cache: dict[str, Profile] = {}

    def get_profiles(self) -> dict[str, Profile]:
        profiles_dir = self.root / "profiles"
        sig: tuple[tuple[str, int], ...] = tuple(
            (p.name, p.stat().st_mtime_ns)
            for p in sorted(profiles_dir.glob("*.env"))
        ) if profiles_dir.is_dir() else ()
        with self._profile_cache_lock:
            if sig != self._profile_cache_sig:
                self._profile_cache = load_profiles(self.root)
                self._profile_cache_sig = sig
            base = self._profile_cache
        return {
            name: Profile(
                name=p.name, backend=p.backend, alias=p.alias, base_model=p.base_model,
                default_ctx=p.default_ctx, max_ctx=p.max_ctx,
                model_file=p.model_file, model_dir=p.model_dir, chat_template=p.chat_template,
                cache_k=p.cache_k, cache_v=p.cache_v, extra_args=p.extra_args, desc=p.desc,
                available=_is_profile_available(self.root, p.backend, p.model_file, p.model_dir),
            )
            for name, p in base.items()
        }

    def resolve_request(
        self,
        model_spec: str | None,
        ctx_override: int | None = None,
        effort_override: str | None = None,
        effort_strict: bool = True,
    ) -> tuple[Profile, int, str]:
        profiles = self.get_profiles()
        default_ctx_from_loaded: int | None = None
        default_effort_from_loaded: str | None = None

        if not model_spec:
            with self.cond:
                if self.loaded is not None and self.loaded.proc.poll() is None:
                    profile = profiles.get(self.loaded.profile.name, self.loaded.profile)
                    default_ctx_from_loaded = self.loaded.ctx
                    default_effort_from_loaded = self.loaded.effort
                    spec_ctx, spec_eff = None, None
                else:
                    raise RequestError(400, "model is required when no backend is loaded")
        else:
            name, spec_ctx, spec_eff = parse_model_spec(model_spec)
            profile = find_profile(profiles, name)
            if profile is None:
                valid = ", ".join(p.model_id for p in profiles.values())
                raise RequestError(404, f"unknown model {name!r}; available: {valid}", "model_not_found")

        if not profile.available:
            raise RequestError(
                400,
                f"model for profile {profile.name!r} is not downloaded/ready (run: ./download.sh {profile.name})",
            )

        if spec_ctx is not None:
            ctx = spec_ctx
        elif ctx_override is not None:
            ctx = ctx_override
        elif default_ctx_from_loaded is not None:
            ctx = default_ctx_from_loaded
        else:
            ctx = profile.default_ctx

        if isinstance(ctx, bool) or not isinstance(ctx, int) or ctx < MIN_CTX or ctx > profile.max_ctx:
            raise RequestError(
                400,
                f"context must be between {MIN_CTX} and {profile.max_ctx} tokens for {profile.name}",
            )

        raw_effort = spec_eff if spec_eff is not None else effort_override
        strict = effort_strict or (spec_eff is not None)
        if not raw_effort:
            if default_effort_from_loaded is not None:
                effort = default_effort_from_loaded
            else:
                effort = profile_default_effort(profile) or "default"
        elif raw_effort == "default":
            effort = profile_default_effort(profile) or "default"
        else:
            allowed = EFFORT_OPTIONS.get(profile.name)
            if not allowed:
                if strict:
                    raise RequestError(400, f"reasoning effort override is not supported for profile {profile.name}")
                effort = "default"
            elif raw_effort not in allowed:
                if strict:
                    opts = ", ".join((*allowed, "default"))
                    raise RequestError(400, f"effort for {profile.name} must be one of: {opts}")
                effort = profile_default_effort(profile) or "default"
            else:
                effort = raw_effort

        return profile, ctx, effort

    def build_command(self, profile: Profile, ctx: int, effort: str) -> tuple[list[str], dict[str, str]]:
        extra = apply_effort_args(profile, effort)
        env = os.environ.copy()
        if profile.backend == "vmlx":
            vmlx = str(self.root / "tools/jang/bin/vmlx")
            cmd = [
                vmlx, "serve", str(self.root / profile.model_dir),
                "--served-model-name", profile.alias,
                "--host", self.backend_host,
                "--port", str(self.backend_port),
                "--max-num-seqs", "1",
                "--max-tokens", "8192",
                "--max-prompt-tokens", str(ctx - 8192),
                "--timeout", "900",
                *extra,
            ]
            if self.api_key:
                env["VLLM_API_KEY"] = self.api_key
            env["HF_HUB_OFFLINE"] = "1"
            env["TRANSFORMERS_OFFLINE"] = "1"
            return cmd, env

        cmd = ["llama-server"]
        if profile.chat_template:
            cmd.extend(["--chat-template-file", str(self.root / profile.chat_template)])
        if self.api_key and self.api_key_file is not None:
            cmd.extend(["--api-key-file", str(self.api_key_file)])
        cmd.extend([
            "-m", str(self.root / profile.model_file),
            "--alias", profile.alias,
            "--host", self.backend_host,
            "--port", str(self.backend_port),
            "-c", str(ctx),
            "-np", "1", "-ngl", "all",
            "--flash-attn", "on", "--jinja",
            "--cache-type-k", profile.cache_k,
            "--cache-type-v", profile.cache_v,
            "--no-webui",
            *extra,
        ])
        return cmd, env

    def _stop_proc(self, backend: LoadedBackend | None) -> None:
        if backend is None:
            return
        proc = backend.proc
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            except PermissionError:
                proc.terminate()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    proc.kill()
                proc.wait(timeout=10)
        try:
            backend.log_handle.close()
        except OSError:
            pass
        for state_file in (self.profile_file, self.context_file, self.effort_file):
            try:
                state_file.unlink(missing_ok=True)
            except OSError:
                pass

    def _wait_ready(self, proc: subprocess.Popen[Any], alias: str) -> None:
        deadline = time.monotonic() + self.startup_timeout
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                tail = ""
                if self.log_path.is_file():
                    tail = "\n".join(self.log_path.read_text(errors="replace").splitlines()[-20:])
                raise RequestError(502, f"backend exited during load (code {proc.returncode}): {tail}", "server_error")
            conn = http.client.HTTPConnection(self.backend_host, self.backend_port, timeout=2)
            try:
                conn.request("GET", "/v1/models", headers=headers)
                resp = conn.getresponse()
                body = resp.read().decode("utf-8", errors="replace")
                if resp.status == 200 and f'"{alias}"' in body:
                    return
            except OSError:
                pass
            finally:
                conn.close()
            time.sleep(0.5)
        raise RequestError(504, f"timed out waiting for {alias} to become ready", "server_error")

    def _start_backend(self, profile: Profile, ctx: int, effort: str) -> LoadedBackend:
        cmd, env = self.build_command(profile, ctx, effort)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        log_handle = self.log_path.open("wb")
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
        backend = LoadedBackend(
            profile=profile,
            ctx=ctx,
            effort=effort,
            proc=proc,
            log_handle=log_handle,
            started_at=time.time(),
        )
        try:
            self._wait_ready(proc, profile.alias)
        except Exception:
            self._stop_proc(backend)
            raise

        self.profile_file.write_text(f"{profile.name}\n")
        self.context_file.write_text(f"{ctx}\n")
        self.effort_file.write_text(f"{effort}\n")
        return backend

    def acquire(self, profile: Profile, ctx: int, effort: str) -> LoadedBackend:
        """Ensure (profile, ctx, effort) is running and increment active_requests."""
        while True:
            with self.cond:
                while self.switching:
                    self.cond.wait()
                cur = self.loaded
                if (
                    cur is not None
                    and cur.proc.poll() is None
                    and cur.profile.name == profile.name
                    and cur.ctx == ctx
                    and cur.effort == effort
                ):
                    self.active_requests += 1
                    return cur

                self.switching = True
                while self.active_requests > 0:
                    self.cond.wait()
                old = self.loaded
                self.loaded = None

            try:
                self._stop_proc(old)
                new_backend = self._start_backend(profile, ctx, effort)
            except Exception:
                with self.cond:
                    self.switching = False
                    self.cond.notify_all()
                raise

            with self.cond:
                self.loaded = new_backend
                self.switching = False
                self.active_requests += 1
                self.cond.notify_all()
                return new_backend

    def release(self) -> None:
        with self.cond:
            self.active_requests = max(0, self.active_requests - 1)
            self.cond.notify_all()

    def switch(self, profile: Profile, ctx: int, effort: str) -> dict[str, Any]:
        backend = self.acquire(profile, ctx, effort)
        self.release()
        return {
            "status": "ready",
            "profile": backend.profile.name,
            "model": backend.profile.model_id,
            "alias": backend.profile.alias,
            "context": backend.ctx,
            "effort": backend.effort,
            "backend": backend.profile.backend,
        }

    def unload(self) -> dict[str, Any]:
        with self.cond:
            while self.switching:
                self.cond.wait()
            if self.loaded is None:
                return {"status": "unloaded", "was_loaded": False}
            self.switching = True
            while self.active_requests > 0:
                self.cond.wait()
            old = self.loaded
            self.loaded = None
        try:
            self._stop_proc(old)
        finally:
            with self.cond:
                self.switching = False
                self.cond.notify_all()
        return {"status": "unloaded", "was_loaded": True}

    def status_dict(self) -> dict[str, Any]:
        with self.cond:
            cur = self.loaded
            if cur is not None and cur.proc.poll() is not None:
                cur = None
            return {
                "status": "ok",
                "switching": self.switching,
                "active_requests": self.active_requests,
                "loaded": None if cur is None else {
                    "profile": cur.profile.name,
                    "model": cur.profile.model_id,
                    "alias": cur.profile.alias,
                    "context": cur.ctx,
                    "effort": cur.effort,
                    "backend": cur.profile.backend,
                    "pid": cur.proc.pid,
                },
            }


class RouterHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], manager: BackendManager, api_key: str):
        self.manager = manager
        self.api_key = api_key
        super().__init__(server_address, RouterRequestHandler)


class RouterRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: RouterHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        sys.stderr.write(f"[router] {self.address_string()} - {format % args}\n")

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, err: RequestError) -> None:
        self._send_json(err.status, {
            "error": {
                "message": err.message,
                "type": err.error_type,
                "code": err.status,
            }
        })

    def _check_auth(self) -> bool:
        expected = self.server.api_key
        if not expected:
            return True
        auth = self.headers.get("Authorization", "")
        token = auth[7:].strip() if auth.startswith("Bearer ") else self.headers.get("x-api-key", "").strip()
        if not token or not hmac.compare_digest(token, expected):
            self._send_error_json(RequestError(401, "invalid or missing API key", "authentication_error"))
            return False
        return True

    def _read_body(self) -> bytes:
        te = self.headers.get("Transfer-Encoding", "").lower()
        if "chunked" in te:
            chunks: list[bytes] = []
            while True:
                line = self.rfile.readline()
                if not line:
                    self.close_connection = True
                    raise RequestError(400, "unexpected EOF in chunked request body")
                size_str = line.split(b";", 1)[0].strip()
                try:
                    size = int(size_str, 16)
                except ValueError:
                    self.close_connection = True
                    raise RequestError(400, "invalid chunk size in request body")
                if size < 0:
                    self.close_connection = True
                    raise RequestError(400, "negative chunk size in request body")
                if size == 0:
                    while True:
                        trailer = self.rfile.readline()
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                data = self.rfile.read(size)
                if len(data) != size:
                    self.close_connection = True
                    raise RequestError(400, "truncated chunk in request body")
                chunks.append(data)
                crlf = self.rfile.readline()
                if crlf not in (b"\r\n", b"\n"):
                    self.close_connection = True
                    raise RequestError(400, "malformed chunk terminator in request body")
            return b"".join(chunks)

        length_hdr = self.headers.get("Content-Length")
        if length_hdr is not None:
            try:
                length = int(length_hdr.strip())
            except ValueError:
                self.close_connection = True
                raise RequestError(400, "invalid Content-Length header")
            if length < 0:
                self.close_connection = True
                raise RequestError(400, "negative Content-Length header")
            return self.rfile.read(length) if length > 0 else b""
        return b""

    def _parse_int_header(self, name: str) -> int | None:
        raw = self.headers.get(name)
        if not raw:
            return None
        try:
            return int(raw.strip())
        except ValueError:
            raise RequestError(400, f"header {name} must be an integer")

    def _handle_models(self) -> None:
        profiles = self.server.manager.get_profiles()
        status = self.server.manager.status_dict()
        loaded = status["loaded"]
        data = [model_object(p, loaded) for p in profiles.values() if p.available]
        self._send_json(200, {"object": "list", "data": data})

    def _handle_model_detail(self, model_id: str) -> None:
        profiles = self.server.manager.get_profiles()
        p = find_profile(profiles, unquote(model_id))
        if p is None or not p.available:
            raise RequestError(404, f"model {model_id!r} not found", "model_not_found")
        loaded = self.server.manager.status_dict()["loaded"]
        self._send_json(200, model_object(p, loaded))

    def _handle_switch(self) -> None:
        raw = self._read_body()
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            raise RequestError(400, f"invalid JSON: {exc}")
        if not isinstance(payload, dict):
            raise RequestError(400, "JSON body must be an object")

        model = payload.get("model") or payload.get("profile")
        if not isinstance(model, str) or not model.strip():
            raise RequestError(400, "field 'model' (or 'profile') is required")
        ctx = payload.get("context")
        if ctx is None:
            ctx = payload.get("num_ctx") or payload.get("context_length")
        if ctx is not None and not isinstance(ctx, int):
            raise RequestError(400, "field 'context' must be an integer")
        effort = payload.get("effort") or payload.get("reasoning_effort")
        if effort is not None and not isinstance(effort, str):
            raise RequestError(400, "field 'effort' must be a string")

        profile, resolved_ctx, resolved_effort = self.server.manager.resolve_request(
            model, ctx_override=ctx, effort_override=effort, effort_strict=True,
        )
        result = self.server.manager.switch(profile, resolved_ctx, resolved_effort)
        self._send_json(200, result)

    def _proxy(self, method: str) -> None:
        raw_body = self._read_body()
        forward_body = raw_body
        path = self.path
        base_path = path.split("?", 1)[0]

        model_spec: str | None = None
        ctx_override = self._parse_int_header("X-Local-LLM-Context")
        effort_header = self.headers.get("X-Local-LLM-Effort")
        effort_override = effort_header.strip() if effort_header else None
        effort_strict = effort_override is not None

        content_type = self.headers.get("Content-Type", "")
        parsed_json: dict[str, Any] | None = None
        if raw_body and "application/json" in content_type.lower():
            try:
                obj = json.loads(raw_body)
            except json.JSONDecodeError as exc:
                raise RequestError(400, f"invalid JSON body: {exc}")
            if isinstance(obj, dict):
                parsed_json = obj
                if isinstance(obj.get("model"), str):
                    model_spec = obj["model"]
                if ctx_override is None:
                    for key in ("num_ctx", "context_length"):
                        if key in obj:
                            val = obj[key]
                            if not isinstance(val, int):
                                raise RequestError(400, f"field {key!r} must be an integer")
                            ctx_override = val
                            break
                if effort_override is None:
                    if isinstance(obj.get("reasoning_effort"), str):
                        effort_override = obj["reasoning_effort"]
                    elif isinstance(obj.get("reasoning"), dict) and isinstance(obj["reasoning"].get("effort"), str):
                        effort_override = obj["reasoning"]["effort"]

        profile, resolved_ctx, resolved_effort = self.server.manager.resolve_request(
            model_spec,
            ctx_override=ctx_override,
            effort_override=effort_override,
            effort_strict=effort_strict,
        )

        if parsed_json is not None and base_path in ("/v1/chat/completions", "/v1/responses", "/v1/messages", "/v1/completions"):
            mutated = False
            if parsed_json.get("model") != profile.alias:
                parsed_json["model"] = profile.alias
                mutated = True
            for key in ("num_ctx", "context_length"):
                if key in parsed_json:
                    del parsed_json[key]
                    mutated = True
            if mutated:
                forward_body = json.dumps(parsed_json).encode("utf-8")

        backend = self.server.manager.acquire(profile, resolved_ctx, resolved_effort)
        conn: http.client.HTTPConnection | None = None
        headers_sent = False
        try:
            fwd_headers = {
                k: v for k, v in self.headers.items()
                if k.lower() not in HOP_BY_HOP_HEADERS
                and not k.lower().startswith("x-local-llm-")
            }
            if forward_body:
                fwd_headers["Content-Length"] = str(len(forward_body))
            if self.server.api_key and "authorization" not in {k.lower() for k in fwd_headers}:
                fwd_headers["Authorization"] = f"Bearer {self.server.api_key}"

            conn = http.client.HTTPConnection(
                self.server.manager.backend_host,
                self.server.manager.backend_port,
                timeout=900,
            )
            conn.request(method, path, body=forward_body if forward_body else None, headers=fwd_headers)
            resp = conn.getresponse()

            headers_sent = True
            self.send_response(resp.status, resp.reason)
            resp_content_length = resp.getheader("Content-Length")
            use_chunked = resp_content_length is None and method != "HEAD"
            for k, v in resp.getheaders():
                kl = k.lower()
                if kl in HOP_BY_HOP_HEADERS:
                    continue
                self.send_header(k, v)
            if resp_content_length is not None:
                self.send_header("Content-Length", resp_content_length)
            elif use_chunked:
                self.send_header("Transfer-Encoding", "chunked")
            self.send_header("X-Local-LLM-Profile", backend.profile.name)
            self.send_header("X-Local-LLM-Context", str(backend.ctx))
            self.send_header("X-Local-LLM-Effort", backend.effort)
            self.end_headers()

            if method == "HEAD":
                return

            if use_chunked:
                while True:
                    chunk = resp.read1(8192)
                    if not chunk:
                        break
                    self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii"))
                    self.wfile.write(chunk)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            else:
                remaining = int(resp_content_length) if resp_content_length else 0
                while remaining > 0:
                    chunk = resp.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except OSError as exc:
            if headers_sent:
                self.close_connection = True
            else:
                self._send_error_json(RequestError(502, f"backend connection error: {exc}", "server_error"))
        finally:
            if conn is not None:
                conn.close()
            self.server.manager.release()

    def do_GET(self) -> None:
        base_path = self.path.split("?", 1)[0]
        try:
            if base_path == "/health":
                self._send_json(200, self.server.manager.status_dict())
                return
            if not self._check_auth():
                return
            if base_path == "/v1/models":
                self._handle_models()
                return
            if base_path.startswith("/v1/models/"):
                self._handle_model_detail(base_path[len("/v1/models/"):])
                return
            if base_path == "/v1/status":
                self._send_json(200, self.server.manager.status_dict())
                return
            self._proxy("GET")
        except RequestError as exc:
            self._send_error_json(exc)

    def do_POST(self) -> None:
        base_path = self.path.split("?", 1)[0]
        try:
            if not self._check_auth():
                return
            if base_path == "/v1/switch":
                self._handle_switch()
                return
            if base_path == "/v1/unload":
                self._send_json(200, self.server.manager.unload())
                return
            self._proxy("POST")
        except RequestError as exc:
            self._send_error_json(exc)

    def do_DELETE(self) -> None:
        try:
            if not self._check_auth():
                return
            self._proxy("DELETE")
        except RequestError as exc:
            self._send_error_json(exc)


def main() -> None:
    parser = argparse.ArgumentParser(description="OpenAI/Anthropic-compatible dynamic local LLM router")
    parser.add_argument("--host", default="127.0.0.1", help="Router bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="Router bind port (default: 8080)")
    parser.add_argument("--backend-host", default="127.0.0.1", help="Internal backend host")
    parser.add_argument("--backend-port", type=int, default=8081, help="Internal backend port (default: 8081)")
    parser.add_argument("--preload", default="", help="Optional model spec to preload on startup (e.g. qwen4@65536:low)")
    parser.add_argument("--auth", action="store_true", help="Enable API key authentication (uses run/api-key)")
    parser.add_argument("--api-key-file", default="", help="Custom API key file path (implies --auth)")
    args = parser.parse_args()

    if os.geteuid() == 0:
        sys.exit("error: do not run with sudo; nothing here needs root")

    api_key = ""
    api_key_file: Path | None = None
    if args.auth or args.api_key_file:
        keyfile = Path(args.api_key_file) if args.api_key_file else (ROOT / "run/api-key")
        if not keyfile.is_file():
            sys.exit(f"error: missing {keyfile} (run ./setup.sh)")
        api_key = keyfile.read_text().strip()
        if not api_key:
            sys.exit(f"error: {keyfile} is empty")
        api_key_file = keyfile

    manager = BackendManager(
        root=ROOT,
        backend_host=args.backend_host,
        backend_port=args.backend_port,
        api_key=api_key,
        api_key_file=api_key_file,
    )
    server = RouterHTTPServer((args.host, args.port), manager, api_key)

    def handle_signal(signum: int, _frame: Any) -> None:
        sys.stderr.write(f"[router] received signal {signum}, shutting down...\n")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    if args.preload:
        preload_profile, preload_ctx, preload_effort = manager.resolve_request(args.preload, effort_strict=True)

        def _do_preload() -> None:
            sys.stderr.write(f"[router] preloading {preload_profile.name} (ctx={preload_ctx}, effort={preload_effort})...\n")
            try:
                manager.switch(preload_profile, preload_ctx, preload_effort)
            except Exception as exc:
                sys.stderr.write(f"[router] preload failed: {exc}\n")

        threading.Thread(target=_do_preload, daemon=True).start()

    auth_note = "auth=on" if api_key else "auth=off"
    sys.stderr.write(f"[router] listening on http://{args.host}:{args.port}/v1 (backend on :{args.backend_port}, {auth_note})\n")
    try:
        server.serve_forever()
    finally:
        server.server_close()
        manager.unload()


if __name__ == "__main__":
    main()
