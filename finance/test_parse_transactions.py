#!/usr/bin/env python3
"""Tests for parse_transactions using real (redacted) email shapes.

Run: python -m unittest finance/test_parse_transactions.py  (or: python finance/test_parse_transactions.py)
"""
import unittest

from parse_transactions import merge_records, parse_batch, parse_message

VENMO_IN = {
    "id": "v1",
    "sender": "venmo@venmo.com",
    "subject": "Saltsgaver Dog Trainer paid you $140.00",
    "date": "2026-07-12T02:52:05Z",
    "htmlBody": (
        '<p class="transaction-note secondary-text">tip jar</p>'
        "<h3>Date</h3><p class=\"transaction-value\">Jul 11, 2026</p>"
        "<h3>Transaction ID</h3><p class=\"transaction-value\">4639376065994978749</p>"
    ),
}

VENMO_OUT = {
    "id": "v2",
    "sender": "venmo@venmo.com",
    "subject": "You paid Jane Doe $12.50",
    "date": "2026-06-01T10:00:00Z",
    "htmlBody": "<h3>Date</h3><p class=\"transaction-value\">May 31, 2026</p>",
}

VENMO_MARKETING = {
    "id": "v3",
    "sender": "venmo@email.venmo.com",
    "subject": "Tickets for everything, now on Venmo",
    "date": "2026-07-14T16:26:22Z",
}

VENMO_NONTX = {
    "id": "v4",
    "sender": "venmo@venmo.com",
    "subject": "Your June 2026 transaction history",
    "date": "2026-07-10T05:39:45Z",
}

CASHAPP_IN = {
    "id": "c1",
    "sender": "cash@square.com",
    "subject": "Payment received",
    "date": "2026-07-11T13:27:11Z",
    "plaintextBody": "You were sent $50 by Ashley. To view your receipt, visit: https://cash.app/x",
    "htmlBody": (
        '<td>+$50.00</td>'
        '<td class="timeline-row-subheadline-title">Recipient: Darrell Messer<br>Sender: Ashley</td>'
        'Transaction number</td><td class="timeline-row-subheadline-title">#D-L3N8KV57M</td>'
        '<td class="text-subtle profile-description">For Fee</td>'
    ),
}

CASHAPP_OUT = {
    "id": "c2",
    "sender": "cash@square.com",
    "subject": "Payment sent",
    "date": "2026-05-02T18:00:00Z",
    "plaintextBody": "You sent $23.00 to Bob's Tacos.",
    "htmlBody": "<td>-$23.00</td>",
}


class ParseTests(unittest.TestCase):
    def test_venmo_incoming(self):
        r = parse_message(VENMO_IN)
        self.assertEqual(r["source"], "venmo")
        self.assertEqual(r["direction"], "in")
        self.assertEqual(r["amount"], 140.0)
        self.assertEqual(r["counterparty"], "Saltsgaver Dog Trainer")
        self.assertEqual(r["date"], "2026-07-11")  # from body, not email date
        self.assertEqual(r["transaction_id"], "4639376065994978749")
        self.assertEqual(r["note"], "tip jar")

    def test_venmo_outgoing(self):
        r = parse_message(VENMO_OUT)
        self.assertEqual(r["direction"], "out")
        self.assertEqual(r["amount"], 12.5)
        self.assertEqual(r["counterparty"], "Jane Doe")
        self.assertEqual(r["date"], "2026-05-31")

    def test_venmo_marketing_ignored(self):
        self.assertIsNone(parse_message(VENMO_MARKETING))

    def test_cashapp_incoming(self):
        r = parse_message(CASHAPP_IN)
        self.assertEqual(r["source"], "cashapp")
        self.assertEqual(r["direction"], "in")
        self.assertEqual(r["amount"], 50.0)
        self.assertEqual(r["counterparty"], "Ashley")
        self.assertEqual(r["date"], "2026-07-11")
        self.assertEqual(r["transaction_id"], "#D-L3N8KV57M")
        self.assertEqual(r["note"], "Fee")

    def test_cashapp_outgoing(self):
        r = parse_message(CASHAPP_OUT)
        self.assertEqual(r["direction"], "out")
        self.assertEqual(r["amount"], 23.0)
        self.assertEqual(r["counterparty"], "Bob's Tacos")

    def test_batch_flags_unparsed_transactional(self):
        records, unparsed = parse_batch([VENMO_IN, VENMO_MARKETING, VENMO_NONTX, CASHAPP_IN])
        self.assertEqual(len(records), 2)
        # VENMO_NONTX is from a transactional sender but not a payment -> flagged
        self.assertEqual([u["id"] for u in unparsed], ["v4"])

    # --- snippet-only path (backfill from search results, no body fetch) ------

    def test_venmo_from_snippet_incoming(self):
        msg = {
            "id": "vs1",
            "sender": "venmo@venmo.com",
            "subject": "Saltsgaver Dog Trainer paid you $140.00",
            "date": "2026-07-12T02:52:05Z",  # late-evening UTC -> prior local day
            "snippet": (
                "Saltsgaver Dog Trainer paid you $140.00 Saltsgaver Dog Trainer paid you "
                "$ 140 . 00 \U0001f4a1 \U0001f4a6\U0001f4b8 See transaction Money credited "
                "to your Venmo account. Transaction details Date Jul 11, 2026 Transaction ID"
            ),
        }
        r = parse_message(msg)
        self.assertEqual(r["direction"], "in")
        self.assertEqual(r["amount"], 140.0)
        self.assertEqual(r["counterparty"], "Saltsgaver Dog Trainer")
        self.assertEqual(r["date"], "2026-07-11")  # snippet body date
        self.assertEqual(r["note"], "\U0001f4a1 \U0001f4a6\U0001f4b8")
        self.assertIsNone(r["transaction_id"])  # truncated in snippet

    def test_venmo_from_snippet_outgoing_with_txid(self):
        msg = {
            "id": "vs2",
            "sender": "venmo@venmo.com",
            "subject": "You paid Brian Beck $2.00",
            "date": "2026-04-14T23:33:13Z",
            "snippet": (
                "You paid Brian Beck $2.00 You paid Brian Beck $ 2 . 00 \U0001f3ab See "
                "transaction Transaction details Date Apr 14, 2026 Status Pending "
                "Transaction ID 4575495710029212381 Payment Method Venmo balance Sent from @"
            ),
        }
        r = parse_message(msg)
        self.assertEqual(r["direction"], "out")
        self.assertEqual(r["amount"], 2.0)
        self.assertEqual(r["counterparty"], "Brian Beck")
        self.assertEqual(r["date"], "2026-04-14")
        self.assertEqual(r["transaction_id"], "4575495710029212381")

    def test_cashapp_from_snippet_incoming(self):
        msg = {
            "id": "cs1",
            "sender": "cash@square.com",
            "subject": "Payment received",
            "date": "2026-07-11T13:27:11Z",
            "snippet": (
                "Ashley paid you $50. A Ashley Today For Fee +$50.00 Transaction details "
                "Complete Payment received Payment between Recipient: Darrell Messer "
                "Sender: Ashley Deposited to Cash balance Transaction number #"
            ),
        }
        r = parse_message(msg)
        self.assertEqual(r["direction"], "in")
        self.assertEqual(r["amount"], 50.0)
        self.assertEqual(r["counterparty"], "Ashley")
        self.assertEqual(r["note"], "Fee")

    def test_cashapp_from_snippet_outgoing(self):
        msg = {
            "id": "cs2",
            "sender": "cash@square.com",
            "subject": "Payment sent",
            "date": "2026-05-13T21:39:22Z",
            "snippet": (
                "You paid James Vega $429.35 J James Vega Today For Lucy $429.35 Transaction "
                "details Complete Payment sent successfully Payment between Recipient: "
                "James Vega Sender: Darrell Messer Payment source"
            ),
        }
        r = parse_message(msg)
        self.assertEqual(r["direction"], "out")
        self.assertEqual(r["amount"], 429.35)
        self.assertEqual(r["counterparty"], "James Vega")
        self.assertEqual(r["note"], "Lucy")

    def test_cashapp_you_sent_uses_subject_boundary(self):
        # Snippet alone can't bound the name; the descriptive subject can.
        msg = {
            "id": "cs3",
            "sender": "cash@square.com",
            "subject": "You sent $170 to James Vega for shipping",
            "date": "2025-09-29T15:25:48Z",
            "snippet": (
                "You sent $170 to James Vega J James Vega Today For shipping $170.00 "
                "Transaction details Completed Payment has completed Payment between "
                "Recipient: James Vega Sender: Darrell Messer Payment source Debit"
            ),
        }
        r = parse_message(msg)
        self.assertEqual(r["direction"], "out")
        self.assertEqual(r["amount"], 170.0)
        self.assertEqual(r["counterparty"], "James Vega")
        self.assertEqual(r["note"], "shipping")

    def test_merge_dedups_by_message_id(self):
        records, _ = parse_batch([VENMO_IN, CASHAPP_IN])
        merged = merge_records(records, records)  # merging same batch twice
        self.assertEqual(len(merged), 2)
        # sorted by date ascending
        self.assertEqual(merged[0]["date"], "2026-07-11")


if __name__ == "__main__":
    unittest.main()
