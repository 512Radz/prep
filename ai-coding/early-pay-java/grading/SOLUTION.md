# Reference solution notes

`solution/com/neobank/earlypay/EarlyPayService.java` (plus the Part 0 fix in
`solution-part0/Statements.java`) passes all 40 visible and 21 hidden test cases:

```bash
./grade.sh ../project --reference
```

## Part 0 fix

```java
public static String formatUsd(long cents) {
    String sign = cents < 0 ? "-" : "";
    long abs = Math.abs(cents);
    return String.format(Locale.US, "%s$%,d.%02d", sign, abs / 100, abs % 100);
}
```

`Math.floorDiv`/`floorMod` round toward negative infinity: `-5` becomes `-1` dollars and `95` cents.
Format the magnitude, then add the sign.

## Shape of the solution

```
sync()                        one at a time (lock)
  loop: GET /v2/ach/events?limit=100&cursor=…   (3 attempts, backoff, Retry-After, 10s timeout)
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

- **Java specifics.** `Deposit` is an immutable record, so state changes replace the map entry.
  Money currently credited per entry is tracked beside it (`credited`), which is what a reversal
  takes back. `sync()` holds a `ReentrantLock`; `getDeposit`/`depositsFor` take it too, so readers
  never see a half-applied page.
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
- **`BigDecimal` for amounts** (`movePointRight(2).longValueExact()`), with a strict `\d+\.\d{2}` format check: a malformed amount is a loud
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
