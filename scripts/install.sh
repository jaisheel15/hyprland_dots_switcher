#!/usr/bin/env bash
# Install dotswitch for your user: the code goes to ~/.local/lib/dotswitch, the command to ~/.local/bin.
#   scripts/install.sh            install or update
#   scripts/install.sh --uninstall  remove the command and code (your profiles and backups are kept)
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
LIB="${XDG_DATA_HOME:-$HOME/.local/share}/../lib/dotswitch"
LIB="$(realpath -m "$LIB")"
BIN="$HOME/.local/bin"

if [[ "${1:-}" == "--uninstall" ]]; then
  rm -f "$BIN/dotswitch"
  [[ -d "$LIB/dotswitch" ]] && rm -r "$LIB/dotswitch"
  echo "removed the dotswitch command. Profiles and backups are still in ${XDG_DATA_HOME:-$HOME/.local/share}/dotswitch"
  exit 0
fi

python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || { echo "dotswitch needs Python 3.11+" >&2; exit 1; }
mkdir -p "$LIB" "$BIN"
[[ -d "$LIB/dotswitch" ]] && rm -r "$LIB/dotswitch"
cp -r "$REPO/dotswitch" "$LIB/dotswitch"
find "$LIB/dotswitch" -name __pycache__ -type d -prune -exec rm -r {} +
cat > "$BIN/dotswitch" <<WRAP
#!/bin/sh
PYTHONPATH="$LIB\${PYTHONPATH:+:\$PYTHONPATH}" exec python3 -P -m dotswitch "\$@"
WRAP
chmod +x "$BIN/dotswitch"
echo "installed: $BIN/dotswitch"
case ":$PATH:" in *":$BIN:"*) ;; *) echo "note: $BIN is not in your PATH" ;; esac
