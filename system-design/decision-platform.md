# Decision platform

> **Understanding the problem.** Every money product keeps asking the same question: should we allow this? A card swipe, a transfer to a new recipient, a SpotMe limit increase, a new signup. A decision platform is one shared service that answers in milliseconds using rules and model scores over member data, and lets risk teams change those rules without a code deploy. Because these decisions decline real people and are reviewed by regulators, every decision must be explainable later.

## Functional requirements

**Core requirements**
1. Product services should be able to request a decision (approve, decline, review, or a number such as a limit) for an action, with reason codes.
2. Risk analysts should be able to create and change decision policies (rules + model scores) without a code deploy.
3. Analysts should be able to test a policy on past data and roll it out gradually.
4. Anyone should be able to see why a past decision was made.

**Below the line (out of scope)**
- Training the ML models (assume a model serving endpoint exists)
- The manual review tool UI
- Case management for investigations

## Non-functional requirements

**Core requirements**
1. Low latency: p99 under 50 ms for card authorization, under 200 ms for transfers.
2. Highly available (99.99%), with a defined fallback when it isn't.
3. Every decision is reproducible: same inputs and same policy version give the same answer.
4. A bad policy change must not hurt many members (safe rollout).
5. ~3K decisions/second at peak.

**Below the line**
- Multi-region active-active
- Real-time model retraining

## Core entities
- **Use case**: a kind of decision (card_auth, p2p_send, spotme_limit) with its latency budget and fallback.
- **Policy**: a versioned set of rules for a use case, which may call models.
- **Feature**: a named input value about a member or event (account age, sends in last hour).
- **Decision**: one answer, with inputs, feature values, policy and model versions, and reasons.
- **Label**: what actually happened later (fraud, chargeback, repaid), linked to a decision.

## API
```
POST /decisions
  { use_case: "p2p_send", member_id, context: { amount, recipient_id, device_id } }
  -> { decision_id, outcome: APPROVE | DECLINE | REVIEW, reasons: [...], policy_version }

GET  /decisions/{id}                      -> full decision record
POST /policies/{use_case}/versions        { rules }        -> version
POST /policies/{use_case}/versions/{v}/backtest            -> impact report
POST /policies/{use_case}/versions/{v}/rollout  { mode: shadow | ramp, percent }
```

## High-level design

The final design. Each requirement below walks through the part of it that serves that requirement.

```mermaid
flowchart TB
  P[Product services<br/>card auth, transfers, SpotMe] --> DS[Decision service<br/>stateless]
  DS --> PC[Policy cache in memory<br/>live + shadow + ramp]
  DS --> FS[(Online feature store)]
  DS --> MS[Model serving]
  DS --> DL[[Decision log]]
  EV[[Transaction + login events]] --> SPR[Stream processor<br/>velocity counters] --> FS
  UI[Policy editor] --> REG[(Policy registry<br/>versions + approvals)]
  REG -->|push on publish| PC
  DL --> WH[(Warehouse<br/>decisions + feature snapshots)]
  WH --> BT[Backtest job]
  REG --> BT
  WH --> GR[Guardrail monitor] -->|auto rollback| REG
```

### 1) Product services should be able to request a decision
1. Product calls `/decisions` with its own timeout.
2. **Decision service** (stateless) loads the live policy for the use case from memory.
3. Fetches features in parallel from the **online feature store** (key-value, single-digit ms), plus any model score.
4. Evaluates the rules, returns outcome and reasons, writes the decision to the **decision log** asynchronously.

Features are kept fresh by a stream processor that updates counters (sends per hour, new devices) from transaction and login events.

### 2) Analysts should be able to change policies without a deploy
Policies are **data**: a small rules language, stored with versions and a second approver. Publishing pushes the new version to every decision service instance. No arbitrary code in rules.

### 3) Analysts should be able to test and roll out safely
A new version is backtested on last month's logged decisions, then runs in **shadow** (computed, not used), then **ramps** 1% → 10% → 100%.

### 4) Anyone should see why a decision was made
The decision log stores the **feature values used**, policy version, model version and reasons. `GET /decisions/{id}` reads it; replay re-runs that policy version on that snapshot.

## Potential deep dives

### 1) How do we stay under 50 ms?
**Bad solution: query source databases at decision time.** Each call fans out to several services; p99 explodes.

**Good solution: precomputed features in a key-value store.** One parallel read for all features.

**Great solution: precomputed features + in-memory policies + strict budgets.** Each feature and model has its own timeout; a late feature uses its default and adds a reason flag. Logging is async so it never sits on the hot path.

### 2) What happens when the decision platform is down?
**Bad solution: fail closed everywhere.** Every card swipe declines; members are stranded.

**Good solution: fail open everywhere.** Members are fine, fraud walks in.

**Great solution: a fallback per use case, chosen by the business.** Card auth uses a simple cached rule set in the auth service; transfers allow small amounts and queue the rest; credit decisions wait. Every fallback decision is marked so you can measure it.

### 3) How do we make every decision explainable and reproducible?
**Bad solution: log only the outcome.** You can't say why.

**Good solution: log outcome + member id + policy version.** But features change over time, so recomputing today gives a different answer.

**Great solution: log the feature snapshot.** Store the exact values used, plus policy and model versions. Replay gives the same answer; models train on what production actually saw (no training/serving skew).

### 4) How do we stop a bad policy from hurting members?
**Bad solution: ship it to 100%.** One wrong threshold declines every swipe at 9 a.m.

**Good solution: backtest first.** Shows the approval-rate change before shipping, but history isn't today.

**Great solution: backtest → shadow → ramp with guardrails.** If the decline rate moves more than a set amount from the previous version, roll back automatically and page the team that owns the policy.

## What is expected at each level?

### Mid-level
A service that evaluates rules against member data and returns an answer. Stores decisions.

### Senior
Feature store for latency, policies as versioned data, async logging, fallbacks, shadow mode.

### Staff+
Reproducibility via feature snapshots, guardrail-driven rollback, per-use-case failure modes agreed with the business, approvals and audit for regulated decisions, and clear ownership between the platform team and the risk teams writing policies.
