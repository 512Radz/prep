# Interviewer guide: Instant Transfer (AI-assisted round)

**Spoilers.** For the person running the round, or for self-grading afterwards.

## What this round measures

1. Can the candidate get oriented in an unfamiliar codebase quickly, with AI help?
2. Can they integrate an external money-moving API **safely**: idempotency, retries, timeouts,
   ambiguous outcomes, webhook security?
3. Do they drive the AI deliberately (good context, small steps, verification) or accept whatever it
   produces?

## Running it (75 min)

| Time | What happens | Interviewer does |
|---|---|---|
| 0–5 | Read README, run tests, Part 0 | Watch how they orient: do they read `ledger.py` and the API doc, or prompt blind? |
| 5–25 | Part 1 | Nudge if they're still on fee rounding at 20 min. |
| 25–45 | Part 2 | Ask "what happens to the member's money if all 3 attempts time out?" if they don't raise it. |
| 45–60 | Part 3 | |
| 60–65 | Run hidden tests: `python3 -m unittest discover -s solution -t .` | Don't share them before this. |
| 65–75 | Walkthrough + follow-ups | Pick 3–4 questions below. |

## Rubric (1–4 each)

| Area | 1: concern | 2: mixed | 3: hire | 4: strong hire |
|---|---|---|---|---|
| **Correctness** | Visible tests mostly failing | Part 1–2 pass | All visible tests pass | Visible + most hidden tests pass |
| **Money safety** | Floats for money, or releases the hold on timeout, or double-charges | Integer cents, holds used, one ambiguity missed | Hold kept when outcome unknown; terminal states final | Explains ambiguous vs. definite failure from the API contract unprompted; amount cross-check on payouts |
| **Idempotency** | New Idempotency-Key per retry | Stable key, client retries not handled | Both layers: client_request_id + provider key derived from the transfer id | Discusses DB unique constraint, concurrent duplicates, key TTL vs reconcile |
| **Retries / timeouts** | No timeout, or retries 4xx | Retries but no backoff | Backoff, 3 attempts, Retry-After honoured | Jitter, caps Retry-After, explains why not to retry 402/400 |
| **Webhooks / security** | No signature check, or `==` compare | Signature checked, no timestamp | HMAC over raw body, constant-time compare, tolerance, dedupe by event id | Matches on reference not payout id; returns 2xx for unknown references; no token in logs |
| **Code quality / tests** | One giant function | Readable | Clear state transitions, small helpers, adds own tests | Tests for the failure modes they reasoned about |
| **AI usage** | Pastes the whole README, accepts output unread | Uses AI, verifies by running tests only | Gives focused context, reviews diffs, catches at least one AI mistake | Uses AI for exploration and test generation too; explains every line; pushes back on wrong suggestions |

Hire bar: mostly 3s, no 1 in money safety or idempotency.

## Traps where AI-generated code usually goes wrong

Watch for these; each is a good "walk me through this line" prompt.

1. **Releasing the hold after retries are exhausted on timeouts.** The API doc says a timeout guarantees
   nothing. The payout may exist, so the money is gone; releasing lets the member spend it twice.
   Correct: stay `processing`, flag for reconciliation. (`test_all_attempts_time_out_keeps_the_hold`)
2. **Mixed failures**: timeout, then 503, then 503. The last response "looks" definitive, but the first
   attempt may have gone through. Any timeout in the loop makes the outcome ambiguous.
3. **Generating a fresh `uuid4()` Idempotency-Key inside the retry loop.** Defeats the purpose.
4. **Floats**: `amount * 0.015` and `round()` (banker's rounding: `round(150.5) == 150`). Fee tests
   catch 154.5 → 155.
5. **Matching webhooks on `provider_payout_id`.** After an ambiguous timeout you never learned the id;
   the `reference` field is the only join key.
6. **Returning 4xx/5xx for unknown or already-processed events**: the provider retries for 3 days.
7. **`signature == expected`** instead of `hmac.compare_digest`; verifying after `json.loads` + re-dump
   instead of over the raw bytes; no timestamp tolerance (replay).
8. **Holding a lock across the network call** (serialises all transfers) vs. **no lock at all** (two
   concurrent identical requests both pay). Good answer: persist the transfer + hold atomically, then
   call out.
9. **Logging the card token or putting provider error bodies in `failure_reason`.**
10. **Counting failed transfers toward the daily limit**, or counting the fee.
11. Part 0: fixing only negatives and missing zero, or fixing it in the ledger in a way that breaks
    legitimate credits. Bonus: noticing `send` isn't atomic (debit can succeed and credit fail).

## Follow-up questions

- The service crashes after RailPay returns 201 but before you capture the hold. What happens? How do
  you make that recoverable? (Webhook still arrives; reconcile job; outbox / state machine in DB.)
- How would you store transfers and webhook events in Postgres? Which unique constraints do the work?
- Reconcile found no payout for a transfer from 25 hours ago. Resubmit? (Idempotency key has expired;
  resubmitting could double pay if RailPay's lookup is lagging. Fail it and alert, or check with ops.)
- RailPay has a 30-minute outage. What does the member see? What do you page on?
- The network reverses a succeeded payout a week later (card account closed). How does the ledger
  model that? (A new credit entry, never editing history.)
- How would you add a second provider for failover without double paying?
- Fraud: a member links a new card and instantly sends their full balance. What controls would you
  add? (Card age, velocity, name match on the card, risk scoring before the hold.)
- What metrics and alerts would you ship with this? (Success rate by decline code, p99 latency,
  processing-age histogram, webhook signature failures, reconcile resolutions.)

## Self-grading checklist (when practising alone)

1. Time-box strictly; stop at 60 minutes of building.
2. Run `python3 -m unittest discover -s tests -t .` and then the hidden tests
   `python3 -m unittest discover -s solution -t .`.
3. Score yourself on the rubric, then read `solution/SOLUTION.md` and diff against
   `solution/transfers.py`.
4. Answer three follow-ups out loud in under two minutes each.
5. Re-read your AI chat: where did you accept something you couldn't explain?
