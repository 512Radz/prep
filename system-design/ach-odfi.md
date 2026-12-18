# ACH transfers and returns (ODFI)

> **Understanding the problem.** ACH is the slow, batch bank-to-bank network. When a member moves money between Chime and their external bank, the transfer looks done right away, but it actually goes out in a NACHA file over SFTP, settles in 1–3 days, and can still **fail days or weeks later** as a "return": a transaction for the same amount with the opposite sign (+$100 becomes −$100). We have to track every transfer, apply returns when they show up, and make sure members can't spend money that might be taken back.

## Functional requirements

**Core requirements**
1. Members should be able to move money in (external bank → Chime, a "credit") and out (Chime → external bank, a "debit") at any time.
2. The system should batch transfers into NACHA files and send them to the bank over SFTP.
3. The system should apply returns that arrive later, even after the money was settled, and adjust the member's balance.
4. Members should not be able to spend money that might later be taken back.

**Below the line (out of scope)**
- Linking and verifying external accounts (given: already linked and verified)
- UI
- Same Day ACH pricing, wires, instant rails

## Non-functional requirements

**Core requirements**
1. Balances are always correct: a transfer or a return is never applied twice or lost.
2. Every transfer is traceable end to end: request → file → trace number → return.
3. Durable and auditable: keep every file sent and received, byte for byte.
4. No missed cutoffs and no duplicate files.
5. ~1M transfers/day, bursty around payday. Throughput is low; correctness and timing are what matter.

**Below the line**
- Real-time fraud models (assume a risk service exists)

## Core entities
- **Member account**: holds a ledger balance (everything posted) and an available balance (what can be spent).
- **Transfer**: one ACH movement; direction, amount, external account, status, trace number.
- **NACHA file**: one batch file, outbound or inbound, stored with its hash.
- **Return**: an inbound entry that reverses a transfer, with a return code (R01, R10...).
- **Hold**: money set aside so it can't be spent.
- **Ledger entry**: immutable debit/credit.

## API
```
POST /transfers                  Idempotency-Key: <key>
  { external_account_id, direction: "IN" | "OUT", amount }
  -> Transfer { id, status: "PENDING", expected_settle_date }

GET  /transfers/{id}             -> Transfer { status, trace_number, return_code }
GET  /accounts/{id}/balance      -> { ledger_balance, available_balance, pending_in }
```

## High-level design

The final design. Each requirement below walks through the part of it that serves that requirement.

```mermaid
flowchart TB
  APP[Member app] --> TS[Transfer service<br/>validation, limits, idempotency]
  TS --> TDB[(Transfers DB)]
  TS --> L[Ledger service<br/>ledger + available balance, holds]
  L --> LDB[(Ledger DB)]
  SCH[Cutoff scheduler] --> FB[NACHA file builder]
  TDB --> FB
  FB --> FS[(File store<br/>immutable + hash)]
  FS --> SF[SFTP sender] --> BANK((Partner bank))
  BANK --> SP[SFTP poller<br/>returns, settlement report]
  SP --> FS
  SP --> RP[Return processor<br/>match by trace number]
  RP --> TDB
  RP --> L
  RP --> RISK[Risk / collections<br/>negative balances]
  SJ[Settlement + availability job] --> TDB
  SJ --> L
  POL[(Availability policy<br/>versioned)] --> SJ
  CARD[Card auth, transfers out] -->|available balance only| L
  TDB --> OB[(Outbox)] --> K[[Events]] --> N[Notifications]
```

### 1) Members should be able to move money in and out
1. Transfer service validates the request (limits, account linked) and saves a Transfer `PENDING` with a unique idempotency key.
2. **Money out:** ledger places a **hold** right away, so available balance drops and the member can't spend it twice.
3. **Money in:** nothing becomes spendable yet; the app shows it as "pending".

### 2) The system should batch transfers into NACHA files and send them over SFTP
1. Before each bank cutoff, the **cutoff scheduler** freezes a batch: pending transfers get a file id and a trace number.
2. **File builder** writes the NACHA file and stores it with its hash **before** sending.
3. **SFTP sender** uploads it and records the bank's acknowledgement. Transfers become `SUBMITTED`.
4. On settlement day (1–3 days), a settlement job posts the ledger entries. Transfers become `SETTLED`.

### 3) The system should apply returns that arrive later
1. **SFTP poller** picks up return files, stores them, skips any file it has seen (by hash).
2. **Return processor** matches each return to its Transfer by the original trace number.
3. Ledger posts the opposite-sign entry. Transfer becomes `RETURNED` with the return code.
4. If the balance goes negative, risk/collections opens a case.

### 4) Members should not spend money that might be taken back
`available = ledger_balance − holds − settled-but-not-released money in`. An **availability job** releases incoming money when a versioned policy says it's safe for that member's risk tier. Everything that spends money reads available balance, never ledger balance.

## Potential deep dives

### 1) How do we keep members from spending money that might be returned?
**Bad solution: available as soon as they ask.** Member pulls $500 from an account with $0, spends it, the R01 (insufficient funds) arrives two days later, and Chime eats the loss.

**Good solution: available at settlement.** Safer, but most returns (R01 no funds, R02 closed, R03 no account) arrive within 2 banking days, often right after settlement.

**Great solution: risk-based release with a cap.** Release at settlement + N days, where N comes from a versioned policy: new members or new external accounts wait past the 2-day return window; trusted members with direct deposit get it at settlement. Unauthorized returns can arrive up to **60 days** later, which you can't hold for, so cap "available but still returnable" money per member, limit pull velocity, and block new pulls while a return is open. Each Transfer records the policy version that released it.

### 2) How do we match and apply returns exactly once?
**Bad solution: match by amount and member.** Two $100 transfers from the same member; you reverse the wrong one.

**Good solution: match by trace number.** Each return carries the original trace number, so the match is exact. But a re-delivered file would apply returns twice.

**Great solution: trace number + dedupe at two levels.** Skip files whose hash was already processed, and keep a unique constraint on `(original_trace_number, return_code)`. Unmatched returns go to a suspense account and an ops queue. Store the raw return record.

### 3) What happens when a return arrives after the member spent the money?
**Bad solution: skip the return or wait for funds.** The ledger no longer matches the bank.

**Good solution: post it and let the balance go negative.** The ledger is right, but nothing stops the member from doing it again.

**Great solution: post it + negative-balance workflow.** Freeze outgoing money, notify the member, recover from the next deposit, and act on the return code: R02/R03 unlink the external account, R10 (unauthorized) goes to fraud. Feed it back into the availability policy.

### 4) How do we never send a file twice or miss a cutoff?
**Bad solution: rebuild and resend on any error.** New trace numbers on the same transfers means the bank processes them twice.

**Good solution: store the file before sending, resend the same bytes.** Never rebuild; check what the bank received first.

**Great solution: store-then-send + freeze early + alerts.** Freeze the batch ~20 minutes before cutoff, alert if there's no acknowledgement by 5 minutes before cutoff, and have a runbook for a backup channel. Late transfers roll to the next file with a new expected date.

## What is expected at each level?

### Mid-level
Transfers table with status, a batch job that writes the file, a job that reads returns and reverses the balance.

### Senior
Ledger vs available balance, holds for money out, trace-number matching with idempotency, store-then-send files, negative balances handled.

### Staff+
Risk-based availability as versioned policy with a cap for the 60-day tail, reconciliation against the bank's settlement report, testing with a fake bank that sends scripted return files, and clear ownership of return-rate monitoring and negative-balance recovery.
