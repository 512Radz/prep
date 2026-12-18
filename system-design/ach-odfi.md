# ACH transfers and returns (ODFI)

> **One-line answer.** Every ACH transfer is a record with a state machine and a trace number. Money is split into **ledger balance** and **available balance**: pushes out are held the moment the member asks, pulls in become spendable only when a versioned **funds-availability policy** says the return risk is acceptable. Returns are matched by trace number and posted as opposite-sign ledger entries, and a late return that drives a balance negative is a handled state, not a bug.

## 1. Requirements (from the prompt)

**Functional**
1. Track member-initiated transfers both ways: **credit** (external bank → Chime, we originate an ACH *debit* to their bank) and **debit** (Chime → external bank, we originate an ACH *credit*).
2. Batch them into NACHA files and send to the partner bank over SFTP.
3. Ingest **returns** (days or weeks later, even after settlement), match each to its original transfer and reverse the money (+$100 becomes −$100).
4. Members can never spend money that might later be taken back (or, where we accept some risk, it is capped and measured).

**Given:** external account already linked and verified. Transfers any time. Settle in 1–3 days. Returns can arrive after settlement. No UI.

**Non-functional**
- Correct balances, always: no double posting of a transfer or a return.
- Every transfer traceable: request → file → trace number → return.
- Durable and auditable: keep every file we sent and received, byte for byte.
- Never send the same transfer twice, never miss a file cutoff silently.

**Scale:** ~20M members, 1M ACH transfers/day ≈ 12/s average, bursty on payday. Return rate 1–3%. Throughput is small; **timing, matching and balance correctness are the hard parts.**

**ACH facts worth one breath:** most returns come within 2 banking days (R01 insufficient funds, R02 account closed, R03 no account). Consumer "unauthorized" returns (R05, R07, R10) can come up to **60 days** later. A return carries the original trace number.

## 2. Core entities
| Entity | Key fields |
|---|---|
| `Transfer` | id, **idempotency_key**, member_id, external_account_id, direction (`PULL_IN` / `PUSH_OUT`), amount, status, **trace_number**, file_id, effective_date, settled_at, **available_at**, return_code, policy_version |
| `NachaFile` | id, direction (out/in), window, sha256, storage path, status, sent_at, ack |
| `ReturnEntry` | id, inbound file_id, **original_trace_number**, return code, amount, matched transfer_id, status |
| `LedgerEntry` | journal_id, account, dr/cr, amount, ref (transfer or return id); append-only |
| `Hold` | member account, amount, transfer_id, released_at |
| `AvailabilityPolicy` | version, rules by member risk tier (release delay, instant-available cap) |

**Balances** are derived from the ledger, per member:
- `ledger_balance` = all posted entries.
- `available_balance` = ledger_balance − holds − **settled but unreleased incoming funds**.

Card auth, transfers out and SpotMe only ever read `available_balance`.

## 3. API
```
POST /ach/transfers         Idempotency-Key: <uuid>
  {member_id, external_account_id, direction: "PULL_IN"|"PUSH_OUT", amount}
  -> {transfer_id, status: "PENDING", expected_settle_date, expected_available_date}
GET  /ach/transfers/{id}    -> status, trace_number, return_code, available_at
GET  /members/{id}/balance  -> {ledger_balance, available_balance, pending_in, held}
Events: ach.transfer.created | submitted | settled | funds_available | returned
```

## 4. High-level design
```mermaid
flowchart TB
  APP[Member app / API] --> TS[Transfer service<br/>validation, limits, idempotency]
  TS --> TDB[(Transfers DB)]
  TS --> LED[Ledger service<br/>entries, holds, balances]
  SCH[Cutoff scheduler] --> FB[NACHA file builder]
  TDB --> FB
  FB --> FST[(File store<br/>immutable + sha256)]
  FST --> SFTP[SFTP sender] --> BANK((Partner bank / ODFI))
  BANK --> RCV[SFTP poller<br/>returns, settlement report]
  RCV --> FST
  RCV --> RP[Return processor<br/>match by trace number]
  RP --> TDB
  RP --> LED
  SET[Settlement + availability job] --> TDB
  SET --> LED
  POL[(Availability policy<br/>versioned)] --> SET
  RP --> RISK[Risk / collections<br/>negative balances]
  TDB --> OB[(Outbox)] --> BUS[[Events]] --> NOTIF[Notifications]
```

**Member pulls $100 in (credit to Chime):**
1. `POST` with an idempotency key. Insert `Transfer(PENDING)`. Show $100 as `pending_in`; nothing spendable.
2. Before the next cutoff the scheduler **freezes** a window: pending transfers get a `file_id` and trace numbers. File builder writes the NACHA file and stores it with its hash, then SFTP sends it. Status `SUBMITTED`.
3. Settlement day (1–3 days later): post the credit to `ledger_balance`. Status `SETTLED`. Still **not spendable** unless policy says so.
4. Availability job releases it at `available_at` (computed at settlement from policy + member risk tier). Status `AVAILABLE`.
5. A return any time later: matched by trace number, post −$100, status `RETURNED`.

**Member pushes $100 out (debit from Chime):**
1. Place a **hold** for $100 at request time, so available balance drops immediately.
2. File, send, settle: convert the hold into a posted debit.
3. A return (e.g. R03 no such account): money comes back, post +$100, status `RETURNED`, notify the member.

## 5. Transfer state machine
```mermaid
stateDiagram-v2
  [*] --> PENDING
  PENDING --> CANCELLED: before file freeze
  PENDING --> SUBMITTED: in a sent file
  SUBMITTED --> SETTLED: settlement date
  SETTLED --> AVAILABLE: policy release (pulls)
  SUBMITTED --> RETURNED: early return
  SETTLED --> RETURNED: return in window
  AVAILABLE --> RETURNED: late return (up to 60 days)
  RETURNED --> [*]
```

## 6. Return handling
```mermaid
sequenceDiagram
  participant B as Partner bank
  participant P as SFTP poller
  participant R as Return processor
  participant T as Transfers DB
  participant L as Ledger
  B->>P: return file (R01, original trace)
  P->>P: store raw file + hash, skip if hash seen
  P->>R: parsed return entries
  R->>T: find transfer by original trace number
  R->>L: post opposite-sign entry (idempotent on trace + code)
  R->>T: status RETURNED, return_code R01
  R-->>R: balance below zero? open negative-balance case
```

## 7. Deep dives

**Not spending money that can come back (the core of the question).** Three layers:
1. **Pending is never spendable.** Before settlement a pull is only `pending_in`.
2. **Settled is not automatically spendable.** Release at settlement + N banking days, with N from a versioned policy by risk tier: a new member or new external account waits past the 2-day window that covers most returns (R01/R02/R03); a long-tenured member with direct deposit gets it at settlement. Each transfer records `policy_version`, so any release can be explained later.
3. **The 60-day tail can't be fully held,** or the product is unusable. Accept it with a cap: a per-member limit on "available but still returnable" money, velocity limits on pulls, and no new pulls while a return is open. That is a business risk call owned by the risk team, so it lives in config, not code.

**Return matching.** Match on the original trace number in the return addenda, with amount as a check. A unique constraint on `(original_trace_number, return_code)` makes reprocessing a file harmless. No match goes to a suspense account and an ops queue with an SLA. Keep the raw return record.

**Late return after the member spent it.** Post the −$100 anyway; the ledger must match reality. If the balance goes negative, open a `NEGATIVE_BALANCE` case: freeze outgoing money, notify, recover from the next deposit, and act on the code (R02/R03: unlink the account; R10 unauthorized: block and send to fraud).

**Files and SFTP (never send twice, never miss).**
- Freeze the window ~20 minutes before the bank's cutoff; late requests roll to the next window with a new expected date.
- Store the file and its hash **before** sending. On an SFTP timeout, check what the bank received (ack file or directory listing) and resend the **same bytes**, never rebuild with new trace numbers.
- Alert if there's no ack by cutoff − 5 min. The poller stores every inbound file before parsing and dedupes on hash.

**Ledger.** Double-entry, append-only, idempotent on `(transfer_id, step)`. Pull settles: debit `ach_settlement`, credit `member`. A return is the exact reverse. Daily recon: our settled totals vs the bank's settlement report; breaks go to a queue owned by payment ops.

## 8. Tradeoffs
- **Hold until the return window vs release at settlement:** safety vs member experience. Do both, chosen per risk tier by policy.
- **Batch files vs per-transfer calls:** the rail is batch, so the core is batch; intake and status are real-time.
- **State column vs event sourcing:** a Transfers table with a state column, plus the ledger as the money's event log. Simpler, and enough at this scale.

## 9. Where the interviewer will probe
- "A return arrives 45 days later and the member has $20." (post it, negative-balance case, recovery, block pulls)
- "The return file gets processed twice." (file hash dedupe + unique on trace + code)
- "SFTP upload times out at the cutoff." (stored bytes, check ack, resend the same file, never rebuild)
- "How does card auth know what's spendable?" (reads `available_balance`, never ledger balance)
- "How do you test this?" (fake bank that drops scripted return files, golden NACHA files, replay a day of files in staging)

**50-minute plan:** requirements + balance model (10), entities + API (8), HLD + pull/push flows (15), returns + availability deep dive (12), probes (5).
