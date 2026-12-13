# RailPay Payouts API (fictional)

RailPay pushes money to a debit card over the card networks (push-to-card).
Base URL `https://api.railpay.example`. All amounts are integer cents. USD only.

## Authentication

Every request needs `Authorization: Bearer <api_key>`. A missing or wrong key returns `401`.

## Create a payout

`POST /v1/payouts`

Headers:

| Header | Required | Notes |
|---|---|---|
| `Authorization` | yes | `Bearer <api_key>` |
| `Idempotency-Key` | yes | Up to 255 chars. See "Idempotency" below. |
| `Content-Type` | yes | `application/json` |

Body:

```json
{
  "amount": 5000,
  "currency": "USD",
  "destination": "tok_card_...",
  "reference": "your-own-id-for-this-payout"
}
```

`reference` is stored on the payout and echoed in every webhook and lookup.

Responses:

| Status | Meaning | Body |
|---|---|---|
| `201` | Payout created. `status` is `succeeded` (pushed in real time) or `pending` (the network will confirm later via webhook). | payout object |
| `400` | Invalid request. Do not retry. | `{"error": {"type": "invalid_request_error", "message": ...}}` |
| `401` | Bad API key. Do not retry. | error |
| `402` | Card declined by the network. Do not retry. | `{"error": {"type": "card_error", "code": "card_declined" \| "do_not_honor" \| ...}}` |
| `409` | The `Idempotency-Key` was already used with different parameters. | error |
| `429` | Rate limited. Nothing was processed. Retry after the `Retry-After` header (seconds). | error |
| `5xx` | RailPay error. Nothing was processed. Safe to retry. | error |

Network timeouts are possible on any request. **A timeout tells you nothing**: the payout may or may not have been created.

Payout object:

```json
{
  "id": "po_000001",
  "object": "payout",
  "amount": 5000,
  "currency": "USD",
  "reference": "your-own-id-for-this-payout",
  "status": "pending | succeeded | failed",
  "failure_code": "account_closed",
  "created": 1765000000
}
```

`pending` can move to `succeeded` or `failed`. `succeeded` and `failed` are final.

## Idempotency

If you send `POST /v1/payouts` again with the **same** `Idempotency-Key` and the same body,
RailPay does not create a second payout. It replays the original response (same status and body)
and adds the header `Idempotent-Replayed: true`. Keys are kept for 24 hours.

## Retrieve payouts

- `GET /v1/payouts/{id}` returns the payout object or `404`.
- `GET /v1/payouts?reference={reference}` returns `{"data": [payout, ...]}` (empty if none).

## Webhooks

RailPay POSTs events to your webhook URL:

```json
{
  "id": "evt_000002",
  "type": "payout.succeeded | payout.failed",
  "created": 1765000000,
  "data": {"object": { ...payout object... }}
}
```

- Events are sent for every payout that reaches a final state, **including payouts that were
  already `succeeded` in the create response**.
- Delivery is at-least-once: the same event (same `id`) can arrive more than once.
- Events can arrive in any order, and can arrive before your create call has returned.
- Respond `2xx` to acknowledge. Any other status makes RailPay retry with backoff for 3 days.

### Verifying signatures

Each delivery has a header:

```
RailPay-Signature: t=1765000000,v1=5257a869e7ecebeda32affa62cdca3fa51cad7e77a0e56ff536d0ce8e108d8bd
```

1. Split on `,` to get `t` (unix seconds) and one or more `v1` values.
2. Compute `HMAC-SHA256(key = webhook_secret, message = f"{t}." + raw_request_body)` as lowercase hex.
3. Accept if any `v1` equals the computed value (use a constant-time comparison)
   **and** `t` is within 300 seconds of the current time.
4. Verify against the raw bytes of the body, before parsing JSON.
