# Build a fin platform: payment processor

> **Understanding the problem.** A payment processor (think Stripe) lets merchants take card payments without talking to card networks themselves. The merchant's checkout sends card details, we ask the card network and the customer's bank to approve, then we move the money to the merchant a day or two later. The hard part is that the network is slow, flaky and asynchronous, while money must never be lost or charged twice.

## Functional requirements

**Core requirements**
1. Merchants should be able to create a payment for an amount and charge a customer's card.
2. Merchants should be able to capture, void or refund a payment.
3. Merchants should be able to see the status of a payment and get notified when it changes.
4. Merchants should get paid out the money they collected, minus fees.

**Below the line (out of scope)**
- Merchant onboarding and KYB
- Disputes and chargebacks
- Multi-currency and FX
- Subscriptions and invoicing

## Non-functional requirements

**Core requirements**
1. The system should never charge a customer twice or lose a payment (correctness over availability).
2. The system should be secure: raw card numbers are isolated (PCI) and every request is authenticated.
3. The system should be durable and auditable: every request and every network response is kept.
4. The system should handle 10K payments per second at peak with authorization in under ~2 seconds.

**Below the line**
- Multi-region active-active
- Fraud models (assume a risk service exists)

## Core entities
- **Merchant**: who gets paid; fee plan, payout account, webhook URL.
- **Payment**: one intent to charge an amount; has a status and an idempotency key.
- **Attempt**: one call to a card network/acquirer for a payment, with its raw response.
- **Refund**: money going back to the customer for a payment.
- **Ledger entry**: an immutable debit or credit that records where money is.
- **Payout**: a transfer of a merchant's balance to their bank.

## API
```
POST /payments                     Idempotency-Key: <key>
  { amount, currency, card_token, capture: "auto" | "manual" }
  -> Payment { id, status }

POST /payments/{id}/capture  { amount }
POST /payments/{id}/void
POST /payments/{id}/refunds  { amount }      Idempotency-Key: <key>
GET  /payments/{id}                          -> Payment
Webhook to merchant: payment.succeeded | payment.failed | refund.succeeded
```
Merchants authenticate with an API key. The card number is never in this API: checkout sends it straight to our vault and gets back a `card_token`.

## High-level design

The final design. Each requirement below walks through the part of it that serves that requirement.

```mermaid
flowchart TB
  C[Checkout JS] -->|card number| V[(Card vault / tokenizer)]
  M[Merchant server] -->|card_token + Idempotency-Key| GW[API gateway<br/>auth, rate limit]
  GW --> PS[Payment service<br/>state machine]
  PS --> DB[(Payments DB<br/>payments + attempts<br/>sharded by merchant)]
  PS --> RK[Risk service]
  PS --> RT[Acquirer router<br/>versioned routing config]
  RT --> A1[Adapter: acquirer A]
  RT --> A2[Adapter: acquirer B]
  A1 --> N((Card networks + issuing banks))
  A2 --> N
  RS[Unknown-status resolver] --> RT
  RS --> DB
  DB --> OB[(Outbox)] --> K[[Event stream]]
  K --> WH[Webhook service] --> M
  K --> L[Ledger service<br/>double-entry]
  L --> LDB[(Ledger DB)]
  SF[Acquirer settlement files] --> RC[Reconciler] --> L
  L --> PO[Payout service] --> MB((Merchant bank))
```

### 1) Merchants should be able to create a payment and charge a card
1. Checkout JS sends the card number to the **card vault**, which returns a token. Only the vault is in PCI scope.
2. Merchant calls `POST /payments` with the token. The **payment service** saves a Payment (`PENDING`) and an Attempt.
3. The **acquirer adapter** detokenizes inside the vault boundary and sends an authorization to the card network.
4. The response is saved on the Attempt and the Payment becomes `AUTHORIZED` or `DECLINED`.

### 2) Merchants should be able to capture, void or refund
Same path. Capture and refund are new Attempts against the same Payment; the payment service checks the state machine first (you can't refund more than you captured, can't capture a voided payment).

### 3) Merchants should see status and get notified
Every status change is written with an outbox row in the same transaction. The **webhook service** delivers events at least once, signed, with retries.

### 4) Merchants should get paid out
The **ledger** records each capture (receivable from the acquirer, payable to the merchant, fee revenue). The acquirer's daily settlement file is reconciled against it, and the **payout service** sends merchants their payable balance.

## Potential deep dives

### 1) How do we avoid charging a customer twice?
**Bad solution: retry on failure.** If the network call fails, call it again. A timeout doesn't mean it failed; the first call may have approved, so you charge twice.

**Good solution: idempotency key on our API.** Unique `(merchant_id, idempotency_key)` and store the response, so a merchant retry returns the first answer. This stops merchant-side duplicates but not our own retries to the network.

**Great solution: idempotency end to end.** Also send our Attempt id to the acquirer as their idempotency key, and only ever retry with the same id. Write the Attempt row **before** the call so a crash mid-call leaves a record to check.

### 2) What happens when the card network times out?
**Bad solution: mark it failed.** The customer may have been charged. Now you've told the merchant "failed" and they ask the customer to pay again.

**Good solution: mark it unknown and query.** Status `UNKNOWN`, tell the merchant `pending`, and a resolver asks the acquirer for the attempt's status by our id.

**Great solution: query, then reconcile.** Query with backoff; if still unknown, the next settlement file decides. Every attempt that stays unknown past a deadline pages payments ops. A late "approved" after we gave up triggers an automatic void or refund.

### 3) How do we keep money correct and auditable?
**Bad solution: a balance column you update.** Concurrent updates and bugs silently corrupt it, and you can't explain how you got there.

**Good solution: transaction log plus balance.** Better audit, but two sources of truth can drift.

**Great solution: double-entry, append-only ledger.** Every movement is a journal whose debits equal its credits; balances are sums; corrections are new entries. Keep the raw network response of every attempt. Daily three-way recon: our ledger vs acquirer file vs bank deposit.

### 4) How do we handle 10K payments per second?
**Bad solution: one big database.** Fine at 100 TPS, falls over at peak.

**Good solution: shard the Payments DB by merchant id.** Payments for one merchant stay together, so state changes are single-shard transactions.

**Great solution: shard + async everything after authorization.** Only the authorization is synchronous. Ledger, webhooks and analytics consume the event stream, so a slow ledger never slows checkout. Multiple acquirers behind adapters with a router and circuit breakers, so one acquirer outage doesn't stop payments.

## What is expected at each level?

### Mid-level
A working flow from checkout to authorization with a payments table and status. Knows card data should be tokenized. Needs some prompting on retries.

### Senior
Drives idempotency at both layers, treats timeouts as unknown, uses a double-entry ledger and an outbox for events. Explains reconciliation.

### Staff+
Frames everything around "the DB write and the network call can't be atomic". Brings up acquirer failover, versioned routing config, testing with a fake acquirer that injects timeouts, and who owns recon breaks.
