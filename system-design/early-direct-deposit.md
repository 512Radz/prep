# Early direct deposit, designed end to end

A Hello Interview–style walkthrough for a Chime-style neobank. Payroll arrives as ACH credits days before the money settles. We decide, per entry, whether to give the member the money now, and we own the risk if it never settles. The parsing is easy. The hard parts are ingesting each file exactly once, matching entries to the right member, posting under a tight window, reconciling against settlement, and unwinding cleanly when an entry is returned or reversed after the member has already spent it.

Section 10 lists where the interviewer is likely to probe, weighted to the themes he writes about publicly: failure handling around non-atomic external calls, audit trails that keep failed attempts and raw vendor data, versioned config instead of constants, thin adapters at the edges with plain workflow objects in the middle, high-value testing with fakes and fault injection, and clear ownership of state.

| Key figure | Value |
|---|---|
| Direct deposits on a peak payday | ~10M entries |
| Posting window per file | all entries posted < 30 min after receipt |
| How early | up to 2 banking days before the settlement date |
| Money at risk | every early-posted dollar until it settles and the 5-day reversal window closes |

## 1. How the money actually moves (say this first, in 60 seconds)

1. The employer (Originator) tells its bank (ODFI) to pay its staff. The ODFI sends ACH credit entries to the ACH operator (FedACH or EPN) with an **effective entry date**, usually 1 to 2 banking days out.
2. The operator delivers the entries to the member's bank, the **RDFI**, in scheduled file windows. For Chime that is a partner bank (The Bancorp Bank or Stride Bank), which passes the file to Chime as program manager.
3. **Settlement** happens on the effective date: the Fed moves the money between the ODFI's and RDFI's accounts.
4. **Early direct deposit** means we credit the member when the file arrives, not when it settles. Between those two moments Chime is fronting the money.

What can go wrong after we post early:

- **Originator reversal.** The ODFI may send a reversing entry within 5 banking days of settlement (duplicate payroll, wrong amount, wrong employee).
- **We return it.** As RDFI we must return entries we can't accept (no such account R03, closed R02, frozen R16, name or account mismatch, suspected fraud R17) within the return window, usually 2 banking days after settlement.
- **Fraud.** Account takeover that redirects someone's payroll, synthetic identities, benefits fraud. Since Nacha's 2026 fraud monitoring rules (phase 1 March 20, phase 2 June 22, 2026), RDFIs must have risk-based monitoring of incoming credits for fraud, including "false pretenses".
- **Settlement mismatch.** The file says one total, settlement says another (late file, missing batch, operator correction).

## 2. Requirements

### Functional

1. Ingest ACH files from the partner bank(s) as they arrive, several windows a day.
2. Match each credit entry to a member account by account number, and check the name.
3. Decide per entry: **post early**, **post on settlement date**, **hold for review**, or **return**.
4. Post to the member's balance through the ledger and notify the member ("Your pay arrived early").
5. Reconcile against settlement on the effective date.
6. Handle returns (ours) and reversals (theirs), including after the member spent the money.
7. Give ops and the member a clear status for every deposit, and give auditors the full history.

### Non-functional

- **Correctness over speed:** never post twice, never lose an entry. Money is double-entry, balances never drift.
- **Exactly-once effect** for each entry, on top of at-least-once file delivery.
- **Timeliness:** post a whole payroll file within ~30 minutes of receipt. Members wake up and check at 4 a.m.
- **Durable audit:** raw files, every decision with its inputs and rules version, every failed attempt, kept for years (bank exam, Reg E disputes).
- **Changeable without deploy:** eligibility rules, limits, holiday calendar, partner routing.
- **Compliance deadlines:** returns must go out inside Nacha windows, so time is a first-class input.

### Out of scope

Originating ACH (pushes, pulls), card authorization, the direct deposit switch flow, the SpotMe design itself (we only emit the event it needs).

## 3. Back-of-envelope

- ~10M direct deposit entries on a peak payday, arriving in 3 to 6 file windows, so a big window can carry 3M+ entries.
- 3M entries in 30 minutes is ~1,700 posts/s; plan for 5K/s to absorb a late file landing on top of another.
- Each NACHA entry is a 94-character record, so even a huge file is a few hundred MB. Parsing is not the bottleneck. **The ledger write path and per-member locking are.**
- Storage: ~10M entries × ~2 KB (entry, decision, events) = ~20 GB a peak day. Raw files kept forever in object storage.

Say out loud: "Throughput is bursty and predictable. The design is about correctness and the ledger, not raw scale."

## 4. Core entities

| Entity | Key fields | Owner (team) |
|---|---|---|
| `AchFile` | id, partner, sha256, file_id_modifier, creation datetime, raw object key, status, control totals | ACH / money movement |
| `AchEntry` | id, file_id, **trace_number** (unique), RDFI account number, individual name, amount, effective_date, company name/ID, SEC code, status | ACH / money movement |
| `MatchResult` | entry_id, member_account_id, name_score, outcome | ACH, using Member data |
| `ReleaseDecision` | entry_id, outcome, reason codes, **rules_version**, inputs snapshot, decided_at | Risk |
| `LedgerTransaction` | id, **idempotency_key** (= entry id + action), postings (debit/credit lines) | Ledger |
| `Settlement` | effective_date, partner, expected total, settled total, status | Treasury / finance |
| `AchReturn` / `Reversal` | entry_id, code, direction (we return / they reverse), deadline, submitted file id, ack | ACH |
| `EntryEvent` | append-only state transitions with actor and payload | ACH (audit) |

The member never sees most of this. They see one **Deposit** read model: amount, employer, status (Arrived early, Pending, Returned).

## 5. API (internal + member-facing)

```
# member-facing
GET  /members/{id}/deposits?status=...           -> Deposit list (read model)
GET  /members/{id}/deposits/{depositId}          -> amount, employer, status, posted_at, expected_settle_date

# ops / internal
POST /ach/files                    (partner adapter -> ingestion; idempotent on sha256 + file header keys)
GET  /ach/files/{id}               -> parse status, control totals, counts by entry status
POST /ach/entries/{id}/decisions   (manual review: release | return, reason, reviewer)  Idempotency-Key header
GET  /ach/entries/{id}/history     -> every event, decision, ledger txn, vendor response

# events (Kafka, via outbox)
ach.entry.received | ach.entry.posted | ach.entry.settled | ach.entry.returned | ach.entry.reversed
```

## 6. High-level design, built step by step

```mermaid
flowchart LR
  PB[Partner bank<br/>SFTP / API] --> AD[Partner adapter<br/>one per bank]
  AD --> RAW[(Raw file store<br/>S3, immutable)]
  AD --> ING[File ingester<br/>dedupe, parse, control totals]
  ING --> DB[(ACH DB<br/>files, entries, events)]
  ING --> Q[[Kafka: entries<br/>key = member account]]
  Q --> MW[Match + decide workers]
  MW --> MEM[Member / account service]
  MW --> RISK[Risk rules engine<br/>versioned config]
  MW --> LED[Ledger service<br/>double-entry, idempotent]
  LED --> OB[[Outbox -> events]]
  OB --> NOTIF[Notifications]
  OB --> SPOT[SpotMe / balances read model]
  SET[Settlement report<br/>from partner] --> REC[Reconciler]
  REC --> DB
  REC --> LED
  RET[Returns builder] --> AD
  AD -->|return file + ack| PB
```

### Step 1. Get the file in exactly once

- A **partner adapter** per bank (SFTP pull for one, API + webhook for another) turns whatever the bank does into one internal call: `IncomingFile(partner, bytes, received_at)`. Nothing past the adapter knows which bank it was.
- First action: write the raw bytes to immutable object storage and record `AchFile(status=RECEIVED)`. If the parse fails later, we still have exactly what the bank sent.
- **Dedup** on `sha256` and on the NACHA header identity (immediate origin, creation date/time, file ID modifier). Same bytes twice is a no-op. Same header, different bytes is an alert, not an overwrite.
- Parse with a plain `NachaParser` object. Check batch and file control records (entry count, entry hash, total credit). A control mismatch rejects the file to quarantine with the parse error stored, never half-loads it.
- Insert entries with a **unique constraint on (partner, trace_number, effective_date)**. Re-running ingestion is safe: inserts that already exist do nothing.

### Step 2. Match each entry to a member

- Look up the RDFI account number in the account service. Outcomes: `MATCHED`, `NO_ACCOUNT` (return R03), `CLOSED` (R02), `FROZEN` (R16).
- **Name check:** fuzzy-compare the entry's individual name with the member's legal name (nicknames, order, initials). A low score does not auto-reject. It feeds the risk decision, because a payroll name that doesn't match is a classic sign of a redirected paycheck.

### Step 3. Decide: early, on settlement, review, or return

A `ReleaseDecider` plain object takes inputs and a **rules version** and returns an outcome with reason codes. Typical rules, all config:

- Account age and history (first deposit from this employer? first ever?).
- Amount caps for early release, scaled by history with this originator.
- Recent risk events: new device, phone or email change, password reset in the last N days (account takeover pattern).
- Name score, velocity (many deposits from different employers into one account), consortium or bank fraud flags.
- Partner bank limits on total early-release exposure per day.

Store the decision with the rules version and a **snapshot of the inputs**, so you can answer "why was this held?" a year later even after the rules changed.

### Step 4. Post to the ledger

- One ledger transaction per entry, idempotency key = `entry_id:POST_EARLY`.
- Postings, early release: **debit** `ACH settlement receivable (partner X)`, **credit** `member DDA`. On settlement, **debit** `cash at partner bank`, **credit** `ACH settlement receivable`. The receivable for a date must net to zero once settled; anything left is a break.
- In the same DB transaction: ledger postings, entry status `POSTED`, and an outbox row. Then the outbox publishes `ach.entry.posted` (notification, SpotMe eligibility, read model).
- Entries for the same member account go to the same Kafka partition, so two payroll entries for one member post in order without fighting for a lock.

### Step 5. Settle and reconcile

- On the effective date the partner sends a settlement report. The reconciler compares, per partner and date: file totals, entries posted, settled amount.
- Matching entries move to `SETTLED` and the receivable clears. Differences become **reconciliation breaks** with an owner and an age, never silent adjustments.

### Step 6. Returns and reversals

- **Returns we send** (no account, frozen, fraud review decided to return): a `ReturnsBuilder` collects them, the adapter submits a return file, and we wait for the bank's acknowledgment. Each return has a deadline computed from the effective date and the bank holiday calendar.
- **Reversals we receive:** a debit entry that references the original. Match it to the original entry, debit the member. If they already spent the money the balance goes negative: hand it to the negative balance / collections flow, and book the uncollectable part to an early-pay loss account so Finance can see the true cost of the feature.

## 7. Entry state machine

```mermaid
stateDiagram-v2
  [*] --> RECEIVED
  RECEIVED --> MATCHED
  RECEIVED --> RETURN_PENDING: no account / closed / frozen
  MATCHED --> POSTED_EARLY: decision = early
  MATCHED --> HELD: decision = on settlement or review
  HELD --> POSTED_ON_SETTLEMENT: settled / reviewer releases
  HELD --> RETURN_PENDING: reviewer returns (R17)
  POSTED_EARLY --> SETTLED
  POSTED_ON_SETTLEMENT --> SETTLED
  SETTLED --> REVERSED: originator reversal within 5 banking days
  RETURN_PENDING --> RETURN_SUBMITTED
  RETURN_SUBMITTED --> RETURN_ACKED
  RETURN_SUBMITTED --> RETURN_PENDING: no ack, check then resubmit same file id
  RETURN_ACKED --> [*]
  SETTLED --> [*]
  REVERSED --> [*]
```

Every transition writes an `EntryEvent` row. Status on the entry is a cache of the latest event.

## 8. Happy path, as a sequence

```mermaid
sequenceDiagram
  participant B as Partner bank
  participant A as Adapter
  participant I as Ingester
  participant W as Decide worker
  participant L as Ledger
  participant N as Notifications
  B->>A: ACH file (window 2, 03:10)
  A->>A: store raw bytes, sha256
  A->>I: IncomingFile
  I->>I: dedupe, parse, control totals
  I->>W: entries (Kafka, key = account)
  W->>W: match + ReleaseDecider(rules v42)
  W->>L: post(idempotency_key = entry:POST_EARLY)
  L-->>W: txn id (or existing txn on retry)
  L->>N: outbox -> ach.entry.posted
  N-->>N: "Your pay arrived early"
```

## 9. Deep dives

### 9.1 The DB write and the external call are not atomic

There are three external calls in this design, and each one has the same shape of problem: our database and the other system can disagree after a timeout.

| Call | If it times out | What we do |
|---|---|---|
| Pull file from partner (SFTP/API) | We may or may not have the whole file | Only act on files whose size/hash match the partner's manifest; re-pulling is safe because ingestion dedupes |
| Post to the ledger (if the ledger or the processor balance is a separate service) | Unknown whether money posted | Send the same idempotency key on retry; before retrying, **query by key**. Never mark the entry FAILED on a timeout, it is `POST_UNKNOWN` until the ledger says yes or no |
| Submit return file to partner | Unknown whether the bank got it | Keep the same file id; ask the partner for its ack status before resubmitting; alert well before the Nacha deadline |

Rules to say out loud:

- **A timeout is an unknown, not a failure.** Record intent first (`POST_REQUESTED`, with the key), make the call, record the outcome. A sweeper retries anything stuck in a requested state past N minutes.
- **Never hold a DB lock or a transaction across a network call.** Lock the decision (one short transaction that claims the entry), then call out, then a second short transaction records the result.
- **Keep every attempt.** `PostingAttempt(entry_id, attempt_no, request, response or timeout, latency)` rows, never overwritten.

### 9.2 Idempotency at every layer

- File: sha256 + header identity.
- Entry: unique (partner, trace_number, effective_date).
- Decision: one decision row per entry per rules evaluation; re-decide only through an explicit manual action.
- Ledger: idempotency key per (entry, action). The ledger returns the existing transaction if the key exists.
- Events: consumers dedupe on event id. "Exactly once" here means at-least-once delivery with idempotent effects.

### 9.3 Audit trail

- Raw files forever, plus parsed form. Partner acks and settlement reports stored raw too.
- Append-only `EntryEvent` and `PostingAttempt`. The full request and response of every external call, with secrets redacted.
- Each `ReleaseDecision` stores the rules version and the input snapshot. A reviewer's action stores who, when, and why.
- From one screen ops should answer: when did the file land, when did we post, why early, when did it settle, what came back.

### 9.4 Config, not constants

- Eligibility rules, amount caps, exposure limits, the holiday calendar and partner routing live in a **versioned, effective-dated config** store with an approval step (risk and compliance sign off) and an audit log of who changed what.
- Decisions record the version they used, so a rule change never rewrites history.
- Ship a rule in **shadow mode** first: evaluate the new version next to the live one, log the difference, then flip it.
- Kill switch per partner and per program: "post everything on settlement only" without a deploy, for a fraud wave or a partner incident.

### 9.5 Adapters at the edges, plain workflow objects in the middle

- One adapter per partner bank: transport, file naming, ack format, settlement report format. It hands the core a normalized `IncomingFile`, `SettlementReport`, `ReturnAck`.
- In the middle, small plain objects (in Rails, POROs called from Sidekiq jobs, not fat models): `IngestFile`, `ParseNacha`, `MatchEntry`, `ReleaseDecider`, `PostEntry`, `ReconcileSettlement`, `BuildReturns`, `ApplyReversal`. Each takes inputs and returns a result object; persistence happens at the edges of each step.
- Adding a third partner bank means writing one adapter and one config row, not touching the decision or ledger code.

### 9.6 Testing that is worth its cost

- A **fake partner bank** that speaks the adapter's interface and can inject faults: duplicate file, truncated file, control total mismatch, late settlement, settlement short by one entry, ack that never comes, reversal after posting.
- **Golden NACHA fixtures** for the parser, including ugly real-world cases (addenda, zero-dollar prenotes, odd padding).
- **Invariant tests** on the ledger: every transaction balances; the receivable for a settled date is zero.
- High-value scenario tests, a handful each run end to end: re-ingest the same file (no double post); ledger timeout then retry (one posting); reversal after the member spent it (negative balance, loss booked); holiday shifts the return deadline. Skip exhaustive per-field tests of the parser beyond the fixtures.
- A **clock you control** in every workflow, because deadlines and effective dates are the logic.

### 9.7 Ownership: who owns which state

| State | Owner | Others read it how |
|---|---|---|
| Files, entries, returns, events | ACH / money movement | Events + history API |
| Balances, postings | Ledger | Ledger API only; nobody writes balances directly |
| Eligibility rules and decisions | Risk | Decision record on the entry |
| Account status, legal name | Member / accounts | Sync lookup at match time |
| Settlement and breaks | Treasury / finance ops | Reconciler dashboards |
| "Your pay arrived" delivery state | Notifications platform | Its own status API |
| Member-facing Deposit view | App / member experience | Read model built from events |

Rule of thumb: **one writer per piece of state**, everyone else subscribes to events or calls the owner's API. That is how you answer "who observes per-member state?": the owner publishes, the observers keep their own projections and can be rebuilt from the event log.

### 9.8 Scale and hot spots

- Partition by member account so one member's entries are serialized without row-lock contention.
- Batch ledger writes per partition (e.g., 100 entries per transaction, each with its own idempotency key) to hit 5K posts/s.
- Pre-warm: we know payday calendars; scale workers before the big Wednesday/Thursday windows.
- Backpressure: if the ledger slows, the queue grows; members get money a few minutes later, never twice.

## 10. Where the interviewer is likely to probe

Each line is a question he could ask, and the one-breath answer.

1. **"The ledger call timed out. Did the member get paid?"** We don't know yet. Entry stays `POST_UNKNOWN`; retry with the same idempotency key after querying by key. Never mark it failed, never post with a new key.
2. **"The same file arrives twice, or a corrected file arrives."** Same bytes: no-op by hash. Same header, different bytes: quarantine and alert. Entries are unique on trace number, so even a partial overlap can't double post.
3. **"We posted early and the employer reversed it. The member spent it."** Apply the reversal, balance goes negative, hand off to the negative balance flow; book the loss to the early-pay loss account; feed the outcome back into risk rules (this originator, this account).
4. **"How do you change the early-release cap without a deploy, and prove what rule applied last March?"** Versioned, effective-dated config with approval; every decision stores the version and input snapshot.
5. **"What do you keep for audit?"** Raw files, acks, settlement reports, every attempt with full request and response, every decision with inputs, every reviewer action. Append-only.
6. **"Where are the adapters?"** One per partner bank at the edge; plain workflow objects in the core. Adding a bank touches the adapter and config only.
7. **"How would you test this?"** Fake partner with fault injection, golden NACHA fixtures, ledger invariants, a few end-to-end scenarios with a fake clock. Not hundreds of field-level tests.
8. **"Who owns the balance? Who owns the deposit status?"** Ledger owns balances; ACH owns entry status; the member view is a projection. One writer per piece of state.
9. **"File and settlement disagree by $40K."** Reconciler opens a break per partner and date, finds the entries (missing batch, late file, operator correction), never auto-adjusts the ledger. Breaks have owners and ageing alerts.
10. **"A fraud wave starts redirecting paychecks."** Flip the kill switch to post-on-settlement for risky segments; rules for recent account changes plus name mismatch; R17 returns for confirmed cases inside the deadline; Nacha's 2026 monitoring rules require this kind of risk-based screening of incoming credits.
11. **"Why not just wait for settlement?"** It's the product. Members are paid up to 2 days early; that's a reason they set up direct deposit. The design's job is to make the risk measurable and controllable.
12. **"What if we miss the return deadline?"** We usually can't return it anymore; we eat it or work it out with the ODFI. So deadlines are computed from the holiday calendar, and returns alert at T-1 day, not at the deadline.

## 11. Tradeoffs to name

- **Post early by default vs hold by default:** member experience vs loss rate. Make the cutoff a config knob and measure losses per rule version.
- **Sync risk call vs precomputed member risk score:** sync is fresher, precomputed is faster for a 3M-entry window. Precompute and refresh on account events; sync only for high-value or first-time cases.
- **Internal ledger vs processor ledger as source of truth:** internal gives you transactions and idempotency you control; a processor ledger adds another non-atomic call. Either way, one source of truth and reconciliation against the other.
- **Per-entry transactions vs batches:** batches are faster; per-entry isolates failures. Batch with per-entry idempotency keys and retry the failed ones alone.

## 12. Pacing for a 60-minute round

Finish a simple, complete design by minute 50, keep 10 for a deep dive.

| Minutes | What |
|---|---|
| 0 to 5 | How ACH works and what "early" means: post at file receipt, settle later, risk window |
| 5 to 8 | Requirements, out of scope, estimates: "bursty, predictable, correctness-bound" |
| 8 to 12 | Entities and APIs; state machine sketch |
| 12 to 30 | Draw: adapter, raw store, ingester, Kafka, match + decide, ledger, outbox, settlement reconciler, returns |
| 30 to 40 | Timeouts and idempotency (9.1, 9.2) |
| 40 to 50 | Reversals after spend, audit, config |
| 50 to 60 | Whatever he picks: testing, ownership, fraud wave, scale |

**Lines to say out loud:** "A timeout is an unknown, not a failure." "We keep every attempt and the raw bytes." "The rules are versioned config and each decision records its version." "Adapters at the edges, plain objects in the middle." "One writer per piece of state."

---

_Scale numbers are round interview estimates, not Chime data. Partner bank names and Nacha rule dates are from public sources as of December 2026; check current Nacha rules for exact return windows._
