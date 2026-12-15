# Interviewer guide: Early Pay, Java (AI-assisted round)

**Spoilers.** For the person running the round, or for self-grading afterwards.

## What this round measures

1. Can the candidate get oriented in an unfamiliar codebase and a bank's API doc quickly, with AI help?
2. Can they consume an **at-least-once, out-of-order event feed** that moves money: cursor handling,
   idempotent state transitions, crash safety, exact money parsing?
3. Do they reason about the business risk (we're fronting money before it settles) and drive the AI
   deliberately, or accept whatever it produces?

Compared with the Instant Transfer round (outbound API calls + webhooks), this one is **inbound and
pull-based**: the hard parts are the consumer loop and the state machine, not the outbound call.

## Running it (75 min)

| Time | What happens | Interviewer does |
|---|---|---|
| 0–5 | Read README, run tests, Part 0 | Do they read `FakeCobaltBank` / the API doc, or prompt blind? |
| 5–25 | Part 1 | If they're still on name matching at 20 min, nudge them on. |
| 25–45 | Part 2 | If they don't raise it: "your process dies halfway through a page. What happens on restart?" |
| 45–60 | Part 3 | Ask "Jane already spent the paycheck. Now what?" |
| 60–65 | Run hidden tests: `./grade.sh ../project` | Don't share them before this. |
| 65–75 | Walkthrough + follow-ups | Pick 3–4 questions below. |

## Rubric (1–4 each)

| Area | 1: concern | 2: mixed | 3: hire | 4: strong hire |
|---|---|---|---|---|
| **Correctness** | Visible tests mostly failing | Part 1–2 pass | All visible tests pass | Visible + most hidden tests pass |
| **Money safety** | `double` for amounts, or a reversal skipped when the balance is low, or double credit | `long` cents via `BigDecimal`; one double-move path missed | Every money move happens exactly once under duplicates and replays | Uses the ledger reference (or a unique key) as the idempotency guard for money, not just in-memory state; explains why |
| **Feed consumption** | Starts from the beginning every sync, or stops on a short page | Cursor kept but advanced before processing | Cursor advanced only after the page is applied; `has_more` respected | Talks about committing effects + cursor in one transaction, poison events, dead-letter queue, lag metrics |
| **State machine** | Status overwritten by whatever event arrived last | Handles duplicates, not out-of-order replays | Explicit transitions; terminal states final; late `created` ignored | Draws the state diagram unprompted; handles "settled/reversed for an entry never seen" |
| **Retries / returns** | No timeout, or retries 401 | Retries but no backoff, or new Idempotency-Key per attempt | Backoff, 3 attempts, Retry-After, stable return key, `already_returned` treated as done | Explains why a return must not be marked done before the bank confirms (Nacha), and why GET is safe to retry blindly |
| **Product / risk judgement** | Treats eligibility rules as string checks to get green | Follows the table | Can explain why each rule exists (fraud, misdirected pay, exposure) | Proposes better signals (employer history, deposit pattern, account age) and how to tune the limit |
| **Code quality / tests** | One giant function | Readable | Small handlers per event type, adds own tests | Tests for the failure modes they reasoned about |
| **AI usage** | Pastes the whole README, accepts output unread | Uses AI, verifies only by running tests | Focused prompts, reviews diffs, catches at least one AI mistake | Uses AI for exploration and test generation too; explains every line; pushes back |

Hire bar: mostly 3s, no 1 in money safety or feed consumption.

## Traps where AI-generated code usually goes wrong

Each one is a good "walk me through this line" prompt.

1. **`(long) (Double.parseDouble(amount) * 100)`.** `4.35 * 100 == 434.99999999999994`, so a $4.35
   deposit credits $4.34. Use `new BigDecimal(amount).movePointRight(2).longValueExact()`.
   (`amountsThatBreakDoubles`)
2. **Advancing the cursor before applying the page** (or saving the deposit row before posting the
   money). A crash mid-page then skips a paycheck forever. (`crashMidPageLosesNothingAndPaysOnce`)
3. **Dedupe by event id only, with no state checks.** It handles exact repeats, but the seen-ids set
   has to be stored, grow forever and commit atomically with the money. And any event the bank
   re-emits under a new id (or a handler that ignores current state) pays twice. Checking the
   entry's **current state** gives the same guarantee from data you already keep.
   (`replayedCreatedAfterReversalDoesNotPayAgain`, `duplicateReversalTakesMoneyBackOnce`)
4. **Overwriting status with the latest event** (`dep.status = event_status`). Regresses `settled` back
   to `early` on a replay.
5. **Substring name matching** (`"AL" in "ALLISON LIM"`) or exact full-string matching (fails on
   `DOE, JANE A`). (`wholeWordsOnly`, `lastCommaFirst`)
6. **Stopping pagination when `len(data) < limit`.** The bank serves 3 per page whatever you ask for.
7. **Skipping the reversal when the member can't cover it** (catching `InsufficientFundsException` and
   moving on). That's free money for a fraudster: link a payroll that reverses, spend it, keep it.
8. **Counting held or settled deposits toward the $5,000 exposure limit**, or only counting deposits
   from this sync.
9. **Marking a return done before the bank confirms**, or generating a fresh `UUID.randomUUID()` Idempotency-Key
   per attempt. Either loses the return or (without `already_returned` handling) wedges the feed.
10. **Retrying 401s** and hammering the bank, or swallowing every exception so `sync()` "succeeds"
    while silently dropping events.
11. **Logging the full account number.** Mask to the last 4.
12. Part 0: `Math.floorDiv(-5, 100) == -1` and `Math.floorMod(-5, 100) == 95`. Fixing it with
    `Math.abs()` but losing the sign, or special-casing only `-5`. (Plain `/` and `%` truncate
    toward zero, so `-5 / 100 == 0` and `-5 % 100 == -5`: also wrong without the sign handling.)

## Follow-up questions

- The early credit is effectively an unsecured loan for 1–2 days. What's our loss model? Which
  numbers would you watch to tune the $5,000 limit?
- How would you persist this in Postgres so "apply the page and move the cursor" is atomic? Which
  unique constraints do the work? (`deposits.entry_id` PK, `ledger_entries.reference` unique.)
- One event in the feed always throws (bad data). The whole feed is now stuck. What do you do?
  (Retry N times, dead-letter with an alert, keep consuming; reconcile against `GET /entries`.)
- A reversal takes a member $1,400 negative. What does the member experience? Collections? How
  would you message it in the app?
- Cobalt is down for 6 hours on payday morning. What does the member see? What do you page on?
  (Feed lag, oldest unprocessed event age, returns approaching the Nacha deadline.)
- Fraud: a member changes their legal name, or a fraud ring opens accounts and points stolen payroll
  at them. Which signals would catch it? (Name match history, first deposit from this employer,
  account age, device signals, deposit velocity.)
- How would you backfill if we discovered a bug that held deposits it shouldn't have?
- How would you run two consumers for availability without double paying?

## Self-grading checklist (when practising alone)

1. Time-box strictly; stop at 60 minutes of building.
2. Run `./mvnw -q test` in the project, then the hidden tests: `./grade.sh <path-to-project>`.
3. Score yourself on the rubric, then read `SOLUTION.md` and diff against
   `solution/com/neobank/earlypay/EarlyPayService.java`.
4. Answer three follow-ups out loud in under two minutes each.
5. Re-read your AI chat: where did you accept something you couldn't explain?
