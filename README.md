# categorize-for-banktivity

A small Mac tool that categorizes the uncategorized **withdrawals** in the
[Banktivity](https://www.iggsoftware.com/banktivity/) accounts you choose. It uses
your own rules first, then your past categorizations, then Claude with web search.
Anything it isn't sure about goes to a review page in your browser, where you decide.

**Deposits are never touched.**

> **Experimental. Back up first.** This tool writes directly to your Banktivity
> document, through a third-party connector. Before letting it write, make a backup
> (in Banktivity: File > Back Up). The tool also copies your document before every
> write (see Backups below), and your first run is always a dry run that changes
> nothing.

Not affiliated with or endorsed by IGG Software, the maker of Banktivity.
"Banktivity" is their trademark.

## How it decides

0. **Your rules.** If the payee contains the text of one of your saved rules, that
   category is used at 100% confidence.
1. **Your history.** It looks at how you categorized the same payee (or a
   near-identical payee name) before. Consistent history means high confidence.
2. **Claude + web search.** If history doesn't settle it, Claude looks the merchant
   up and picks the best of *your* expense categories, with a confidence score.
3. **You.** A page opens in your browser. Rows under 75% are left blank with a
   one-click suggestion; rows at 75%+ are pre-filled. Nothing is written until you
   click **Apply to Banktivity…** and confirm. (If every row is 75%+, it applies
   without asking.)

On the review page:

- **Save as rule** turns your decision into a rule: "payee contains *this text* →
  this category". Shorten the text to catch more variants, or blank it for no rule.
- **Accounts as well as categories.** You can type an account name instead of a
  category, for example a "Reimbursable" account for charges you'll bill to someone
  else. The charge becomes a transfer to that account. Claude never suggests
  accounts; only you choose them.
- **Return never submits.** Only the Apply button does, after showing you how many
  payees, transactions and rules it is about to write.

Blank rows are skipped and come back next run. Splits, transfers and credit-card
payments are left alone.

## What you need

- A Mac with [Banktivity](https://www.iggsoftware.com/banktivity/) and Python 3
  (`brew install python`).
- [banktivity-swift-mcp](https://github.com/sflinter/banktivity-swift-mcp) by Steve
  Flinter (MIT-licensed), which this tool uses to read and write your Banktivity
  document:

  ```bash
  brew install sflinter/tap/banktivity-swift-mcp
  ```

- An [Anthropic API key](https://console.anthropic.com/). Lookups are billed to
  your own account.

## Setup

```bash
git clone https://github.com/lessig/categorize-for-banktivity.git
cd categorize-for-banktivity
bash check_dependencies.sh
```

`check_dependencies.sh` creates a Python environment at
`~/.venvs/categorize-for-banktivity` and tells you what's missing.

Give it your API key in either of two ways:

- set `ANTHROPIC_API_KEY` in your shell environment, or
- put `ANTHROPIC_API_KEY=sk-ant-...` in
  `~/Library/Application Support/categorize-for-banktivity/.env`.

## Run it

Double-click `Categorize Transactions.command`, or:

```bash
~/.venvs/categorize-for-banktivity/bin/python3 categorize.py --accounts
```

Options:

- `--accounts`: choose which accounts to work on (shown automatically on first run)
- `--since 2025-01-01`: only transactions on or after a date
- `--dry-run`: go through everything, write nothing
- `--undo`: put every transaction from the most recent run back to Uncategorized,
  and remove the rules that run saved. Run it again to undo the run before that.
  Anything you've changed by hand since that run is left alone.

Banktivity can stay open while the tool reads and you review. When it's time to
save, the tool asks you to quit Banktivity (the connector won't write to a
document the app has open), then reopens it when done.

## Backups, and how to go back

Before every real write (a normal run or `--undo`), right after Banktivity has been
quit, the tool copies your whole Banktivity document to
`~/Library/Application Support/categorize-for-banktivity/backups/<date time>/`. It keeps the 5 newest and deletes older ones. If the
backup fails, nothing is written. Dry runs make no backup.

- **For an ordinary mistake, use `--undo`.** It reverses one run inside your live
  document, so sync is unaffected.
- **For a disaster:**
  1. Quit Banktivity.
  2. Open the backup in Banktivity with File > Open. It opens as a separate
     document; check it there.
  3. **Don't** copy a backup over the original document in
     `~/Library/Group Containers/...`. Banktivity's sync would fight it.
  4. If the backup must become your synced document again, use Banktivity's own
     sync settings (see Banktivity's help).
- **Not yet tested:** opening a backup in the Banktivity app itself. A backup has
  been checked by reading it with banktivity-mcp, which found the same accounts
  and transactions as the original.

## Your data and privacy

- **Where your data is kept.** Your chosen accounts, rules, cached Claude answers
  and change logs are kept in
  `~/Library/Application Support/categorize-for-banktivity/`, outside the code
  folder, so they can't be committed to git by accident. Set `CATEGORIZER_DATA_DIR`
  to keep them somewhere else.
- **What goes to Anthropic.** For payees that your rules and history can't
  settle, it sends Anthropic:
  - the payee name, amount, account name and a few dates;
  - the names of your expense categories.

  These go under your own API key and account. Nothing is sent anywhere else, and
  the author receives nothing.
- **No telemetry.** The tool has none.

## Settings

| Environment variable | What it does |
|---|---|
| `ANTHROPIC_API_KEY` | Your Anthropic key |
| `CATEGORIZER_MODEL` | Claude model to use (default `claude-opus-5`) |
| `CATEGORIZER_DATA_DIR` | Where your rules, cache and logs live |
| `BANKTIVITY_MCP` | Path to `banktivity-mcp`, if it isn't on your PATH |

To use a Banktivity document other than the one found automatically, add
`"vault_path": "/path/to/file.bank8"` to `config.json` in the data folder.

Rules are a plain JSON list in `rules.json` in the data folder; see
`rules.example.json`. Longest matching text wins.

## Known limits

- **Sync to other devices is unconfirmed.** Changes are made through
  banktivity-swift-mcp, not through Banktivity itself, and whether they sync to
  Banktivity on your other devices has not been confirmed. Check on another device
  after your first real run.
- **Rules run only when you run the tool.** They are kept by this tool, not as
  Banktivity import rules, so they don't apply when transactions are imported.
  banktivity-swift-mcp currently creates import-rule templates with "fixed amount"
  turned on, which could split imported charges wrongly.

## No support, no warranty

This is a personal tool shared as-is, free and non-commercially, under the MIT
License (see `LICENSE`). There is no paid version and no paid support. Issues and
pull requests are welcome, but may not get a reply.
