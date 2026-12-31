#!/usr/bin/env bash
# Keyboard launcher helper for OpenBox (rofi/wofi/dmenu).
set -euo pipefail

picker="${1:-rofi}"
data_dir="${OPENBOX_DATA_DIR:-$HOME/.local/share/openbox-game-launcher}"
port_file="$data_dir/server.port"
token_file="$data_dir/server.token"

if [[ ! -f "$port_file" ]]; then
  echo "OpenBox is not running. Start the web UI first." >&2
  exit 1
fi

port="$(cat "$port_file")"
token=""
if [[ -f "$token_file" ]]; then
  token="$(cat "$token_file")"
fi

# One prompt helper for every question, so `openbox-launcher.sh wofi` and
# `openbox-launcher.sh dmenu` never fall back to rofi. A cancelled prompt is
# an exit 1 from the picker, which is "no selection", not an error.
prompt() {
  local label="$1"
  case "$picker" in
    rofi) rofi -dmenu -i -p "$label" ;;
    wofi) wofi --dmenu --insensitive --prompt "$label" ;;
    *) dmenu -i -p "$label" ;;
  esac
}

# /api/v2 is the live surface: the unversioned /api/launcher/menu and
# /api/launch this script used to call are retired (ADR 0091/0099), so every
# request failed with 404 against the Rust server and 410 against Python.
menu=$(
  curl -fsS -H "X-OpenBox-Token: $token" "http://127.0.0.1:${port}/api/v2/launcher/menu" \
    | python3 -c 'import json,sys; print("\n".join("{}\t{}".format(row.get("id",""), row.get("label","")) for row in json.load(sys.stdin).get("items",[])))'
)

if [[ -z "$menu" ]]; then
  echo "Launcher menu is empty." >&2
  exit 1
fi

selection="$(printf '%s\n' "$menu" | prompt OpenBox || true)"
[[ -n "$selection" ]] || exit 0
id="${selection%%$'\t'*}"

case "$id" in
  bigbox) xdg-open "http://127.0.0.1:${port}/?deeplink=bigbox&token=${token}" ;;
  settings) xdg-open "http://127.0.0.1:${port}/?deeplink=settings&token=${token}" ;;
  search)
    query="$(prompt 'Search games' 2>/dev/null || true)"
    [[ -n "$query" ]] && xdg-open "http://127.0.0.1:${port}/?deeplink=search&q=$(python3 -c "import urllib.parse,sys; print(urllib.parse.quote(sys.argv[1]))" "$query")&token=${token}"
    ;;
  launch:*)
    game_id="${id#launch:}"
    # json.dumps, not shell interpolation: an id carrying a quote, a backslash
    # or a UUID used to produce invalid JSON -- or extra keys -- in the body.
    # A decimal id is the legacy index and a string id stays a stable id, the
    # same rule pkg/parity/parity_deeplinks.py applies.
    payload="$(python3 -c 'import json,sys
value = sys.argv[1]
print(json.dumps({"id": int(value)} if (value.isascii() and value.isdigit()) else {"game_id": value}))' "$game_id")"
    curl -fsS -X POST -H "Content-Type: application/json" -H "X-OpenBox-Token: $token" \
      -d "$payload" "http://127.0.0.1:${port}/api/v2/launch" >/dev/null
    ;;
  *)
    xdg-open "http://127.0.0.1:${port}/?token=${token}"
    ;;
esac
