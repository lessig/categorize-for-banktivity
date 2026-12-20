#!/usr/bin/env python3
"""
Categorize uncategorized Banktivity transactions in the accounts you choose.

For each uncategorized withdrawal (deposits are never touched):
  1. Look at how you categorized the same payee before (pattern match on history).
  2. If that doesn't settle it, ask Claude (with web search) what the merchant is
     and which of your categories fits.
  3. Anything at 75%+ confidence is pre-approved; everything else goes to a small
     web page where you pick the category. Nothing is written until you click Apply
     on that page (unless every item is 75%+, in which case they're applied directly).

Usage:
    python3 categorize.py                 # run on your saved accounts
    python3 categorize.py --accounts      # choose which accounts first
    python3 categorize.py --dry-run       # show everything, write nothing
    python3 categorize.py --since 2025-01-01
    python3 categorize.py --undo          # reverse the most recent run

Your first run is always a dry run. Back up your Banktivity document before
letting it write. See README.md.

Copyright (c) 2026 Lawrence Lessig. MIT License (see LICENSE).
Not affiliated with or endorsed by IGG Software, maker of Banktivity.
"""

import argparse
import asyncio
import csv
import html
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import webbrowser
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from dotenv import load_dotenv
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

# Your own data (chosen accounts, rules, cached answers, logs, API key) lives outside the
# code folder, so it can never be committed to git by accident.
DATA_DIR = Path(os.environ.get("CATEGORIZER_DATA_DIR",
                               Path.home() / "Library/Application Support/categorize-for-banktivity"))
CONFIG_FILE = DATA_DIR / "config.json"          # which accounts to run on
LLM_CACHE_FILE = DATA_DIR / "llm_cache.json"    # Claude's answers, so re-runs don't re-search
RULES_FILE = DATA_DIR / "rules.json"            # your saved rules: payee text -> category
LOG_DIR = DATA_DIR / "logs"                     # CSV of every change made, for undo
UNDONE_FILE = LOG_DIR / "undone.json"          # runs already undone with --undo
ENV_FILE = DATA_DIR / ".env"                    # optional: ANTHROPIC_API_KEY=...

BANKTIVITY_CMD = (os.environ.get("BANKTIVITY_MCP") or shutil.which("banktivity-mcp")
                  or "/opt/homebrew/bin/banktivity-mcp")
# Banktivity's synced vault lives in the app's group container.
VAULTS_DIR = Path.home() / ("Library/Group Containers/group.com.iggsoftware.banktivity.library"
                            "/IGGFinance/production/Documents")


def find_vault():
    """config.json "vault_path" if set; otherwise the most recently changed synced vault."""
    configured = load_json(CONFIG_FILE, {}).get("vault_path")
    if configured:
        return configured
    vaults = sorted(VAULTS_DIR.glob("*/*.bank8"),
                    key=lambda p: (p / "StoreContent" / "core.sql-wal").stat().st_mtime
                    if (p / "StoreContent" / "core.sql-wal").exists() else 0)
    if not vaults:
        sys.exit(f"No Banktivity vault found in {VAULTS_DIR}.\n"
                 f'Set "vault_path" in {CONFIG_FILE} to your .bank8 file.')
    return str(vaults[-1])


def banktivity_is_open():
    return subprocess.run(["pgrep", "-x", "Banktivity"], capture_output=True).returncode == 0


def wait_for_banktivity_closed():
    """banktivity-mcp refuses to write while the app has the vault open (writing under a
    running, syncing app could corrupt it). Returns True if we asked you to quit it."""
    if not banktivity_is_open():
        return False
    print("\nBanktivity is open. Changes can only be saved while it's closed.")
    while banktivity_is_open():
        input("Quit Banktivity (⌘Q), then press Enter here… ")
    return True


def backup_vault(vault):
    """Copy the whole Banktivity document before anything is written, keeping the last few.
    Call only after Banktivity has been quit, so the copy is complete and consistent."""
    src = Path(vault)
    dest = BACKUP_DIR / datetime.now().strftime("%Y-%m-%d %H-%M-%S") / src.name
    print(f"Backing up your Banktivity document to {dest.parent} …")
    try:
        shutil.copytree(src, dest)
    except Exception as e:  # noqa: BLE001 - never write without a backup
        sys.exit(f"Backup failed ({e}). Nothing was written to Banktivity.")
    for old in sorted(p for p in BACKUP_DIR.iterdir() if p.is_dir())[:-BACKUP_KEEP]:
        shutil.rmtree(old)
    return dest

# Before every real write, the whole document is copied here. The newest BACKUP_KEEP are kept.
BACKUP_DIR = DATA_DIR / "backups"
BACKUP_KEEP = 5

MODEL = os.environ.get("CATEGORIZER_MODEL", "claude-opus-5")
THRESHOLD = 0.75

# Credit-card payments and the like: these are transfers, not expenses.
SKIP_PAYEES = re.compile(
    r"credit card payment|payment received|online payment|autopay|payment thank you",
    re.IGNORECASE,
)


# ---------------------------------------------------------------- Banktivity

class Banktivity:
    """Keeps one banktivity-mcp session open in a background thread; call() is synchronous."""

    def __init__(self, vault):
        self.vault = vault
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self._start()

    def _start(self):
        self.ready = threading.Event()
        self.stop = None
        self.error = None
        asyncio.run_coroutine_threadsafe(self._run(), self.loop)
        self.ready.wait()
        if self.error:
            raise self.error

    async def _run(self):
        params = StdioServerParameters(command=BANKTIVITY_CMD,
                                       env={"BANKTIVITY_FILE_PATH": self.vault})
        try:
            with open(os.devnull, "w") as quiet:
                async with stdio_client(params, errlog=quiet) as (r, w):
                    async with ClientSession(r, w) as session:
                        await session.initialize()
                        self.session = session
                        self.stop = asyncio.Event()
                        self.ready.set()
                        await self.stop.wait()
        except BaseException as e:  # noqa: BLE001 - surface startup failures to the caller
            if not self.ready.is_set():
                self.error = e
                self.ready.set()

    def call(self, tool, **kwargs):
        try:
            fut = asyncio.run_coroutine_threadsafe(self.session.call_tool(tool, kwargs), self.loop)
            result = fut.result(timeout=600)
        except Exception as e:  # noqa: BLE001
            # banktivity-mcp occasionally dies mid-run ("Connection closed").
            # Every call here is safe to repeat, so restart it and try once more.
            print(f"  (Banktivity connection dropped: {e} — reconnecting)")
            self.close()
            self._start()
            fut = asyncio.run_coroutine_threadsafe(self.session.call_tool(tool, kwargs), self.loop)
            result = fut.result(timeout=600)
        text = result.content[0].text if result.content else "null"
        if result.is_error:
            raise RuntimeError(f"{tool}: {text}")
        return json.loads(text)

    def close(self):
        if self.stop:
            self.loop.call_soon_threadsafe(self.stop.set)


# ---------------------------------------------------------------- Helpers

def load_json(path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    path.write_text(json.dumps(data, indent=2, sort_keys=True))


def normalize(payee):
    """Reduce a bank payee string to something comparable across transactions.
    'SQ *BLUE BOTTLE #123 CAMBRIDGE' and 'Blue Bottle' both become 'blue bottle ...'."""
    s = payee.lower()
    s = re.sub(r"^(sq|tst|sp|pp|paypal|pos|ach|dd|debit|purchase|py|clip mx)\s*\*\s*", "", s)
    s = re.sub(r"\*\s*\w+$", "", s)            # trailing "*AB12345" order codes
    s = re.sub(r"[#\d]+", " ", s)              # store numbers, dates, ids
    s = re.sub(r"[^a-z& ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def key_words(norm):
    """First two meaningful words: the fallback key for fuzzy payee matching."""
    words = [w for w in norm.split() if len(w) > 1 and w not in {"the", "inc", "llc", "co"}]
    return " ".join(words[:2])


def money(x):
    return f"-${abs(x):,.2f}" if x < 0 else f"${x:,.2f}"


# ---------------------------------------------------------------- Step 0: accounts

def choose_accounts_ui(accounts, current):
    """Show a checkbox page of accounts; return the chosen account ids."""
    by_type = defaultdict(list)
    for a in accounts:
        by_type[a["accountType"]].append(a)
    sections = []
    for kind in sorted(by_type):
        rows = "".join(
            f'<label><input type="checkbox" name="acct" value="{a["id"]}"'
            f'{" checked" if a["id"] in current else ""}> {html.escape(a["name"])}'
            f'{" <em>(hidden)</em>" if a.get("hidden") else ""}</label>'
            for a in sorted(by_type[kind], key=lambda a: a["name"].lower()))
        sections.append(f"<fieldset><legend>{html.escape(kind)}</legend>{rows}</fieldset>")
    page = PAGE.format(title="Choose accounts", body=f"""
      <h1>Which accounts should the categorizer work on?</h1>
      <p>Your choice is saved. Run with <code>--accounts</code> to change it later.</p>
      <form method="post">{''.join(sections)}
        <p><button type="submit">Save and continue</button></p></form>""")
    form = serve_once(page)
    return [int(x) for x in form.get("acct", [])]


# ---------------------------------------------------------------- Rules

def match_rule(title, rules):
    """A rule matches when the payee contains its text (case doesn't matter). Longest text wins."""
    hits = [r for r in rules if r["contains"].lower() in title.lower()]
    if not hits:
        return None
    r = max(hits, key=lambda r: len(r["contains"]))
    return {"category": r["category"], "confidence": 1.0, "source": "rule",
            "reason": f"Your rule: payee contains “{r['contains']}”", "rule": r["contains"]}


def suggest_rule_text(title):
    """'Sq *Corner Bakery Springfield' -> 'Corner Bakery Springfield';
    'Streamco* AB12345' -> 'Streamco'. Cut before store numbers and order codes."""
    s = re.sub(r"^(sq|tst|sp|pp|py|dp|clip mx)\s*\*\s*", "", title, flags=re.IGNORECASE)
    s = re.split(r"[#*\d]", s)[0].strip(" -,.")
    return s if len(s) >= 4 else title.strip()


# ---------------------------------------------------------------- Step 1: history

def build_history(bt):
    """payee (normalized) -> Counter of expense categories, plus the same keyed by first two words."""
    print("Reading your categorization history…")
    summary = bt.call("get_payee_category_summary", min_transactions=1)
    exact, fuzzy = defaultdict(Counter), defaultdict(Counter)
    for p in summary:
        norm = normalize(p["title"])
        if not norm:
            continue
        for c in p["categories"]:
            if c["categoryPath"].startswith("E:"):      # withdrawals only get expense categories
                exact[norm][c["categoryPath"]] += c["count"]
                fuzzy[key_words(norm)][c["categoryPath"]] += c["count"]
    return exact, fuzzy


def guess_from_history(title, exact, fuzzy):
    norm = normalize(title)
    for table, key, how in ((exact, norm, "same payee"), (fuzzy, key_words(norm), "similar payee")):
        counts = table.get(key)
        if not counts:
            continue
        total = sum(counts.values())
        cat, n = counts.most_common(1)[0]
        share = n / total
        # One or two prior examples are weaker evidence than many.
        conf = share * min(1.0, 0.7 + 0.1 * total)
        if how == "similar payee":
            conf *= 0.9
        others = ", ".join(f"{c} ×{k}" for c, k in counts.most_common(4)[1:])
        reason = f"History ({how}): {cat} {n} of {total} times" + (f"; also {others}" if others else "")
        return {"category": cat, "confidence": round(conf, 2), "reason": reason, "source": "history"}
    return None


# ---------------------------------------------------------------- Step 2: Claude + web search

LLM_SYSTEM = """You categorize personal credit-card and bank transactions into the user's own \
Banktivity expense categories. You are given a raw payee string. Use web search when you don't \
already know what the merchant is. Then pick the single best category from the list provided — \
the exact path string, nothing invented. Be honest about confidence: 90+ only if the merchant is \
clear and exactly one category fits; below 75 if the merchant is unclear or several categories \
could fit (e.g. a person's name, Zelle/Venmo, Amazon, a generic store).

Reply with only a JSON object:
{"merchant": "what this business is, in a few words", "category": "E:...", "confidence": 0-100, \
"reason": "one short sentence"}"""


def ask_claude(client, categories_text, group, hints):
    example = group[0]
    prompt = (f"Payee: {example['title']}\n"
              f"Amount: {money(example['amount'])} (withdrawal)\n"
              f"Account: {example['accountName']}\n"
              f"Dates seen: {', '.join(sorted({t['date'] for t in group})[:5])}\n")
    if hints:
        prompt += f"Loose matches in the user's history: {hints}\n"
    try:
        response = client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "low"},
            system=[{"type": "text", "text": LLM_SYSTEM},
                    {"type": "text", "text": "The user's expense categories:\n" + categories_text,
                     "cache_control": {"type": "ephemeral"}}],
            tools=[{"type": "web_search_20260209", "name": "web_search", "max_uses": 3}],
            messages=[{"role": "user", "content": prompt}],
        )
        text = "".join(b.text for b in response.content if b.type == "text")
        found = re.findall(r"\{.*\}", text, re.DOTALL)
        answer = json.loads(found[-1])
        return {"category": answer.get("category"),
                "confidence": float(answer.get("confidence", 0)) / 100,
                "merchant": answer.get("merchant", ""),
                "reason": "Claude: " + answer.get("reason", ""),
                "source": "claude"}
    except Exception as e:  # noqa: BLE001 - one bad lookup shouldn't stop the run
        return {"category": None, "confidence": 0, "merchant": "",
                "reason": f"Claude lookup failed: {e}", "source": "error"}


# ---------------------------------------------------------------- Step 3: review page

PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>{title}</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
 body{{font:15px -apple-system,system-ui,sans-serif;margin:24px;color:#222;background:#fafafa}}
 h1{{font-size:20px}} h2{{font-size:17px;margin-top:28px}}
 fieldset{{border:1px solid #ddd;margin:10px 0;padding:8px 12px;background:#fff}}
 fieldset label{{display:inline-block;width:320px;padding:2px 0}}
 table{{border-collapse:collapse;width:100%;background:#fff}}
 td,th{{border-bottom:1px solid #eee;padding:6px 8px;text-align:left;vertical-align:top}}
 th{{background:#f0f0f0;font-weight:600}}
 .amt{{text-align:right;white-space:nowrap}} .why{{color:#666;font-size:13px}}
 input[type=text]{{width:100%;min-width:220px;padding:4px;font-size:14px}}
 .conf{{font-size:12px;padding:1px 6px;border-radius:8px;background:#eee;white-space:nowrap}}
 .hi{{background:#d8f3dc}} .lo{{background:#ffe5d9}}
 button{{font-size:16px;padding:8px 18px}}
 button.use{{font-size:12px;padding:2px 8px;margin-top:4px;cursor:pointer}}
</style></head><body>{body}</body></html>"""


def review_ui(groups, categories, accounts):
    """groups: list of dicts with payee, txns, guess. Returns {group_index: category or ''}."""
    datalist = ("".join(f'<option value="{html.escape(a)}">account</option>' for a in accounts)
                + "".join(f'<option value="{html.escape(c)}">' for c in categories))

    def rows(indexes):
        out = []
        for i in indexes:
            g = groups[i]
            t = g["txns"]
            guess = g["guess"]
            pct = int(round(guess["confidence"] * 100))
            dates = ", ".join(sorted({x["date"] for x in t})[-3:])
            what = html.escape(guess.get("merchant") or "")
            sure = guess["confidence"] >= THRESHOLD
            suggestion = html.escape(guess["category"] or "")
            # Confident rows come pre-filled; weak guesses are offered but not filled in.
            use_btn = (f'<button type="button" class="use" onclick="this.previousElementSibling.value='
                       f'this.dataset.cat" data-cat="{suggestion}">use {suggestion}</button>'
                       if suggestion and not sure else "")
            # Rows you decide get a rule by default; confident rows don't need one.
            if guess.get("source") == "rule":
                rule_cell = '<span class="why">already a rule</span>'
            else:
                rule_text = html.escape(suggest_rule_text(t[0]["title"])) if not sure else ""
                rule_cell = (f'<input type="text" name="r{i}" value="{rule_text}" '
                             f'placeholder="blank = no rule">')
            out.append(f"""<tr>
              <td><b>{html.escape(t[0]['title'])}</b><div class="why">{html.escape(t[0]['accountName'])} · {dates}
                  {'· ' + str(len(t)) + ' transactions' if len(t) > 1 else ''}</div></td>
              <td class="amt">{money(sum(x['amount'] for x in t))}</td>
              <td>{'<div>' + what + '</div>' if what else ''}<div class="why">{html.escape(guess['reason'])}</div></td>
              <td><span class="conf {'hi' if sure else 'lo'}">{pct}%</span></td>
              <td><input type="text" name="g{i}" list="cats" data-n="{len(t)}" value="{suggestion if sure else ''}"
                   placeholder="blank = skip">{use_btn}</td>
              <td>{rule_cell}</td></tr>""")
        return "".join(out)

    low = [i for i, g in enumerate(groups) if g["guess"]["confidence"] < THRESHOLD]
    high = [i for i, g in enumerate(groups) if g["guess"]["confidence"] >= THRESHOLD]
    head = ("<tr><th>Payee</th><th>Amount</th><th>What it is / why</th><th>Conf.</th>"
            "<th>Category</th><th>Save as rule: payee contains…</th></tr>")
    body = f"""<h1>Categorize transactions</h1>
      <p>Pick a category for each row (type to search), or click the suggestion under the box.
         Leave a box blank to skip that payee; it will come back next run.</p>
      <p>The last column saves a rule: from now on, any payee containing that text gets that
         category automatically. Shorten the text to make it catch more; blank it to skip the rule.
         Deposits are never shown or changed. Nothing is written to Banktivity until you click Apply.</p>
      <p>You can also type an <b>account</b> name (e.g. a "Reimbursable" account) to assign a
         charge to that account instead of a category, as for expenses that will be billed to others.</p>
      <script>
        function checkPicks() {{
          const ok = new Set([...document.querySelectorAll('#cats option')].map(o => o.value.toLowerCase()));
          const bad = [...document.querySelectorAll('input[list=cats]')]
            .filter(i => i.value.trim() && !ok.has(i.value.trim().toLowerCase()));
          document.querySelectorAll('input[list=cats]').forEach(i => i.style.outline = '');
          bad.forEach(i => i.style.outline = '2px solid #d00');
          if (bad.length) {{
            alert(bad.length + ' box(es) in red are not a category or account. Fix or clear them.');
            bad[0].focus();
            return false;
          }}
          return confirmApply();
        }}
        // Before anything is written, say what will happen and let you go back.
        function confirmApply() {{
          const boxes = [...document.querySelectorAll('input[list=cats]')];
          const filled = boxes.filter(i => i.value.trim());
          const txns = filled.reduce((n, i) => n + Number(i.dataset.n), 0);
          const blank = boxes.length - filled.length;
          const rules = filled.filter(i => {{
            const r = i.closest('tr').querySelector('input[name^=r]');
            return r && r.value.trim();
          }}).length;
          return confirm('Apply to Banktivity?\\n\\n'
            + '• ' + filled.length + ' payee(s), ' + txns + ' transaction(s), will be categorized\\n'
            + '• ' + blank + ' payee(s) left blank will be skipped\\n'
            + '• ' + rules + ' rule(s) will be saved\\n\\n'
            + 'OK to apply. Cancel to keep reviewing.');
        }}
        // Charges sent to an account (e.g. Reimbursable) are usually one-offs, so picking an account
        // clears that row's suggested rule. Retype it if you really want one.
        document.addEventListener('change', e => {{
          if (e.target.list?.id !== 'cats') return;
          const v = e.target.value.trim().toLowerCase();
          const isAccount = [...document.querySelectorAll('#cats option')]
            .some(o => o.textContent === 'account' && o.value.toLowerCase() === v);
          const rule = e.target.closest('tr').querySelector('input[name^=r]');
          if (isAccount && rule) rule.value = '';
        }});
      </script>
      <form method="post" id="picks" onsubmit="return false"><datalist id="cats">{datalist}</datalist>
      <h2>Needs your decision ({len(low)})</h2>
      <table>{head}{rows(low)}</table>
      <h2>Confident, 75%+ ({len(high)}) — will be applied as shown unless you change them</h2>
      <table>{head}{rows(high)}</table>
      <p><button type="button" onclick="if (checkPicks()) document.getElementById('picks').submit()">Apply to Banktivity…</button>
         <span class="why">Return never submits; only this button does, after you confirm.</span></p></form>"""
    form = serve_once(PAGE.format(title="Categorize transactions", body=body))
    return ({i: form.get(f"g{i}", [""])[0].strip() for i in range(len(groups))},
            {i: form.get(f"r{i}", [""])[0].strip() for i in range(len(groups))})


def serve_once(page_html):
    """Serve one page on localhost, open it in the browser, and return the submitted form."""
    result = {}
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, body):
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._send(page_html)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            result.update(parse_qs(self.rfile.read(length).decode(), keep_blank_values=True))
            self._send(PAGE.format(title="Done", body="<h1>Got it.</h1><p>Back to the terminal "
                                   "window for results (if Banktivity is open, it will ask you to "
                                   "quit it first). You can close this tab.</p>"))
            done.set()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    url = f"http://127.0.0.1:{server.server_port}/"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"\nOpening {url} in your browser (Ctrl-C here to cancel)…")
    webbrowser.open(url)
    done.wait()
    server.shutdown()
    return result


# ---------------------------------------------------------------- Undo

def read_runs():
    """All real (not dry-run) changes in the logs, grouped by run, oldest run first.
    Logs written before runs had ids count each day's file as one run."""
    runs = {}
    for path in sorted(LOG_DIR.glob("*.csv")):
        with open(path, newline="") as f:
            rows = list(csv.reader(f))[1:]
        for row in rows:
            if len(row) < 8 or row[7] != "False":
                continue
            run_id = row[8] if len(row) > 8 and row[8] else f"{path.stem} (whole day)"
            runs.setdefault(run_id, []).append(
                {"id": int(row[0]), "date": row[1], "account": row[2], "payee": row[3],
                 "amount": float(row[4]), "category": row[5]})
    return runs


def undo_last_run(bt):
    undone = load_json(UNDONE_FILE, [])
    done_ids = {u["run"] for u in undone}
    runs = {k: v for k, v in read_runs().items() if k not in done_ids}
    if not runs:
        print("No run left to undo.")
        return
    run_id, rows = list(runs.items())[-1]

    print(f"\nMost recent run: {run_id}, {len(rows)} transaction(s), for example:")
    for r in rows[:8]:
        print(f"  {r['date']}  {r['payee'][:40]:40} {money(r['amount']):>12}  → {r['category']}")
    if len(rows) > 8:
        print(f"  … and {len(rows) - 8} more")
    if input("\nPut all of these back to Uncategorized? [y/N] ").strip().lower() != "y":
        print("Nothing changed.")
        return
    reopen = wait_for_banktivity_closed()
    backup_vault(bt.vault)

    # The categorizer added one line item (the category, or an account) to a
    # one-line charge. Deleting that line item returns the charge to Uncategorized.
    # Skip anything changed since, so a fix you made by hand is never undone.
    ids = {c["fullName"]: c["id"] for c in bt.call("list_categories", type="expense")}
    ids.update({a["name"]: a["id"] for a in bt.call("list_accounts", include_hidden=True)})
    reverted, skipped = 0, []
    for r in rows:
        try:
            t = bt.call("get_transaction", transaction_id=r["id"])
            items = t["lineItems"]
            ours = [li for li in items if li["accountId"] == ids.get(r["category"])]
            if len(items) != 2 or len(ours) != 1:
                skipped.append(f"{r['date']} {r['payee']}: changed since the run, left as is")
                continue
            bt.call("delete_line_item", line_item_id=ours[0]["id"])
            reverted += 1
        except Exception as e:  # noqa: BLE001
            skipped.append(f"{r['date']} {r['payee']}: {e}")

    # Take back the rules that run saved, restoring any rule a new one replaced.
    day = run_id.split(" ")[0]
    rules, removed = [], 0
    for r in load_json(RULES_FILE, []):
        made_here = r.get("run") == run_id or (run_id.endswith("(whole day)")
                                               and "run" not in r and r.get("added") == day)
        if made_here:
            removed += 1
            if r.get("replaces"):
                rules.append(r["replaces"])
        else:
            rules.append(r)
    save_json(RULES_FILE, sorted(rules, key=lambda r: r["contains"].lower()))

    undone.append({"run": run_id, "undone_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                   "reverted": reverted, "skipped": len(skipped)})
    save_json(UNDONE_FILE, undone)

    print(f"\nBack to Uncategorized: {reverted}   Left alone: {len(skipped)}   Rules removed: {removed}")
    for line in skipped:
        print("  – " + line)
    print("Run ./categorize.py to do them again.")
    if reopen:
        print("Reopening Banktivity…")
        subprocess.run(["open", "-a", "Banktivity"])


# ---------------------------------------------------------------- Main

def main():
    ap = argparse.ArgumentParser(description="Categorize uncategorized Banktivity withdrawals")
    ap.add_argument("--accounts", action="store_true", help="choose which accounts to run on")
    ap.add_argument("--since", metavar="YYYY-MM-DD", help="only transactions on or after this date")
    ap.add_argument("--dry-run", action="store_true", help="show everything, change nothing")
    ap.add_argument("--undo", action="store_true",
                    help="put the most recent run's transactions back to Uncategorized")
    args = ap.parse_args()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if args.undo:
        vault = find_vault()
        print(f"Opening Banktivity vault: {vault}")
        bt = Banktivity(vault)
        try:
            undo_last_run(bt)
        finally:
            bt.close()
        return

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    load_dotenv(ENV_FILE)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("No ANTHROPIC_API_KEY. Set it in your environment, or put\n"
                 f"ANTHROPIC_API_KEY=... in {ENV_FILE}")
    import anthropic
    client = anthropic.Anthropic()

    vault = find_vault()
    print(f"Opening Banktivity vault: {vault}")
    bt = Banktivity(vault)
    try:
        run(bt, client, args)
    finally:
        bt.close()


def run(bt, client, args):
    # --- accounts
    config = load_json(CONFIG_FILE, {})
    first_run = not config.get("first_run_done")
    if first_run and not args.dry_run:
        # The very first run never writes: see what it would do before trusting it.
        print("\nFirst run: this is a DRY RUN. Nothing will be written to Banktivity.\n"
              "Back up your Banktivity document (File > Back Up) before running again for real.\n")
        args.dry_run = True
    accounts = bt.call("list_accounts", include_hidden=True)
    names = {a["id"]: a["name"] for a in accounts}
    if args.accounts or not config.get("account_ids"):
        chosen = choose_accounts_ui(accounts, set(config.get("account_ids", [])))
        if not chosen:
            sys.exit("No accounts chosen.")
        config["account_ids"] = chosen
        save_json(CONFIG_FILE, config)
    chosen = set(config["account_ids"])
    print("Accounts:", ", ".join(names.get(i, str(i)) for i in sorted(chosen, key=lambda i: names.get(i, ""))))

    # --- uncategorized withdrawals in those accounts
    kwargs = {"limit": 100000, "exclude_transfers": True}
    if args.since:
        kwargs["start_date"] = args.since
    raw = bt.call("get_uncategorized_transactions", **kwargs)
    txns, skipped = [], Counter()
    for t in raw:
        items = t.get("lineItems", [])
        if not items or items[0]["accountId"] not in chosen:
            continue
        if len(items) != 1:
            skipped["split or transfer"] += 1
        elif t["amount"] >= 0:
            skipped["deposit / zero"] += 1            # never categorize deposits
        elif SKIP_PAYEES.search(t.get("title", "")):
            skipped["card payment"] += 1
        else:
            txns.append(t)
    print(f"Found {len(txns)} uncategorized withdrawals"
          + (f" (left alone: {', '.join(f'{n} {k}' for k, n in skipped.items())})" if skipped else ""))
    if not txns:
        return

    # --- group by payee so each payee is decided once
    by_payee = defaultdict(list)
    for t in txns:
        by_payee[normalize(t["title"]) or t["title"]].append(t)
    groups = [{"payee": k, "txns": v} for k, v in by_payee.items()]

    # --- step 1: your rules, then history
    rules = load_json(RULES_FILE, [])
    exact, fuzzy = build_history(bt)
    expense_cats = bt.call("list_categories", type="expense")
    categories = sorted(c["fullName"] for c in expense_cats)
    valid = set(categories)                    # what Claude may suggest: expense categories only
    # What you may choose: any expense category, or an account (e.g. a Reimbursable account, for charges
    # that will be expensed and billed to others). Assigning to an account makes it a transfer.
    targets = {c["fullName"].lower(): (c["fullName"], c["id"], "category") for c in expense_cats}
    for a in accounts:
        if not a.get("hidden") and a["name"].lower() not in targets:
            targets[a["name"].lower()] = (a["name"], a["id"], "account")
    target_accounts = sorted(name for name, _, kind in targets.values() if kind == "account")
    need_llm = []
    for g in groups:
        title = g["txns"][0]["title"]
        g["guess"] = match_rule(title, rules) or guess_from_history(title, exact, fuzzy)
        if not g["guess"] or g["guess"]["confidence"] < THRESHOLD:
            need_llm.append(g)
    by_rule = sum(1 for g in groups if g["guess"] and g["guess"]["source"] == "rule")
    print(f"{by_rule} payees matched your rules; {len(groups) - len(need_llm) - by_rule} settled from history; "
          f"{len(need_llm)} need a closer look.")

    # --- step 2: Claude + web search (cached per payee)
    cache = load_json(LLM_CACHE_FILE, {})
    todo = [g for g in need_llm if g["payee"] not in cache]
    if todo:
        print(f"Asking Claude about {len(todo)} payees (with web search)…")
        cats_text = "\n".join(categories)

        def work(g):
            hist = g["guess"]["reason"] if g["guess"] else ""
            return g["payee"], ask_claude(client, cats_text, g["txns"], hist)

        with ThreadPoolExecutor(max_workers=5) as pool:
            for n, (payee, answer) in enumerate(pool.map(work, todo), 1):
                print(f"  [{n}/{len(todo)}] {payee[:40]:40} → {answer['category']} "
                      f"({int(answer['confidence'] * 100)}%)")
                if answer["source"] == "claude":
                    cache[payee] = answer
        save_json(LLM_CACHE_FILE, cache)
    for g in need_llm:
        answer = cache.get(g["payee"])
        if answer and answer.get("category") not in valid:
            answer = dict(answer, confidence=0, reason=answer["reason"] + " (not one of your categories)")
        if answer and (not g["guess"] or answer["confidence"] > g["guess"]["confidence"]):
            g["guess"] = answer
        g["guess"] = g["guess"] or {"category": None, "confidence": 0, "reason": "No history, no answer."}

    # --- step 3: review (only if something is below the threshold)
    if any(g["guess"]["confidence"] < THRESHOLD for g in groups):
        picks, new_rules = review_ui(groups, categories, target_accounts)
    else:
        print("Everything is 75%+ confident — applying without review.")
        picks = {i: g["guess"]["category"] for i, g in enumerate(groups)}
        new_rules = {}

    # --- step 4: apply
    # banktivity-mcp refuses to write while the Banktivity app has the vault open
    # (writing under a running, syncing app could corrupt it). So ask you to quit it.
    reopen = False
    if not args.dry_run and any(picks.values()):
        reopen = wait_for_banktivity_closed()
        backup_vault(bt.vault)

    run_id = datetime.now().strftime("%Y-%m-%d %H:%M:%S")   # what --undo uses to find this run
    LOG_DIR.mkdir(exist_ok=True)
    log_path = LOG_DIR / f"{date.today()}.csv"
    new_log = not log_path.exists()
    applied = skipped_n = failed = 0
    added_rules = []
    with open(log_path, "a", newline="") as f:
        log = csv.writer(f)
        if new_log:
            log.writerow(["transaction_id", "date", "account", "payee", "amount", "category", "source", "dry_run", "run"])
        for i, g in enumerate(groups):
            cat = picks.get(i, "")
            if not cat:
                skipped_n += len(g["txns"])
                continue
            target = targets.get(cat.lower())
            if not target:
                print(f"  ✗ '{cat}' is not one of your categories or accounts — skipped {g['txns'][0]['title']}")
                failed += len(g["txns"])
                continue
            cat, target_id, kind = target           # canonical spelling of what you typed
            source = "you" if cat != g["guess"]["category"] or g["guess"]["confidence"] < THRESHOLD else g["guess"]["source"]
            failed_before = failed
            for t in g["txns"]:
                if t["amount"] >= 0:               # belt and braces: never a deposit
                    continue
                if kind == "account" and t["lineItems"][0]["accountId"] == target_id:
                    print(f"  ✗ {t['date']} {t['title']}: can't assign a charge to its own account")
                    failed += 1
                    continue
                try:
                    if not args.dry_run:
                        # category_id takes any account id, so this also does transfers to accounts
                        bt.call("recategorize_transaction", transaction_id=t["id"], category_id=target_id)
                    log.writerow([t["id"], t["date"], t["accountName"], t["title"], t["amount"], cat, source,
                                 args.dry_run, run_id])
                    applied += 1
                except Exception as e:  # noqa: BLE001
                    print(f"  ✗ {t['date']} {t['title']}: {e}")
                    failed += 1
            if failed > failed_before:
                continue                           # no ✓ and no rule if the write didn't happen
            print(f"  ✓ {g['txns'][0]['title'][:40]:40} → {cat}  ({len(g['txns'])})")
            text = new_rules.get(i, "")
            if text:
                old = [r for r in rules if r["contains"].lower() == text.lower()]
                rules = [r for r in rules if r["contains"].lower() != text.lower()]  # replace same text
                rule = {"contains": text, "category": cat, "added": str(date.today()),
                        "example": g["txns"][0]["title"], "run": run_id}
                if old:
                    rule["replaces"] = old[0]           # so --undo can put the old rule back
                rules.append(rule)
                added_rules.append(f"“{text}” → {cat}")

    if added_rules:
        if args.dry_run:
            print(f"\nWould save {len(added_rules)} rule(s) (dry run, not saved).")
        else:
            save_json(RULES_FILE, sorted(rules, key=lambda r: r["contains"].lower()))
            print(f"\nSaved {len(added_rules)} new rule(s) to {RULES_FILE.name}:")
        for line in added_rules:
            print("  " + line)

    verb = "Would apply" if args.dry_run else "Applied"
    print(f"\n{verb}: {applied}   Skipped: {skipped_n}   Failed: {failed}")
    print(f"Log: {log_path}")
    if applied and not args.dry_run:
        print("To reverse this whole run: ./categorize.py --undo")
    if first_run:                               # the dry run finished; next run may write
        config = load_json(CONFIG_FILE, {})
        config["first_run_done"] = True
        save_json(CONFIG_FILE, config)
        print("\nThat was the first-run dry run. Back up Banktivity, then run again to apply.")
    if reopen:
        print("Reopening Banktivity…")
        subprocess.run(["open", "-a", "Banktivity"])


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nCancelled. Nothing further was changed.")
