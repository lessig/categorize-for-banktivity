#!/bin/zsh
# Double-click to categorize uncategorized Banktivity transactions.
DIR="$(cd "$(dirname "$0")" && pwd)"
bash "$DIR/check_dependencies.sh" --quiet || { read -r "?Press Enter to close..."; exit 1; }
"$HOME/.venvs/categorize-for-banktivity/bin/python3" "$DIR/categorize.py" "$@"
echo
read -r "?Press Enter to close..."
