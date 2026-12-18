# Move money system

> **Understanding the problem.** At a neobank, many products move money: sending to a friend, paying out to an external bank, instant cash-out to a debit card. A move money system is the one internal platform they all call. It decides which payment rail to use (internal book transfer, ACH, RTP/FedNow, push-to-card), reserves the money, sends it, and tracks it until it's final. Rails differ wildly: book transfers are instant, ACH takes days and can be returned, instant rails are final but can time out.

## Functional requirements

**Core requirements**
1. Members should be able to send money from their account to another member or to an external account/card.
2. Members should be able to choose speed (instant or standard) and see the fee and arrival time before sending.
3. Members should be able to see the status of a transfer until it completes or fails.
4. The system should handle money coming back later (returns and reversals).

**Below the line (out of scope)**
- Linking and verifying external accounts (assume done)
- Receiving inbound transfers from other banks
- International transfers

## Non-functional requirements

**Core requirements**
1. Exactly-once effect on balances: a transfer is never doubled or lost.
2. Members can never spend money that is already on its way out.
3. Adding a new rail should not change the core.
4. Every decision is auditable (limits, rail choice, raw rail responses).
5. ~600 transfers/second at peak (payday mornings), book transfers in under 500 ms.

**Below the line**
- Multi-region failover
- Building the fraud models themselves

## Core entities
- **Account**: a member's balance, with ledger and available balance.
- **Transfer**: one request to move money; source, destination, amount, speed, rail, status.
- **Hold**: money reserved on an account for an in-flight transfer.
- **Rail attempt**: one submission to a rail, with its external reference and raw response.
- **Ledger entry**: immutable debit/credit.
- **Limit policy**: versioned rules for how much can move, how fast, on which rail.

## API
```
GET  /transfers/quote?amount=&destination=&speed=
  -> [{ rail, fee, eta }]
POST /transfers                      Idempotency-Key: <key>
  { source_account_id, destination, amount, speed }
  -> Transfer { id, status, eta }
GET  /transfers/{id}                 -> Transfer
POST /transfers/{id}/cancel          (only before it reaches the rail)
```

## High-level design

The final design. Each requirement below walks through the part of it that serves that requirement.

```mermaid
flowchart TB
  APP[Member app / product services] --> TS[Transfer service<br/>quote, idempotency, state machine]
  TS --> RISK[Limits + risk<br/>versioned policy]
  TS --> TDB[(Transfers DB)]
  TS --> L[Ledger service<br/>holds + postings]
  L --> LDB[(Ledger DB)]
  TS -->|member to member| L
  TS -->|external| WF[Workflow orchestrator<br/>durable, idempotent steps]
  WF --> RT{Rail router<br/>versioned config}
  RT --> ACH[ACH adapter]
  RT --> RTP[RTP / FedNow adapter]
  RT --> PTC[Push-to-card adapter]
  ACH --> BANK((Partner bank))
  RTP --> BANK
  PTC --> NET((Card network))
  BANK -->|confirmations, returns| IN[Inbound processor]
  NET --> IN
  IN --> WF
  WF --> L
  WF --> TDB
  TDB --> OB[(Outbox)] --> K[[Event stream]]
  K --> N[Notifications]
  K --> RC[Reconciliation per rail]
```

### 1) Members should be able to send money to another member
Both accounts live in our ledger, so this is one database transaction: debit sender, credit receiver, mark the Transfer `COMPLETED`. Unique idempotency key on the Transfer stops double taps. Most volume is this path, so keep it simple and fast.

### 2) Members should be able to send money to an external account or card
1. Transfer service checks limits and risk, saves the Transfer (`CREATED`).
2. Ledger places a **hold**: available balance drops now, ledger balance later.
3. The **workflow orchestrator** runs durable steps keyed by transfer id: pick rail → submit → wait for result → post or release the hold.
4. **Rail adapters** hide each rail behind one interface (`submit`, `status`), so the core never sees rail formats.

### 3) Members should choose speed and see fee and ETA
The **rail router** uses a versioned policy: speed, amount, destination type, rail health and cost. `/quote` runs the same policy without side effects, and the Transfer records which policy version picked its rail.

### 4) Members should see status, and money that comes back is handled
Rail results and later returns come back through an **inbound processor**, matched by our external reference. The workflow posts or reverses ledger entries and the status change goes out as an event.

## Potential deep dives

### 1) How do we make sure a transfer moves money exactly once?
**Bad solution: call the rail, then update the DB.** If we crash between the two, we don't know if money moved, and a retry sends it again.

**Good solution: idempotency key + state machine.** Unique client key on the Transfer, and every step only runs from the right state. Stops duplicate requests, but crashes mid-call are still a gap.

**Great solution: durable workflow with idempotent steps.** Write the attempt before calling the rail, pass our attempt id as the rail's idempotency key, and resume from the last recorded step after a crash (Temporal-style engine or a DB-backed state machine with a poller).

### 2) How do we stop members spending money that is in flight?
**Bad solution: debit at the end.** Between request and completion the member can spend the same money twice.

**Good solution: debit up front.** Correct balance, but every failure or return needs a reversal entry, and the ledger gets noisy.

**Great solution: holds.** `available = ledger_balance − active holds`. Hold at request, convert to a debit on success, release on a definite failure. A hold on a submitted transfer never expires by itself; only a rail outcome releases it.

### 3) What do we do when an instant rail times out?
**Bad solution: mark it failed and release the hold.** RTP payments are final. If it actually went through, the member now has the money twice.

**Good solution: mark it unknown and keep the hold.** Show "processing", query the rail by our message id.

**Great solution: unknown + query + reconcile + ownership.** Query with backoff, then the daily rail statement settles it. Unknowns past an SLA page the payments on-call team; the runbook says who decides.

### 4) How do we add a new rail without touching the core?
**Bad solution: if/else per rail in the transfer service.** Every rail change is a risky core deploy.

**Good solution: adapter interface per rail.** Core only knows `submit` and `status`.

**Great solution: adapters + routing as versioned config + contract tests.** A fake adapter per rail with scripted faults (timeout, reject, late success) runs the same test suite as the real one.

## What is expected at each level?

### Mid-level
Book transfer in one transaction, an external transfer with a status field, basic idempotency.

### Senior
Holds vs ledger balance, a durable workflow, adapters per rail, timeouts as unknown, returns handled as reversals.

### Staff+
Explains the rail tradeoffs (finality, cost, return risk), versioned routing and limits policy with audit, reconciliation per rail, testing with fault-injecting fakes, and clear ownership between the platform and product teams.
