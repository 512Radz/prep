# Build a fin platform: payment processor

> **One-line answer.** A merchant-facing API that turns a card payment into an auth, a capture and a settled payout. Every external call is written down *before* it happens, every outcome (including "unknown") is a state, and a double-entry ledger is the only source of truth for money.

## 1. Requirements

**Functional (scope these first, out loud)**
1. Merchant creates a payment (card) and gets a sync result: approved / declined / pending.
2. Authorize, then capture (full or partial); void an auth; refund a capture.
3. Merchant gets webhooks for every state change.
4. Daily settlement: reconcile with the acquirer, pay merchants out net of fees.

**Out of scope:** onboarding/KYB, disputes UI, multi-currency FX (mention as follow-ups).

**Non-functional**
- **Correctness over availability** for money: never double charge, never lose a charge.
- Auth latency p99 < 1.5 s end to end (network is most of it).
- 99.99% for the payment API; durability of every accepted request.
- Auditable: keep every request and every raw processor response.
- PCI: card data never touches most services.

**Scale (round numbers)**: 10M payments/day ≈ 115 TPS avg, 1–2K TPS peak (Black Friday 10×). Ledger: ~4 entries/payment → 40M rows/day.

## 2. Core entities
| Entity | Key fields |
|---|---|
| `Merchant` | id, fee plan version, payout account, webhook URL |
| `PaymentIntent` | id, merchant_id, amount, currency, **idempotency_key**, status |
| `Attempt` | id, payment_id, processor, request, **raw response**, outcome, latency |
| `Capture` / `Refund` | id, payment_id, amount, status |
| `LedgerEntry` | txn_id, account, debit/credit, amount (immutable) |
| `Token` | vault token ↔ PAN (lives only in the PCI vault) |
| `SettlementRecord` | from acquirer file: payment ref, amount, fee, date |

## 3. API
```
POST /v1/payments            Idempotency-Key: <uuid>
  {amount, currency, card_token, capture: "auto"|"manual"}
  -> {id, status: authorized|declined|pending, decline_code}
POST /v1/payments/{id}/capture   {amount}
POST /v1/payments/{id}/void
POST /v1/payments/{id}/refunds   {amount}   Idempotency-Key
GET  /v1/payments/{id}
Webhook -> merchant: payment.authorized | captured | failed | refunded
```

## 4. High-level design
```mermaid
flowchart TB
  M[Merchant / checkout JS] -->|PAN| V[(PCI vault / tokenizer)]
  M -->|token + Idempotency-Key| GW[API gateway<br/>auth, rate limit]
  GW --> PS[Payment service<br/>state machine]
  PS --> DB[(Payments DB<br/>intents + attempts)]
  PS --> RK[Risk check]
  PS --> RT[Processor router]
  RT --> A1[Adapter: Acquirer A]
  RT --> A2[Adapter: Acquirer B]
  A1 --> NET((Card networks / issuer))
  PS --> OB[(Outbox)] --> K[[Event bus]]
  K --> LG[Ledger service]
  K --> WH[Webhook sender]
  SF[Settlement files] --> RC[Reconciler] --> LG
  LG --> PO[Payout service]
```

**Happy path (auth):**
1. Checkout JS sends the PAN straight to the vault and gets a token, so merchant and core services stay out of PCI scope.
2. `POST /payments` with an idempotency key. Payment service inserts `PaymentIntent(status=CREATED)` with a unique `(merchant_id, idempotency_key)`.
3. Risk check (sync, budget ~100 ms, fail-open below a threshold amount).
4. Insert `Attempt(status=SENT)` **and commit**, then call the acquirer adapter.
5. Store the full raw response on the attempt, move intent to `AUTHORIZED` / `DECLINED`, and write an outbox row in the same transaction.
6. Outbox relay publishes the event; ledger posts the entries, webhooks fan out.

## 5. State machine
```mermaid
stateDiagram-v2
  [*] --> CREATED
  CREATED --> AUTH_PENDING: attempt sent
  AUTH_PENDING --> AUTHORIZED
  AUTH_PENDING --> DECLINED
  AUTH_PENDING --> UNKNOWN: timeout / 5xx
  UNKNOWN --> AUTHORIZED: status query / recon
  UNKNOWN --> DECLINED
  AUTHORIZED --> CAPTURED
  AUTHORIZED --> VOIDED
  CAPTURED --> SETTLED: acquirer file
  CAPTURED --> REFUNDED
```

## 6. Deep dives

**Timeouts are unknown, not failed.** The DB write and the processor call can't be atomic. So: write the attempt first, call, then record. On timeout the payment goes to `UNKNOWN`; a resolver queries the acquirer by our attempt id (sent as their idempotency key / order ref) and, failing that, the next settlement file decides. Never retry an auth with a new id, that is a double charge. Tell the merchant `pending`.

**Idempotency at two layers.** Inbound: unique `(merchant, key)` plus a stored response, so a retry returns the same body. Outbound: our attempt id goes to the acquirer as their idempotency key.

**Ledger.** Double-entry, append-only. Auth = no money moves (optional memo hold). Capture: debit `acquirer_receivable`, credit `merchant_payable`, credit `fee_revenue`. Refund reverses. Balances are sums; corrections are new entries.

**Settlement and recon.** Acquirer sends a daily file. Three-way match: our captures vs file vs bank deposit. Mismatches go to a break queue with an owner and an SLA. Payout = `merchant_payable` minus reserve, on the merchant's schedule.

**Multi-acquirer routing.** Adapters behind one interface (`authorize`, `capture`, `refund`, `status`) so the core never sees vendor JSON. Router picks by BIN, cost, health. Route rules are **versioned config**, and each attempt records which version picked it.

**Webhooks.** At-least-once from the outbox, signed (HMAC), exponential retry for 3 days, event ids so merchants dedupe.

## 7. Tradeoffs to say out loud
- **Sync auth vs async:** sync because checkout needs an answer; async everything after.
- **SQL (Postgres, sharded by merchant)** for intents and ledger: we need transactions and unique constraints more than write scale.
- **Fail-open vs fail-closed risk:** fail-open under a small amount, closed above; that limit is config.

## 8. Where the interviewer will probe
- "The acquirer times out. What does the merchant see, and what happens next?"
- "How do you prove you never double captured?" (unique constraints + recon + ledger invariants: sum of debits = credits per txn)
- "Acquirer A goes down mid-day." (circuit breaker, router fails over new auths only; in-flight stay with A)
- "How do you test this?" (fake acquirer adapter with scripted faults: timeout, 500, late success; contract tests per adapter)
- "Who owns a break in recon?" (payments ops, with an alert and a runbook)
