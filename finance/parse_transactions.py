#!/usr/bin/env python3
"""Deterministic parser for Venmo and Cash App transaction notification emails.

The pipeline is: a Claude session (or any Gmail export tool) fetches the raw
notification emails and dumps them as a JSON array; this script turns that raw
JSON into normalized, deduplicated ledger rows. No LLM is involved in the actual
field extraction, so results are stable and auditable.

Input JSON is an array of Gmail-message objects with (at minimum) these keys:
    id, sender, subject, date, snippet, plaintextBody (optional), htmlBody (optional)
That shape matches what the Gmail MCP `get_message` tool returns.

Usage:
    # Parse a batch and merge into the running ledger (writes JSON + CSV):
    python parse_transactions.py parse messages.json --ledger data/ledger.json

    # Parse and print records to stdout without touching the ledger:
    python parse_transactions.py parse messages.json --dry-run

See EXTRACTION_SPEC.md for the sender filters and field rules this implements.
"""
from __future__ import annotations

import argparse
import csv
import html
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

try:  # Transaction dates are interpreted in the account holder's local time.
    from zoneinfo import ZoneInfo

    _LOCAL_TZ = ZoneInfo("America/New_York")
except Exception:  # zoneinfo/tzdata unavailable — fall back to UTC.
    _LOCAL_TZ = None

# --- Sender allow-lists -------------------------------------------------------
# Only these senders carry real transactions. Everything else from these brands
# (venmo@email.venmo.com, cash-app@messages.cash.app, ...) is marketing noise.
VENMO_TX_SENDERS = {"venmo@venmo.com"}
CASHAPP_TX_SENDERS = {
    "cash@square.com",
    "noreply@notifications.cash.app",  # Cash App is migrating transactional mail here
}

# --- Venmo subject patterns ---------------------------------------------------
# The Venmo subject line encodes the whole transaction. Amount may contain commas.
_AMT = r"\$(?P<amt>[0-9][0-9,]*(?:\.\d{2})?)"
VENMO_SUBJECT_PATTERNS = [
    # (regex, direction, counterparty_group)
    (re.compile(rf"^(?P<who>.+?) paid you {_AMT}$"), "in", "who"),
    (re.compile(rf"^You paid (?P<who>.+?) {_AMT}$"), "out", "who"),
    (re.compile(rf"^(?P<who>.+?) charged you {_AMT}$"), "out", "who"),
    (re.compile(rf"^You completed (?P<who>.+?)'s? request for {_AMT}$"), "out", "who"),
    (re.compile(rf"^(?P<who>.+?) paid your request for {_AMT}$"), "in", "who"),
]

def _clean(text: str) -> str:
    """Collapse whitespace and unescape HTML entities in a short field value."""
    return html.unescape(re.sub(r"\s+", " ", text or "")).strip()


def _amount_to_float(raw: str) -> float:
    return float(raw.replace(",", ""))


def _sender_addr(sender: str) -> str:
    """Extract a bare email address from a possibly-decorated From header."""
    m = re.search(r"<([^>]+)>", sender or "")
    addr = (m.group(1) if m else (sender or "")).strip().lower()
    return addr


def _parse_email_date(raw: str) -> str | None:
    """Return a local-time ISO date (YYYY-MM-DD) from an email 'date' field.

    Gmail MCP returns RFC3339 UTC like 2026-07-12T02:52:05Z; a late-evening
    payment reads as the *next* UTC day, so we convert to local time first.
    """
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    dt = dt.astimezone(_LOCAL_TZ) if _LOCAL_TZ is not None else dt.astimezone(timezone.utc)
    return dt.date().isoformat()


# --- Shared text helper -------------------------------------------------------
def _extract(patterns: list[re.Pattern], *texts: str) -> str | None:
    """Return cleaned group(1) of the first pattern that matches any given text.

    Patterns are tried in order (most reliable first, e.g. HTML then snippet),
    and for each pattern every text source is checked. Lets the same extractor
    work on full-body messages and on cheap search-result snippets alike.
    """
    for pat in patterns:
        for t in texts:
            if not t:
                continue
            m = pat.search(t)
            if m:
                return _clean(m.group(1))
    return None


# --- Venmo enrichment (HTML body first, snippet as fallback) ------------------
_VENMO_DATE = [
    re.compile(r"Date</h3>\s*<p[^>]*>\s*([^<]+?)\s*</p>", re.IGNORECASE),
    re.compile(r"Date\s+([A-Z][a-z]{2} \d{1,2}, \d{4})"),
]
_VENMO_TXID = [
    re.compile(r"Transaction ID</h3>\s*<p[^>]*>\s*([^<]+?)\s*</p>", re.IGNORECASE),
    re.compile(r"Transaction ID\s+(\d+)"),
]
_VENMO_NOTE = [
    re.compile(r'class="transaction-note[^"]*"[^>]*>([^<]*)<', re.IGNORECASE),
    # Spaced amount form seen in snippets: "$ 140 . 00 <note> See transaction".
    re.compile(r"\$\s+\d[\d,]*\s+\.\s+\d{2}\s+(.+?)\s+See transaction"),
]

# --- Cash App enrichment ------------------------------------------------------
_CASH_NOTE = [
    re.compile(r'profile-description[^>]*>\s*For ([^<]+?)\s*</td>', re.IGNORECASE),
    re.compile(r"\bFor (.+?)\s+[+-]?\$"),
]
_CASH_TXNO = [
    re.compile(
        r"Transaction number</td>.*?timeline-row-subheadline-title[^>]*>\s*(#[^<]+?)\s*<",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(r"Transaction number\s+(#\S+)"),
]
_CASH_SIGN = re.compile(r"([+-])\$[0-9][0-9,]*\.\d{2}")

# Direction/amount/counterparty patterns, tried against each text source in
# priority order (plaintext, subject, snippet). See EXTRACTION_SPEC.md.
CASHAPP_PATTERNS = [
    (re.compile(rf"You were sent {_AMT} by (?P<who>[^.]+?)\."), "in", "who"),
    (re.compile(rf"You received {_AMT} from (?P<who>[^.]+?)\."), "in", "who"),
    (re.compile(rf"You sent {_AMT} to (?P<who>.+?)(?: for |\.|$)"), "out", "who"),
    (re.compile(rf"You paid (?P<who>.+?) {_AMT}"), "out", "who"),
    (re.compile(rf"(?P<who>.+?) paid you {_AMT}"), "in", "who"),
]


def _to_iso_date(value: str | None, fmt: str) -> str | None:
    try:
        return datetime.strptime(value, fmt).date().isoformat()
    except (ValueError, TypeError):
        return None


def parse_venmo(msg: dict) -> dict | None:
    subject = _clean(msg.get("subject", ""))
    html_body = msg.get("htmlBody", "") or ""
    snippet = msg.get("snippet", "") or ""
    for pattern, direction, who_group in VENMO_SUBJECT_PATTERNS:
        m = pattern.match(subject)
        if not m:
            continue
        raw_date = _extract(_VENMO_DATE, html_body, snippet)
        return {
            "source": "venmo",
            "message_id": msg.get("id"),
            "date": _to_iso_date(raw_date, "%b %d, %Y") or _parse_email_date(msg.get("date")),
            "direction": direction,
            "amount": _amount_to_float(m.group("amt")),
            "counterparty": _clean(m.group(who_group)),
            "note": _extract(_VENMO_NOTE, html_body, snippet),
            "transaction_id": _extract(_VENMO_TXID, html_body, snippet),
            "raw_subject": subject,
        }
    return None


def parse_cashapp(msg: dict) -> dict | None:
    subject = _clean(msg.get("subject", ""))
    text = msg.get("plaintextBody", "") or ""
    html_body = msg.get("htmlBody", "") or ""
    snippet = msg.get("snippet", "") or ""
    # Cash App receipts show a relative "Today", so the email timestamp (in local
    # time) is the reliable transaction date.
    for source in (text, subject, snippet):
        if not source:
            continue
        for pattern, direction, who_group in CASHAPP_PATTERNS:
            m = pattern.search(source)
            if not m:
                continue
            # A signed amount ("+$50.00") disambiguates direction when present.
            sign = _CASH_SIGN.search(html_body) or _CASH_SIGN.search(snippet)
            if sign:
                direction = "in" if sign.group(1) == "+" else "out"
            return {
                "source": "cashapp",
                "message_id": msg.get("id"),
                "date": _parse_email_date(msg.get("date")),
                "direction": direction,
                "amount": _amount_to_float(m.group("amt")),
                "counterparty": _clean(m.group(who_group)),
                "note": _extract(_CASH_NOTE, html_body, snippet, text),
                "transaction_id": _extract(_CASH_TXNO, html_body, snippet, text),
                "raw_subject": subject,
            }
    return None


def parse_message(msg: dict) -> dict | None:
    """Return a normalized record, or None if this isn't a parseable transaction."""
    addr = _sender_addr(msg.get("sender", ""))
    if addr in VENMO_TX_SENDERS:
        return parse_venmo(msg)
    if addr in CASHAPP_TX_SENDERS:
        return parse_cashapp(msg)
    return None


def parse_batch(messages: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split a raw message batch into (records, unparsed-but-transactional)."""
    records, unparsed = [], []
    for msg in messages:
        addr = _sender_addr(msg.get("sender", ""))
        is_tx_sender = addr in VENMO_TX_SENDERS or addr in CASHAPP_TX_SENDERS
        rec = parse_message(msg)
        if rec:
            records.append(rec)
        elif is_tx_sender:
            # From a transactional sender but didn't match a pattern — surface it
            # rather than dropping silently, so the patterns can be extended.
            unparsed.append(
                {"id": msg.get("id"), "sender": addr, "subject": _clean(msg.get("subject", ""))}
            )
    return records, unparsed


def _record_key(rec: dict) -> str:
    return f"{rec['source']}:{rec['message_id']}"


def load_ledger(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return json.loads(path.read_text())


def merge_records(existing: list[dict], new: list[dict]) -> list[dict]:
    """Merge, dedup by (source, message_id), sort by date then amount."""
    by_key = {_record_key(r): r for r in existing}
    for r in new:
        by_key[_record_key(r)] = r
    merged = list(by_key.values())
    merged.sort(key=lambda r: (r.get("date") or "", r.get("source"), r.get("amount", 0)))
    return merged


def write_ledger(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(records, indent=2) + "\n")
    write_csv(path.with_suffix(".csv"), records)


CSV_FIELDS = [
    "date",
    "source",
    "direction",
    "amount",
    "counterparty",
    "note",
    "transaction_id",
    "message_id",
    "raw_subject",
]


def write_csv(path: Path, records: list[dict]) -> None:
    with path.open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for r in records:
            writer.writerow(r)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("parse", help="parse a raw message batch")
    p.add_argument("messages", help="path to JSON array of Gmail messages")
    p.add_argument("--ledger", help="ledger JSON to merge into (also writes .csv)")
    p.add_argument("--dry-run", action="store_true", help="print records, don't write")
    args = ap.parse_args(argv)

    messages = json.loads(Path(args.messages).read_text())
    if isinstance(messages, dict):  # tolerate a single message or {messages:[...]}
        messages = messages.get("messages", [messages])
    records, unparsed = parse_batch(messages)

    summary = {
        "parsed": len(records),
        "unparsed_transactional": len(unparsed),
        "unparsed_detail": unparsed,
    }

    if args.dry_run or not args.ledger:
        json.dump({"records": records, **summary}, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0

    ledger_path = Path(args.ledger)
    merged = merge_records(load_ledger(ledger_path), records)
    write_ledger(ledger_path, merged)
    summary["ledger_total"] = len(merged)
    json.dump(summary, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
