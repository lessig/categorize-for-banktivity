#!/bin/bash
# Checks (and on first run, creates) everything categorize.py needs.
# Usage: bash check_dependencies.sh [--quiet]
QUIET=$1
say() { [ "$QUIET" = "--quiet" ] || echo "$@"; }
DIR="$(cd "$(dirname "$0")" && pwd)"
VENV="$HOME/.venvs/categorize-for-banktivity"
DATA="${CATEGORIZER_DATA_DIR:-$HOME/Library/Application Support/categorize-for-banktivity}"
ok=1

chmod +x "$DIR/categorize.py" "$DIR/Categorize Transactions.command"

command -v python3 >/dev/null || { echo "✗ python3 not found (brew install python)"; exit 1; }
say "✓ python3: $(python3 --version)"

if [ ! -x "$VENV/bin/python3" ]; then
    echo "Creating virtual environment at $VENV …"
    python3 -m venv "$VENV" || exit 1
fi
if ! "$VENV/bin/python3" -c "import anthropic, mcp, dotenv" 2>/dev/null; then
    echo "Installing Python packages …"
    "$VENV/bin/pip" install -q -r "$DIR/requirements.txt" || exit 1
fi
say "✓ Python packages (anthropic, mcp, python-dotenv) in $VENV"

if [ -n "$BANKTIVITY_MCP" ] || command -v banktivity-mcp >/dev/null || [ -x /opt/homebrew/bin/banktivity-mcp ]; then
    say "✓ banktivity-mcp"
else
    echo "✗ banktivity-mcp not found. Install it with:"
    echo "    brew install sflinter/tap/banktivity-swift-mcp"
    ok=0
fi

VAULTS="$HOME/Library/Group Containers/group.com.iggsoftware.banktivity.library/IGGFinance/production/Documents"
if grep -q '"vault_path"' "$DATA/config.json" 2>/dev/null || ls -d "$VAULTS"/*/*.bank8 >/dev/null 2>&1; then
    say "✓ Banktivity document found"
else
    echo "✗ No Banktivity document in $VAULTS"
    echo "  (open Banktivity once, or set \"vault_path\" in $DATA/config.json)"
    ok=0
fi

if [ -n "$ANTHROPIC_API_KEY" ] || grep -q "^ANTHROPIC_API_KEY=." "$DATA/.env" 2>/dev/null; then
    say "✓ ANTHROPIC_API_KEY"
else
    echo "✗ No ANTHROPIC_API_KEY. Set it in your environment, or put"
    echo "  ANTHROPIC_API_KEY=... in \"$DATA/.env\""
    ok=0
fi

[ $ok = 1 ] && say "✓ All dependencies verified" || exit 1
