#!/usr/bin/env bash
# Usage: ./link-model.sh <profile> <mlx-model-dir>
# Makes a locally trained MLX model (e.g. a fused fine-tune) servable by a vMLX profile without
# copying weights: creates the profile's MODEL_DIR under models/ (git-ignored) with one symlink per
# source file, checks the layout, and marks it verified. Re-run to point at a new model.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
. "$ROOT/profile.sh"
die() { echo "error: $*" >&2; exit 1; }
[ $# -eq 2 ] || die "usage: $0 <profile> <mlx-model-dir>"
P="$1"; SRC="$(cd "$2" 2>/dev/null && pwd)" || die "no such directory: $2"
resolve_profile "$P"
BACKEND=llama.cpp; MODEL_DIR=
# shellcheck disable=SC1090
. "$PROFILE_DIR/$P.env"
# shellcheck disable=SC1090
[ ! -f "$PROFILE_DIR/$P.local.env" ] || . "$PROFILE_DIR/$P.local.env"
[ "$BACKEND" = vmlx ] && [ -n "$MODEL_DIR" ] || die "profile $P is not a vMLX profile"
python3 - "$SRC" <<'PY' || exit 1
import json, pathlib, sys
src = pathlib.Path(sys.argv[1])
cfg = src / "config.json"
if not cfg.is_file():
    sys.exit(f"error: {src} has no config.json (not an MLX model directory)")
json.loads(cfg.read_text())
idx = src / "model.safetensors.index.json"
shards = sorted({src / f for f in json.loads(idx.read_text())["weight_map"].values()}) if idx.is_file() \
    else sorted(src.glob("*.safetensors"))
missing = [s.name for s in shards if not s.is_file()]
if not shards or missing:
    sys.exit(f"error: missing safetensors weights in {src}: {missing or 'none found'}")
if not (src / "tokenizer.json").is_file() and not (src / "tokenizer.model").is_file():
    sys.exit(f"error: {src} has no tokenizer")
PY
DEST="$ROOT/$MODEL_DIR"
case "$DEST" in "$ROOT"/models/*) ;; *) die "MODEL_DIR must be under models/: $MODEL_DIR" ;; esac
if [ -e "$DEST" ]; then
  # only replace a directory this script created: symlinks plus the .verified marker
  [ -z "$(find "$DEST" -mindepth 1 ! -type l ! -name .verified -print -quit)" ] \
    || die "$MODEL_DIR exists and holds real files; remove it yourself if it should be replaced"
  rm -rf "$DEST"
fi
mkdir -p "$DEST"
for f in "$SRC"/*; do ln -s "$f" "$DEST/"; done
date -u +%Y-%m-%dT%H:%M:%SZ >"$DEST/.verified"
echo "linked $MODEL_DIR -> $SRC"
echo "start it with: ./llm.sh switch $P"
