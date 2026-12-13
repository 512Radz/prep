# AI-assisted coding round: Early Pay (get paid up to 2 days early)

A practice exercise in the style of a fintech "AI-assisted coding" interview round: you get a small
existing codebase, a new external API to integrate, and an AI coding assistant. You are judged on
the code you ship **and** on how you drive the AI.

**Time box:** 75 minutes (5 warm-up, 60 build, 10 walkthrough). Python 3.11+, standard library only.

> Interviewers / self-graders: see [INTERVIEWER.md](INTERVIEWER.md). The reference solution is in
> [`solution/`](solution/). Don't open either until you're done.

## Context

You're an engineer on the Deposits team at a neobank. Our sponsor bank, **Cobalt Bank**, holds the
member accounts, so every paycheck an employer sends by ACH lands at Cobalt a day or two before it
settles. Product wants **Early Pay**: as soon as Cobalt tells us a payroll deposit is on its way, credit
the member, instead of waiting for settlement. We're fronting the money, so we only do it when we're
confident the deposit is real and really theirs.

Cobalt exposes an events feed and a returns endpoint: [docs/cobalt_ach_api.md](docs/cobalt_ach_api.md).
In tests, `neobank/cobalt_fake.py` stands in for Cobalt (including its failure modes). Treat the fake
as the bank's code: don't edit it.

## The codebase

```
neobank/
  ledger.py         accounts and balances (integer cents)            existing
  members.py        members, their account numbers, Early Pay opt-in existing
  notifications.py  push notifications to the app                    existing
  statements.py     money formatting for statements                  existing
  clock.py          Clock / FakeClock (sleep is instant in tests)    existing
  cobalt_fake.py    the bank, as an in-memory fake                   provided, read-only
  early_pay.py      Early Pay service                                YOU IMPLEMENT THIS
docs/cobalt_ach_api.md
tests/              test_ledger, test_statements, test_early_pay
```

Run the tests from this folder:

```bash
python3 -m unittest discover -s tests -t .      # everything
python3 -m unittest tests.test_early_pay         # just the new feature
```

At the start, the ledger tests pass and the rest fail.

## Part 0: warm-up bug (5 min)

Support escalated: *"My statement says my balance is $-1.95, but the app says I'm 5 cents overdrawn."*
`tests/test_statements.py` reproduces it. Fix it.

## Part 1: decide what to do with each deposit (20 min)

Implement `EarlyPayService.sync`, `get_deposit` and `deposits_for` well enough to handle
`entry.created` events. For each new ACH entry, decide in this order:

| Check | Outcome |
|---|---|
| `account_number` matches no member | Return it to the bank with `R03`. Status `returned`. |
| The member's account is `closed` | Return it with `R02`. Status `returned`. |
| Member hasn't opted in (`early_pay_enabled` is false) | Status `held`, `hold_reason="opted_out"`. |
| Not payroll: `sec_code` isn't `PPD`, or `company_entry_description` (trimmed, any case) isn't one of `PAYROLL`, `SALARY`, `DIR DEP`, `DIRECT DEP` | `held`, `not_payroll` |
| `receiver_name` doesn't match the member's legal name: both the member's first and last names must appear as whole words, ignoring case, punctuation and middle initials | `held`, `name_mismatch` |
| The member's outstanding early credits (credited early, not yet settled) plus this one would exceed **$5,000.00** | `held`, `over_limit` |
| Otherwise | Credit the member now. Status `early`. Ledger description includes the company name. Send one `early_pay` notification. |

- `amount` in the feed is a decimal string in dollars. Store and post integer cents.
- A `held` deposit moves no money yet. Nothing is sent to the member.

## Part 2: the feed, settlement and a flaky bank (20 min)

- Read the whole feed: follow `next_cursor` until `has_more` is false. The next `sync()` must carry on
  from where the last one stopped, not start over.
- Delivery is at-least-once and replays can arrive out of order. Applying the same event twice must
  never move money twice or send a second notification.
- `entry.settled`: an `early` deposit becomes `settled` (no money moves). A `held` deposit is credited
  now (description includes the company name), becomes `settled`, and the member gets one
  `deposit_received` notification. If we never saw the entry before, treat it as final money for
  that member.
- Every request needs a timeout. Retry timeouts, `429` and `5xx` up to **3 attempts in total** with
  exponential backoff, honouring `Retry-After`. Don't retry other `4xx`. If the bank still can't be
  reached, raise `SyncError`; calling `sync()` again later must lose nothing.
- Returns go through `POST /v2/ach/entries/{id}/returns`. Read the API doc on what a timeout guarantees.

## Part 3: reversals (15 min)

An employer can reverse a deposit before or after it settles (wrong person, paid twice).

- `entry.reversed` on a deposit we credited (early or at settlement): take the money back, even if
  that takes the member's balance negative (`ledger.post(..., allow_negative=True)`), set status
  `reversed`, and send one `deposit_reversed` notification.
- A reversal of a `held` deposit moves no money; status `reversed`.
- Reversals can be duplicated and replays can arrive late. Money comes back exactly once, and a
  reversed deposit never gets paid again.
- A reversed deposit no longer counts toward the $5,000 limit.

## Stretch (if time remains)

1. Two `sync()` calls running at the same time (say, a deploy overlapped two schedulers) pay once.
2. Nacha requires a return within 2 business days of settlement. How would you guarantee that if
   Cobalt is down for a day, or one event keeps failing?
3. Write down (in a few bullets) what you'd change for production: persistence, transactions around
   "apply a page and move the cursor", alerting, fraud signals, the member experience of a reversal.

## Ground rules for the AI assistant

Use it as you would at work: explore the codebase, generate code, write tests. Narrate what you're
asking it and why. You own the result: you'll be asked to explain any line it wrote, and the hidden
tests probe exactly the places where generated code usually goes wrong.
