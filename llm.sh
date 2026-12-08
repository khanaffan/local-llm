#!/usr/bin/env bash
# Usage: llm.sh [menu] | {start|switch} <profile> [context] [effort] | {stop|status} | router [start|stop|status]
# One resident model at a time, bound to 127.0.0.1:8080. Profiles run on llama.cpp unless they
# set BACKEND=vmlx (JANG/MLX models, runtime installed in tools/jang by ./setup.sh).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
. "$ROOT/profile.sh"
HOST=127.0.0.1
PORT=8080
PIDFILE="$ROOT/run/server.pid"
PROFILEFILE="$ROOT/run/server.profile"
CONTEXTFILE="$ROOT/run/server.context"
EFFORTFILE="$ROOT/run/server.effort"
LOG="$ROOT/run/server.log"
ROUTER_PIDFILE="$ROOT/run/router.pid"
ROUTER_LOG="$ROOT/run/router.log"
KEYFILE="$ROOT/run/api-key"
VMLX="$ROOT/tools/jang/bin/vmlx"
PROFILES=(fast lite medium coder smart long max jang-coder qwen4 imodel imodel-small)

die() { echo "error: $*" >&2; exit 1; }

# Running as root creates root-owned files/processes that break normal-user runs.
[ "$(id -u)" -ne 0 ] || die "do not run with sudo; nothing here needs root"

owned_pid() {
  [ -f "$PIDFILE" ] || return 1
  local pid; pid=$(cat "$PIDFILE")
  # verify the pid is still our server, not a recycled pid
  ps -p "$pid" -o command= 2>/dev/null | grep -Eq "(llama-server|$VMLX serve) .*--port $PORT" || return 1
  echo "$pid"
}

auth_header() {
  if [ -s "$KEYFILE" ]; then
    printf 'Authorization: Bearer %s' "$(cat "$KEYFILE")"
  fi
}

# Succeeds only when the running server reports no active or queued request.
idle() {
  local pid="$1"
  if ps -p "$pid" -o command= | grep -q "$VMLX serve"; then
    # vMLX: scheduler counters from /health; fail safe if they cannot be read.
    curl -fs -m 5 "http://$HOST:$PORT/health" | python3 -c '
import json, sys
s = json.load(sys.stdin)["scheduler"]
sys.exit(0 if s["num_running"] == 0 and s["num_waiting"] == 0 else 1)' 2>/dev/null
  else
    local hdr=(); [ ! -s "$KEYFILE" ] || hdr=(-H "$(auth_header)")
    ! curl -fs -m 2 ${hdr[@]+"${hdr[@]}"} "http://$HOST:$PORT/slots" | grep -q '"is_processing": *true'
  fi
}

health() {
  local hdr=(); [ ! -s "$KEYFILE" ] || hdr=(-H "$(auth_header)")
  curl -fs -m 2 ${hdr[@]+"${hdr[@]}"} "http://$HOST:$PORT/v1/models" 2>/dev/null
}

read_profile() {
  local p="$1"
  resolve_profile "$p" || return 1
  # shellcheck disable=SC1090
  BACKEND=llama.cpp; MODEL_FILE=; MODEL_DIR=; CHAT_TEMPLATE=; EXTRA_ARGS=
  CTX=; MAX_CTX=; ALIAS=; DESC=; CACHE_K=; CACHE_V=; MIN_RAM_GB=; UNSUPPORTED_AGENTS=
  . "$PROFILE_DIR/$p.env"
  # optional per-machine overrides (git-ignored), e.g. CTX=65536 on smaller Macs
  # shellcheck disable=SC1090
  [ ! -f "$PROFILE_DIR/$p.local.env" ] || . "$PROFILE_DIR/$p.local.env"
  MAX_CTX="${MAX_CTX:-$CTX}"
  [ "$MAX_CTX" -ge "$CTX" ] || MAX_CTX="$CTX"
}

set_cli_effort() {
  local effort="$1" found=0 i
  local -a args=()
  read -r -a args <<<"$EXTRA_ARGS"
  for ((i = 0; i < ${#args[@]}; i++)); do
    if [ "${args[$i]}" = --reasoning-effort ]; then
      [ "$((i + 1))" -lt "${#args[@]}" ] || die "profile has an incomplete reasoning-effort option"
      args[$((i + 1))]="$effort"
      found=1
      break
    fi
  done
  [ "$found" -eq 1 ] || args+=(--reasoning-effort "$effort")
  EXTRA_ARGS="${args[*]}"
}

load_profile() {
  local p="$1" ctx_override="${2:-}" effort_override="${3:-}"
  read_profile "$p" || return 1
  EFFORT_USED="profile default"
  case "$BACKEND" in
    llama.cpp) [ -f "$ROOT/$MODEL_FILE" ] || die "model file missing: $MODEL_FILE (run: ./download.sh $p)" ;;
    vmlx)
      [ -f "$ROOT/$MODEL_DIR/.verified" ] || die "model not downloaded/verified: $MODEL_DIR (run: ./download.sh $p; local models: ./link-model.sh $p <dir>)"
      [ -x "$VMLX" ] || die "vMLX runtime missing: tools/jang (run: ./setup.sh --models $p)" ;;
    *) die "profile $p: unknown BACKEND '$BACKEND'" ;;
  esac

  if [ -n "$ctx_override" ]; then
    [[ "$ctx_override" =~ ^[0-9]{1,9}$ ]] || die "context must be a whole number of tokens (at most 9 digits)"
    local ctx_value=$((10#$ctx_override))
    [ "$ctx_value" -ge 16384 ] && [ "$ctx_value" -le "$MAX_CTX" ] \
      || die "context must be between 16384 and $MAX_CTX tokens for $p"
    CTX="$ctx_value"
  fi

  if [ -n "$effort_override" ] && [ "$effort_override" != default ]; then
    case "$p" in
      fast|smart)
        case "$effort_override" in low|medium|high) ;; *) die "effort for $p must be low, medium, high, or default" ;; esac
        set_cli_effort "$effort_override"
        EFFORT_USED="$effort_override"
        ;;
      qwen4)
        case "$effort_override" in low|high|xhigh) ;; *) die "effort for $p must be low, high, xhigh, or default" ;; esac
        set_cli_effort "$effort_override"
        EFFORT_USED="$effort_override"
        ;;
      coder|jang-coder)
        case "$effort_override" in low|medium|xhigh) ;; *) die "effort for $p must be low, medium, xhigh, or default" ;; esac
        if [ "$p" = jang-coder ]; then
          EXTRA_ARGS="$(python3 - "$EXTRA_ARGS" "$effort_override" <<'PY'
import re, sys
args, count = re.subn(r'("reasoning_effort"\s*:\s*")[^"]*(")',
                     lambda match: match[1] + sys.argv[2] + match[2], sys.argv[1])
if count != 1:
    sys.exit("error: expected one reasoning_effort setting in the vMLX profile")
print(args)
PY
          )"
        else
          set_cli_effort "$effort_override"
        fi
        EFFORT_USED="$effort_override"
        ;;
      *) die "effort override is not supported for profile $p" ;;
    esac
  fi
}

cmd_stop() {
  local pid
  if pid=$(owned_pid); then
    # servers start in their own process group; stop helpers (vMLX) with it
    kill -- "-$pid" 2>/dev/null || kill "$pid"
    for _ in $(seq 1 60); do kill -0 -- "-$pid" 2>/dev/null || kill -0 "$pid" 2>/dev/null || break; sleep 1; done
    kill -0 "$pid" 2>/dev/null && die "process $pid did not exit"
    echo "stopped $pid"
  else
    echo "not running"
  fi
  rm -f "$PIDFILE" "$PROFILEFILE" "$CONTEXTFILE" "$EFFORTFILE"
}

cmd_start() {
  local p="${1:-}" ctx="${2:-}" effort="${3:-default}"
  [ -n "$p" ] || die "profile required"
  owned_pid >/dev/null && die "already running ($(cat "$PROFILEFILE")); use switch"
  # Match the server's specific IPv4 bind, not unrelated wildcard/IPv6 listeners.
  python3 - "$HOST" "$PORT" <<'PY' || die "cannot listen on $HOST:$PORT"
import socket
import sys

try:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((sys.argv[1], int(sys.argv[2])))
        listener.listen(1)
except OSError as exc:
    print(f"error: {exc}", file=sys.stderr)
    sys.exit(1)
PY
  load_profile "$p" "$ctx" "$effort"
  if [ "${LOCAL_LLM_AUTH:-0}" = 1 ]; then
    [ -s "$KEYFILE" ] || die "missing $KEYFILE (required when LOCAL_LLM_AUTH=1)"
  fi
  mkdir -p "$ROOT/run"
  set -m  # own process group, so stop can end the whole server tree
  if [ "$BACKEND" = vmlx ]; then
    # shellcheck disable=SC2086
    if [ "${LOCAL_LLM_AUTH:-0}" = 1 ]; then
      VLLM_API_KEY="$(cat "$KEYFILE")" HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
        nohup "$VMLX" serve "$ROOT/$MODEL_DIR" --served-model-name "$ALIAS" \
        --host $HOST --port $PORT --max-num-seqs 1 \
        --max-tokens 8192 --max-prompt-tokens $((CTX - 8192)) --timeout 900 \
        $EXTRA_ARGS </dev/null >"$LOG" 2>&1 &
    else
      HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
        nohup "$VMLX" serve "$ROOT/$MODEL_DIR" --served-model-name "$ALIAS" \
        --host $HOST --port $PORT --max-num-seqs 1 \
        --max-tokens 8192 --max-prompt-tokens $((CTX - 8192)) --timeout 900 \
        $EXTRA_ARGS </dev/null >"$LOG" 2>&1 &
    fi
  else
    local tmpl=(); [ -z "${CHAT_TEMPLATE:-}" ] || tmpl=(--chat-template-file "$ROOT/$CHAT_TEMPLATE")
    local auth_args=(); [ "${LOCAL_LLM_AUTH:-0}" != 1 ] || auth_args=(--api-key-file "$KEYFILE")
    # shellcheck disable=SC2086
    nohup llama-server ${tmpl[@]+"${tmpl[@]}"} ${auth_args[@]+"${auth_args[@]}"} \
      -m "$ROOT/$MODEL_FILE" --alias "$ALIAS" \
      --host $HOST --port $PORT \
      -c "$CTX" -np 1 -ngl all --flash-attn on --jinja \
      --cache-type-k "$CACHE_K" --cache-type-v "$CACHE_V" \
      --no-webui $EXTRA_ARGS </dev/null >"$LOG" 2>&1 &
  fi
  echo $! >"$PIDFILE"
  set +m
  echo "$p" >"$PROFILEFILE"
  echo "$CTX" >"$CONTEXTFILE"
  echo "$EFFORT_USED" >"$EFFORTFILE"
  for _ in $(seq 1 300); do
    kill -0 "$(cat "$PIDFILE")" 2>/dev/null || { tail -20 "$LOG" >&2; cmd_stop >/dev/null; die "server exited during load"; }
    if health | grep -q "\"$ALIAS\""; then echo "ready: $p ($ALIAS) at http://$HOST:$PORT/v1"; return 0; fi
    sleep 2
  done
  tail -20 "$LOG" >&2; cmd_stop >/dev/null; die "timed out waiting for readiness"
}

cmd_status() {
  local pid
  if pid=$(owned_pid); then
    echo "running: $(cat "$PROFILEFILE") pid=$pid"
    [ ! -f "$CONTEXTFILE" ] || echo "context: $(cat "$CONTEXTFILE") tokens"
    [ ! -f "$EFFORTFILE" ] || echo "effort: $(cat "$EFFORTFILE")"
    health | python3 -c "import sys,json;print('models:',[m['id'] for m in json.load(sys.stdin)['data']])" || echo "not healthy"
  else
    echo "stopped"
  fi
}

cmd_switch() {
  local p="${1:-}" ctx="${2:-}" effort="${3:-default}"
  [ -n "$p" ] || die "profile required"
  load_profile "$p" "$ctx" "$effort"
  if owned_pid >/dev/null; then
    # refuse while a request is being processed
    idle "$(owned_pid)" || die "active request in progress (or idle state unknown); retry when idle, or ./llm.sh stop"
    cmd_stop
  fi
  cmd_start "$p" "$ctx" "$effort"
}

model_size() {
  python3 - "$ROOT/manifest.json" "$1" <<'PY'
import json, sys
manifest = json.load(open(sys.argv[1]))
if sys.argv[2] not in manifest:
    print("local")  # locally trained/linked model (./link-model.sh), not in the download manifest
    sys.exit()
entry = manifest[sys.argv[2]]
total = sum(f["bytes"] for f in entry["files"]
            if f["file"].endswith((".gguf", ".safetensors")))
print(f"{total / 1_000_000_000:.1f} GB")
PY
}

choose_context() {
  local max="$1" default="$2" index=0 choice candidate
  local options=()
  for candidate in 16384 32768 65536 131072 204800 262144; do
    if [ "$candidate" -le "$max" ]; then options+=("$candidate"); fi
  done
  if [[ " ${options[*]} " != *" $max "* ]]; then options+=("$max"); fi
  echo "Context window (profile maximum: $max tokens):"
  for candidate in "${options[@]}"; do
    index=$((index + 1))
    if [ "$candidate" = "$default" ]; then
      printf '  %d) %s tokens (profile default)\n' "$index" "$candidate"
    else
      printf '  %d) %s tokens\n' "$index" "$candidate"
    fi
  done
  printf '  0) Enter a custom value\n'
  read -r -p "Choose context [default $default]: " choice || die "no context selection received"
  if [ -z "$choice" ]; then CONTEXT_CHOICE="$default"; return; fi
  if [ "$choice" = 0 ]; then
    read -r -p "Context tokens (16384-$max): " CONTEXT_CHOICE || die "no context selection received"
    [[ "$CONTEXT_CHOICE" =~ ^[0-9]{1,9}$ ]] || die "context must be a whole number of tokens (at most 9 digits)"
    local custom=$((10#$CONTEXT_CHOICE))
    [ "$custom" -ge 16384 ] && [ "$custom" -le "$max" ] || die "context must be between 16384 and $max tokens"
    CONTEXT_CHOICE="$custom"
    return
  fi
  [[ "$choice" =~ ^[0-9]{1,2}$ ]] || die "choose a listed context option"
  local selected=$((10#$choice))
  [ "$selected" -ge 1 ] && [ "$selected" -le "${#options[@]}" ] || die "choose a listed context option"
  CONTEXT_CHOICE="${options[$((selected - 1))]}"
}

choose_effort() {
  local p="$1" choice
  case "$p" in
    fast|smart) EFFORT_OPTIONS=(low medium high) ;;
    qwen4) EFFORT_OPTIONS=(low high xhigh) ;;
    coder|jang-coder) EFFORT_OPTIONS=(low medium xhigh) ;;
    *) EFFORT_CHOICE=default; echo "Reasoning effort: profile/model default"; return ;;
  esac
  echo "Reasoning effort:"
  local index=0 option
  for option in "${EFFORT_OPTIONS[@]}"; do
    index=$((index + 1))
    printf '  %d) %s\n' "$index" "$option"
  done
  printf '  0) Keep profile default\n'
  read -r -p "Choose effort [profile default]: " choice || die "no effort selection received"
  if [ -z "$choice" ] || [ "$choice" = 0 ]; then EFFORT_CHOICE=default; return; fi
  [[ "$choice" =~ ^[0-9]{1,2}$ ]] || die "choose a listed effort option"
  local selected=$((10#$choice))
  [ "$selected" -ge 1 ] && [ "$selected" -le "${#EFFORT_OPTIONS[@]}" ] || die "choose a listed effort option"
  EFFORT_CHOICE="${EFFORT_OPTIONS[$((selected - 1))]}"
}

cmd_menu() {
  local index=0 p choice state
  echo "Available models (size is the downloaded model weights):"
  for p in "${PROFILES[@]}"; do
    read_profile "$p"
    index=$((index + 1))
    if [ "$BACKEND" = vmlx ]; then
      state=$([ -f "$ROOT/$MODEL_DIR/.verified" ] && echo present || echo "not present")
    else
      state=$([ -f "$ROOT/$MODEL_FILE" ] && echo present || echo "not downloaded")
    fi
    printf '  %d) %-11s %-7s %s [%s]\n' "$index" "$p" "$(model_size "$p")" "$DESC" "$state"
  done
  printf '  0) Cancel\n'
  read -r -p "Choose model: " choice || die "no model selection received"
  [[ "$choice" =~ ^[0-9]{1,2}$ ]] || die "choose a listed model option"
  choice=$((10#$choice))
  [ "$choice" -ne 0 ] || { echo "cancelled"; return; }
  [ "$choice" -le "${#PROFILES[@]}" ] || die "choose a listed model option"
  p="${PROFILES[$((choice - 1))]}"
  read_profile "$p"
  choose_context "$MAX_CTX" "$CTX"
  choose_effort "$p"
  echo "Starting $p at $CONTEXT_CHOICE tokens (effort: $EFFORT_CHOICE)"
  cmd_switch "$p" "$CONTEXT_CHOICE" "$EFFORT_CHOICE"
}

router_pid() {
  [ -f "$ROUTER_PIDFILE" ] || return 1
  local pid; pid=$(cat "$ROUTER_PIDFILE")
  ps -p "$pid" -o command= 2>/dev/null | grep -Fq "router.py" || return 1
  echo "$pid"
}

cmd_router() {
  local sub="${1:-start}"; shift || true
  case "$sub" in
    start)
      router_pid >/dev/null && die "router already running (pid=$(cat "$ROUTER_PIDFILE"))"
      owned_pid >/dev/null && die "standalone server is running ($(cat "$PROFILEFILE")); run ./llm.sh stop first"
      local extra_router_args=()
      [ "${LOCAL_LLM_AUTH:-0}" != 1 ] || extra_router_args+=(--auth)
      mkdir -p "$ROOT/run"
      nohup python3 "$ROOT/router.py" --host "$HOST" --port "$PORT" ${extra_router_args[@]+"${extra_router_args[@]}"} "$@" </dev/null >"$ROUTER_LOG" 2>&1 &
      local rpid=$!
      echo "$rpid" >"$ROUTER_PIDFILE"
      for _ in $(seq 1 30); do
        kill -0 "$rpid" 2>/dev/null || { tail -20 "$ROUTER_LOG" >&2; rm -f "$ROUTER_PIDFILE"; die "router exited during startup"; }
        if curl -fs -m 2 "http://$HOST:$PORT/health" >/dev/null 2>&1; then
          echo "router ready at http://$HOST:$PORT/v1 (log: run/router.log)"
          return 0
        fi
        sleep 0.5
      done
      kill "$rpid" 2>/dev/null || true
      rm -f "$ROUTER_PIDFILE"
      tail -20 "$ROUTER_LOG" >&2; die "timed out waiting for router"
      ;;
    stop)
      local pid
      if pid=$(router_pid); then
        kill "$pid"
        for _ in $(seq 1 60); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
        kill -0 "$pid" 2>/dev/null && die "router process $pid did not exit"
        echo "stopped router $pid"
      else
        echo "router not running"
      fi
      rm -f "$ROUTER_PIDFILE"
      ;;
    status)
      local pid
      if pid=$(router_pid); then
        echo "router running: pid=$pid"
        curl -fs -m 2 "http://$HOST:$PORT/health" && echo
      else
        echo "router stopped"
      fi
      ;;
    *) die "usage: $0 router [start [--preload <spec>]|stop|status]" ;;
  esac
}

case "${1:-}" in
  ""|menu) cmd_menu ;;
  start) cmd_start "${2:-}" "${3:-}" "${4:-default}" ;;
  stop) cmd_stop ;;
  status) cmd_status ;;
  switch) cmd_switch "${2:-}" "${3:-}" "${4:-default}" ;;
  router) shift; cmd_router "$@" ;;
  *) die "usage: $0 [menu] | {start|switch} <profile> [context] [effort] | {stop|status} | router [start|stop|status]" ;;
esac
