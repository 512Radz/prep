# SpotMe overdraft with card authorization (Chime-style)

A Hello Interview–style walkthrough. A member taps their debit card. In a few hundred milliseconds we must decide: approve from their balance, approve into overdraft with SpotMe, approve part of it, or decline. Then, days later, the purchase clears for a different amount, or never clears, or clears with no authorization at all, and the ledger still has to be right.

The compute is easy. The interview is about four things: **deciding fast and correctly under concurrency**, **what we do when we don't know the outcome** (timeouts, stand-in), **holds versus final settlement**, and **changing SpotMe limits and rules safely without a deploy**.

> **Why this prompt suits this interviewer.** Noel Rappin's public writing on payments keeps coming back to the same ideas: the DB write and the external call are not atomic, so design for the gap; keep failed attempts and the full vendor responses; rules are versioned config, not constants; thin adapters at the edges and plain workflow objects in the middle; a few high-value tests with fake vendors and fault injection; and clear team ownership of state. Each of those has a home in this design, and [section 10](#10-where-noel-is-likely-to-probe) lists where he is likely to push.

---

## 0. The prompt, as likely given

**Design SpotMe: fee-free overdraft on debit card purchases.**

1. Eligible members can spend past a zero balance on **card purchases and ATM withdrawals**, up to a **personal SpotMe limit** (Chime's public pages describe limits starting around $20 and going up to $200, tied to qualifying direct deposits; check current terms).
2. We are the **issuer**. Card authorizations come to us from an **issuer processor** (Galileo- or Marqeta-style) that sits between the card network and us.
3. We must answer each authorization within the processor's time budget, or the processor answers for us (**stand-in**).
4. Purchases later **clear** (settle) through a daily file, often for a different amount.
5. The negative balance is **repaid automatically** from the member's next deposit. No fees, no interest.
6. Members see their available balance and SpotMe usage in the app, and get a notification for declines and SpotMe use.

**Assumptions to state**

- Authentication is at the edge; the processor talks to us over a signed, mutually-authenticated webhook ("just-in-time" / gateway auth).
- A **Ledger** service owns posted money movements (double-entry).
- **Direct deposit** history comes from the Deposits domain as events.
- A **Risk** service can score an authorization.
- Single currency (USD). Cross-border fees out of scope.

---

## 1. Requirements

### Functional (core)

1. **Authorize**: for each card auth request, return approve, partial approve, or decline with a reason code, and place a **hold** on approved funds.
2. **SpotMe decision**: if the balance is short, cover the difference up to the member's SpotMe limit, when the member and the merchant category are eligible.
3. **Lifecycle messages**: handle reversals, incremental auths, partial reversals, expirations, and **advice** messages (the processor telling us what it decided while we were unreachable).
4. **Settle**: ingest the daily clearing file, match each line to its hold, post final ledger entries, release or adjust the hold.
5. **Limits and rules**: compute each member's SpotMe limit from deposit history and risk, and change the rules (thresholds, eligible MCCs, stand-in policy) with **versioned config**, not a deploy.
6. **Repay**: the next deposit brings the balance back toward zero first.
7. **Audit**: for every decision, be able to say later **why**: inputs, limit version, rule version, raw processor message.

**Out of scope** (say it out loud): card issuance and PIN, disputes and chargebacks (mention the hook), credit cards, cross-border, the app UI, the limit-boost social feature, the tips flow.

### Non-functional

| Property | Target | Why |
|---|---|---|
| Latency | Our decision **< 100 ms p99** inside a processor budget of roughly 1–2 s | Miss the budget and the processor stands in with rules we don't control |
| Availability | **99.99%** for the auth path | A declined card at a grocery checkout is the worst member experience we have |
| Correctness | No double holds; no approval beyond balance + SpotMe limit (except stand-in and force-posts, which we track as a loss bucket) | Every over-approval is Chime's money |
| Consistency | Strong, per account, on the decision | Two auths racing on the same balance must not both spend the last $50 |
| Durability | No lost hold, no lost settlement | Lost holds mean double spending; lost settlements mean the ledger drifts |
| Auditability | Every request, response, retry and failure kept with raw payloads, for years | Reg E disputes, regulators, the partner bank |

### Scale (round numbers)

- ~10M active card members, ~3 card auths per member per day → **~30M auths/day**.
- Average ~350/s; **peak ~5K/s** (lunch, Friday evenings, Black Friday, payday morning).
- Lifecycle messages (reversals, incrementals, advices) add ~20%.
- Clearing: ~25M lines/day in a few files, mostly overnight.
- The hot state is tiny: one balance row and a few open holds per account. This is a **latency and correctness** problem, not a throughput problem.

---

## 2. Core entities

| Entity | Key fields | Owner |
|---|---|---|
| **Account** | `accountId`, `memberId`, `postedBalance`, `heldAmount`, `spotmeUsed`, `version` | Card platform (the hot projection); Ledger is the book of record |
| **SpotMeLimit** | `memberId`, `limitCents`, `eligible`, `limitVersion`, `policyVersion`, `computedAt`, `reasons[]` | SpotMe team |
| **Policy** | `policyVersion`, `effectiveFrom`, rules: eligible MCCs, min DD, stand-in limits, risk thresholds | SpotMe team (eligibility) and Card team (stand-in) |
| **Authorization** | `authId` (ours), `processorAuthId` (unique), `networkTxnId`, `accountId`, `requested`, `approved`, `fromBalance`, `fromSpotMe`, `decision`, `reasonCode`, `mcc`, `status`, `policyVersion`, `limitVersion`, `expiresAt` | Card platform |
| **Hold** | `authId`, `amount`, `status` (ACTIVE, RELEASED, CLEARED, EXPIRED) | Card platform |
| **AuthEvent** | `authId`, `type` (REQUEST, RESPONSE, INCREMENT, REVERSAL, ADVICE, EXPIRY, CLEARING), `rawPayload`, `receivedAt` (append-only) | Card platform |
| **ClearingRecord** | `fileId`, `lineNo`, `networkTxnId`, `amount`, `matchStatus` | Card platform (settlement) |
| **LedgerEntry** | double-entry lines: member cash, SpotMe receivable, settlement payable | Ledger team |

Two things to say out loud:

- **SpotMe is not a separate loan account.** It is permission for the member's balance to go negative. `spotmeUsed = max(0, -postedBalance + heldAmount)` is derived, not separately updated. That removes a whole class of "two numbers disagree" bugs.
- **AuthEvent is append-only and keeps the raw payload**, including failures and duplicates. That's the audit trail and the replay source.

---

## 3. API design

**Inbound from the processor** (adapter turns each into a plain domain object):

```http
POST /card/auth                (authorization request; must answer in budget)
  { processorAuthId, networkTxnId, cardToken, amount, currency, mcc,
    merchant, partialAllowed, entryMode, isIncremental, originalAuthId }
→ 200 { decision: APPROVE | PARTIAL | DECLINE, approvedAmount, reasonCode }

POST /card/reversal            (full or partial; may arrive before the auth)
POST /card/advice              (what the processor decided on our behalf, or a final status)
```

**Internal events** (published through an outbox, keyed by `accountId`):

```text
card.auth.decided     { authId, accountId, approved, fromBalance, fromSpotMe, reasonCode, policyVersion }
card.hold.released    { authId, amount, reason }
card.txn.settled      { authId, finalAmount, ledgerTxnId }
spotme.limit.changed  { memberId, limitCents, limitVersion, policyVersion }
```

**Member-facing** (read only, eventually consistent within a second or two):

```http
GET /members/{id}/spending-power
→ { available, spotmeLimit, spotmeUsed, pendingHolds[] }
```

**Ops** (versioned config, audited):

```http
POST /spotme/policies           (draft a new version)
POST /spotme/policies/{v}/rollout { percent, cohort }
```

---

## 4. High-level design, requirement by requirement

### 4.1 Authorize a purchase

```mermaid
flowchart LR
  POS[Merchant POS] --> ACQ[Acquirer] --> NET[Card network] --> PROC[Issuer processor]
  PROC -->|auth webhook| AD[Processor adapter]
  AD --> AS[Auth service]
  AS --> DEC[[decide: plain function]]
  AS --> DB[(Account + holds + auth log)]
  AS -.read.-> LIM[(SpotMe limit snapshot)]
  AS -.read.-> POL[(Policy config, versioned)]
  AS -.optional, budgeted.-> RISK[Risk score]
  AS --> OB[(Outbox)] --> K[(Kafka)]
  K --> LED[Ledger] & NOTIF[Notifications] & APP[Spending-power view]
```

1. The **processor adapter** verifies the signature, stores the raw request (`AuthEvent REQUEST`) and maps vendor fields to an `AuthRequest` object. Nothing vendor-specific gets past it.
2. The **auth service** loads the account row, open holds total, the member's **SpotMe limit snapshot** and the **active policy version** (all local reads: same DB or an in-process cache fed by events; **no synchronous call to the SpotMe service**).
3. `decide(request, account, limit, policy, riskScore?)` is a **pure function** returning a `Decision` with the split: `fromBalance`, `fromSpotMe`, `reasonCode`.
4. In **one DB transaction**: insert the `Authorization` (unique on `processorAuthId`), conditionally update the account (`WHERE version = ?` or a guarded `heldAmount` update), insert the outbox row.
5. Respond. Downstream (ledger memo post, notification, app view) happens from the outbox, after we've answered.

**The decision logic**

```text
spendable   = postedBalance - heldAmount
spotmeRoom  = (limit.eligible && policy.mccEligible(mcc)) ? limit.limitCents - spotmeUsed : 0
if amount <= spendable                    → APPROVE, all from balance
elif amount <= spendable + spotmeRoom     → APPROVE, split balance + SpotMe   (risk check here)
elif partialAllowed && spendable+spotmeRoom > 0 → PARTIAL for spendable + spotmeRoom
else                                      → DECLINE (insufficient funds)
```

### 4.2 Concurrency on one account

Two taps a second apart (or a merchant retry) must not both spend the last dollars. Options:

- **Conditional single-row update** (pick this): `UPDATE account SET held = held + :amt, version = version + 1 WHERE id = :id AND version = :v`. On conflict, reload and re-decide (rare, cheap).
- Per-account partitioning (Kafka/actor) gives serial order but adds a queue hop to a 100 ms path.
- `SELECT … FOR UPDATE` is fine too, as long as the lock is held only for local work.

**Rule: lock the decision, never the network call.** No call to Risk, SpotMe or anyone else inside the transaction. Risk is called **before** the transaction with its own small budget (say 30 ms); if it's late, policy decides the fallback.

### 4.3 Holds, lifecycle and settlement

- **Reversal**: release the hold (full or partial). If it arrives **before** its auth (it happens), store it as a tombstone keyed by `processorAuthId`; when the auth arrives it's immediately released.
- **Incremental auth** (hotels, car rental, tips at restaurants): a new decision on the delta, added to the same auth chain.
- **Expiry**: a job releases holds not cleared after N days (per MCC, from config: e.g. 7 days default, longer for hotels and car rental).
- **Clearing**: the daily file is ingested **idempotently** (`fileId` + `lineNo` unique). Each line is matched to an auth by network transaction id (fallbacks: processor id, then amount/merchant/date fuzzy match into a review queue). Matching posts the **final** ledger entries and converts the hold.
  - Clears for **more** than the hold (gas station, tips): post anyway; we're obliged to pay the network. The balance can go further negative; that overage beyond SpotMe is a tracked **loss bucket**, not a bug.
  - Clears for **less**: release the difference.
  - **Force post** (clears with no auth): post it, flag it, and count it.
  - Never clears: hold expires.

### 4.4 SpotMe limits

```mermaid
flowchart LR
  DD[Deposits domain<br/>direct deposit events] --> SM[SpotMe service]
  RK[Risk models] --> SM
  REPAY[Repayment history] --> SM
  POLC[(Policy versions)] --> SM
  SM -->|nightly + on event| LIMS[(SpotMeLimit table,<br/>versioned rows)]
  LIMS -->|spotme.limit.changed| CACHE[(Auth service local snapshot)]
```

- The SpotMe team computes eligibility and limit offline and on events (a qualifying deposit arrives, a member repays, risk changes). Each result is a new **versioned row** with the policy version and the reasons.
- The auth service keeps a **local snapshot** fed by `spotme.limit.changed`. If SpotMe is down, auth keeps working on the last snapshot. Staleness is a few seconds, and the direction that matters (limit **lowered** for risk) can also be pushed as a priority event.
- Changing the rules (min direct deposit, eligible MCCs, max limit, cohort rollout) is a **new policy version**, rolled out by percentage, recorded on every decision. Rollback is flipping the active version.

### 4.5 Repayment

- A deposit posts as a normal credit to the ledger. Because SpotMe usage is just a negative balance, **the credit repays it automatically**. There is no separate "collect" job to go wrong.
- The SpotMe service listens to `ledger.posted` to update repayment history, which feeds future limits.
- Edge case to mention: an **early direct deposit** that is later returned. The limit can drop, and the member may be negative beyond their new limit. We don't claw back; we stop new SpotMe use until it's covered.

### 4.6 Full picture

```mermaid
flowchart TB
  subgraph Network
    POS[POS / ATM] --> NET[Visa / Mastercard]
  end
  NET --> PROC[Issuer processor<br/>stand-in rules]
  PROC <-->|auth, reversal, advice| AD[Processor adapter]
  subgraph Card platform
    AD --> AS[Auth service]
    AS --> DB[(Accounts, holds,<br/>auth log, outbox)]
    AS -.-> SNAP[(SpotMe limit +<br/>policy snapshot)]
    EXP[Hold expiry job] --> DB
    CF[Clearing ingester] --> MATCH[Matcher] --> DB
    MATCH --> EXC[Exceptions queue]
  end
  PROC -->|daily clearing file| CF
  DB --> K[(Kafka)]
  K --> LED[Ledger]
  K --> NOTIF[Notifications]
  K --> SMS[SpotMe service]
  SMS --> SNAP
  RISK[Risk] -.-> AS
  K --> LAKE[(Audit lake: raw messages, WORM)]
```

---

## 5. Authorization sequence, including the timeout

```mermaid
sequenceDiagram
  autonumber
  participant N as Network
  participant P as Processor
  participant A as Adapter
  participant S as Auth service
  participant D as DB (account, holds, outbox)
  N->>P: auth $60, grocery (partial allowed)
  P->>A: POST /card/auth (processorAuthId)
  A->>D: store raw REQUEST event
  A->>S: AuthRequest
  S->>S: decide(): balance $45, SpotMe room $50 → approve $60 (45 + 15)
  S->>D: 1 tx: insert auth (unique id), hold $60, outbox
  S-->>A: APPROVE 60
  A->>D: store raw RESPONSE event
  A-->>P: 200 APPROVE
  P-->>N: approved
  Note over P,A: If our answer is late, the processor stands in and decides itself
  P->>A: POST /card/advice (stand-in DECLINE or APPROVE)
  A->>S: reconcile with our record
```

---

## 6. Authorization state machine

```mermaid
stateDiagram-v2
  [*] --> RECEIVED
  RECEIVED --> APPROVED: decided, hold placed
  RECEIVED --> DECLINED: decided, no hold
  RECEIVED --> STOOD_IN: processor answered for us (advice)
  APPROVED --> APPROVED: incremental auth / partial reversal
  APPROVED --> REVERSED: full reversal
  APPROVED --> EXPIRED: no clearing in N days
  APPROVED --> CLEARED: clearing matched
  STOOD_IN --> APPROVED: advice says approved → place hold
  STOOD_IN --> DECLINED: advice says declined → release ours
  DECLINED --> CLEARED: force post (no valid auth)
  EXPIRED --> CLEARED: late clearing
  CLEARED --> [*]
```

`EXPIRED → CLEARED` matters: merchants clear late, and we must post it even after we've given the money back to the available balance.

---

## 7. Deep dives

### 7.1 We don't know the outcome: timeouts and stand-in

This is the heart of it, and the most likely deep dive.

| Gap | What actually happened | What we do |
|---|---|---|
| We answered, but after the processor's timeout | Processor **stood in** using its own rules; our hold may or may not match what the member experienced | The processor's **advice** is the truth for the member. On advice: if it says declined and we hold, release; if it says approved and we have nothing (or declined), place the hold even if it takes the balance past the SpotMe limit, and tag it `STAND_IN_OVERDRAFT` |
| Processor timed out *to us* and retried | We may already have decided | Unique `processorAuthId`: return the **stored** decision, never re-decide (balance may have moved) |
| Our DB commit succeeded but the response was lost | Same as above from our side | Same: idempotent replay |
| Risk service slow | Unknown risk | Policy decides per amount band: e.g. approve from balance without risk; SpotMe portion above $X without risk → decline. That's config, versioned |
| Advice never arrives | Rare | Clearing file is the final backstop; daily reconciliation catches any auth with no matching outcome |

**Stand-in rules are config we own.** We send the processor a stand-in profile (e.g. "approve up to available balance as of the last balance file, no SpotMe"), and we version it the same way as SpotMe policy. Push the processor a balance file periodically so stand-in has something sane to use.

**The line to say:** a timeout is not a failure, it's an *unknown*. We never mark it failed and we never re-decide; we record it as pending and let the advice or the clearing file tell us the truth.

### 7.2 Exactly-once effects on a hot path

- Every inbound message is **at-least-once**. Every effect is **idempotent**:
  - auth: unique `processorAuthId`
  - reversal: unique `(processorAuthId, reversalSeq)`, tombstone if early
  - clearing: unique `(fileId, lineNo)`, and one clearing per network txn unless it's a documented multi-clear
  - ledger posting: idempotency key `authId:clearing` or `authId:hold`
- **Outbox**, not dual writes: the auth tx writes the outbox row; a relay publishes to Kafka. The ledger and notifications consume with dedupe on `eventId`.
- Duplicates are kept as **AuthEvents** (raw payload, `DUPLICATE` tag), not dropped silently. They're evidence.

### 7.3 Holds versus final settlement: three numbers

| Number | Meaning | Who owns it |
|---|---|---|
| Posted balance | Settled money (ledger) | Ledger team |
| Held amount | Approved, not yet cleared | Card platform |
| Available | posted − held (+ SpotMe room for card spend) | Derived; shown in app |

Rules that keep them sane:

- A hold is never "converted" by editing it. Clearing writes a **new** ledger posting and marks the hold `CLEARED`, in one transaction.
- Daily **three-way reconciliation**: our auth log vs the processor's file vs the network settlement funds that actually moved. Every break goes to an exceptions queue with an owner and an age.

### 7.4 Versioned config, not constants

Things that look like constants and must not be:

- SpotMe eligibility (min qualifying deposit, lookback window), max limit, limit tiers
- Eligible MCCs (no SpotMe on gambling, crypto, money transfer, cash-like)
- Hold expiry days per MCC
- Risk thresholds and the "risk is slow" fallback
- Stand-in profile

Each is an immutable **policy version** with `effectiveFrom`, an author, an approval, and a rollout percentage. **Every decision records the policy version and limit version used.** So "why was this declined?" is a lookup, not an investigation, and "what if we raise the floor to $25?" is a backtest over stored inputs.

### 7.5 Adapters at the edges, plain objects in the middle

- `ProcessorAdapter` (one per processor): signature checks, ISO/JSON mapping, reason-code mapping, raw payload storage. Swapping or dual-running processors is an adapter change.
- `AuthRequest`, `Decision`, `HoldChange`, `ClearingLine`: plain value objects.
- `Authorize`, `Reverse`, `ApplyAdvice`, `SettleLine`: small workflow objects, each with one `call`. Easy to read, easy to test, easy to give to one team.
- `decide()` is pure: no I/O, no clock (time passed in). It's the most valuable thing to test.

### 7.6 Testing: high-value over exhaustive

- **Fake processor** with fault injection: slow response (to trigger stand-in), duplicate auth, reversal before auth, advice contradicting us, clearing above the hold, force post, file delivered twice. Each is one scenario test.
- **Table tests on `decide()`**: balance × SpotMe room × MCC × partial flag × risk late. Cheap and complete.
- **Invariant checks** (property tests and a production job): ledger lines sum to zero; no account below −(SpotMe limit) except tagged stand-in/force-post; every hold ends cleared, reversed or expired.
- **Contract tests** on the adapter against recorded processor payloads.
- Don't bother unit-testing the outbox relay against mocks; test it once end-to-end.

### 7.7 Performance

- Keep the path to **one DB round trip for reads + one transaction**. Snapshot and policy are in memory.
- Account rows partitioned by `accountId` (Postgres with read replicas for the app view; or a sharded store). Primary only for the decision.
- Multi-AZ, synchronous replica; if the primary fails over, stand-in covers the gap and advices reconcile.

---

## 8. Tradeoffs to call out

| Choice | Picked | Alternative | Why |
|---|---|---|---|
| Decision consistency | Strong per account, conditional update | Eventually consistent balances | Over-approval is real money |
| SpotMe in the hot path | Local snapshot of limit | Synchronous call to SpotMe service | Latency and blast radius; a few seconds stale is acceptable |
| SpotMe modelling | Negative balance, derived usage | Separate loan account | One number, repayment is automatic |
| Risk check | Budgeted, before the tx, policy fallback | Inside the transaction | Never hold a lock across a network call |
| Stand-in | Our profile + advice reconciliation | Fail closed on any doubt | A decline at the register is worse than a small, tracked loss |
| Clearing above hold | Always post, track loss | Reject | We owe the network; rejecting is a dispute, not a fix |
| Config | Versioned, recorded on decisions | Env vars / constants | Audit, backtest, rollback |

---

## 9. Ownership: who owns which state

This is the "who observes per-member state" question in another form.

| State | Owner team | Others get it by |
|---|---|---|
| Posted balance, ledger entries | Ledger | `ledger.posted` events, read API |
| Holds, auth log, available-to-spend | Card platform (authorizations) | `card.*` events |
| SpotMe eligibility, limit, policy | SpotMe / Credit | `spotme.limit.changed`, snapshot |
| Stand-in profile, processor config | Card platform | Processor adapter |
| Risk scores | Risk | Budgeted call |
| Member-facing "spending power" view | App/Member experience, built from the events above | Read model |
| Reconciliation breaks | Card settlement ops, with alerts to the owning team | Exceptions queue |

Principle: **one writer per piece of state.** The card platform never writes the SpotMe limit; SpotMe never writes holds. Anyone else reads events and builds a view. When something is wrong for a member, the per-member timeline (auth events + ledger + limit versions) is assembled by a read model, owned by member support tooling, not by any write path.

---

## 10. Where Noel is likely to probe

Short answers to rehearse out loud.

**"The processor times out waiting for you. What happened to the member?"**
We don't know yet. The processor stood in. The advice tells us; until then our record is pending. If advice disagrees with us, advice wins for the hold, and we tag the difference. A timeout is an unknown, never a failure.

**"You wrote the hold and then the response failed to send. Now what?"**
The processor retries with the same `processorAuthId`. We return the stored decision. We never re-decide, because the balance may have moved.

**"How do you know your ledger matches reality?"**
Daily three-way reconciliation: auth log, processor clearing file, network settlement amount. Breaks go to a queue with an owner. Invariant jobs run continuously.

**"What do you keep when an auth fails?"**
Everything: the raw request, our response, the reason code, the policy and limit versions, retries and duplicates. Failed attempts are data, not noise.

**"Product wants SpotMe limits up to $250 for some members tomorrow."**
New policy version, cohort rollout at 5%, decisions record the version, dashboards by version, rollback by switching versions. No deploy, and we can backtest on stored decision inputs first.

**"Where does the processor-specific code live?"**
In one adapter. The middle speaks `AuthRequest` and `Decision`. A second processor is a second adapter.

**"How would you test this?"**
A fake processor with fault injection for the six or seven ways money goes wrong, table tests on the pure decision function, invariant checks. Not mocks of every class.

**"Two auths hit the same account at once."**
Conditional update on the account row; the loser reloads and re-decides. Lock only local work.

**"Which team gets paged when a member is overdrawn past their limit?"**
Depends on why: stand-in and force-posts are the card platform's loss bucket; a wrong limit is SpotMe's; a posting error is Ledger's. The tag on the auth tells you which.

**"An early direct deposit is returned after the member used SpotMe."**
Limit is recomputed down, new SpotMe use stops, we don't claw back the past approvals. That's a policy decision recorded as a version.

---

## 11. Common follow-ups

- **ATM withdrawals**: same path, separate MCC policy; network fees out of scope.
- **Disputes**: a dispute is a new workflow keyed by `authId`; provisional credit posts to the ledger. The auth log is the evidence.
- **Card frozen in app**: freeze flag checked in `decide()`; the flag is written by the card controls service and replicated like the limit.
- **Recurring merchant (subscriptions)**: same decision; maybe a policy that excludes SpotMe for some recurring MCCs.
- **Moving processors**: shadow-mode adapter, compare decisions, cut over by BIN range.

---

## 12. What's expected by level

- **Mid**: auth → decide → hold, a clearing job, idempotency key.
- **Senior**: concurrency per account, holds vs settlement, stand-in and advice, outbox, versioned limits.
- **Staff**: reconciliation as a product, ownership boundaries, loss buckets, policy rollout and backtesting, test strategy with fault injection, processor migration.

---

## 13. Pacing for a 60-minute round

| Minutes | Do |
|---|---|
| 0 to 5 | Clarify: issuer, processor, stand-in exists, SpotMe = negative balance up to a limit |
| 5 to 10 | Requirements, latency budget, scale (~5K/s peak, tiny hot state) |
| 10 to 15 | Entities and the three balance numbers |
| 15 to 30 | Draw: processor → adapter → auth service → DB + outbox; SpotMe snapshot; clearing path |
| 30 to 40 | Decision function, concurrency, policy versions |
| 40 to 50 | Timeouts, stand-in, advice, reconciliation |
| 50 to 60 | Whatever he picks: testing, ownership, rollout |

**If you only have 50 minutes for the design**: skip partial and incremental auths, mention them in one line, and spend the time on the timeout table in 7.1. That table is the answer to his favourite question.
