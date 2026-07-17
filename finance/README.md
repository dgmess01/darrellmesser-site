# Finance ledger tooling

Keeps a running ledger of Venmo and Cash App transactions **without manual
statement exports**, by parsing the receipt emails those apps already send.

Neither app has a personal transaction API, so email is the practical,
ToS-compliant source. See [`EXTRACTION_SPEC.md`](./EXTRACTION_SPEC.md) for the
exact sender filters and field rules.

## ⚠️ Data never lives in this repo

This repository is a **public** website. Transaction data must never be
committed here. The `data/` directory is git-ignored on purpose — the ledger
JSON/CSV stays local (or in a separate private repo). Only the *tooling* is
tracked here.

## How it works

```
Gmail (receipt emails)  ──►  fetch batch as JSON  ──►  parse_transactions.py  ──►  data/ledger.json + .csv
        source of truth         (Gmail MCP / export)      deterministic parser         normalized ledger
```

1. **Fetch** — a Claude session (via the Gmail MCP tool) or any Gmail export
   pulls the transactional emails matching the queries in the spec and saves
   them as a JSON array (`messages.json`).
2. **Parse** — this script normalizes and merges them into the ledger. Parsing
   is pure Python/regex — no LLM in the extraction path — so it's deterministic
   and auditable.
3. **Repeat** — on a schedule, fetch only mail since the last run
   (`newer_than:` / `after:`); merges are idempotent (dedup by message id).

## Usage

```sh
# Merge a fetched batch into the running ledger (writes data/ledger.json + data/ledger.csv)
python parse_transactions.py parse messages.json --ledger data/ledger.json

# Inspect what would be parsed, without writing
python parse_transactions.py parse messages.json --dry-run

# Run the tests
python test_parse_transactions.py
```

The parse command prints a summary including `unparsed_transactional` — emails
from a transactional sender that no pattern matched. If that count is ever
nonzero, extend the patterns in `parse_transactions.py` (and the spec + tests)
rather than ignoring it.

## Keeping it current (automation)

The recurring update is driven by a scheduled trigger that wakes a Claude
session to run steps 1–2 above. Because the Gmail connection is
interactively authenticated, a scheduled/headless run may not always have Gmail
access; if a run can't reach Gmail, it should surface that rather than silently
recording nothing. Gmail itself is the durable source of truth, so a missed run
is caught up by the next successful one.
