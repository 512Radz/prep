# Member-to-member transfers with exactly-once semantics

A Hello Interview–style walkthrough for a Chime-style neobank's "Pay Anyone" feature: one member sends money to another member, instantly, and it must never be lost, never be doubled, and always be explainable later. The compute is easy. The hard parts are where the transaction boundary sits, what happens when something times out, how you prove money is conserved, and what you keep for audit. [Section 10](#10-where-noel-is-likely-to-probe) lists where the interviewer is likely to probe, with short answers.

> **The one-line answer.** "Exactly once" is not a delivery guarantee anyone can buy. It is **at-least-once delivery plus idempotent effects**: the client retries with the same idempotency key, the server records that key **in the same database transaction** as the double-entry ledger posting, and every downstream consumer dedupes by event id. Nothing external is called while a row lock is held.

## 0. The prompt, as given

"Design transfers between Chime members. A member picks a recipient by $ChimeSign, phone or email, enters an amount, and taps Send. The money should arrive instantly. Make sure a transfer happens exactly once."

Ask early: are both accounts on our own ledger? (Assume yes. Both are Chime members, so this is a **book transfer** on our ledger, not an ACH or card network movement. Partner-bank settlement is a follow-up.) Is there a request-money flow? (Out of scope.) Can a member cancel? (No, it is instant. Reversals go through disputes.)

## 1. Requirements

### Functional

1. A member sends an amount to another member, identified by $ChimeSign, phone or email. The sender's balance goes down and the recipient's goes up, **atomically**.
2. Retries, double taps and flaky networks never produce a second transfer.
3. Both members see the transfer in their activity feed, with status, and get a notification.
4. Limits (per transfer, daily, monthly) and risk checks apply before money moves. Limits change without a deploy.
5. Every attempt, including declines and failures, is kept for audit and support.

**Out of scope:** request money, scheduled transfers, transfers to non-members (that is an external payout), currency conversion.

### Non-functional

| Property | Target | Why it matters |
|---|---|---|
| Correctness | No money created or destroyed; each intent moves money at most once and, if accepted, exactly once | It is a bank. One bad week of duplicates is a regulator conversation. |
| Consistency | Strong for balances (read-your-writes after Send) | A member must not be able to spend the same dollar twice. |
| Latency | p99 under 500 ms from tap to "Sent" | It is sold as instant. |
| Availability | 99.95%+ for sends; degrade gracefully if risk or notifications are down | Payday Friday is when people pay rent and split bills. |
| Durability | RPO 0 for committed postings | A committed transfer can never be lost on failover. |
| Auditability | Every attempt, decision, config version and vendor response retained for 7+ years | Disputes, fraud investigations, exams. |

### Back-of-envelope (round interview numbers, not Chime data)

- ~20M active members, ~30% send at least once a month, a few transfers each: **~10M transfers a day**.
- Average ~115/s, payday peak 10× to 20×: **design for ~2,000 to 3,000 writes/s**.
- Each transfer writes about 1 transfer row, 1 idempotency row, 1 journal, 2 entries, 2 balance updates and 1 outbox row: ~8 rows, ~2 KB. **~20 GB a day, ~7 TB a year** of hot ledger data, partitioned by month.
- Reads (activity feed, balance) are 10× to 50× writes, served from replicas and caches, never from the primary for history.

A single well-tuned Postgres primary handles 3K small transactions per second. **Start with one ledger database**, and say when you would shard.

## 2. Core entities

| Entity | Key fields | Notes |
|---|---|---|
| **Account** | `account_id`, `member_id`, `status`, `partner_bank` | Frozen or closed accounts cannot send or receive. |
| **IdempotencyKey** | `(member_id, key)` unique, `request_hash`, `state`, `transfer_id`, `response_snapshot`, `expires_at` | Written in the same transaction as the posting. |
| **Transfer** | `transfer_id`, `sender_account`, `recipient_account`, `amount_cents`, `currency`, `state`, `policy_version`, `risk_decision_id`, `created_at` | The business record. State machine below. |
| **Journal** | `journal_id`, `transfer_id`, `type` (transfer, reversal) | One balanced group of entries. |
| **LedgerEntry** | `entry_id`, `journal_id`, `account_id`, `direction` (debit/credit), `amount_cents` | **Immutable, append-only.** Entries in a journal sum to zero. |
| **Balance** | `account_id`, `available_cents`, `version` | A projection of entries, updated in the same transaction. Never the source of truth. |
| **TransferAttempt** | `attempt_id`, `idempotency_key`, `outcome`, `reason_code`, `detail` | Every try, including declines and errors. |
| **RiskDecision** | `decision_id`, `model_version`, `score`, `outcome`, `raw_response` | Full vendor or model response kept. |
| **LimitPolicy** | `version`, `effective_at`, `rules` (JSON), `approved_by` | Versioned config. Each transfer is stamped with the version that applied. |
| **OutboxEvent** | `event_id`, `aggregate_id`, `type`, `payload`, `published_at` | Same transaction as the posting; relayed to Kafka. |

## 3. API design

```http
POST /v1/transfers
Idempotency-Key: 7f3c2a9e-5b1d-4c8e-9f0a-2d6b8e1c4a77   # generated once per Send intent, on the device
{
  "recipient": { "type": "chimesign", "value": "$alex-r" },
  "amountCents": 4500,
  "currency": "USD",
  "memo": "pizza"
}

→ 201 Created            first time; body = transfer
→ 200 OK                 same key, same body: replay of the stored response
→ 409 Conflict           same key still in progress; Retry-After: 1
→ 422 Unprocessable      same key, different body (amount or recipient changed)
→ 402 / 403 with code    declined: INSUFFICIENT_FUNDS, LIMIT_EXCEEDED, RISK_DECLINED, RECIPIENT_INELIGIBLE
```

```http
GET /v1/transfers/{transferId}
→ 200 { "transferId": "tr_01J...", "state": "COMPLETED", "amountCents": 4500,
        "recipient": { "displayName": "Alex R." }, "createdAt": "..." }

GET /v1/accounts/{accountId}/activity?cursor=...    # read model, from replicas
```

Design notes to say out loud:

- The **client** creates the idempotency key when the member taps Send, stores it with the pending screen, and reuses it on every retry, including after an app restart. A new tap after editing the amount is a new intent and a new key.
- The key is scoped to the member (`member_id, key`), so one member cannot collide with or probe another's keys.
- A declined request is also stored under its key. Retrying a decline replays the decline. The member must make a new intent to try again.
- Amounts are integer cents. Never floats.

## 4. High-level design, requirement by requirement

### 4.1 Move the money atomically

The naive design is "debit sender, credit recipient" as two calls. That is how money gets lost. Both members are on our ledger, so the move is **one database transaction**: a balanced journal with two entries, plus the balance projections.

```mermaid
flowchart LR
  App[Member app] -->|POST /transfers + Idempotency-Key| GW[API gateway<br/>auth, rate limit]
  GW --> TS[Transfer service<br/>plain workflow object]
  TS -->|one DB transaction| DB[(Ledger DB<br/>transfers, journals, entries,<br/>balances, idempotency, outbox)]
```

```sql
BEGIN;
  -- 1. claim the intent (unique (member_id, key) makes duplicates collide here)
  INSERT INTO idempotency_keys (member_id, key, request_hash, state)
  VALUES (:m, :k, :h, 'IN_PROGRESS');

  -- 2. lock both balance rows in account_id order (no A→B / B→A deadlock)
  SELECT 1 FROM balances WHERE account_id IN (:sender, :recipient)
   ORDER BY account_id FOR UPDATE;

  -- 3. debit only if funds are there; no read-then-write race
  UPDATE balances SET available_cents = available_cents - :amt, version = version + 1
   WHERE account_id = :sender AND available_cents >= :amt;        -- 0 rows → ROLLBACK, store the decline
  UPDATE balances SET available_cents = available_cents + :amt, version = version + 1
   WHERE account_id = :recipient;

  -- 4. the immutable record
  INSERT INTO transfers (...) VALUES (... 'COMPLETED', :policy_version, :risk_decision_id);
  INSERT INTO journals (journal_id, transfer_id, type) VALUES (:j, :t, 'TRANSFER');
  INSERT INTO ledger_entries VALUES (:e1, :j, :sender,    'DEBIT',  :amt),
                                    (:e2, :j, :recipient, 'CREDIT', :amt);

  -- 5. tell the world, later, reliably
  INSERT INTO outbox (event_id, type, payload) VALUES (:ev, 'transfer.completed', :json);

  UPDATE idempotency_keys SET state = 'COMPLETED', transfer_id = :t, response_snapshot = :resp
   WHERE member_id = :m AND key = :k;
COMMIT;
```

Locking the two balance rows **in account_id order** means A→B and B→A at the same moment queue instead of deadlocking. If the debit matches 0 rows, the transaction rolls back and a short second transaction stores the key as `DECLINED` with the decline response, so a retry replays the decline.

### 4.2 Never move it twice

```mermaid
sequenceDiagram
  participant App
  participant TS as Transfer service
  participant DB as Ledger DB
  App->>TS: POST /transfers (key K)
  TS->>DB: BEGIN, claim K, post journal, COMMIT
  DB-->>TS: committed
  TS--xApp: response lost (phone went into a tunnel)
  Note over App: still showing "Sending…", same key K
  App->>TS: POST /transfers (key K) retry
  TS->>DB: SELECT idempotency_keys WHERE K
  DB-->>TS: COMPLETED, response_snapshot
  TS-->>App: 200, same transferId, no new posting
```

Three cases on a retry with the same key:

| Stored state | Same request hash | Response |
|---|---|---|
| none | n/a | Process normally |
| `COMPLETED` or `DECLINED` | yes | Replay the stored response (200) |
| `IN_PROGRESS` | yes | 409 with Retry-After; the first request still holds the row |
| any | **no** | 422: a key is bound to one intent forever |

Because the key row is inserted **in the same transaction** as the posting, there is no window where the money moved but the key is missing, or the key exists but the money did not move. If the transaction rolls back, the key row rolls back too and a retry is safe.

### 4.3 Check risk and limits before money moves, outside the transaction

```mermaid
flowchart LR
  TS[Transfer workflow] --> R[Resolve recipient<br/>directory lookup]
  R --> L[Limits check<br/>policy v42 from config]
  L --> K[Risk adapter<br/>timeout 150 ms]
  K -->|approve| TX[[DB transaction<br/>4.1]]
  K -->|decline / review| D[Store attempt + decision<br/>return decline]
  TX --> OB[(Outbox)]
```

- Every network call (directory, risk model, any vendor) happens **before** `BEGIN`. The transaction only touches our own rows and lasts a few milliseconds. **Never hold a database lock, or a `synchronized` block, across an HTTP call.**
- Limits are evaluated against the **current policy version**, read from a versioned config table and cached. The transfer row stores `policy_version`, so a support agent can see exactly which rule allowed or blocked it.
- Daily and monthly limit usage is checked inside the transaction too (a per-member counter row updated with a conditional `UPDATE ... WHERE used + :amt <= :cap`), so two parallel sends cannot both squeeze under the cap.

### 4.4 Tell everyone, reliably

```mermaid
flowchart LR
  DB[(Ledger DB<br/>outbox table)] --> RL[Outbox relay<br/>or CDC]
  RL --> K[[Kafka: transfer.events<br/>key = transfer_id]]
  K --> N[Notifications<br/>dedupe by event_id]
  K --> F[Activity feed<br/>upsert by transfer_id]
  K --> FR[Fraud features]
  K --> A[Analytics / audit lake]
```

The relay can publish an event twice (it crashes after sending, before marking `published_at`). That is fine: every consumer is idempotent by `event_id` or upserts by `transfer_id`. This is the second half of "exactly once": **at-least-once delivery, idempotent effects.**

### 4.5 Full picture

```mermaid
flowchart TB
  App[Member app<br/>creates Idempotency-Key] --> GW[API gateway]
  GW --> TS[Transfer service]
  TS --> DIR[Member directory]
  TS --> CFG[(Limit policies<br/>versioned)]
  TS --> RA[Risk adapter] --> RM[Risk model / vendor]
  TS --> LDB[(Ledger DB primary<br/>sync replica)]
  LDB --> RL[Outbox relay] --> K[[Kafka]]
  K --> NS[Notification service]
  K --> FEED[Activity feed]
  K --> AUD[(Audit lake, WORM)]
  REC[Reconciler<br/>nightly + continuous] --> LDB
  REC --> PB[Partner bank FBO statements]
```

## 5. Transfer lifecycle (sequence)

```mermaid
sequenceDiagram
  autonumber
  participant App
  participant TS as Transfer service
  participant Dir as Directory
  participant Risk as Risk adapter
  participant DB as Ledger DB
  participant OB as Outbox relay
  participant N as Notifications
  App->>TS: POST /transfers (K, $alex-r, 4500)
  TS->>DB: lookup K (fast path replay)
  TS->>Dir: resolve $alex-r → account
  TS->>Risk: score(sender, recipient, 4500)
  Risk-->>TS: APPROVE (decision d_9, stored with raw response)
  TS->>DB: BEGIN claim K, limits, debit, credit, journal, outbox, COMMIT
  TS-->>App: 201 COMPLETED tr_123
  OB->>DB: poll unpublished outbox rows
  OB->>N: transfer.completed (event_id)
  N-->>App: "You sent $45 to Alex R." / "Alex got $45"
```

## 6. Transfer state machine

In the single-database design, a transfer is born `COMPLETED` or `DECLINED` in one transaction. The extra states matter when risk asks for review or when the ledger is sharded (deep dive 7.5).

```mermaid
stateDiagram-v2
  [*] --> RECEIVED
  RECEIVED --> DECLINED: limits / risk / funds
  RECEIVED --> PENDING_REVIEW: risk says review
  PENDING_REVIEW --> DECLINED: analyst or timeout
  PENDING_REVIEW --> HELD: approved, funds held
  RECEIVED --> HELD: sharded path, debit hold placed
  HELD --> COMPLETED: credit posted
  HELD --> RELEASED: credit impossible, hold released
  RECEIVED --> COMPLETED: single-DB path, one transaction
  COMPLETED --> REVERSED: dispute / fraud (new journal)
  DECLINED --> [*]
  COMPLETED --> [*]
  REVERSED --> [*]
  RELEASED --> [*]
```

Rules: states only move forward; `COMPLETED` is never edited, only answered with a new reversal journal; nothing moves to `FAILED` because something **timed out**. A timeout means "unknown", and unknown is resolved by looking, not by guessing.

## 7. Deep dives

### 7.1 What "exactly once" actually means here

There are three places a duplicate can come from, and each layer has its own fix:

| Source of duplicates | Example | Fix |
|---|---|---|
| Client | Double tap; response lost; app killed and reopened | Client-generated idempotency key per intent, reused on retry |
| Server | Load balancer retries; our own retry after a DB failover | Same key; unique constraint makes the second insert collide |
| Async | Outbox relay or Kafka consumer redelivers | Consumers dedupe by `event_id`, feed upserts by `transfer_id` |

Say explicitly: **no system gives exactly-once delivery across a network.** We get exactly-once **effects** on the ledger because the effect and the dedupe record commit atomically.

### 7.2 Idempotency key edge cases

- **Concurrent duplicates.** Two identical requests arrive within milliseconds. Both try to insert `(member_id, key)`. One wins; the other blocks on the unique index until the first commits, then sees `COMPLETED` and replays. (Or, with a pre-check outside the transaction, it sees `IN_PROGRESS` and gets 409.)
- **Same key, different body.** Store a hash of the canonical request (recipient account, amount, currency). A mismatch is a client bug or tampering: 422, and log it.
- **How long to keep keys.** Keep the key table hot for 7 days (longer than any client retry), then archive. The transfer record itself lives forever, so support can still find it.
- **Crash between commit and response.** The retry replays from `response_snapshot`. Store the snapshot, not just `transfer_id`, so the replay is byte-identical even if the transfer later changes state.
- **Declines are idempotent too.** If risk declined, the replay says declined. Otherwise a retry loop could re-roll a risk model until it approves.

### 7.3 Ledger and balance correctness

- **Double entry.** Every journal's entries sum to zero. A database check (or a deferred constraint trigger) rejects an unbalanced journal. Money can only move, never appear.
- **Immutable entries.** No `UPDATE` or `DELETE` on `ledger_entries`; grant the app role `INSERT` only. Corrections are new reversal journals that point at the original.
- **Balance is a projection.** `balances` is updated in the same transaction for speed, and a **reconciler** continuously re-derives balances from entries for a sample of accounts and fully every night. Any drift pages the ledger team.
- **External reconciliation.** Our ledger totals per partner bank must match the partner bank's FBO (for-benefit-of) account. Member-to-member within one partner bank changes nothing at the bank; across partner banks it creates a net settlement obligation, settled by a daily wire, and reconciled against the bank statement.
- **Conditional update, not read-then-write.** `WHERE available_cents >= :amt` makes the funds check and the debit one atomic step.

### 7.4 Failure matrix: what happens when each piece fails

| Failure | When | Outcome | What we keep |
|---|---|---|---|
| App loses the response | After commit | Retry with same key replays 200 | Attempt row for each call |
| Service crashes | Before `COMMIT` | Transaction rolls back, key row gone, retry does it fresh | Nothing committed; request log |
| Service crashes | After `COMMIT` | Money moved; retry replays snapshot | Transfer, entries, key |
| Risk adapter times out | Before transaction | **Config decides**: under $X and known recipient → approve with a flag; else decline with `RISK_UNAVAILABLE` | Attempt, timeout detail, policy version used |
| Risk returns 5xx repeatedly | Before transaction | Circuit breaker opens, same config fallback | Breaker events, every response body |
| DB primary fails over | Mid-transaction | Client gets an error; with synchronous replication the commit either happened on the replica or did not. The retry with the same key finds out which. | Nothing lost (RPO 0) |
| Kafka unavailable | After commit | Outbox rows wait; transfers keep working; notifications are late, not lost | Outbox backlog metric |
| Notification vendor down | Async | Notification service retries / fails over; the transfer is unaffected | Delivery attempts in notification store |

The key sentence: **the DB write and every external call are not atomic, so each external call is either before the transaction (and its result is an input) or after it (through the outbox), never inside it.**

### 7.5 When one database is not enough: sharding

At 3K writes/s, one primary is fine. Shard when write volume or table size forces it, by `account_id`. Now sender and recipient may live on different shards, and one local transaction cannot cover both. Options:

| Option | How | Trade-off |
|---|---|---|
| Distributed SQL (Spanner, CockroachDB, Yugabyte) | Keep the single-transaction design; the database does 2PC internally | Simplest code; higher write latency, vendor or ops cost |
| Saga with holds (recommended to describe) | Shard A: debit sender into a **hold**, write transfer `HELD` + outbox. Shard B: credit recipient, idempotent by `transfer_id`. Shard A: finalize hold. | Each step is local and idempotent; needs a recovery worker for stuck `HELD` |
| Clearing account per shard | Sender shard: sender → clearing. Recipient shard: clearing → recipient. | Each shard stays balanced; clearing accounts must net to zero, which the reconciler checks |

```mermaid
sequenceDiagram
  participant A as Shard A (sender)
  participant Bus as Kafka
  participant B as Shard B (recipient)
  participant W as Recovery worker
  A->>A: tx: claim key, hold $45, transfer HELD, outbox
  A->>Bus: transfer.held (transfer_id)
  Bus->>B: transfer.held
  B->>B: tx: insert credit if transfer_id not seen, outbox
  B->>Bus: transfer.credited
  Bus->>A: transfer.credited
  A->>A: tx: capture hold, transfer COMPLETED
  W-->>A: scans HELD older than 30 s, re-publishes (idempotent)
```

Never mark a stuck `HELD` as failed and release the hold because a message seemed slow. Ask shard B whether `transfer_id` was credited. Release only on a definite "no, and it now never will be" (B records a tombstone for that id).

### 7.6 Risk, fraud and reversals

- P2P is a favourite scam rail. Risk scores sender behaviour, recipient account age, new-pair relationship, velocity, device and amount. Outcomes: approve, decline, or review (funds held up to N minutes).
- Keep the **full risk response** (model version, features, score, reason codes), not just approve or decline. When a dispute arrives in three weeks, you need to show why it was allowed.
- Reversals are new journals: credit sender, debit recipient. If the recipient has spent it, the recipient balance can go negative and becomes a recovery case. Never delete or edit the original.
- Freezing an account blocks both send and receive at the transaction step (status check inside the transaction, not only at the API edge).

### 7.7 Config over constants

- Limits, risk fallback thresholds, review-hold durations and feature flags live in a **versioned config table** (or config service), not in code constants. Each change has an author, approver, reason and effective time.
- Every transfer stores `policy_version`. "Why was my $600 blocked on Tuesday?" is answered by reading the row, not by archaeology in git.
- Roll out a new policy to a percentage of members first; roll back by pointing at the previous version, with no deploy.

### 7.8 Testing: high-value tests, not exhaustive ones

| Test | What it proves |
|---|---|
| **Conservation property test**: thousands of random concurrent transfers between a few accounts, then assert sum of all balances is unchanged and each balance equals the sum of its entries | Money is never created or destroyed, even under races |
| **Duplicate test**: fire the same key 50 times in parallel; exactly one journal exists | Idempotency under concurrency |
| **Crash injection**: kill the workflow after each step (before commit, after commit, before response) and retry | The failure matrix above, really |
| **Fake risk vendor with fault injection**: slow, timeout, 500, garbage body | Fallback policy, breaker, and that every response is stored |
| **Deadlock test**: A→B and B→A in a tight loop | Lock ordering works |
| **Contract tests on each adapter** | The vendor's shape is pinned at the edge, not leaked into the workflow |

Skip: testing every permutation of limit rules through the HTTP stack. Test the rule evaluator as a plain function with a table of cases.

### 7.9 Ownership

| State | Owner (single writer) | Everyone else |
|---|---|---|
| Ledger entries, balances, journals | **Ledger team**: the only service with write access | Read via API or events |
| Transfer state machine, idempotency keys | **Transfers / P2P team** | Subscribe to `transfer.*` events |
| Risk decisions, models | **Risk team** | Transfer service calls through an adapter |
| Limit policies | **Risk + Compliance** approve; Transfers reads | Versioned, audited |
| Notification delivery state | **Notifications team** | Fire-and-forget via events |
| Activity feed read model | **Member experience team** | Rebuilt from events if lost |

One writer per piece of state means one team is paged when it is wrong, and no service can "fix" a balance with a direct `UPDATE`.

### 7.10 Audit trail

- Keep **every attempt**, not only successes: key, request hash, outcome, reason code, latency, device and IP. A decline you did not record is a complaint you cannot answer.
- Keep **full external responses** (risk, directory) as raw JSON next to the parsed fields.
- Outbox events land in an append-only, write-once audit store, retained 7+ years.
- Support tools read from these records; they never write ledger rows directly. A manual adjustment is a journal with a reason, an author and a second approver.

## 8. Tradeoffs to call out

| Decision | Chosen | Alternative | Why |
|---|---|---|---|
| Atomicity | One local DB transaction | Debit and credit as separate calls | Separate calls lose money on a crash between them |
| Dedupe | Client idempotency key + unique index in the same transaction | Dedupe cache in Redis | Redis and DB are not atomic; a cache miss after a failover double-posts |
| Balance | Projection updated in-transaction, reconciled from entries | Sum entries on every read | Reads would be slow; the projection is checked, not trusted |
| Events | Transactional outbox | Publish to Kafka after commit | Crash between commit and publish loses the event |
| External calls | Before (inputs) or after (outbox) the transaction | Inside the transaction | Holds locks for network time, and a timeout leaves you guessing |
| Scale-out | Single primary, shard later with saga or distributed SQL | Shard on day one | 3K TPS fits one node; sharding adds a whole failure class |
| Risk timeout | Config-driven fallback, recorded | Hard-coded approve or decline | Product, risk and compliance change this without a deploy |

## 9. Common follow-ups

- **"What if the member has two phones and taps Send on both?"** Two different intents, two keys, two transfers. That is correct. A soft "you just sent Alex $45, send again?" check is a product feature, not dedupe.
- **"Hot accounts?"** Rare in P2P (no single merchant). If a large account (a payroll pool, a promo account) gets hot, split it into sub-accounts or post its side in batches.
- **"Negative balances?"** Only through reversals, or if SpotMe covers it. That is a deliberate overdraft product with its own limit check, not a side effect.
- **"Read-your-writes for the activity feed?"** Return the new transfer in the POST response and have the app insert it locally; the feed catches up from events in under a second.
- **"Why not 2PC/XA?"** Coordinator failures leave locks held across services, and most of the participants (Kafka, vendors) do not speak XA. The outbox gives the same outcome with local transactions.
- **"Multi-region?"** Ledger writes go to one home region per account (a single writer); failover is a controlled promotion. Active-active writes to one balance need consensus, which costs latency you do not need at this scale.

## 10. Where Noel is likely to probe

His public writing keeps returning to: **payment failures where the DB write and the external call are not atomic**, **keeping failed attempts and full gateway responses**, **versioned config instead of constants**, **thin adapters at the edges with plain workflow objects in the middle**, **high-value tests with fakes**, and **who owns what**. Expect him to push on each with a "what if" question. Have these answers ready.

| He asks | Answer in two sentences |
|---|---|
| "The response timed out. Did the money move?" | Unknown, and we never guess. The client retries with the same key; the server either replays the committed result or does it for the first time, because the key and the posting commit together. |
| "Show me your transaction boundary. Is anything external inside it?" | Only our own rows: key, limits counter, two balances, transfer, journal, entries, outbox. Directory, risk and notifications are before (inputs) or after (outbox), so no lock is held during network time. |
| "Risk vendor is down. Approve or decline?" | Neither is hard-coded. A versioned policy says, for example, approve under $100 to an existing payee and decline the rest with `RISK_UNAVAILABLE`; the transfer stores the policy version and the timeout. |
| "A transfer failed. What do you have to show for it?" | An attempt row with reason code and latency, the raw risk response if there was one, the policy version, and the idempotency record. Failed attempts are first-class data, not log lines. |
| "How do you prove money can't be created?" | Double entry with a balanced-journal constraint, insert-only entries, and a reconciler that re-derives balances from entries and matches totals against the partner bank. Plus a conservation property test in CI. |
| "Where does this code live?" | A plain `SendTransfer` workflow object that takes adapters (directory, risk, clock) and a ledger repository. Controllers and jobs are thin; vendor SDKs only appear inside adapters. Easy to test with fakes. |
| "How would you test it?" | Fake risk adapter with fault injection, a concurrency test that fires one key 50 times, crash injection at each step, and a conservation property test. Not every limit permutation through HTTP. |
| "Who owns the balance? Who gets paged?" | The ledger team, as the single writer. Transfers asks the ledger to post a journal; nobody else updates balances. |
| "How would you change the daily limit tomorrow?" | New policy version in the config table, approved by risk and compliance, rolled to 5% then 100%. No deploy, and old transfers still show the version that applied to them. |
| "Now shard it." | Shard by account; cross-shard becomes a hold-then-credit saga, each step idempotent by `transfer_id`, with a recovery worker that asks rather than assumes. Or pay for distributed SQL and keep one transaction. |

### A Rails-flavoured sketch (his home turf)

```ruby
class SendTransfer                      # plain object; no HTTP, no vendor SDKs
  def initialize(ledger:, directory:, risk:, policies:, clock:)
    @ledger, @directory, @risk, @policies, @clock = ledger, directory, risk, policies, clock
  end

  def call(member:, key:, recipient_handle:, amount_cents:)
    if (prior = @ledger.find_idempotent(member.id, key)) then return prior.replay end

    recipient = @directory.resolve(recipient_handle)            # network, outside tx
    policy    = @policies.current                               # versioned config
    decision  = @risk.score(member, recipient, amount_cents)    # adapter; timeout → policy fallback
    @ledger.record_attempt(member.id, key, decision)            # failed or not, keep it

    return Result.declined(decision) unless decision.approved?

    @ledger.post_transfer(member:, key:, recipient:, amount_cents:,
                          policy_version: policy.version, decision:) # ONE transaction inside
  end
end
```

`ActiveRecord::Base.transaction` and `lock!` live inside `ledger.post_transfer`, never around the risk call. The same shape in Java is a service class with injected interfaces and `@Transactional` on the repository method only.

### Your two weak spots from the mock round, applied here

- **"What does a timeout guarantee?"** Nothing about the outcome. Keep the state as unknown or pending and reconcile by looking (retry with the same key, or query by `transfer_id`). Never write `FAILED` on a timeout.
- **"Lock the decision, not the network call."** Row locks and `synchronized` blocks cover only the few milliseconds of the database transaction.

## 11. What's expected by level

| Level | Bar |
|---|---|
| Mid | Single transaction for debit and credit, idempotency key, insufficient-funds check |
| Senior | Key in the same transaction, conditional update, lock ordering, outbox, failure matrix, double entry |
| Staff | Exactly-once as at-least-once plus idempotent effects at every layer, reconciliation with the bank, versioned policy and audit, ownership boundaries, sharding plan with honest trade-offs, testing strategy |

## 12. Pacing for a 60-minute round (50 + 10)

| Minutes | Do |
|---|---|
| 0–5 | Clarify: both on our ledger, instant, no cancel, limits and risk exist. Say "exactly once = at-least-once + idempotent effects" now. |
| 5–10 | Requirements, numbers (10M/day, 3K/s peak), entities |
| 10–15 | API with Idempotency-Key and the response table |
| 15–30 | HLD: the single transaction (draw the SQL steps), dedupe, risk before, outbox after |
| 30–40 | Failure matrix: timeout, crash before and after commit, risk down, Kafka down |
| 40–50 | Ledger invariants and reconciliation; ownership and config versioning |
| 50–60 | His deep dive: likely sharding, testing, or "risk is down" |
