# Shared profile resolver; callers set ROOT before sourcing this file.
resolve_profile() {
  local name="$1"
  case "$name" in
    fast|lite|medium|qwen4|cosmos2|coder|smart|long|max|jang-coder|imodel|imodel-small)
      PROFILE_DIR="$ROOT/profiles"
      PROFILE_MANIFEST="$ROOT/manifest.json"
      ;;
    *) echo "error: unknown profile '$name'" >&2; return 1 ;;
  esac
  [ -f "$PROFILE_DIR/$name.env" ] || {
    echo "error: profile file missing: $PROFILE_DIR/$name.env" >&2; return 1;
  }
}
