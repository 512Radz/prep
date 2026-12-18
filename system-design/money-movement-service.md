# Money movement service

**Understanding the problem.** Today every product service (P2P transfers, direct deposit, check deposit, pay-outs) calls a third-party processor directly. The processor gives us two primitive calls: **add funds** to an account and **remove funds** from an account. A member-to-member $10 transfer is therefore two calls: remove $10 from A, add $10 to B. Those two calls are not atomic, so a crash, timeout or bug between them can make money vanish or appear. Some movements are naturally one-sided: a direct deposit or check deposit is an add with nothing to balance it inside our system, and a pay-out to someone outside the system is a remove with nothing to balance it. We are building the **money movement service**: the layer that sits on the arrow between product services and the processor, so that every movement is correct, safe from abuse, visible to the member, and easy to extend with new transfer types.

> This is the actual prompt. Restate it in one sentence before you start: "We're putting a service between the products and the processor whose job is to make two non-atomic processor calls behave like one transaction, while supporting one-sided movements, blocking abuse, notifying members, and making new transfer types cheap."

## Clarifying questions to ask first

| Question | Why it matters | Assume if not told |
|---|---|---|
| Does the processor accept an idempotency key / our reference on add and remove? | Decides whether retrying a call is safe | Yes, a client reference that it dedupes on |
| Can we query a call's outcome by that reference? | Decides how we resolve timeouts | Yes |
| Who is the source of truth for balances: us or the processor? | Decides whether we keep our own ledger | Processor holds the balance; we keep our own journal of every movement and reconcile |
| Does the processor support holds (reserve, then capture/release)? | A hold makes the debit side reversible | Not assumed; design works without it |
| Does the processor send webhooks or a daily settlement file? | Inbound signal for async outcomes and recon | Both |
| Do product services need a synchronous answer? | Sync vs accepted-then-async API | P2P wants a fast answer; deposits and pay-outs are fine async |

## Functional requirements

**Core requirements**

1. Product services should be able to move money between two members' accounts as one all-or-nothing transfer.
2. Product services should be able to add funds with no internal counterpart (direct deposit, check deposit) and remove funds with no internal counterpart (pay-out to an external bank, card or wallet).
3. Members should be notified as their transfer moves through its states (sent, received, failed, reversed).
4. Engineers should be able to add a new kind of transfer (a new rail, tool or product) without changing the core.

**Below the line (out of scope)**

- Building the fraud models themselves (we call a risk service)
- The rails behind pay-outs (ACH files, card push) and how deposits are detected
- Member-facing UI, fees and FX

## Non-functional requirements

**Core requirements**

1. **Money is conserved.** Every transfer ends fully applied or fully undone. No money vanishes or appears, even across crashes, timeouts and retries.
2. **Exactly-once effect.** A retried request or replayed message never moves money twice.
3. **Resilient to abuse.** Fraudulent transfers are blocked, and a flood of requests (malicious or buggy) can't take the service or the processor down.
4. **Auditable.** Every decision and every raw processor request/response is stored and traceable.
5. **Scale and latency.** Rough numbers: ~20M members, ~10M movements/day, ~1,000/s peak on payday mornings. P2P answers within ~1 s at p99.

**Below the line**

- Multi-region active-active
- Sub-100 ms latency

## Core entities

- **Transfer**: one business request (type, amount, idempotency key, status, who asked for it).
- **Transfer type**: a versioned definition of a kind of transfer: its legs, limits, risk policy and notifications.
- **Leg**: one processor call that belongs to a transfer: `REMOVE` from A or `ADD` to B. A balanced transfer has two legs; a one-sided transfer has one.
- **Processor attempt**: one try of a leg, with our reference, raw request, raw response and outcome.
- **Journal entry**: our own immutable double-entry record of money moving, including external "clearing" accounts for the one-sided cases.
- **Outbox event**: a state change waiting to be published (notifications, analytics).

## API

```
POST /v1/transfers                         Idempotency-Key: <uuid>
  { type: "P2P" | "DIRECT_DEPOSIT" | "CHECK_DEPOSIT" | "PAYOUT_ACH" | ...,
    source:      { account_id } | { external: {...} },
    destination: { account_id } | { external: {...} },
    amount: { value: 1000, currency: "USD" },     // minor units
    metadata: { initiated_by, product_ref, memo } }
  -> 201 { transfer_id, status: "PENDING" | "COMPLETED" | "REJECTED" }

GET  /v1/transfers/{transfer_id}
  -> { transfer_id, type, status, legs: [{ kind, status }], reason }

POST /v1/processor/events                  (processor webhook, signed)
  { reference, status, processor_txn_id, raw }
```

Product services never call the processor directly any more. The `Idempotency-Key` is required, and the service rejects the same key with a different body.

## High-level design

One diagram, the final design. Each requirement below walks through the part of it that serves that requirement.

![Money movement service high-level design](img/money-movement-service-hld.svg)

### 1) Move money between two members as one transfer

1. A product service calls `POST /transfers` through the API gateway (service auth, rate limits).
2. The **Transfer API** looks up the **transfer type** definition, validates the request, and checks limits and risk.
3. In **one database transaction** it writes the Transfer (`PENDING`), its two Legs (`REMOVE A`, `ADD B`, both `NOT_STARTED`), and an outbox row. Nothing has touched the processor yet, but the intent is durable.
4. A **transfer worker** runs the legs in a fixed order: **remove first, then add**. Before each call it records an attempt with our reference (`transfer_id:leg_no`), and passes that reference to the processor as its idempotency key.
5. When both legs succeed, the transfer is `COMPLETED` and the journal gets the matching entries. If the remove fails definitively (insufficient funds, closed account), nothing moved, so the transfer is `FAILED`. If the add fails after the remove succeeded, the worker retries the add; if it is definitively rejected, it runs a **compensating add back to A** and marks the transfer `REVERSED`.

Debit first is deliberate: in the worst moment between the two calls, money is "in flight" inside our system (owed to someone), never created out of nothing.

### 2) Add funds or remove funds with no internal counterpart

Same pipeline, but the transfer type has **one leg**. To keep the books balanced, the missing side is a **clearing account** we own in our journal: a direct deposit is `ADD member` balanced by `DEBIT dd_clearing`; a pay-out is `REMOVE member` balanced by `CREDIT ach_payout_clearing`. Every transfer still sums to zero in our journal, and each clearing account is reconciled against the bank or network settlement for that rail. "One-sided" is just a transfer whose other side lives outside the processor.

### 3) Notify members as the transfer progresses

Every state change writes an **outbox** row in the same DB transaction as the state change. A relay publishes outbox rows to **Kafka**, and the **notification service** turns them into push/SMS/email using templates named in the transfer type. Because the event is written with the state, a member is never told "sent" for a transfer that rolled back, and never misses a "failed".

### 4) Add new kinds of transfer without changing the core

The core only understands transfers, legs and attempts. Everything specific to a kind of transfer lives in its **transfer type definition** (versioned config in the registry) and, when it touches a new outside system, a **rail adapter** behind one interface. A new product is a new definition plus, maybe, an adapter, not a change to the worker.

## Potential deep dives

### 1) How do we make two non-atomic processor calls behave like one transaction?

**Bad solution: call remove, then add, inside the HTTP request.** If the service crashes, the pod restarts, or the add times out after the remove succeeded, $10 has left A and arrived nowhere, and nothing remembers it. A client retry can also remove it twice.

**Good solution: persist the intent first, use idempotency keys, retry.** Write the Transfer and its legs before any call, pass a unique reference per leg so the processor dedupes retries, and have a sweeper retry stuck legs. Money no longer vanishes silently, but there is no rule for what happens when the add can never succeed, and no ordering guarantee.

**Great solution: a saga with a durable state machine.** Legs run in a fixed order (remove, then add), each from a known state, each with a write-ahead attempt record and a deterministic reference. Definitive failure of a later leg triggers **compensating legs** in reverse order (add back to A), which are themselves idempotent legs. Workers claim transfers with a lease (`SELECT ... FOR UPDATE SKIP LOCKED`) so only one worker drives a transfer at a time, and no lock is held across the processor call. A daily **reconciliation** job compares our journal to the processor's settlement file and flags any transfer whose legs don't net to zero. If the processor supports holds, use a hold on A instead of a remove, then capture after the add; that makes the first step cheaply reversible.

### 2) What do we do when a processor call times out?

**Bad solution: treat the timeout as a failure.** Mark the leg failed and compensate. If the remove actually succeeded, we now return money that was never taken, or refund twice.

**Good solution: treat it as unknown and retry with the same reference.** The processor dedupes on our reference, so a retry either does the work or returns the original result.

**Great solution: `UNKNOWN` is a real state with an owner.** On timeout the leg goes to `UNKNOWN`. A resolver queries the processor by our reference with backoff; webhooks can resolve it sooner. We never compensate a leg whose outcome is unknown. If it is still unknown after an SLA (say 15 minutes), it pages the payments on-call with a runbook, and the settlement file is the final word. The member sees "processing", not "failed".

### 3) How do we handle one-sided transfers without breaking "money is conserved"?

**Bad solution: special-case code paths.** A separate "deposit" handler and "payout" handler that call the processor directly. Each one reinvents retries and idempotency, and nothing proves the money balanced.

**Good solution: nullable source or destination.** One pipeline, but a transfer may have only one leg. Simpler, but our records can't show where the other side of the money is.

**Great solution: double-entry with clearing accounts.** Every transfer type names both sides; external sides map to clearing accounts we own (`dd_clearing`, `check_clearing`, `ach_payout_clearing`, `card_push_clearing`). The journal always sums to zero, and each clearing account's balance must match what the bank or network says is in flight for that rail. Any drift is a bug we can see on a dashboard, not money that disappeared.

### 4) How do we stop fraud and people trying to crash the system?

**Bad solution: trust the product services.** Any bug or compromised caller can move any amount, and a retry storm goes straight to the processor.

**Good solution: limits and rate limits.** Gateway rate limits per caller, and per-member amount and velocity limits in the transfer API.

**Great solution: layered defence, all driven by versioned config.**
- **Edge:** per-service and per-member rate limits at the gateway, request size limits, mTLS between services.
- **Before any money moves:** amount and velocity limits per member, per transfer type and per counterparty (new payee, first transfer, odd hours) from the transfer type's versioned policy; a synchronous risk score for risky types (P2P to a new payee, instant pay-outs). Every rejection stores the policy version and reason.
- **Absorb repeats:** the idempotency key turns replays into reads; per-member concurrency limits stop a burst of parallel transfers racing the balance.
- **Protect the processor:** a circuit breaker and bulkhead per rail adapter, and a priority queue so payroll deposits aren't starved by a P2P flood. When the processor is down, accept and queue (status `PENDING`) instead of failing the member.

### 5) How do we add new transfer types without touching the core?

**Bad solution: `if type == ...` in the transfer service.** Every new product is a risky change to the code that moves all money.

**Good solution: a strategy class per type.** Cleaner, but each type still ships code and reimplements validation.

**Great solution: transfer types as versioned data, plus adapters.** A type definition lists its legs (which side is internal, which is a clearing account), its limits, risk policy, notification templates and which adapter handles the external side. The transfer records the definition version it ran with, so old transfers stay explainable. New rails implement one adapter interface (`submit`, `status`), and every adapter is tested against a fake processor that scripts faults (timeout after success, duplicate webhook, late reject).

### 6) How do we notify members reliably without double-notifying?

**Bad solution: send the notification in the request after the processor call.** A crash loses it; a retry sends it twice; a rollback leaves a wrong message.

**Good solution: publish an event after commit.** Better, but the publish can still fail after the commit (dual write).

**Great solution: transactional outbox plus dedupe.** The event is written in the same transaction as the state change, relayed at least once to Kafka, and the notification service dedupes on `(transfer_id, state)`. Notify on meaningful states only: sender on `COMPLETED`/`FAILED`/`REVERSED`, receiver on `COMPLETED`.

## Where Noel will probe

| Probe | What a strong answer says |
|---|---|
| "The DB write and the processor call aren't atomic. What happens if you crash in between?" | Intent is written first; the attempt row records we were about to call; the worker resumes and retries with the same reference. |
| "The add to B fails. Now what?" | Retry if transient; if definitive, compensating add back to A, transfer `REVERSED`, both members notified. |
| "Timeout on the remove?" | `UNKNOWN`, query by reference, never compensate an unknown; on-call owns it after an SLA. |
| "Where do failed attempts go?" | Kept forever with the full raw response; never overwritten, so support and recon can see every try. |
| "Your limits are hard-coded?" | No: versioned config per transfer type; each transfer stores the version it used. |
| "How do you test this?" | Fake processor with scripted faults, a property test that the journal always sums to zero, contract tests per adapter. |
| "Who owns a stuck transfer?" | Payments platform team; alerts on `UNKNOWN` age and on clearing-account drift, with a runbook. |

## What is expected at each level?

### Mid-level

Puts a service between products and the processor, stores transfers with a status, calls remove then add, and adds idempotency keys. Needs prompting for crashes between the two calls and for one-sided transfers.

### Senior

Durable state machine with debit-first ordering and compensations, timeouts as unknown, outbox for notifications, layered rate limits and velocity limits, and an adapter per rail. Explains why each step is safe to retry.

### Staff+

Frames conservation as an invariant the system can prove: double-entry journal with clearing accounts and reconciliation. Treats transfer types as versioned data so new products are config plus an adapter. Talks about ownership of stuck money, fault-injecting fakes, migration of existing product services onto the new path (shadow mode first, then cut over one transfer type at a time), and what happens when the processor itself is down.

---

Scale numbers are round interview estimates, not real company data.
