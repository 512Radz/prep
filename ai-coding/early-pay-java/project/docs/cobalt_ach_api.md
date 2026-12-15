# Cobalt Bank Incoming ACH API (fictional)

Cobalt Bank is our sponsor bank. Member account numbers are Cobalt account numbers, so every ACH
credit an employer sends to a member lands at Cobalt first. This API tells us about those entries
as they move through the ACH network, and lets us send an entry back to the payer.

Base URL `https://partners.cobaltbank.example`. USD only.

## Authentication

Every request needs `Authorization: Bearer <api_key>`. A missing or wrong key returns `401`.

## How an ACH credit moves

```
employer's payroll file ──► entry.created  (status: pending, settles on effective_date,
                                             usually 1–2 business days later)
                         ──► entry.settled  (status: settled, the money is now final at Cobalt)
                     or  ──► entry.reversed (status: reversed, the employer pulled it back;
                                             can happen before OR after settlement)
we return it           ──► entry.returned (status: returned)
```

Entry object:

```json
{
  "id": "ach_000123",
  "trace_number": "021000000000456",
  "amount": "1500.00",
  "currency": "USD",
  "account_number": "000123456789",
  "receiver_name": "DOE, JANE A",
  "company_name": "ACME CORP",
  "company_entry_description": "PAYROLL",
  "sec_code": "PPD",
  "effective_date": "2026-12-18",
  "status": "pending"
}
```

| Field | Notes |
|---|---|
| `amount` | **A decimal string in dollars**, always exactly two decimal places. Not cents. |
| `account_number` | As the payer typed it. It may not belong to anyone. |
| `receiver_name` | Free text from the payer's payroll system, max 22 chars. Formats vary: `JANE DOE`, `DOE, JANE A`, `Jane A. Doe`. |
| `company_entry_description` | Free text from the payer, max 10 chars, e.g. `PAYROLL`, `DIR DEP`, `VENMO`. |
| `sec_code` | `PPD` = consumer payment (payroll, benefits). `CCD` = business-to-business. `WEB` = consumer-initiated online. |
| `status` | `pending`, `settled`, `reversed`, `returned`. |

## List events

`GET /v2/ach/events?limit=<1..100>&cursor=<cursor>`

Returns events in the order Cobalt recorded them.

```json
{
  "data": [
    {"id": "evt_000124", "type": "entry.created", "created": 1765000000, "entry": { ...entry snapshot... }}
  ],
  "has_more": true,
  "next_cursor": "eyJvIjogM30="
}
```

- Omit `cursor` to start from the beginning of the feed. To continue, pass the `next_cursor` from the
  previous page. Cursors are opaque: don't parse or build them.
- **A page may hold fewer events than `limit` even when more are available.** Use `has_more`.
- When `has_more` is `false`, keep the `next_cursor` and use it on your next poll to get only new events.
- Each event carries a snapshot of the entry **at the time of the event**.
- **Delivery is at-least-once.** The same event (same `id`) may appear again later in the feed, for
  example after a replay on Cobalt's side. Events for one entry are usually in order, but a replayed
  event can show up after newer events for the same entry.

Event types: `entry.created`, `entry.settled`, `entry.reversed`, `entry.returned`.

Listing events has no side effects. It is always safe to retry.

## Get an entry

`GET /v2/ach/entries/{entry_id}` returns the current entry object, or `404`.

## Return an entry

`POST /v2/ach/entries/{entry_id}/returns`

Sends the entry back to the payer, e.g. because the account doesn't exist. Nacha rules require us to
return an entry we can't post within 2 business days of settlement.

Headers: `Authorization`, `Content-Type: application/json`, and **`Idempotency-Key`** (required, up to
255 chars). Repeating a request with the same key and the same body returns the original response
(with an `Idempotent-Replayed: true` header) and does nothing else. Keys are kept for 24 hours.

Body:

```json
{"reason_code": "R03"}
```

| Code | Meaning |
|---|---|
| `R02` | Account closed |
| `R03` | No account / unable to locate account |
| `R04` | Invalid account number |
| `R16` | Account frozen |
| `R17` | File record edit criteria (suspected fraud) |

Responses:

| Status | Meaning |
|---|---|
| `201` | Return submitted. Body: `{"id": "ret_...", "entry_id": ..., "reason_code": ..., "status": "submitted"}`. An `entry.returned` event follows in the feed. |
| `400` | Invalid request (missing key, bad reason code). Do not retry. |
| `401` | Bad API key. Do not retry. |
| `404` | No such entry. |
| `409` | `idempotency_error`: key reused with a different body. Or `already_returned`: this entry was already returned (by an earlier request with a different key). |
| `422` | `invalid_state`: the entry was reversed by the payer and can't be returned. |
| `429` | Rate limited. Nothing was processed. Retry after `Retry-After` seconds. |
| `5xx` | Cobalt error. Nothing was processed. Safe to retry. |

Network timeouts are possible on any request. **A timeout tells you nothing**: the return may or may
not have been submitted.

## Errors

```json
{"error": {"type": "invalid_request_error", "message": "..."}}
```

Rate limit: 20 requests per second per API key.
