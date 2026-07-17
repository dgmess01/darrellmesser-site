# Extraction spec: Venmo & Cash App transaction emails

This documents the exact rules `parse_transactions.py` implements, derived from
inspecting real notification emails. Update this doc and the tests together
whenever a pattern changes.

## Why email parsing

Neither Venmo nor Cash App exposes a personal API for reading transaction
history. Both, however, send a receipt email for every payment. Those receipts
are structured and stable, so they make a reliable, ToS-compliant data source.
The tradeoff: coverage depends on notifications being enabled, and it captures
the payment stream — not statement-only artifacts like some fees.

## Distinguishing transactions from marketing

The single most important filter is the **From address**. Each brand sends
marketing from a different subdomain than its receipts.

| Brand    | Transactional sender(s)                                   | Marketing (ignore)                                             |
| -------- | --------------------------------------------------------- | ------------------------------------------------------------- |
| Venmo    | `venmo@venmo.com`                                         | `venmo@email.venmo.com`                                       |
| Cash App | `cash@square.com`, `noreply@notifications.cash.app`       | `cash-app@messages.cash.app`, `cash-app@updates.cash.app`     |

> Cash App is migrating transactional mail from `cash@square.com` to
> `noreply@notifications.cash.app`; both are treated as transactional.

Note that not every email from a transactional sender is a payment (e.g. Venmo's
"Your June 2026 transaction history" or "New device login" from Cash App). The
parser matches payment patterns and **flags anything from a transactional sender
that it could not parse** so patterns can be extended rather than data lost.

### Gmail search queries used for backfill / incremental pulls

```
# Venmo payments
from:venmo@venmo.com (subject:"paid you" OR subject:"you paid" OR subject:"charged you" OR subject:"request")

# Cash App payments
from:(cash@square.com OR noreply@notifications.cash.app) (subject:"Payment received" OR subject:"Payment sent" OR subject:"payment")
```

Add `after:YYYY/MM/DD` (or `newer_than:30d`) to scope incremental runs to only
mail since the last checkpoint.

## Venmo field rules

The **subject line encodes the transaction**. Amounts may contain commas.

| Subject pattern                              | direction | counterparty |
| -------------------------------------------- | --------- | ------------ |
| `<who> paid you $<amt>`                       | in        | `<who>`      |
| `You paid <who> $<amt>`                       | out       | `<who>`      |
| `<who> charged you $<amt>`                    | out       | `<who>`      |
| `You completed <who>'s request for $<amt>`    | out       | `<who>`      |
| `<who> paid your request for $<amt>`          | in        | `<who>`      |

Enriched from the HTML body:
- **date** — labeled `Date` value (e.g. `Jul 11, 2026`); falls back to the email date.
- **transaction_id** — labeled `Transaction ID` value.
- **note** — the `transaction-note` element (may be emoji/empty).

## Cash App field rules

The **`plaintextBody`** is the cleanest signal:

| Plaintext pattern              | direction | counterparty |
| ------------------------------ | --------- | ------------ |
| `You were sent $<amt> by <who>.`| in        | `<who>`      |
| `You received $<amt> from <who>.`| in       | `<who>`      |
| `You sent $<amt> to <who>.`     | out       | `<who>`      |
| `You paid <who> $<amt>.`        | out       | `<who>`      |

Direction is then **confirmed/overridden** by the signed amount in the receipt
body (`+$50.00` → in, `-$23.00` → out). Enriched from the HTML body:
- **date** — Cash App receipts show a relative "Today", so the **email timestamp**
  is used as the transaction date.
- **transaction_id** — the `Transaction number` value (e.g. `#D-L3N8KV57M`).
- **note** — the `For <note>` profile line.

## Normalized record

See `schema.json`. Every record:

```json
{
  "source": "venmo | cashapp",
  "message_id": "gmail message id (dedup key)",
  "date": "YYYY-MM-DD",
  "direction": "in | out",
  "amount": 140.0,
  "counterparty": "Saltsgaver Dog Trainer",
  "note": "tip jar",
  "transaction_id": "4639376065994978749",
  "raw_subject": "Saltsgaver Dog Trainer paid you $140.00"
}
```

Records are deduplicated by `source:message_id`, so re-running over overlapping
date ranges is safe and idempotent.
