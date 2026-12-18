# Mobile Check Deposit: my whiteboard design, written up and reviewed

This write-up takes **my own whiteboard design** for mobile check deposit and turns it into a full Hello Interview–style answer. My choices stay as the backbone: the API, Check Deposit Service with OCR and fraud, Redis idempotency cache, S3, Postgres, CDC to Kafka, worker orchestration, payment processor, webhook through an internal gateway, and a reconciliation service. Where an interviewer would push back, the feedback is called out inline and collected in **section 8**. For the version to actually draw in a 60-minute round, see **The 50-minute version** right after section 0, followed by **Interviewer lens: Noel Rappin** (the topics to go deeper on).

Companion to [mobile-check-deposit.md](mobile-check-deposit.md), the reference design (added in PR #4).

> **Reading note.** On the board, the Redis key reads `userId: IdempotencyKey + Big3`. "Big3" is read here as the **MICR trio** printed on the bottom of every check: **routing number, account number, check number**. That is the right instinct: it is the standard duplicate-check fingerprint.

---

## 0. The design at a glance

### As drawn on the whiteboard

```mermaid
flowchart LR
  C[Client<br/>adds idempotency key] -- upload images --> S3[(S3 blob storage)]
  C --> GW[API GW<br/>routing, LB,<br/>rate limit, auth]
  subgraph CDS[Check Deposit domain]
    D[Check Deposit Service]
    O[OCR Service]
    F[Fraud Check]
  end
  GW --> D
  D --> R[(Redis cache<br/>userId: idemKey + Big3)]
  D --> PG[(PostgreSQL)]
  PG -- CDC --> K[[Kafka queue]]
  WO[Worker orchestration] --> K
  WO --> W[Workers]
  subgraph PAY[External]
    PP[Payment processor] --> EB[External bank]
  end
  W --> PP
  EB --> XDB[(Bank DB)]
  PP -- webhook --> IGW[Internal API GW]
  IGW -- updates failure status --> CDS
  IGW -- conditionally updates payment status --> PG
  REC[Reconciliation Service<br/>after 4 days: PENDING + FAILED] --> PG
```

### Verdict in one paragraph

The skeleton is strong and recognisably senior: **direct-to-S3 upload**, a **client idempotency key with server-side dedupe**, **CDC from Postgres into Kafka** (which avoids the dual-write bug), **async workers** for money movement, a **separate internal gateway for webhooks**, **conditional status updates**, and a **reconciliation job**. The gaps an interviewer will push on are about money correctness, not boxes: Redis as the only dedupe store, OCR and fraud in the synchronous path with a 200 ms target, **no ledger credit drawn for "receive the money"**, check clearing modeled as a real-time payment, returns that arrive after the 4-day window, and no presigned-URL step for the upload.

### Top fixes, in priority order

1. **Make Postgres the source of truth for dedupe**: unique constraints on `(user_id, idempotency_key)` and on the MICR fingerprint. Redis is only a fast path.
2. **Return `202 Accepted` fast, then process async**: persist the deposit first, then run OCR, duplicate and fraud checks as workflow steps.
3. **Draw the ledger**: a Ledger Service that posts a double-entry credit, with holds, and reverses on return.
4. **Model clearing correctly**: batched image cash letters (Check 21 / X9.37) through the partner bank, acks and return files, not a per-check payment call.
5. **Handle late returns**: returns can arrive well after day 4; reverse a settled deposit, not just sweep pending ones.
6. **Add the upload handshake**: `POST /v1/check/uploads` returns presigned URLs; the deposit references image keys, never raw S3 links.

---

## The 50-minute version (middle way)

The full write-up below is the "everything an interviewer could ask" version. This is the one to **actually draw in the room**: your board, with only the fixes that change correctness, and with boxes merged or dropped where they add time but not points. It fits in **50 minutes**, leaving **10 minutes for the interviewer's deep dive**.

### What changes from your board, and why

| Your board | 50-minute version | Why |
|---|---|---|
| Redis idempotency cache | **Drop it.** Postgres `UNIQUE (user_id, idempotency_key)` | ~20 writes/s needs no cache; one store is simpler *and* durable. Mention Redis only if asked about latency. |
| OCR + Fraud inside the request | **Move into the worker** as two steps | Submit returns `202` fast; no 200 ms OCR promise to defend. |
| Worker orchestration + workers | **One Deposit Worker** consuming Kafka | Same idea, one box. Say "could be Temporal" in one sentence. |
| No ledger | **Add one Ledger Service** box | FR4 ("receive the money") is otherwise undesigned. This is the one box you must add. |
| Payment processor → external bank → DB | **Partner bank (clearing)**, labelled "daily batch" | Two words fix the real-time-payment mistake. Drop the external DB. |
| Webhook → internal GW → DB and OCR/fraud | Webhook → internal GW → **Deposit Service** | One writer of deposit state. |
| Recon on PENDING/FAILED after 4 days | **Daily recon: partner file vs ledger** | Same box, a better sentence. |
| 4 statuses | **5 states**: RECEIVED, REJECTED, CREDITED, CLEARED, RETURNED | Small, covers returns. |

**Left out on purpose** (have one sentence ready, don't draw): manual review queue, DLQ, stuck-deposit sweeper, consortium duplicate lookup, Reg CC hold rules, X9.37 file format.

### The diagram to draw

```mermaid
flowchart LR
  C[Client<br/>Idempotency-Key] -- 1 presigned PUT --> S3[(S3 images)]
  C -- 2 POST /deposits --> GW[API GW<br/>auth, rate limit]
  GW --> D[Deposit Service]
  D -- INSERT RECEIVED<br/>unique user + key --> PG[(Postgres<br/>deposits)]
  PG -- CDC --> K[[Kafka]]
  K --> W[Deposit Worker<br/>OCR, duplicate MICR,<br/>fraud score]
  W -- credit with hold --> L[Ledger Service<br/>double-entry]
  W -- daily batch --> PB[Partner bank<br/>clearing]
  PB -- acks, returns<br/>webhook --> IG[Internal GW]
  IG --> D
  D -- return: reverse --> L
  R[Reconciliation<br/>daily: partner file vs ledger] --> L
```

11 boxes. Your original board had about 15.

### Entities and API (keep them short)

- **Deposit**: depositId, userId, accountId, idempotencyKey, frontKey, backKey, declaredAmountCents, ocrAmountCents, micrRouting/Account/CheckNo, status, createdAt
- **LedgerEntry**: entryId, postingId, accountId, amountCents (+/-), reference (depositId), kind
- **Account**: accountId, userId (balance is the sum of ledger entries)

```http
POST /v1/check/uploads                 -> presigned URLs for front + back
POST /v1/check/deposits                -> 202 { depositId, status: RECEIVED }
  Idempotency-Key: <uuid>
  { uploadId, accountId, amountCents }
GET  /v1/check/deposits/{depositId}    -> { status, amountCents, rejectReason }
```

### State machine

```mermaid
stateDiagram-v2
  [*] --> RECEIVED
  RECEIVED --> REJECTED: bad image, duplicate, fraud
  RECEIVED --> CREDITED: checks pass, credit with hold
  CREDITED --> CLEARED: settled, hold released
  CREDITED --> RETURNED: bounced, credit reversed
  CLEARED --> RETURNED: late return
```

### The clock (50 + 10)

| Minutes | Do | Say out loud |
|---|---|---|
| 0–5 | Functional reqs (your 4 + "see status"), out of scope | "Provisional credit and history are out; returns are in." |
| 5–8 | NFRs + one line of scale | "~25K deposits a day, ~20/s peak. Not a throughput problem; it's correctness and fraud." |
| 8–12 | Entities | "Balance is derived from the ledger, never a column." |
| 12–17 | API | "Client uploads straight to S3; submit returns 202 because the outcome comes later." |
| 17–22 | HLD pass 1: upload | Presigned URLs, private encrypted bucket. |
| 22–30 | HLD pass 2: submit | Idempotency key + unique constraint, insert RECEIVED, 202. |
| 30–40 | HLD pass 3: money | CDC → Kafka → worker (OCR, duplicate, fraud) → ledger credit → partner bank batch → webhook → returns reverse. |
| 40–45 | State machine + conditional updates | `UPDATE ... WHERE status = 'CREDITED'`; at-least-once is safe. |
| 45–50 | Walk one failure end to end, then recap | "Client retries after a timeout: same key, same row, same response." |
| **50–60** | **Deep dive** (interviewer picks) | Use the menu below. |

### Deep-dive menu (2-minute answers, pick what they ask)

1. **Duplicates** (most likely). Two kinds: retry duplicate (idempotency key, per user) and check duplicate (MICR fingerprint, all users, forever). Both are unique constraints in Postgres. Redis can front them for speed; it is never the guarantee. See 7.1.
2. **Returns and the ledger.** Credit with a hold; return arrives days later via webhook; Deposit Service moves to RETURNED; Ledger posts a reversing entry, account can go negative. See 7.5.
3. **Exactly-once with Kafka.** At-least-once delivery + idempotent consumers: postings unique on (depositId, kind), status changes conditional. Retries, then DLQ. See 7.3.
4. **Reconciliation.** Daily partner settlement file vs ledger vs deposits; breaks to a finance queue; separate sweeper for stuck states. See 7.6.
5. **Fraud.** Signals: OCR vs typed amount, new account, velocity, device; outcomes accept / longer hold / review / reject; returns feed the model.

---
## Interviewer lens: what Noel Rappin is likely to push on

Noel Rappin is a Senior Staff Engineer at Chime. His public work is mostly about **payments in Rails apps** (the book *Take My Money* and podcasts on payment mistakes), **testing** (*Rails Test Prescriptions*, talks such as "High Cost Tests and High Value Tests" and "Test Doubles are Not To Be Mocked"), **long-lived object design in Rails**, and **coordinating big Ruby teams**. Those themes are a guide, not a script, but they point at five places to go deeper than the boxes. Each one below plugs into the 50-minute design above. Use them during the clock where marked, and in the 10-minute deep dive.

> Sources: [Medium profile](https://noelrap.medium.com/about), [talks on RubyEvents](https://www.rubyevents.org/speakers/noel-rappin), [Frontside podcast on taking payments](https://frontside.com/podcast/047-taking-payments-on-the-web-with-noel-rappin), [Full Stack Radio: common payment handling mistakes](https://share.transistor.fm/s/7a185e9e).

### L1. The database write and the external call are not atomic (highest priority)

His recurring point about payments: the gateway call is the easy part; the **failure handling around it** is the hard part, because "update the DB" and "call the partner" cannot be one transaction. Your board has two of these seams: **worker → partner bank** and **webhook → our DB**. Walk both explicitly.

**Seam 1: sending to the partner bank.**

```mermaid
sequenceDiagram
  autonumber
  participant W as Deposit Worker
  participant PG as Postgres
  participant PB as Partner bank
  W->>PG: INSERT clearing_attempt (deposit_id, attempt_no, status=PENDING, request payload)
  W->>PB: submit item, idempotency key = deposit_id
  alt success
    PB-->>W: 200 + partner_item_id
    W->>PG: attempt SENT, store full response
  else timeout or 5xx
    W->>PG: attempt UNKNOWN, store error
    W->>PB: GET item by deposit_id (status query)
    Note over W,PB: never resubmit blindly. Ask first, then retry with the same key
  else 4xx rejected
    PB-->>W: 4xx + reason
    W->>PG: attempt FAILED, store response, deposit stays CREDITED, alert ops
  end
```

What to say:
- **Write the intent before the call.** The `clearing_attempts` row exists before any network I/O, so a crash leaves evidence, not silence.
- **"Unknown" is a real outcome.** A timeout does not mean failure. Query the partner by our key before retrying.
- **Same idempotency key on every retry** (`deposit_id`), so the partner dedupes too.
- **Keep failed attempts.** Never let a rollback erase them; they are what ops and recon need.

**The two tables behind L1.** Both live in the same Postgres as `check_deposits`. Draw them as one small box labelled "attempts + events" beside Postgres in the 50-minute diagram.

```sql
-- One row per try at sending a deposit to the partner bank.
CREATE TABLE clearing_attempts (
  attempt_id        BIGSERIAL PRIMARY KEY,
  deposit_id        UUID NOT NULL REFERENCES check_deposits,
  attempt_no        INT  NOT NULL,
  status            TEXT NOT NULL,   -- PENDING, SENT, UNKNOWN, FAILED
  request_payload   JSONB NOT NULL,  -- exactly what we sent
  response_payload  JSONB,           -- full partner response or error, never summarised
  partner_item_id   TEXT,
  created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (deposit_id, attempt_no)
);

-- Raw inbound webhooks, stored before any processing.
CREATE TABLE partner_events (
  event_id      TEXT PRIMARY KEY,    -- the partner's id: duplicates hit this key
  deposit_id    UUID,
  event_type    TEXT NOT NULL,       -- ACK, SETTLED, RETURNED
  raw_body      JSONB NOT NULL,
  received_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  processed_at  TIMESTAMPTZ          -- null until the Deposit Service applies it
);
```

**Seam 2: the webhook.** Store the raw event first (`partner_events`, unique on partner `event_id`), return `200`, then process from that table. A crash after storing replays safely; a duplicate delivery hits the unique key.

### L2. Store everything about the transaction, minimise personal data

His advice: save as little personal data as possible, and **as much transaction data as possible**, including the **full gateway response** and **every component of a calculated value as it was at the time**, so old decisions still make sense after the rules change. Apply it to the deposit:

| Store at decision time | Why |
|---|---|
| `declared_amount_cents` and `ocr_amount_cents`, plus OCR confidence | Disputes: who said what, and how sure we were |
| `fraud_score`, `fraud_model_version`, top reason codes | Explain an old reject after the model changes |
| `hold_policy_version`, `available_on`, inputs used (account age, amount tier) | Explain why *this* user waited 2 days |
| `limit_config_version` and the limits applied | Limits change; old rejects must still be explainable |
| Raw partner request and response per attempt; raw webhook bodies | Recon and support read the truth, not our summary |
| Images by key in S3, not copied into rows; MICR digits encrypted at rest | Keep PII in one locked place |

Mistake to name and avoid: **hard-coding** limits, fees or hold days as constants. Put them in versioned config and stamp the version on each deposit.

### L3. Encapsulate the partner; keep the workflow in plain objects

The design point he tends to make for Rails apps: keep the third-party integration behind your own interface, and keep business workflow in **plain objects**, not in model callbacks. In a Chime-style Rails codebase the 50-minute design maps to:

```ruby
# Domain workflow: plain Ruby, easy to test, no network
class CheckDeposits::Process
  def initialize(deposit, ocr:, fraud:, ledger:, clearing:)
    @deposit, @ocr, @fraud, @ledger, @clearing = deposit, ocr, fraud, ledger, clearing
  end

  def call
    reading = @ocr.read(@deposit)
    return reject(:unreadable) unless reading.ok?
    return reject(:duplicate) if CheckDeposit.live_with_micr?(reading.fingerprint)
    decision = @fraud.score(@deposit, reading)
    return reject(decision.reason) if decision.reject?
    @ledger.credit_with_hold(@deposit, available_on: decision.available_on)
    @deposit.transition!(from: :received, to: :credited)
  end
end

# Adapter: the only code that knows the partner's API
class Clearing::PartnerBankGateway
  def submit(deposit) = ... # returns a Clearing::Result, never raw HTTP
  def status(deposit_id) = ...
end
```

- `CheckDeposit` model: persistence, the state guard (`transition!` is a conditional `UPDATE`), no callbacks that call out.
- Kafka consumer or Sidekiq job is a thin shell that calls `CheckDeposits::Process`.
- Swapping partner banks touches one adapter.

### L4. Testing strategy: spend tests where the money is

From his testing talks: some tests are cheap and valuable, some are expensive and catch little; doubles are good at **your own** boundaries, risky when they fake behaviour you do not own. A 2-minute answer:

| Test | What it proves | Cost | Value |
|---|---|---|---|
| State machine unit tests | Every legal transition works; every illegal one raises | Low | **High** |
| Idempotency tests | Same key twice → one row, same response; same check by two users → second rejected | Low | **High** |
| `CheckDeposits::Process` with fakes for OCR, fraud, ledger, clearing | Workflow branches (reject, credit) | Low | High |
| Adapter **contract tests** against recorded partner responses (incl. timeout, 4xx, duplicate) | Our gateway maps their world to ours correctly | Medium | **High** (this is where bugs hide) |
| Ledger property test: postings always sum to zero; replay never double-posts | Money invariants | Medium | **High** |
| Reconciliation tests with fixture settlement and return files | Breaks are found and classified | Medium | High |
| One end-to-end happy path in staging against partner sandbox | Wiring | High | Medium; keep to one or two |

Line to use: "I would not mock the partner bank's behaviour in the workflow tests. I'd fake *our* adapter interface there, and test the adapter itself against recorded real responses."

### L5. Many teams, one codebase

His team-scaling talks point at ownership. Say where the boundaries are:

- **Deposits** team owns `check_deposits`, the workflow and the partner adapter. **Ledger** team owns postings and balances; deposits call it through a public API only, never its tables.
- Enforce boundaries in a Rails monolith with packages (e.g. Packwerk-style) or as separate services; either is fine at ~20 writes/s, so pick by **team ownership**, not by load.
- Events (`DepositCredited`, `DepositReturned`) are the contract between teams; version them.

### How this changes the 50 + 10 clock

| Minutes | Change |
|---|---|
| 12–17 (API) | Add one sentence: "Idempotency key is required; same key, same response." |
| 30–40 (money pass) | Draw the `clearing_attempts` and `partner_events` tables ([defined in L1](#l1-the-database-write-and-the-external-call-are-not-atomic-highest-priority)) next to Postgres; say "intent before call, unknown is a real state". |
| 45–50 (failure walk) | Walk the **partner timeout** case (L1), not just the client retry. |
| 50–60 (deep dive) | Lead with **L1**, then offer **L4** (testing) or **L2** (audit data). Keep L3 and L5 ready if he asks "how would you build this in Rails?" or "who owns what?". |

---

## 1. Requirements

### Functional (mine, as stated)

1. User can **upload the front and back** of the check.
2. User can **deposit** a check.
3. User can **enter the amount** of the check.
4. User **receives the money** in their account.

**Out of scope (mine):** transaction history; provisional credit.

> **Feedback.** Good, tight list, and calling out provisional credit as out of scope is a smart way to sidestep holds. Two things an interviewer will expect you to add or say:
> - **"User can see the status of a deposit"** (accepted, under review, rejected with a reason, credited). Transaction *history* can be out of scope, but the status of *this* deposit cannot, or the user stares at a spinner.
> - **Returns.** A check can bounce days after it is credited. Even if you keep the detail light, say "returned checks reverse the credit" so FR4 is honest.

### Non-functional (mine, tightened)

| Property | My board | Tightened version | Note |
|---|---|---|---|
| Consistency | Strong consistency when depositing | **Strong** for the deposit record, dedupe, and ledger; eventual is fine for status reads and notifications | Correct. Say *where* it is strong. |
| Availability | "Eventual availability" | **High availability (99.9%+) for capture and submit**; clearing is batch with cutoffs and tolerates short outages | "Eventual availability" is not a term. You meant: accept the deposit even when downstream is degraded, finish later. |
| Latency | p95 300–500 ms upload, 200 ms OCR | Submit ack **< 500 ms p95** (no OCR on the path); OCR + checks done **within ~1–2 min**; image upload bound by the network, not us | 200 ms OCR on two check images is not realistic; take it off the request path. |
| Idempotency | Client key + server dedupe | Same, plus **MICR fingerprint dedupe across all users**, enforced by DB constraints | Already the right idea. |
| Durability | Fault tolerant, reliable, durable | Images and records **retained ≥ 7 years**, encrypted, write-once; no deposit is lost after the ack | Make "durable" concrete. |
| Security | (not listed) | Auth on every call, encryption at rest and in transit, audit log of every state change, PII minimisation | Interviewers at a fintech will ask. |

### Scale (add this, it was missing)

- ~10M monthly active users; ~5% deposit a check a month, ~1.5 checks each → **~750K deposits a month ≈ 25K a day**.
- Peaks (tax season, paydays) at 10× → **~250K a day, ~20 submits/s**.
- Images ~1 MB per deposit (front + back, colour + bitonal) → **~25 GB a day, ~65 TB over 7 years**.
- Conclusion to say out loud: **this is not a throughput problem**. One Postgres cluster handles it easily. It is a **correctness, money-movement and fraud** problem.

---

## 2. Core entities

### Mine, as drawn

- **User**: userId (PK), name, balance, accountNumber, routingNumber, …userMetadata
- **Check**: transactionId, checkNumber, accountNumber, routingNumber, amountInCents, s3MediaLink, status (`OCRCompleted | PendingPayment | Success | Failed`), timestamp, …checkMetadata
- **Ledger** (no access): transactionId (PK), amountInCents, status

### What to change and why

| Entity | Issue | Fix |
|---|---|---|
| User | `balance` stored on the user row drifts from the ledger and becomes a hot row under concurrent updates | Derive balance from ledger entries (or keep a balance projection updated in the **same transaction** as the ledger posting). Move account and routing numbers to an **Account** entity. |
| Check | `accountNumber`/`routingNumber` are the **payer's** MICR data, but there is no link to the **depositor** | Add `user_id` and `deposit_account_id`. Keep payer MICR fields as `micr_routing`, `micr_account`, `micr_check_no`. |
| Check | One `s3MediaLink` for two images | `front_image_key`, `back_image_key` (object keys, not URLs). |
| Check | Only the user's amount | Keep `declared_amount_cents` (user typed) **and** `ocr_amount_cents` (read from the check). A mismatch is a key review signal. |
| Check | Statuses skip real states | `RECEIVED → PROCESSING → (IN_REVIEW) → ACCEPTED → CREDITED → CLEARED`, plus `REJECTED` and `RETURNED`. See section 6. |
| Check | No idempotency key stored | `idempotency_key` with `UNIQUE (user_id, idempotency_key)`. |
| Ledger | A row with a `status` is not a ledger | **Append-only, double-entry** journal: each posting has ≥ 2 entries that sum to zero; corrections are new entries, never updates. |

### Refined schema (Postgres)

```sql
CREATE TABLE check_deposits (
  deposit_id            UUID PRIMARY KEY,
  user_id               UUID NOT NULL,
  deposit_account_id    UUID NOT NULL,
  idempotency_key       TEXT NOT NULL,
  front_image_key       TEXT NOT NULL,
  back_image_key        TEXT NOT NULL,
  declared_amount_cents BIGINT NOT NULL CHECK (declared_amount_cents > 0),
  ocr_amount_cents      BIGINT,
  micr_routing          TEXT,
  micr_account          TEXT,
  micr_check_no         TEXT,
  micr_fingerprint      TEXT,          -- hash(routing|account|check_no), the "Big3"
  status                TEXT NOT NULL,  -- RECEIVED, PROCESSING, IN_REVIEW, ...
  reject_reason         TEXT,
  version               INT  NOT NULL DEFAULT 0,
  created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (user_id, idempotency_key)
);

-- A check can be deposited successfully only once, by anyone.
CREATE UNIQUE INDEX one_live_deposit_per_check
  ON check_deposits (micr_fingerprint)
  WHERE status NOT IN ('REJECTED');

CREATE TABLE ledger_entries (
  entry_id      BIGSERIAL PRIMARY KEY,
  posting_id    UUID NOT NULL,        -- groups the legs of one posting
  account_id    UUID NOT NULL,
  amount_cents  BIGINT NOT NULL,      -- +credit / -debit; legs sum to zero
  reference     TEXT NOT NULL,        -- e.g. deposit_id
  kind          TEXT NOT NULL,        -- DEPOSIT_CREDIT, HOLD, HOLD_RELEASE, RETURN_REVERSAL
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (reference, kind, account_id)  -- idempotent posting
);
```

---

## 3. API design

### Mine, as drawn

```http
POST /v1/check/deposits
Authorization: Bearer <token>

{ "s3Link": "...", "amountInCents": "...", "idempotencyKey": "...", "timestamp": "..." }
-> Success | Fail
```

> **Feedback.**
> - **How did the client get to S3?** The board shows the client uploading straight to S3, which is right, but there is no call that hands out credentials. Add an endpoint that returns **short-lived presigned PUT URLs**.
> - **Never accept a raw S3 link.** Accept object keys the server issued, and verify they belong to this user.
> - **Idempotency key in a header** (`Idempotency-Key`) is the common convention; either is defensible if you say why.
> - **Drop the client `timestamp`.** The server stamps time; a client clock is untrusted.
> - **`amountInCents` is an integer**, not a string, and the target account should be explicit if a user can have more than one.
> - **Return `202 Accepted` with a `depositId` and status**, not `Success | Fail`. The real outcome is known minutes (or days) later.
> - **Add a status read**, even with history out of scope.

### Refined

```http
POST /v1/check/uploads
Authorization: Bearer <token>
-> 201 { "uploadId": "upl_123",
         "front": { "key": "u/42/upl_123/front.jpg", "putUrl": "https://...", "expiresIn": 300 },
         "back":  { "key": "u/42/upl_123/back.jpg",  "putUrl": "https://...", "expiresIn": 300 } }

PUT <putUrl>                      # client uploads each image straight to S3

POST /v1/check/deposits
Authorization: Bearer <token>
Idempotency-Key: 6f1c...           # generated once per deposit attempt on the device
{ "uploadId": "upl_123", "accountId": "acc_9", "amountCents": 125000 }
-> 202 { "depositId": "dep_77", "status": "RECEIVED" }
-> 200 (same body) on a retry with the same key
-> 409 if the same key is reused with a different body
-> 422 { "reason": "IMAGE_MISSING" | "OVER_LIMIT" | ... } for fixable input errors

GET /v1/check/deposits/{depositId}
-> 200 { "depositId": "dep_77", "status": "IN_REVIEW", "amountCents": 125000,
         "availableOn": "2026-12-15", "rejectReason": null }
```

`userId` always comes from the token, never the body.

---

## 4. High-level design, built requirement by requirement

### FR1: Upload front and back

My choice: the client uploads directly to S3. Keep it, and add the handshake.

```mermaid
flowchart LR
  C[Client] -- 1 POST /uploads --> GW[API GW] --> D[Check Deposit Service]
  D -- 2 presigned PUT URLs<br/>5 min, size + type limits --> C
  C -- 3 PUT front.jpg, back.jpg --> S3[(S3<br/>KMS-encrypted,<br/>private bucket)]
```

- Presigned URLs are scoped to one key, short-lived, with content-type and size limits.
- The client runs **on-device image quality checks** first (four corners found, not blurry, MICR band readable). This removes most bad submissions before any server cost, and is the honest answer to "how do you make OCR fast": reject bad photos on the phone.
- Bucket is private, encrypted with KMS, versioned with object lock (write-once) for retention.

### FR2 + FR3: Deposit the check with an amount

My design ran OCR and fraud inside the request, checked Redis for duplicates, then wrote to Postgres. The refined version **persists first, acks fast, processes async**.

```mermaid
flowchart LR
  C[Client] -- POST /deposits<br/>Idempotency-Key --> GW[API GW<br/>auth, rate limit] --> D[Check Deposit Service]
  D -- fast path --> R[(Redis<br/>idem key lock + cached response)]
  D -->|"INSERT status=RECEIVED<br/>UNIQUE user_id + idem_key"| PG[(Postgres)]
  D -- 202 depositId --> C
  PG -- CDC --> K[[Kafka<br/>deposit-events]]
```

Request-path steps in the Check Deposit Service:

1. Authenticate (gateway), load user, check **deposit limits** (per-deposit, daily, monthly). Business limits live here, not in the gateway rate limiter.
2. Idempotency: `SET idem:{userId}:{key} NX` in Redis as a cheap in-flight lock. If the key exists with a stored response, return it.
3. Verify both image keys exist in S3 and belong to this user.
4. `INSERT` the deposit as `RECEIVED`. On unique-violation of `(user_id, idempotency_key)`, load and return the existing deposit. **This constraint, not Redis, is the guarantee.**
5. Return `202` with `depositId`.

### FR4: User receives the money

This is the part the board does not draw: the money never lands in the user's ledger. Here it is with my CDC → Kafka → workers backbone kept.

```mermaid
flowchart LR
  K[[Kafka<br/>deposit-events]] --> WO[Worker orchestration]
  WO --> OCR[OCR / MICR worker]
  WO --> DUP[Duplicate check<br/>MICR fingerprint]
  WO --> FR[Fraud scoring]
  FR -- low confidence --> MR[Manual review queue]
  WO --> L[Ledger Service<br/>credit + hold]
  L --> LDB[(Ledger DB<br/>append-only)]
  WO --> CL[Clearing worker<br/>batch X9.37 file at cutoff]
  CL --> PB[Partner bank /<br/>payment processor]
  PB --> FED[Fed / paying bank]
  PB -- acks + return files<br/>webhook --> IGW[Internal API GW]
  IGW --> D[Check Deposit Service<br/>owns status]
  D -- return: reverse credit --> L
```

1. **OCR / MICR** reads the MICR line and the amount (courtesy amount in digits, legal amount in words). Writes `ocr_amount_cents` and the MICR fields.
2. **Duplicate check** on the MICR fingerprint across **all users**, enforced by the partial unique index.
3. **Fraud scoring**: rules + model (new account, amount vs history, amount mismatch, velocity, device signals, endorsement present). Outcomes: accept, hold longer, manual review, reject.
4. **Ledger credit**: post the deposit to the user's account with a **hold** until the funds-availability date. Since provisional credit is out of scope, the simplest honest version is "credit after clearing confirms", but say the user waits 1–2 business days.
5. **Clearing**: accepted deposits are batched into an image cash letter and sent to the partner bank (my "payment processor") before its cutoff. The partner presents to the paying bank through the Fed or a clearinghouse.
6. **Acks and returns** come back from the partner. My webhook → internal API GW path receives them, verifies the signature, and hands them to the Check Deposit Service, which moves the state and, for a return, tells the Ledger Service to **reverse** the credit.

### Full architecture (refined, my backbone kept)

```mermaid
flowchart LR
  C[Mobile client<br/>capture + on-device IQA]
  S3[(S3 images<br/>KMS, object lock)]
  GW[API GW<br/>routing, LB,<br/>rate limit, auth]
  subgraph Deposit[Check Deposit domain]
    D[Check Deposit Service<br/>idempotency,<br/>state machine owner]
    R[(Redis<br/>idem lock +<br/>response cache)]
    PG[(Postgres<br/>deposits + outbox)]
  end
  subgraph Async[Async processing]
    K[[Kafka<br/>deposit-events<br/>keyed by depositId]]
    WO[Worker orchestration<br/>or Temporal]
    OCR[OCR / MICR]
    DUP[Duplicate check<br/>MICR fingerprint]
    FR[Fraud scoring]
    MR[Manual review]
    DLQ[[DLQ]]
  end
  subgraph Money
    L[Ledger Service]
    LDB[(Ledger DB<br/>double-entry)]
    CL[Clearing worker<br/>X9.37 batches]
  end
  subgraph Ext[External]
    PB[Partner bank /<br/>payment processor]
    FED[Fed / paying bank]
  end
  IGW[Internal API GW<br/>webhook, HMAC verify]
  REC[Reconciliation Service<br/>daily: settlement file<br/>vs ledger]
  SW[Stuck-deposit sweeper<br/>every few minutes]

  C -- presigned PUT --> S3
  C --> GW --> D
  D --> R
  D --> PG
  PG -- CDC --> K --> WO
  WO --> OCR & DUP & FR
  FR -. low confidence .-> MR
  WO -. poison events .-> DLQ
  WO --> L --> LDB
  WO --> CL --> PB --> FED
  PB -- acks, returns --> IGW --> D
  D -. reverse on return .-> L
  SW --> PG
  REC --> LDB
  REC --> PG
```

---

## 5. Deposit lifecycle (sequence)

```mermaid
sequenceDiagram
  autonumber
  participant C as Client
  participant GW as API GW
  participant D as Check Deposit Svc
  participant R as Redis
  participant PG as Postgres
  participant K as Kafka (CDC)
  participant W as Workers
  participant L as Ledger Svc
  participant PB as Partner bank
  participant IG as Internal API GW

  C->>GW: POST /v1/check/uploads
  GW->>D: forward (userId from token)
  D-->>C: presigned PUT URLs (front, back)
  C->>C: on-device quality check
  Note over C: PUT images straight to S3
  C->>GW: POST /v1/check/deposits + Idempotency-Key
  GW->>D: forward
  D->>R: SET idem:user:key NX (lock)
  D->>PG: INSERT deposit RECEIVED (unique user_id, key)
  D-->>C: 202 { depositId, RECEIVED }
  PG-->>K: CDC: DepositReceived
  K->>W: consume (by depositId)
  W->>W: OCR/MICR, duplicate, fraud
  W->>D: set ACCEPTED (if status = PROCESSING)
  W->>L: post credit with hold (idempotent on depositId)
  W->>PB: add to X9.37 batch before cutoff
  PB-->>IG: webhook: batch acked
  IG->>D: mark CLEARING_SENT
  PB-->>IG: webhook: settled or RETURNED (days later)
  IG->>D: conditional update
  D->>L: on RETURNED: reverse credit
  D-->>C: push notification
```

---

## 6. Deposit status (state machine)

My board had `OCRCompleted | PendingPayment | Success | Failed`. Those are steps, not business states, and "Failed" hides very different outcomes (blurry photo vs fraud vs bounced). The refined machine:

```mermaid
stateDiagram-v2
  [*] --> RECEIVED: POST /deposits
  RECEIVED --> PROCESSING: worker picks up
  PROCESSING --> REJECTED: bad image, duplicate, over limit
  PROCESSING --> IN_REVIEW: fraud score medium
  IN_REVIEW --> ACCEPTED: analyst approves
  IN_REVIEW --> REJECTED: analyst rejects
  PROCESSING --> ACCEPTED: checks pass
  ACCEPTED --> CREDITED: ledger credit posted (held)
  CREDITED --> CLEARED: settled, hold released
  CREDITED --> RETURNED: paying bank returns
  CLEARED --> RETURNED: late return
  RETURNED --> [*]
  REJECTED --> [*]
  CLEARED --> [*]
```

Every transition is a **conditional update**, which my board already hints at ("conditionally updates the status"):

```sql
UPDATE check_deposits
   SET status = 'CLEARED', version = version + 1, updated_at = now()
 WHERE deposit_id = $1 AND status = 'CREDITED' AND version = $2;
-- 0 rows updated => duplicate or out-of-order event; log and ignore
```

---

## 7. Deep dives

### 7.1 Idempotency and duplicate detection (Redis vs Postgres, and the "Big3")

There are **two different duplicates**, and the board merges them into one Redis key:

| | Retry duplicate | Check duplicate |
|---|---|---|
| What | Same request sent twice (timeout, double tap) | Same paper check deposited twice (re-snap, or fraud) |
| Key | `(user_id, idempotency_key)` | MICR fingerprint `hash(routing, account, check_no)` + amount |
| Scope | One user | **All users** (fraud often uses a second account) |
| Lifetime | Hours to a day | **Forever** (years) |
| Response | Return the original response | Reject, or send to review |

Why Redis alone is not enough:

- **Not durable.** Failover or eviction loses keys; a retry then creates a second deposit.
- **TTL.** A check re-deposited next month must still be caught; a cache with a TTL forgets.
- **Race.** "check Redis then write Postgres" has a window between the two.
- **Wrong scope.** `userId: key + Big3` only catches the same user. The same check from a second user slips through.

Fix: keep Redis as a fast in-flight lock and response cache, and put the **guarantees in Postgres** with `UNIQUE (user_id, idempotency_key)` and the partial unique index on `micr_fingerprint`. The MICR fingerprint is only known after OCR, so it is enforced in the worker step, not at submit time. Add an external **consortium lookup** (shared industry duplicate database) to catch checks deposited at *other* banks.

### 7.2 Sync OCR + fraud vs async pipeline

| | My board: sync in request | Refined: async after ack |
|---|---|---|
| Latency | OCR + fraud on two images: seconds, not 200 ms | Ack < 500 ms |
| Failure | OCR timeout fails the whole request; user retries | Deposit is durable; steps retry on their own |
| Coupling | Deposit Service availability = min(OCR, fraud) | Each step degrades independently |
| UX | User knows the result at once | User sees "Received", then a push in ~1 min |

Middle ground worth naming: run **fast image-quality checks synchronously** (so a blurry photo gets an instant fixable error) and everything else async.

### 7.3 CDC → Kafka → workers

My CDC choice is the best idea on the board: the deposit row and its event are committed **atomically** because the event *is* the committed row. Points to add:

- **Use an outbox table** (`deposit_events`) rather than CDC on the main table, so event shape is a stable contract, not your schema.
- **Partition by `depositId`** so steps for one deposit stay ordered.
- **At-least-once delivery** means every consumer is idempotent: ledger postings keyed on `(deposit_id, kind)`, state changes conditional on current status.
- **Retries with backoff, then a DLQ** with alerting and a replay tool.
- **Worker orchestration** is a custom workflow engine. A durable workflow engine (Temporal, Step Functions) gives retries, timers (holds, waiting for returns) and visibility for free. Either is fine if you name the tradeoff.

### 7.4 Payment processor, webhooks, and the internal API GW

- Checks do **not clear in real time per item**. Accepted deposits are batched into **image cash letters (X9.37, Check 21)** and sent to the partner bank by a daily cutoff; the partner presents to the paying bank through the Fed or a clearinghouse.
- The "External bank → DB" box on the board is the other bank's system; we do not draw or rely on it.
- The webhook path needs: **signature verification (HMAC) and mTLS** at the internal gateway, **idempotency by event id**, tolerance for **out-of-order** events (conditional updates), and a fast `200` with processing on a queue.
- The board shows the webhook writing to the DB directly and also "updating the failure status" in the OCR/fraud group. Prefer **one writer**: the Check Deposit Service owns deposit state; everything else asks it to transition.
- Send the processor an **idempotency key per item** (the `depositId`) so a worker retry never presents the same check twice.

### 7.5 Ledger and "receive the money"

- **Ledger Service** owns balances. A credit is a double-entry posting: debit a *check clearing receivable* account, credit the user's account. A hold is a separate entry (or an availability row) released on the availability date.
- Posting is idempotent on `(reference = deposit_id, kind)`.
- Balance reads come from the ledger (or a projection updated in the same transaction), never from `User.balance`.
- On **return**: post a reversing entry. If the user already spent the money, the account can go negative; that becomes a collections and risk-model input.

### 7.6 Reconciliation (my 4-day job, extended)

My board: "at the end of 4 days pick all the PENDING and FAILED statuses". Good that it exists; an interviewer will ask what it compares and what it does.

Split it into two jobs:

| Job | Runs | Compares | Action |
|---|---|---|---|
| **Stuck-deposit sweeper** | Every few minutes | Deposits sitting in a non-terminal state past an SLA (e.g. `PROCESSING` > 15 min) | Re-drive the step, page on-call if repeated |
| **Financial reconciliation** | Daily, after partner settlement file arrives | Our deposits ↔ our ledger ↔ partner's settlement and return files | Auto-fix known breaks, open a ticket for the rest; finance signs off |

Also: **returns can arrive well after day 4** (some return reasons have much longer windows). So `CLEARED` is not final forever; the return path must work for any prior deposit.

### 7.7 Security and compliance

- Images and MICR data are sensitive financial PII: KMS encryption, private bucket, presigned URLs with short TTL, access logged.
- Retain images and records ≥ 7 years, write-once (object lock).
- Every state change is an audit event (the outbox gives this almost for free).
- Endorsement check ("For mobile deposit only at …") on the back image.
- Deposit limits per user by account age and risk tier; velocity checks on the device and account.

---

## 8. Feedback: what an interviewer would raise

### What you got right (say these with confidence)

- Clear FR / NFR split, provisional credit explicitly out of scope.
- `amountInCents` as integer cents.
- Client idempotency key **plus** server-side dedupe, and the MICR "Big3" as the check fingerprint.
- Direct client → S3 upload (keeps big payloads off your services).
- **CDC from Postgres to Kafka**: no dual-write between DB and queue.
- Async workers for money movement, separate **internal API GW** for webhooks.
- **Conditional** status updates.
- A **reconciliation service** at all. Many candidates forget it.

### Gaps and mistakes

| # | Area | On the board | Why an interviewer pushes back | Fix | Severity |
|---|---|---|---|---|---|
| 1 | Dedupe store | Redis `userId: key + Big3` | Not durable, TTL forgets, race with DB write, scoped to one user | Postgres unique constraints; MICR fingerprint across all users; Redis as fast path only | High |
| 2 | Crediting | No ledger in the flow; `User.balance` | FR4 is not actually designed; balance on user row drifts | Ledger Service, double-entry, idempotent postings | High |
| 3 | Returns | Recon after 4 days on PENDING/FAILED | Returns arrive after success, sometimes much later | Return path reverses a settled credit; state `RETURNED` | High |
| 4 | Sync path | OCR + fraud in request, 200 ms OCR target | Unrealistic latency; failures fail the submit | Persist, `202`, async steps; on-device IQA | Medium |
| 5 | Clearing model | Worker → payment processor → external bank per check | Checks clear in batches (X9.37) with cutoffs, acks, return files | Batch clearing worker, partner bank | Medium |
| 6 | API | `s3Link`, client timestamp, `Success / Fail` | Security (arbitrary links), trust (client clock), async reality | Upload handshake, image keys, `202` + status endpoint | Medium |
| 7 | Status model | `OCRCompleted / PendingPayment / Success / Failed` | Mixes steps with outcomes; "Failed" hides reasons | Explicit state machine (section 6) | Medium |
| 8 | Ownership | Webhook updates DB and the OCR/fraud group directly | Multiple writers to deposit state | Check Deposit Service is the single writer | Medium |
| 9 | Fraud | One sync "Fraud Check" box | No review outcome, no feedback loop from returns | Score → accept / hold / review / reject; returns feed the model | Medium |
| 10 | NFRs | "Eventual availability", no scale numbers | Terminology; no sizing | HA for capture, strong for money; add the scale math | Low |
| 11 | User status | Not designed | User has no idea what happened | `GET /deposits/{id}` + push notifications | Low |
| 12 | Limits | Only gateway rate limiter | Rate limiting ≠ business deposit limits | Per-user deposit limits in the Deposit Service | Low |

### How to say it in the interview (30-second recap)

> "Client gets presigned URLs and uploads images to S3. Submit hits the Check Deposit Service with an idempotency key; we write the deposit to Postgres under a unique constraint and return 202. CDC puts the event on Kafka; workers run OCR, duplicate detection on the MICR fingerprint, and fraud scoring. Accepted deposits get a held ledger credit and go into the next clearing batch to the partner bank. Acks and returns come back by webhook through an internal gateway; the deposit service moves the state machine and reverses the ledger on a return. A daily reconciliation matches our ledger to the partner's settlement file."

---

## 9. Tradeoffs to call out

| Decision | Option A | Option B | Pick |
|---|---|---|---|
| Dedupe store | Redis only (fast, simple) | Postgres constraints (+ Redis fast path) | **B**: money needs durable guarantees |
| Processing | Sync OCR/fraud (instant answer) | Async after ack (resilient) | **B**, with sync image-quality check |
| Event publishing | App writes DB then publishes to Kafka | CDC / outbox | **CDC/outbox** (my choice): no dual write |
| Orchestration | Custom worker orchestration | Durable workflow engine (Temporal) | Either; Temporal if long timers (holds, returns) matter |
| Funds availability | Provisional credit at accept | Credit after clearing | **After clearing** (my scope), say the UX cost |
| Balance | Column on user | Derived from ledger | **Ledger** |
| Recon | One 4-day sweep | Sweeper (minutes) + daily financial recon | **Both** |

---

## 10. Common interviewer follow-ups

1. **The client times out after POST and retries. What happens?** Same idempotency key → unique constraint hit → return the stored deposit with `200`. No second row.
2. **Same check, two different users?** MICR fingerprint unique index across all users rejects the second at the duplicate step; flag both accounts for review.
3. **Redis is down.** Skip the fast path; Postgres constraints still guarantee correctness. Latency rises slightly.
4. **Kafka consumer crashes after posting the ledger credit but before committing the offset.** Event is redelivered; ledger posting is idempotent on `(deposit_id, kind)`, state update is conditional. No double credit.
5. **Webhook arrives twice, or out of order.** Dedupe on event id; conditional update on current status; an older event that does not match is ignored and logged.
6. **OCR amount differs from what the user typed.** Small difference → use OCR amount and tell the user; large difference → manual review. Never silently trust the typed amount.
7. **Check bounces after the user spent the money.** Reverse the credit; account may go negative; recovery flow; feed into fraud model and future limits.
8. **How do you make the 200 ms OCR target?** You don't on the server; move OCR off the request path and do quality checks on the device.
9. **Partner bank is down at cutoff.** Batches wait in the outbox and go in the next window; funds availability dates shift; alert ops.
10. **Where does reconciliation get its truth?** The partner's daily settlement and return files vs our ledger and deposit table; breaks go to a queue for finance.
11. **How do you scale for tax season?** Stateless services autoscale; Kafka absorbs bursts; OCR workers scale on lag; Postgres is nowhere near its limit at ~20 writes/s.

---

## 11. Where this lands by level

- **As drawn on the board:** solid mid-level to early senior. The idempotency, CDC and reconciliation instincts are senior signals.
- **With fixes 1–6 from section 0:** senior. Durable dedupe, async pipeline, ledger, clearing in batches, returns.
- **Staff:** add the risk/loss framing (fraud basis points, holds as a risk lever), partner-bank liability and reconciliation ownership, feedback loop from returns into limits, and operational tooling (review queue, replay, stuck-deposit alerts).

*Scale numbers are round interview estimates, not company data.*
