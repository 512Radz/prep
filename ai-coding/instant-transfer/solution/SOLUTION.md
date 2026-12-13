# Reference solution notes

`solution/transfers.py` passes all visible and hidden tests:

```bash
TRANSFERS_IMPL=solution.transfers python3 -m unittest discover -s tests -t .
TRANSFERS_IMPL=solution.transfers python3 -m unittest discover -s solution -t .
```

(`tests/test_p2p.py` still fails until you apply the Part 0 fix below; it imports `neobank.p2p` directly.)

## Part 0 fix

```python
def send(self, from_user, to_user, amount_cents, memo=""):
    if not isinstance(amount_cents, int) or isinstance(amount_cents, bool) or amount_cents <= 0:
        raise ValueError("amount must be a positive integer number of cents")
    ...
```

Validate at the service boundary; the ledger legitimately posts negative amounts (debits). Follow-up
worth raising: the two `post` calls aren't atomic. If the credit fails, the debit has already
happened. Fix with a ledger method that posts a balanced set of entries under one lock / DB
transaction.

## Shape of the solution

```
create_transfer
  _reserve (under lock)      idempotency lookup -> validate -> limit -> place hold -> save row (PROCESSING)
  _submit  (no lock)         POST /v1/payouts, Idempotency-Key = transfer id, 3 attempts
      201 succeeded            -> _complete: capture hold as [amount, fee]
      201 pending              -> stay PROCESSING, wait for webhook
      402                      -> _fail: release hold, failure_reason=declined:<code>
      400/401                  -> _fail (our bug, nothing created)
      409                      -> ambiguous (key reused with other params: our bug, payout may exist)
      429/5xx every attempt    -> _fail provider_unavailable (contract: nothing processed)
      any timeout + exhausted  -> ambiguous: KEEP the hold, needs_review, reconcile decides
handle_webhook
  verify HMAC(raw body) + 300s tolerance -> dedupe event id -> find transfer by reference
  -> _apply_payout -> _complete/_fail (both no-ops unless PROCESSING)
reconcile_processing
  GET /v1/payouts?reference=<id> -> apply if found; else resubmit with the SAME key (inside 23h), else fail
```

Key decisions:

- **The transfer id is both our reference and the Idempotency-Key.** One stable identifier ties the
  create call, retries, reconcile resubmits and webhooks together.
- **State transitions are guarded by `status == PROCESSING`.** That single check makes duplicate
  webhooks, late `failed` after `succeeded`, and the sync-201-plus-webhook race all safe.
- **Lock scope:** reservation is atomic (no double hold for concurrent duplicates, no overdraft),
  the network call is outside the lock. In production the lock is a DB transaction plus a
  `UNIQUE(user_id, client_request_id)` constraint.
- **Amount cross-check** on every payout we apply: if RailPay reports a different amount, don't move
  money; flag for review.
- **Retry-After is capped** (10s) because this runs in the member's request path. A real system would
  return `processing` to the app quickly and finish asynchronously.

## What production would add

- Postgres tables for transfers and webhook events; a transactional outbox so "save transfer + enqueue
  payout job" commit together; a worker does `_submit` instead of the request thread.
- Webhook handler that only verifies, stores the raw event and acks; processing happens async.
- Metrics: success/decline rate by code, attempts per transfer, age of oldest PROCESSING, signature
  failures. Page on PROCESSING older than N minutes.
- Member push notification on completed/failed; reversal handling (`payout.returned`) as a new credit.
- Secrets in a vault, API key rotation, webhook secret rotation (multiple `v1` values are already
  accepted).
