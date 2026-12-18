# Decision platform

> **One-line answer.** A shared service that answers "should we allow this?" for every product (transfers, card auth, SpotMe limits, signup) in milliseconds. It runs **versioned policies** (rules + ML scores) over **features** and logs every decision with its inputs, so any decision can be explained, replayed and safely changed.

## 1. Requirements

**Functional**
1. Products call `decide(use_case, entity, context)` and get `APPROVE / DECLINE / REVIEW` (or a number, like a limit) plus reason codes.
2. Policies combine rules ("amount > $2,000 and account age < 7 days → review") and model scores.
3. Risk and credit teams author and ship policies **without a code deploy**: draft, test on history, shadow, ramp.
4. Every decision stored with inputs, feature values, policy version, model version and reasons.
5. Manual review queue for `REVIEW` outcomes; labels flow back to training.

**Non-functional**
- Latency: p99 < 50 ms for card auth, < 200 ms for transfers.
- Availability 99.99%, with a defined fallback per use case when it is down.
- Deterministic and auditable (regulators, adverse action notices for credit).
- Safe change: a bad policy must not decline every member.

**Scale:** 3K decisions/s peak (card auth dominates). Decision log ~250M rows/day.

## 2. Core entities
| Entity | Key fields |
|---|---|
| `UseCase` | name (card_auth, p2p_send, spotme_limit), SLA, fallback, owner team |
| `Policy` | use_case, version, rules DSL, models referenced, status (draft / shadow / live), ramp % |
| `Feature` | name, entity, source, freshness SLA, default value |
| `Model` | id, version, feature list, threshold config |
| `Decision` | id, use_case, entity, outcome, reasons, policy_version, model_versions, **feature snapshot**, latency |
| `Label` | decision_id, outcome (fraud / chargeback / repaid), source |

## 3. API
```
POST /decide
  {use_case: "p2p_send", entity: {member_id}, context: {amount, recipient, device}}
  -> {decision_id, outcome: APPROVE|DECLINE|REVIEW, reasons: ["R_NEW_RECIPIENT"],
      policy_version: "p2p_send@42", fallback_used: false}
POST /outcomes   {decision_id, label}            (async feedback)
Admin: POST /policies/{use_case}/versions, /simulate, /promote {mode, ramp_pct}
```

## 4. High-level design
```mermaid
flowchart TB
  P[Product services<br/>card auth, transfers, SpotMe] --> DS[Decision service<br/>stateless]
  DS --> PC[Policy cache<br/>compiled rules, version pinned]
  DS --> FS[(Online feature store<br/>Redis / DynamoDB)]
  DS --> MS[Model serving<br/>low-latency scorer]
  DS --> LOG[[Decision log stream]]
  LOG --> DW[(Warehouse<br/>decisions + features)]
  EV[[Events: txns, logins, devices]] --> SP[Stream processor<br/>velocity counters] --> FS
  DW --> OFF[Offline features + training]
  OFF --> MS
  UI[Policy studio] --> REG[(Policy registry<br/>versions, approvals)]
  REG --> PC
  DW --> SIM[Backtest / simulation]
  UI --> SIM
  DS --> RQ[Review queue] --> LBL[Labels] --> DW
```

**Request path:**
1. Product calls `/decide` with a timeout and a fallback of its own.
2. Decision service loads the live policy (in-memory, pushed on change) for that use case.
3. Fetches features in parallel from the online store (velocity counts, account age, device risk) and computes request features from `context`.
4. Calls model serving if the policy needs a score (budget 10–20 ms).
5. Evaluates rules in order, returns outcome + reason codes.
6. Writes the decision (with the feature snapshot) to the log stream asynchronously. If the stream is down, buffer locally; never block the decision on logging for card auth, but do for credit (where an unlogged decision is not allowed).

## 5. Policy lifecycle
```mermaid
stateDiagram-v2
  [*] --> DRAFT
  DRAFT --> BACKTESTED: simulate on 30 days of logs
  BACKTESTED --> SHADOW: runs live, result ignored
  SHADOW --> RAMPING: 1% → 10% → 50%
  RAMPING --> LIVE
  RAMPING --> ROLLED_BACK: guardrail breach
  LIVE --> RETIRED
```

## 6. Deep dives

**Explain and replay any decision.** Store the exact feature values used, not just ids, plus policy and model versions. Replay = run that version on that snapshot and get the same answer. This is what audit, disputes and adverse-action notices need.

**Training/serving skew.** Same feature definitions for online and offline (one feature registry). Train on the logged feature snapshots, not on recomputed warehouse values, so the model sees what production saw.

**Safe rollout.** Backtest shows the approval-rate change before shipping. Shadow mode compares live. Ramp with guardrails: if decline rate moves more than X% from baseline, auto-rollback to the previous version. Policies need a second approver (four-eyes).

**Fallbacks per use case.** Card auth: if decision service times out, use a cached simple rule set in the auth service (stand-in limits). Transfers: fail closed above a small amount, queue the rest. Every fallback is recorded as `fallback_used=true` so you can measure it.

**Velocity features.** Stream processor keeps counters (sends in the last 1h / 24h per member, per device, per recipient) in the online store with TTLs. Freshness SLA per feature; stale feature → default value + reason flag.

**Rules engine choice.** A small DSL compiled to an expression tree, or JSON rules with a safe evaluator. No arbitrary code in policies. Rules are data, so they are versioned, diffed and tested like code.

## 7. Tradeoffs
- **Central platform vs embedded rules in each service:** central for consistency and audit; the cost is a network hop, so cache policies in-process and keep the service stateless.
- **Rules vs ML:** both. Rules for hard limits, regulation and fast reaction to new fraud; ML for ranking risk. Rules can override a model, never the other way.
- **Sync logging vs async:** async for latency, but with local buffering and a reconciliation count (decisions served vs logged).

## 8. Where the interviewer will probe
- "A new policy declines 30% of card swipes at 9 a.m." (guardrail auto-rollback, alert, who owns it: the risk team that shipped it)
- "Feature store is slow." (per-feature timeout, defaults, degrade to a simpler policy)
- "Regulator asks why member X was declined in March." (decision log + replay)
- "How do you test a policy?" (unit tests for rules with fixtures, backtest, shadow)
- "Who can change a credit policy?" (role-based, two approvers, change log)
