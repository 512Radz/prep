# AI-assisted coding round: Instant Transfer to a debit card

A practice exercise in the style of a fintech "AI-assisted coding" interview round: you get a small
existing codebase, a new external API to integrate, and an AI coding assistant. You are judged on
the code you ship **and** on how you drive the AI.

**Time box:** 75 minutes (5 warm-up, 60 build, 10 walkthrough). Python 3.11+, standard library only.

> Interviewers / self-graders: see [INTERVIEWER.md](INTERVIEWER.md). The reference solution is in
> [`solution/`](solution/). Don't open either until you're done.

## Context

You're an engineer on the Money Movement team at a neobank. Members can already send money to each
other instantly (`neobank/p2p.py`). Product now wants **Instant Transfer**: a member moves money from
their spending account to a debit card they've linked at another bank, and it arrives in seconds.

We've signed with **RailPay**, a push-to-card payouts provider. Its API is in
[docs/railpay_api.md](docs/railpay_api.md). In tests, `neobank/railpay_fake.py` stands in for RailPay
(including its failure modes). Treat the fake as the provider's code: don't edit it.

## The codebase

```
neobank/
  ledger.py        accounts, balances, holds (integer cents)    existing
  cards.py         linked external debit cards                  existing
  p2p.py           member-to-member transfers                   existing
  clock.py         Clock / FakeClock (sleep is instant in tests) existing
  railpay_fake.py  the provider, as an in-memory fake          provided, read-only
  transfers.py     Instant Transfer service                     YOU IMPLEMENT THIS
docs/railpay_api.md
tests/             test_ledger, test_p2p, test_instant_transfer
```

Run the tests from this folder:

```bash
python3 -m unittest discover -s tests -t .        # everything
python3 -m unittest tests.test_instant_transfer    # just the new feature
```

At the start, the ledger tests pass and the rest fail.

## Part 0: warm-up bug (5 min)

Support escalated: *"A member pulled money out of a friend's account using Pay Anyone."*
`tests/test_p2p.py::test_rejects_non_positive_amounts` reproduces it. Fix it.

## Part 1: create a transfer (20 min)

Implement `InstantTransferService.quote_fee`, `create_transfer` and `get_transfer`.

| Rule | Detail |
|---|---|
| Fee | 1.5% of the amount, rounded half up to the cent, minimum $0.25, maximum $15.00. The member pays amount + fee; only the **amount** is pushed to the card. |
| Amount | Integer cents, $1.00 to $2,500.00 per transfer. |
| Daily limit | $5,000.00 per member in any rolling 24 hours, counting transfers that haven't failed. Fees don't count. |
| Card | Must exist, belong to the member, and be `instant_eligible`. Don't reveal whether another member's card id exists. |
| Funds | Hold amount + fee on the member's account **before** calling RailPay. Not enough available balance: reject without calling RailPay. |
| Success | Capture the hold as two statement lines: the transfer, then the fee. Status `completed`. |
| Rejections | Raise `TransferError(code)` with one of: `invalid_amount`, `card_not_found`, `card_not_eligible`, `limit_exceeded`, `insufficient_funds`, `idempotency_conflict`. |

## Part 2: idempotency and provider failures (20 min)

- The mobile app retries on flaky networks and sends the same `client_request_id`. A repeat with the
  same parameters returns the original transfer and never pays twice. A repeat with different
  parameters raises `idempotency_conflict`. Request ids are scoped per member.
- Call RailPay with a timeout. Retry transient failures (timeouts, `429`, `5xx`) up to **3 attempts in
  total** with exponential backoff, honouring `Retry-After`. Never retry `4xx` (other than `429`).
- A card decline (`402`) fails the transfer, releases the hold, and records the decline code in
  `failure_reason`.
- Read the API doc carefully about what each failure **guarantees**. Decide what to do with the
  member's money when you've run out of retries, and be ready to defend it.

## Part 3: webhooks (15 min)

Implement `handle_webhook(headers, body) -> status code`.

- Verify the signature and timestamp as the doc describes. Reject bad ones with `400` and change nothing.
- `payout.succeeded` completes a `processing` transfer; `payout.failed` fails it and releases the hold.
- Deliveries can repeat, arrive in any order, and arrive for a payout that already completed
  synchronously. None of that may move money twice.

## Stretch (if time remains)

1. `reconcile_processing()`: a periodic job that resolves transfers stuck in `processing` using
   `GET /v1/payouts?reference=...`.
2. Two identical requests arriving concurrently on different threads pay once.
3. Write down (in a few bullets) what you'd change for production: persistence, the outbox pattern,
   alerting, member notifications, metrics.

## Ground rules for the AI assistant

Use it as you would at work: explore the codebase, generate code, write tests. Narrate what you're
asking it and why. You own the result: you'll be asked to explain any line it wrote, and the hidden
tests probe exactly the places where generated code usually goes wrong.
