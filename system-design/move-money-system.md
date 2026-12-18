# Move money system

> **One-line answer.** One internal "money movement" API that every product calls. It owns the transfer state machine, the ledger holds, limits and risk, then hands the transfer to a **rail adapter** (book, ACH, RTP/FedNow, card push). Products never talk to rails directly.

## 1. Requirements

**Functional**
1. Product teams create a transfer: `from`, `to`, amount, speed (instant / same day / standard).
2. Rails: internal book transfer (member to member), ACH in/out, instant (RTP / FedNow / Visa Direct push-to-card).
3. Check limits and risk, place a hold, move the money, notify.
4. Status for the member, and full history for ops and audit.
5. Handle returns and reversals that arrive days later.

**Non-functional**
- Exactly-once effect on balances. A transfer is never lost or doubled.
- Available balance is always right (no spending money that is still in flight).
- Rail-agnostic core, easy to add a rail.
- Audit: every decision, config version and raw rail response kept.

**Scale:** ~20M members, 5M transfers/day ≈ 60 TPS avg, 600 TPS peak (payday mornings). Book transfers ~70%.

## 2. Core entities
| Entity | Key fields |
|---|---|
| `Transfer` | id, idempotency_key, source, destination, amount, speed, **rail**, status, config_version |
| `RailAttempt` | id, transfer_id, rail, external_ref, request, raw response, status |
| `Hold` | account, amount, transfer_id, expires_at |
| `LedgerEntry` | journal_id, account, dr/cr, amount |
| `LimitPolicy` | version, per-member daily / per-rail / velocity rules |
| `ExternalAccount` | member, routing/acct token, verification method, status |

## 3. API
```
POST /transfers   Idempotency-Key
  {source_account, destination, amount, speed}
  -> {transfer_id, status, rail, eta, fee}
GET  /transfers/{id}
POST /transfers/{id}/cancel           (only before submit to rail)
GET  /quotes?amount&speed&destination -> rail options + fee + eta
Events: transfer.created | held | submitted | completed | failed | returned
```

## 4. High-level design
```mermaid
flowchart TB
  APP[Member app / product services] --> MM[Money movement API]
  MM --> LIM[Limits + risk<br/>decision platform]
  MM --> DB[(Transfers DB<br/>state machine)]
  MM --> LED[Ledger<br/>holds + postings]
  MM --> ORCH[Workflow orchestrator<br/>durable, retries]
  ORCH --> R{Rail router}
  R --> BOOK[Book adapter<br/>same ledger]
  R --> ACH[ACH adapter<br/>Nacha files via ODFI]
  R --> RTP[RTP / FedNow adapter]
  R --> PTC[Push-to-card adapter]
  ACH --> BANK[(Partner bank)]
  RTP --> BANK
  BANK -->|returns, confirmations| IN[Inbound processor] --> ORCH
  DB --> OB[(Outbox)] --> BUS[[Event bus]] --> NOTIF[Notifications] & RECON[Reconciliation]
```

**Flow (outbound ACH, standard speed):**
1. Insert `Transfer(CREATED)` with unique idempotency key.
2. Limits and risk decision (sync). Record the decision and policy version on the transfer.
3. Ledger: **hold** the amount on the source (available balance drops, ledger balance doesn't).
4. Orchestrator picks the rail: book if both are members, else by speed, amount and cost.
5. ACH adapter queues it for the next batch window; status `SUBMITTED` with the trace number.
6. Settlement date passes: post the hold as a debit, status `COMPLETED`. Return within the window: reverse, status `RETURNED`.

## 5. State machine
```mermaid
stateDiagram-v2
  [*] --> CREATED
  CREATED --> REJECTED: limits / risk
  CREATED --> HELD
  HELD --> SUBMITTED: rail accepted
  HELD --> FAILED: rail rejected (release hold)
  SUBMITTED --> UNKNOWN: timeout
  UNKNOWN --> SUBMITTED: status query
  SUBMITTED --> COMPLETED
  COMPLETED --> RETURNED: late return / reversal
```

## 6. Deep dives

**Book transfers are one DB transaction.** Same ledger, so debit A and credit B in one journal, idempotent on transfer id. No orchestration needed. This is most of the volume, so keep it fast.

**External rails need a durable workflow.** Use a workflow engine (Temporal-style) or a DB-backed state machine with a poller. Each step is idempotent and keyed by transfer id. Steps: hold → submit → await confirmation → post / release.

**Holds and available balance.** `available = ledger_balance - active_holds`. Holds have an expiry and a sweeper, but a hold on a `SUBMITTED` transfer never expires on its own; only a rail outcome releases it.

**Instant rails and the unknown outcome.** RTP/FedNow are final once accepted. On timeout, do not resend with a new id; query by our message id, keep the hold, show "processing". Only release on a definitive reject.

**Inbound money (ACH credit, RTP receive).** Same pipeline in reverse: match to member, risk check, post credit, publish event. Unmatched goes to a suspense account and an ops queue.

**Rail choice and limits are versioned config.** "Instant up to $X, fee Y%", per-member caps. Every transfer records the policy version that decided it, so you can explain any past decision.

**Reconciliation.** Daily: our ledger vs partner bank statement per rail. Breaks to a queue owned by payment ops, alerting if the total drifts.

## 7. Tradeoffs
- **Orchestration (central workflow) vs choreography (events):** orchestration, because money needs one place that knows the state and can be asked "where is it?".
- **Reserve then move (hold) vs debit up front:** hold, because rails fail and returns are common; reversing a hold is cleaner than reversing a debit.
- **One DB vs per-rail stores:** one transfers DB, per-rail detail in `RailAttempt`.

## 8. Where the interviewer will probe
- "Member double taps send." (idempotency key from the client, unique constraint)
- "RTP call times out. Do you show success?" (no: processing; keep hold; query)
- "ACH return 3 days later after the member spent the money." (negative balance, collections, and a risk signal for next time)
- "Add a new rail next quarter." (new adapter + router config, no core change)
- "How do you test it?" (fake rail adapters with scripted faults; replay a day of rail files in staging)
