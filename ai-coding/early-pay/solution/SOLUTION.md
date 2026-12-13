# Reference solution notes

`solution/early_pay.py` passes all visible and hidden tests:

```bash
EARLY_PAY_IMPL=solution.early_pay python3 -m unittest discover -s tests -t .
EARLY_PAY_IMPL=solution.early_pay python3 -m unittest discover -s solution -t .
```

(`tests/test_statements.py` still fails until you apply the Part 0 fix below; it imports
`neobank.statements` directly.)

## Part 0 fix

```python
def format_usd(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    dollars, rem = divmod(abs(cents), 100)
    return f"{sign}${dollars:,}.{rem:02d}"
```

Python's `divmod` floors toward negative infinity: `divmod(-5, 100) == (-1, 95)`. Format the
magnitude, then add the sign.

## Shape of the solution

```
sync()                        one at a time (lock)
  loop: GET /v2/ach/events?limit=100&cursor=…   (3 attempts, backoff, Retry-After, timeout)
        apply every event on the page
        THEN cursor = next_cursor               (crash mid-page -> page is re-read, apply is idempotent)
        stop when has_more is false

_apply(event) -> handler by event type, keyed on the entry's current state:

            created                 settled                       reversed                 returned
  (none)    route + decide          route, credit now -> SETTLED  record REVERSED          record RETURNED
  HELD      ignore                  credit now -> SETTLED         -> REVERSED (no money)   ignore
  EARLY     ignore                  -> SETTLED (no money)         debit back -> REVERSED   ignore
  SETTLED   ignore                  ignore                        debit back -> REVERSED   ignore
  REVERSED  ignore                  ignore                        ignore                   ignore
  RETURNED  ignore                  ignore                        ignore                   ignore

route: no member -> POST return R03; closed -> R02 (Idempotency-Key "return-<entry id>")
       the deposit is saved as RETURNED only after the bank answers 201 or 409 already_returned
decide: opted_out -> not_payroll -> name_mismatch -> over_limit -> credit early
```

Key decisions:

- **State machine over event-id dedupe.** Every handler looks at the entry's current state, so exact
  duplicates and late replays (a `created` after `reversed`) are both no-ops, without a separate
  ever-growing table of seen event ids that would have to commit atomically with the money.
- **The ledger reference is the idempotency key for money.** `ach:<entry>:credit` and
  `ach:<entry>:reversal` are checked before posting. In production that's a unique constraint on
  `ledger_entries.reference`, so even a crash between "post" and "save the deposit row" can't double
  pay on retry.
- **Money first, then state, then cursor.** If posting fails, nothing was saved, and the page is
  re-read next time. If the notification fails after the money moved, the member misses a push but
  the money is right (production: outbox).
- **Returns block the cursor.** If the bank can't be reached to return an entry, `sync()` raises
  without moving past it. The stable Idempotency-Key makes the next attempt safe whether or not the
  first one landed; `409 already_returned` counts as done.
- **Reversals always succeed** (`allow_negative=True`). Skipping one when the balance is low is the
  fraud hole this product is most exposed to.
- **`Decimal` for amounts**, with a strict `\d+\.\d{2}` format check: a malformed amount is a loud
  error, not a guess.
- **Name match on whole tokens, initials dropped.** First and last legal name tokens must both
  appear. Handles `DOE, JANE A`, rejects `ALLISON LIM` for `Al Li`.

## What production would add

- Postgres: `deposits(entry_id PK, member_id, amount_cents, status, …)`, `ledger_entries(reference
  UNIQUE)`, `feed_cursor(name PK, cursor)`. Apply a page's effects and update the cursor in **one
  transaction**.
- A dead-letter path: an event that fails N times is parked with an alert so one bad record can't
  stall payday for everyone. A reconcile job compares our deposits against `GET /entries/{id}`.
- Return deadline tracking: alert well before the Nacha 2-business-day window closes.
- Metrics: feed lag (now minus newest event `created`), events/min, early-credit exposure total,
  reversal rate by employer, hold reasons, returns by code.
- Risk: limit per member tuned by tenure and deposit history; first deposit from a new employer
  held; reversal-then-spend patterns flagged; negative balances routed to Collections with an
  in-app explanation.
- Notifications through an outbox so they're sent exactly once after the transaction commits.
