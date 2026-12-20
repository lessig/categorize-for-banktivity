# categorize-for-banktivity

Public, MIT-licensed copy of a tool that categorizes uncategorized Banktivity
withdrawals. The pipeline is:

1. local rules;
2. payee history;
3. Claude with web search;
4. a browser review page;
5. `recategorize_transaction` through banktivity-swift-mcp.

See README.md.

## Ground rules for this copy

- **No personal data, ever.** That means no account names, payees, rules, logs, API
  keys or file paths from anyone's machine. User data lives in `DATA_DIR`
  (`~/Library/Application Support/categorize-for-banktivity`), never in this folder.
- **Never categorize deposits** (`amount >= 0`). The check happens at fetch and again
  at apply.
- **Keep it non-commercial.** No telemetry, no payment links, no paid features.
- **First run is forced dry.** `config.json` gets `first_run_done` only after a
  completed dry run.

## Key technical facts

- **mcp 2.x:** check `result.is_error`, not `isError`.
- **One session:** a single `banktivity-mcp` session runs in a background thread.
  `Banktivity.call()` is synchronous; it reconnects and retries once if the
  connection drops.
- **Write guard:** banktivity-mcp refuses writes while Banktivity.app has the
  document open, so the tool waits for the user to quit the app.
- **Account filtering:** `get_uncategorized_transactions` ignores `account_id`, so
  the tool filters on `lineItems[0].accountId` itself.
- **Account targets:** `recategorize_transaction` accepts any account's id as
  `category_id`. That is how assigning a charge to an account works.
- **Undo:** `--undo` deletes the line item the tool added (`delete_line_item`),
  which returns the transaction to Uncategorized. Transactions changed since the run
  are skipped.
- **Review-page JS:** the page's JavaScript lives inside a Python f-string, so write
  `\\n` there, not `\n`.

- **Backups**: `backup_vault()` copies the whole .bank8 package to `~/Library/Application Support/categorize-for-banktivity/backups/<stamp>/` right after Banktivity is quit and before any write (run and --undo), keeps 5, and exits if the copy fails. Verified 2026-12-20: rotation keeps 5; a backup read through banktivity-mcp matched the live vault (74 accounts, 1803 uncategorized). Restoring is File > Open in Banktivity, never copying over the synced vault. Not yet tested in the app.

## Files

- `categorize.py`: the whole tool.
- `Categorize Transactions.command`: double-click launcher.
- `check_dependencies.sh`: creates the venv at `~/.venvs/categorize-for-banktivity`
  and checks for banktivity-mcp, the Banktivity document and the API key.
- `rules.example.json`, `requirements.txt`, `LICENSE`, `.gitignore`.

## Last Updated

2026-12-20
