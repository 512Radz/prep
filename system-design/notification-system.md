# Notification system for a neobank (Chime-style)

A Hello Interview–style walkthrough. Internal domain services (transfers, card, direct deposit, security, statements) ask one platform to reach a member by SMS, email or push, through interchangeable vendors, with templates anyone can edit, a status API, and a full audit trail.

The compute is easy. The interview is about four things: **never losing or double-sending a message**, **picking and failing over vendors**, **sending only to the right people and devices**, and **proving later what was sent**.

---

## 0. The prompt, as given

**Requirements**

1. Internal domain services can send a notification to an **active** Chime member.
2. A notification can go out on up to three methods: **SMS, email, push**.
3. Each method can have **one or more external providers**. Push can go through a third party (Braze) or straight to Apple (APNs) or Google (FCM).
4. Some vendors serve **several methods**. Twilio does all three.
5. **Templating** for technical and non-technical users.
6. Internal services can **get the status** of a notification.
7. Keep an **audit history** of communication.

**Assumptions**

- `userId` is available everywhere.
- Authentication is done at the edge.
- A **User Service** returns contact info for a `userId`.
- Each vendor has a **RESTful CRUD API** for communications (so we can create a message and also read it back).
- Each device has a **unique push token** given to the push vendor; tokens work the same on every mobile platform.

**Stretch questions** (answered in section 9)

1. Scheduled and recurring messages.
2. A domain service already integrated directly with a vendor: migrate with no downtime.
3. Push must not reach logged-out members. What about deactivated members?
4. Ordering, vendor outages, retries.
5. Whose responsibility is observing the overall state of notifications per member?

---

## 1. Requirements

### Functional (core)

1. **Send**: a domain service sends `{userId, template, variables, channels, priority}`; we accept it durably and return a `notificationId`.
2. **Resolve and render**: we look up the member's status, preferences and contact points, render the right template version per channel and locale.
3. **Route**: for each channel we pick a provider, fail over when one is unhealthy, and support vendors that cover several channels.
4. **Templates**: create, version, preview, approve and publish templates, from a UI (non-technical) or from code (technical).
5. **Status**: domain services can read the status of a notification and each channel delivery, or subscribe to status events.
6. **Audit**: an immutable history of every message, attempt and vendor response per member.

**Out of scope** (say it out loud): marketing segmentation and campaign builder, in-app inbox, two-way SMS conversations (we only honour STOP/HELP), physical mail, the member-facing preference center UI (we read preferences, we do not build the screen).

### Non-functional

| Property | Target | Why |
|---|---|---|
| Durability | An accepted notification is never lost | A missed fraud alert or Reg E notice is a real harm and a compliance gap |
| Duplicates | Effectively once per channel per device (at-least-once inside, deduped at every hop) | Two OTPs or two "payment received" texts erode trust and cost money (SMS is paid per segment) |
| Latency | Critical (OTP, fraud, card decline) handed to the vendor in **< 2 s p99**; normal in < 1 min; bulk can lag minutes | An OTP that arrives after 60 s is useless |
| Availability | Intake API **99.99%**; must keep accepting when vendors are down | Callers should not have to build their own retry for our outages |
| Scale | ~10M active members, bursty (see estimates) | Payday deposit waves |
| Security / privacy | No contact data in requests; PII encrypted at rest; masked in logs; least-privilege vendor credentials | Contact data is account-takeover fuel |
| Compliance | TCPA (SMS consent, STOP), CAN-SPAM (email unsubscribe), multi-year retention of what was sent | Regulators and disputes ask "did you tell the member?" |
| Observability | Per-vendor, per-channel, per-template delivery SLOs; per-member timeline for support | "I never got my code" is a daily support ticket |

### Back-of-envelope

Round interview numbers, not Chime data.

| Quantity | Estimate |
|---|---|
| Active members | ~10M |
| Notifications per member per day | ~5 (transactions, balance, card, security, marketing) |
| Notifications per day | ~50M, so **~600/s average** |
| Deliveries (× ~1.5 channels, × devices for push) | ~75M/day, **~900/s average** |
| Peak | Payday early deposit wave: millions of "your money is here" pushes within ~30 min. Design for **~10K deliveries/s** |
| Status events (sent, delivered, opened, bounced) | ~3 per delivery, so ~225M/day, **~30K/s peak** |
| Storage | ~1 KB per delivery with events, so ~75 GB/day, **~27 TB/year**; keep 90 days hot, the rest in cheap object storage |

**The real bottleneck is the vendors, not us.** SMS throughput is capped per sender number or short code, push providers throttle, email has IP reputation limits. Queues absorb bursts; per-vendor rate limiters drain them.

---

## 2. Core entities

| Entity | Key fields | Notes |
|---|---|---|
| **Notification** | `notificationId`, `callerService`, `idempotencyKey`, `userId`, `templateId`, `templateVersion`, `variables` (encrypted), `category`, `priority`, `requestedChannels`, `sendAt`, `expiresAt`, `status` | One logical message from one caller |
| **Delivery** | `deliveryId`, `notificationId`, `channel`, `destinationRef` (deviceId or contact hash), `provider`, `providerMessageId`, `status`, `attempts`, `lastError` | One per channel, and one per device for push |
| **DeliveryEvent** | `deliveryId`, `seq`, `status`, `provider`, `rawResponse` (encrypted), `at` | Append-only. This *is* the audit log |
| **Template** | `templateId`, `name`, `ownerTeam`, `category`, `variablesSchema` | The stable name callers use |
| **TemplateVersion** | `templateId`, `version`, `channel`, `locale`, `content`, `state` (DRAFT, IN_REVIEW, PUBLISHED, RETIRED), `approvedBy` | Immutable once published |
| **Provider** | `providerId`, `vendor`, `channel`, `weight`, `rateLimit`, `credentialsRef`, `enabled`, `configVersion` | One row per (vendor, channel). Twilio has three rows |
| **Device** | `deviceId`, `userId`, `pushToken`, `platform`, `sessionId`, `state` (ACTIVE, LOGGED_OUT, INVALID), `lastSeenAt` | Our own push token registry |
| **Preference** | `userId`, `channel`, `category`, `optedIn`, `source`, `updatedAt` | Consent record, kept with history |
| **Member contact** | phone, email, locale, time zone, status | **Not ours.** Read from User Service at send time |

`category` drives policy: `SECURITY` (OTP, login alert), `TRANSACTIONAL` (deposit, payment), `REGULATORY` (required notices), `MARKETING`. Priority comes from category by default.

---

## 3. API design

Internal only, behind the service mesh (mTLS, caller identity from the mesh). Callers send IDs, never phone numbers or emails.

```http
POST /v1/notifications
Idempotency-Key: transfers-svc:transfer-8812:completed
{
  "userId": "u_123",
  "templateId": "transfer_completed",
  "templateVersion": null,          // null = current published version
  "variables": { "amount": "120.00", "recipientFirstName": "Sam" },
  "channels": ["PUSH", "SMS"],      // optional; template default otherwise
  "category": "TRANSACTIONAL",
  "sendAt": null,                   // optional, see scheduling
  "expiresAt": "2026-12-17T20:00:00Z",
  "orderingKey": "transfer-8812"    // optional, see ordering
}
→ 202 Accepted
{ "notificationId": "ntf_9f2", "status": "ACCEPTED" }
```

A repeat with the same `Idempotency-Key` and same body returns the same `notificationId`. Same key with a different body returns `409`.

```http
GET /v1/notifications/{notificationId}
→ 200
{
  "notificationId": "ntf_9f2",
  "status": "PARTIALLY_DELIVERED",
  "deliveries": [
    { "channel": "PUSH", "device": "dev_ab", "status": "DELIVERED", "provider": "apns", "updatedAt": "..." },
    { "channel": "SMS", "status": "FAILED", "reason": "CARRIER_REJECTED", "provider": "twilio", "updatedAt": "..." }
  ]
}

GET /v1/members/{userId}/notifications?from=&to=&channel=&cursor=   // audit timeline (ops, support)
DELETE /v1/notifications/{notificationId}                            // cancel if not yet sent
```

Status push instead of polling: every state change goes to a `notification.status` topic. Callers that care subscribe and filter by their own `callerService`.

Templates:

```http
POST /v1/templates                                  // name, category, variablesSchema
POST /v1/templates/{id}/versions                    // draft content per channel and locale
POST /v1/templates/{id}/versions/{v}/preview        // render with sample variables
POST /v1/templates/{id}/versions/{v}/submit         // to review
POST /v1/templates/{id}/versions/{v}/publish        // moves the "published" pointer
```

Devices (called by the mobile backend, not by domain services):

```http
PUT    /v1/devices/{deviceId}   { userId, pushToken, platform, sessionId }
DELETE /v1/devices/{deviceId}   // logout
```

Vendor callbacks: `POST /v1/providers/{providerId}/events`, signature checked per vendor.

---

## 4. High-level design, requirement by requirement

### 4.1 Accept a send request, durably

```mermaid
flowchart LR
  DS[Domain service] -->|POST /notifications| API[Notification API]
  API -->|1 tx: notification + deliveries + outbox row| DB[(Notification store)]
  DB -->|outbox relay / CDC| K[[Kafka: notifications.requested<br/>key = userId]]
```

- The API checks the caller is allowed to use this template and category, validates `variables` against the template's schema, and checks the idempotency key.
- It writes the Notification, a placeholder row per requested channel and an **outbox** row in one transaction, then returns `202`. No vendor call happens on the request path.
- An outbox relay (or change data capture from the table) publishes to Kafka. If Kafka is down, rows wait in the outbox; nothing is lost and the API stays up.
- Partition by `userId` so one member's notifications are processed in order by one consumer.

**Store choice.** ~5K writes/s average and tens of thousands at peak, simple key access, plus a per-member timeline. A wide-column / key-value store (DynamoDB or Cassandra) fits: `notifications` by `notificationId`, `deliveries` by `notificationId`, and a `member_timeline` table keyed `(userId, createdAt)`. Idempotency is a conditional put on `callerService#idempotencyKey` with a TTL. Postgres sharded by `userId` with daily partitions also works; say which you pick and why.

### 4.2 Resolve, check, render

A **Dispatcher** consumes `notifications.requested`:

1. **Member check**: User Service says the member is ACTIVE (see section 9.3 for deactivated members). Not active, then mark `SUPPRESSED(MEMBER_INACTIVE)`.
2. **Preferences and consent**: drop channels the member opted out of for this category. `SECURITY` and `REGULATORY` ignore marketing opt-outs but still honour SMS STOP (TCPA).
3. **Contact points**: phone and email from User Service; active device tokens from our Device registry. No contact point, then `SUPPRESSED(NO_DESTINATION)` for that channel.
4. **Render** the published template version for each channel and the member's locale.
5. **Fan out**: one Delivery per channel (per device for push) onto per-channel, per-priority topics: `deliveries.push.critical`, `deliveries.sms.normal`, and so on.

Contact data is read **at send time** and not stored on the notification. It changes, and a stale phone number is a privacy breach. A short-TTL cache (a minute) invalidated by User Service change events keeps load down.

### 4.3 Route to a provider and send

```mermaid
flowchart LR
  Q[[deliveries.sms.*]] --> W[SMS workers]
  W --> R{Provider router}
  R -->|weight 80| TW[Twilio adapter]
  R -->|weight 20 / failover| VG[Vonage adapter]
  TW --> T((Twilio API))
  VG --> V((Vonage API))
```

- **Channel workers** pull deliveries, take a lease (`QUEUED → SENDING`, conditional update), call the router, call the adapter, store `providerMessageId` and the full vendor response, move to `SENT`.
- **Provider router** picks a provider from versioned config: weights, per-template pinning (e.g. OTP only via the provider with the best delivery rate), health from circuit breakers, and remaining rate-limit budget.
- **Adapters** hide vendors behind one interface per channel: `SmsSender.send(to, body, ref)`, `EmailSender.send(...)`, `PushSender.send(token, payload, ref)`. A **multi-channel vendor is one adapter class implementing several interfaces**, sharing credentials, HTTP client and webhook parser. Twilio is one adapter registered as three Provider rows. Push has `BrazeAdapter`, `ApnsAdapter`, `FcmAdapter`.
- We always pass our `deliveryId` to the vendor as the client reference (metadata, custom args, `externalId`). That makes callbacks matchable and lets us look a message up after a timeout.

### 4.4 Status

```mermaid
flowchart LR
  VEN((Vendors)) -->|webhooks| CB[Callback ingester]
  CB -->|verify signature, map providerMessageId to deliveryId| SE[[delivery.events]]
  POLL[Poller for vendors without webhooks] --> SE
  SE --> SU[Status updater]
  SU --> DB[(Notification store)]
  SU --> ST[[notification.status]]
  ST --> DS[Domain services]
```

- The ingester only verifies, maps and enqueues, then returns 200 fast. Vendors retry webhooks, so events are deduped on `(providerId, vendorEventId)`.
- The **status updater** applies a monotonic state machine (section 6). Webhooks arrive out of order ("delivered" before "sent"); a lower-rank state never overwrites a higher one.
- Notification status is derived from its deliveries: `DELIVERED` if every channel delivered, `PARTIALLY_DELIVERED`, `FAILED`, or `SUPPRESSED`.
- `GET /notifications/{id}` reads the store. Domain services that need to react subscribe to `notification.status`.

### 4.5 Templates

A **Template service** owns templates and versions; the Dispatcher calls a renderer that caches published versions.

- **Non-technical users** (product, marketing, compliance, support content) use an admin UI: a block editor with locked brand header and footer, a variable picker driven by the schema, live preview with sample data, test-send to themselves, and an approval step.
- **Technical users** keep templates as code in a Git repo (Mustache or Handlebars files plus a schema), reviewed by PR, rendered against fixtures in CI, and synced to the Template service by the pipeline.
- Both paths produce the **same artifact**: an immutable, versioned TemplateVersion. Publishing moves a pointer; rollback moves it back.
- Details in deep dive 7.5.

### 4.6 Audit

- Every state change is an append-only **DeliveryEvent** with the raw vendor response (encrypted). Failed attempts are kept, not overwritten.
- Events stream from Kafka into object storage (Parquet or Iceberg, partitioned by date) with WORM retention for the compliance period, queryable from the warehouse.
- Hot store keeps 90 days for the API and the support timeline.
- What we store about content: `templateId + version + encrypted variables`, which reproduces the exact message, plus a hash of the rendered body. Storing every rendered body is simpler for disputes but multiplies PII; pick per category (store full body for REGULATORY).

### Full picture

```mermaid
flowchart LR
  subgraph Callers
    DS1[Transfers]
    DS2[Card]
    DS3[Security / OTP]
    DS4[Direct deposit]
  end
  subgraph Platform[Notification platform]
    API[Notification API]
    DB[(Notification store<br/>+ outbox)]
    K1[[notifications.requested]]
    DIS[Dispatcher]
    TS[Template service]
    DEV[(Device registry)]
    PREF[(Preferences)]
    SCH[Scheduler]
    QP[[push queues]]
    QS[[sms queues]]
    QE[[email queues]]
    WP[Push workers]
    WS[SMS workers]
    WE[Email workers]
    RT{Provider router<br/>+ breakers + rate limits}
    CB[Callback ingester]
    SU[Status updater]
    AUD[(Audit lake, WORM)]
  end
  US[User Service]
  DS1 & DS2 & DS3 & DS4 --> API --> DB --> K1 --> DIS
  SCH --> K1
  DIS --> US
  DIS --> TS & DEV & PREF
  DIS --> QP & QS & QE
  QP --> WP --> RT
  QS --> WS --> RT
  QE --> WE --> RT
  RT --> BR((Braze)) & AP((APNs)) & FC((FCM)) & TW(("Twilio: SMS, email, push")) & SG(("SendGrid: email"))
  BR & AP & FC & TW & SG -.->|webhooks| CB --> SU --> DB
  SU --> AUD
  SU -.->|notification.status| DS1
```

---

## 5. Send lifecycle (sequence)

```mermaid
sequenceDiagram
  autonumber
  participant DS as Domain service
  participant API as Notification API
  participant DB as Store + outbox
  participant K as Kafka
  participant D as Dispatcher
  participant U as User Service
  participant W as SMS worker
  participant V as Twilio
  participant CB as Callback ingester
  DS->>API: POST /notifications (Idempotency-Key)
  API->>DB: insert notification + outbox (1 tx)
  API-->>DS: 202 notificationId
  DB->>K: relay outbox to notifications.requested
  K->>D: consume (partition = userId)
  D->>U: status + phone + locale
  D->>D: preferences, render template v7
  D->>K: deliveries.sms.normal (deliveryId)
  K->>W: consume
  W->>DB: QUEUED to SENDING (conditional, lease)
  W->>V: create message (ref = deliveryId)
  V-->>W: 201 providerMessageId
  W->>DB: SENT + raw response event
  V->>CB: webhook delivered
  CB->>DB: DELIVERED (monotonic)
  CB->>K: notification.status
```

---

## 6. Delivery state machine

```mermaid
stateDiagram-v2
  [*] --> PENDING
  PENDING --> SUPPRESSED: inactive member / opted out / no destination
  PENDING --> QUEUED: rendered, routed to channel queue
  QUEUED --> SENDING: worker takes lease
  SENDING --> SENT: vendor accepted (2xx)
  SENDING --> UNKNOWN: timeout / connection reset
  UNKNOWN --> SENT: lookup by ref finds it
  UNKNOWN --> QUEUED: lookup says not found, retry
  SENDING --> RETRY_WAIT: 429 / 5xx
  RETRY_WAIT --> QUEUED: backoff elapsed
  SENDING --> FAILED: permanent error (invalid number, bad token)
  SENT --> DELIVERED: delivery receipt
  SENT --> FAILED: bounce / undeliverable
  RETRY_WAIT --> EXPIRED: past expiresAt
  QUEUED --> EXPIRED: past expiresAt
  QUEUED --> CANCELLED: caller cancelled
  DELIVERED --> [*]
```

Rank for out-of-order webhooks: `PENDING < QUEUED < SENDING < UNKNOWN < SENT < DELIVERED`, with terminal states (`FAILED`, `EXPIRED`, `SUPPRESSED`, `CANCELLED`) final. Opens and clicks are engagement events in the audit log, not states.

**`UNKNOWN` is the important one.** A timeout means we do not know whether the vendor sent it. We do not mark it failed and we do not blindly resend. We read it back from the vendor's CRUD API by our reference, then decide.

---

## 7. Deep dives

### 7.1 No lost messages, no duplicates

Every hop is at-least-once; every hop dedupes.

| Hop | Risk | Defence |
|---|---|---|
| Caller to API | Caller retries after a timeout | `Idempotency-Key` (conditional insert), same response on replay |
| API to Kafka | Crash between DB write and publish | Transactional outbox / CDC |
| Kafka to Dispatcher | Redelivery after rebalance | Deliveries are created with deterministic ids `hash(notificationId, channel, deviceId)`, insert-if-absent |
| Worker to vendor | Worker dies after the vendor accepted | Lease + state check before send; on restart, a delivery in `SENDING` past its lease goes to `UNKNOWN` and is looked up, not resent |
| Vendor call times out | Did it send? | Vendor idempotency key where offered; otherwise `GET` by our client reference before any retry |
| Webhooks | Vendor resends | Dedupe on `(providerId, vendorEventId)`; monotonic states |

Say it plainly: **exactly-once to the member is not possible over SMS or push**; we get effectively-once by deduping on our side and reconciling unknowns. Never hold a lock or a DB transaction open across the vendor HTTP call: take the lease, release the transaction, call, then record the result.

### 7.2 Provider routing and failover

- Config per `(channel, category)`: ordered providers with weights, e.g. SMS OTP: Twilio 100, Vonage on failover; SMS normal: Twilio 70 / Vonage 30. **Versioned config in a table, not constants in code**, so ops can shift traffic without a deploy and every change is audited.
- **Circuit breaker per (vendor, channel)**: open on error rate, p99 latency, or a drop in delivery-receipt rate (a vendor that returns 200 but never delivers is the nasty case). Half-open probes before closing.
- **Rate limiter per vendor account** (token bucket in Redis), set below the vendor's documented throughput. Critical traffic has a reserved share.
- Failover has limits: SMS sender identity differs per vendor (different short code or number), so members may see a different sender. Email needs warmed IPs and authenticated domains (SPF, DKIM) on both vendors. Push failover between Braze and direct APNs/FCM works because **we own the token registry** and the token is the same.
- **Why own push tokens instead of letting Braze own them:** vendor independence, logout control (9.3), and one place for token hygiene.

### 7.3 Priority and bursts

- Separate topics and worker pools per priority. An OTP never waits behind 5M payday pushes.
- Payday wave: Direct deposit publishes millions of "money arrived" requests in minutes. Kafka absorbs; push workers autoscale on lag; APNs/FCM handle the volume; SMS for the same event is rate-limited and may take longer, which is fine for TRANSACTIONAL.
- `expiresAt` on everything time-sensitive. An OTP or "your card was declined at a store" that is 10 minutes stale is dropped, not sent.
- Per-member frequency caps for MARKETING only.

### 7.4 Push specifics

- Delivery per device. A member with a phone and a tablet gets two deliveries.
- APNs `410 Unregistered` / FCM `UNREGISTERED` mark the device `INVALID`. Never retry those.
- Use collapse keys (`apns-collapse-id`, FCM `collapse_key`) so "balance updated" replaces the previous one instead of stacking.
- No sensitive data in the push body. Lock screens are public. "You received a payment" is fine; amounts and names are a product and privacy decision.

### 7.5 Templating in depth

- **Logic-less templates** (Mustache or Handlebars) so a template cannot run code. Variables are escaped for HTML email.
- **Variables schema** (JSON Schema) per template. The API rejects requests with missing or wrongly typed variables; the editor only offers schema variables.
- **Per-channel content**: email subject + HTML + plain text; SMS body (estimate segments: 160 GSM-7 characters or 70 with any emoji / UCS-2, and each segment costs money); push title + body + deep link.
- **Locales**: en and es at minimum, fallback to en.
- **Publish checks**: renders with sample data, SMS segment count under a limit, required footers present (email unsubscribe for MARKETING, "Reply STOP to opt out" for SMS marketing), links on allowed domains.
- **Approval**: MARKETING and REGULATORY need a compliance approver; SECURITY needs the security team. Recorded on the version.
- **Callers can pin a version** (deterministic, good for tests) or use latest published (lets content teams fix a typo without a deploy).
- **We render, not the vendor.** Vendor-hosted templates (Braze, SendGrid dynamic templates) are nice for marketers but lock you in and split the audit. Rendering ourselves keeps vendors swappable and the audit complete.

### 7.6 Security and privacy

- Callers pass `userId`, never contact data. Rendered content and variables are encrypted at rest; logs mask phone and email.
- Vendor credentials in a secrets manager, scoped per channel, rotated. Webhook signatures verified (Twilio signs requests, SendGrid signs events).
- **Contact change attack**: when a phone number or email changes, send a security notice to the **old** contact too. Account takeover often starts with a contact change.
- Per-caller allowlists: the marketing service cannot send SECURITY templates.

### 7.7 Observability

- SLOs: accept latency, time to vendor handoff by priority, delivery rate per vendor per channel, webhook lag, queue lag per topic.
- Alerts on delivery-receipt rate drops per vendor (silent failures), DLQ growth, `UNKNOWN` backlog.
- Reconciliation job: deliveries in `SENT` with no receipt after N hours get a vendor `GET`.
- Support tool: member timeline by `userId`.

---

## 8. Tradeoffs to call out

| Decision | Chosen | Alternative | Why |
|---|---|---|---|
| Sync vs async send | Async (202 + status) | Sync call to vendor | Vendor latency and outages stay off callers' paths |
| Who renders | We render | Vendor templates | Vendor independence, single audit |
| Contact data | Fetched at send time | Caller passes it / we copy it | Freshness, less PII spread |
| Push tokens | Our registry | Vendor (Braze) owns them | Failover, logout control |
| Store | Key-value / wide-column | Sharded Postgres | Write volume and simple access; Postgres fine if you can shard |
| Queue | Kafka, partition by userId | SQS per channel | Ordering per member, replay, many consumers. SQS is simpler and fine without ordering |
| Delivery guarantee | At-least-once + dedupe + reconcile | "Exactly once" | Honest about what SMS and push allow |
| Retries | Retry topics with backoff | Retry in place | Do not block a partition on one slow member |

---

## 9. Stretch questions

### 9.1 Scheduled and recurring messages

**Model**

- One-off: `sendAt` on the request.
- Recurring: a `Schedule { scheduleId, userId, templateId, variables, rule (RRULE or cron), timezone, startAt, endAt, nextFireAt, state }`. Examples: weekly spending summary, bill due reminder, savings goal nudge.

**Design**

```mermaid
flowchart LR
  API[Schedule API] --> SDB[(Schedules<br/>index on nextFireAt bucket)]
  SDB --> SW[Scheduler workers<br/>own a shard of buckets]
  SW -->|create notification<br/>key = scheduleId + fireTime| K[[notifications.requested]]
  SW -->|compute next occurrence| SDB
```

- Store schedules indexed by a **time bucket** (e.g. minute) plus a shard id. Workers each own shards, scan the current bucket, and use a lease per schedule so two workers never fire the same occurrence.
- On fire, create a normal notification with **idempotency key `scheduleId:fireTime`**. A double fire becomes a no-op. Then compute and store `nextFireAt`.
- **Evaluate at fire time, not schedule time**: member still active, still opted in, template still published, variables still true (fetch fresh values, e.g. current balance, through a callback or a data provider rather than freezing them).
- Time zones: store the rule in the member's zone and compute in UTC per occurrence. DST makes 2:30 AM not exist or happen twice; pick a rule (skip or shift) and test it.
- **Thundering herd at 9:00 AM**: add jitter across a window, and give recurring sends low priority.
- **Quiet hours** for non-critical messages in the member's local time (also a TCPA expectation for marketing SMS).
- Missed fires after an outage: per-template policy, "send late" vs "skip if older than X" via `expiresAt`.
- Alternatives worth naming: a durable workflow engine (Temporal timers), or a managed scheduler (EventBridge Scheduler). SQS delay alone caps at 15 minutes, so it does not work for days-ahead sends.

### 9.2 Migrating a service that calls a vendor directly, with no downtime

Strangler pattern, one notification type at a time, reversible at every step.

```mermaid
flowchart TB
  A[1. Onboard same vendor account<br/>in platform, port templates] --> B[2. Shadow: platform renders<br/>but does not send, compare]
  B --> C[3. Flag in domain service<br/>per type, 1% to 100%]
  C --> D[4. Move webhooks and history]
  D --> E[5. Remove old path,<br/>revoke service's vendor keys]
```

1. **Same vendor, same sender.** Configure the platform with the vendor and sender the service already uses (same Twilio number or short code, same email domain), so members and carriers see no change.
2. **Port templates** and prove identical output: render each of the service's real messages both ways and diff.
3. **Shadow mode.** The service keeps sending directly and also calls the platform with `dryRun=true`. The platform does everything except the vendor call. Compare recipients, channel choice, content, suppression decisions. Never let both paths send, or members get duplicates.
4. **Feature flag in the domain service**, per notification type, ramped by percentage of members. The flag is evaluated **once per business event** and stored, so a retry of the same event takes the same path. Idempotency keys are derived from the business event, so even a flip mid-flight cannot double send.
5. **Webhooks.** Point the vendor's status callback at our ingester. For message ids we did not send (still from the old path), forward the event to the service's old handler until the old path is drained.
6. **History.** Backfill the service's past sends from the vendor's REST API (it has read endpoints) into the audit store, so the member timeline has no gap.
7. **Ramp and watch**: delivery rate, latency, cost per type. Rollback is flipping the flag.
8. **Decommission**: delete the old client code, rotate the vendor credentials so only the platform holds them.

### 9.3 Logged-out and deactivated members

**Logged out (push)**

- We own the **Device registry**: `deviceId, userId, pushToken, sessionId, state`.
- On logout, the app calls `DELETE /devices/{id}` (best effort, the phone may be offline), and the **auth service emits `SessionEnded`** which we consume and set the device to `LOGGED_OUT`. The server-side event is the source of truth; the app call is a speed-up.
- Session expiry, "log out everywhere", password reset and device removal from settings all emit the same event.
- The Dispatcher only targets `ACTIVE` devices, and the push worker **re-checks device state right before sending** (late binding), because logout can happen while the message sits in a queue.
- A new login on the same phone re-registers the token under the new user. A token is unique, so registering it to user B deactivates it for user A. Shared or resold phones never get the previous member's alerts.
- Defence in depth on the device: send a data payload the app checks against its local session before showing (iOS notification service extension, Android messaging service). If no session, show nothing or a generic "Sign in to see your notification".
- Invalid-token responses from APNs or FCM mark `INVALID`.

**Deactivated members**

- The prompt says active members only, so the default is **suppress**, recorded as `SUPPRESSED(MEMBER_INACTIVE)` in the audit log, not silently dropped.
- Consume member lifecycle events (`MemberDeactivated`, `AccountClosed`, `FraudLocked`) from User Service and keep a local status cache, and still check at send time.
- Push is always suppressed (they cannot use the app) and devices are deactivated.
- **Exception: legally required notices** (account closure confirmation, final statement, adverse action, some fraud or dispute outcomes) must still reach a closed account by email or mail. Model it as category `REGULATORY` with an explicit allowlist of templates that may bypass the active check, approved by compliance.
- Distinguish **locked** (e.g. fraud hold) from **closed**: a locked member may still need security and fraud messages.

### 9.4 Ordering, vendor outages, retries

**Ordering: only where it matters, only per key.**

- Global order is impossible and unnecessary. Carriers do not guarantee SMS order anyway.
- Per-member order in dispatch comes from Kafka partitioning by `userId`.
- Where a sequence matters ("transfer started" then "transfer completed"), the caller passes an `orderingKey` (e.g. `transferId`) and a sequence. Workers allow **one in-flight delivery per ordering key**; the next waits until the previous is terminal or a timeout passes.
- Often the better fix is **supersede, not order**: a newer OTP cancels the older one still queued; "completed" makes "started" pointless, so drop it if unsent. Collapse keys do this on the device for push.

**Retries**

- Classify errors: **retryable** (timeouts, 5xx, 429, connection errors) vs **permanent** (invalid number, unsubscribed, invalid token, 4xx validation). Never retry permanent ones.
- Exponential backoff with jitter through **retry topics** (`sms.retry.10s`, `.1m`, `.10m`) so a failing delivery does not block its partition. Max attempts, then **DLQ** with alerting and a replay tool.
- Respect `Retry-After` from the vendor.
- **Timeouts are unknown outcomes**: look the message up by our reference before retrying (section 6).
- Every attempt is its own DeliveryEvent with the full vendor response.

**Vendor outage**

1. Circuit breaker on `(vendor, channel)` opens.
2. Router shifts traffic to the next provider for that channel (Twilio SMS down, so Vonage SMS; Braze down, so direct APNs/FCM).
3. If every provider for a channel is down: **critical** messages fall back to another channel per template policy (OTP by email, or tell the caller to show in-app); **normal** messages wait in the queue until `expiresAt`.
4. Multi-channel vendor outage (all of Twilio down) is why we keep a second vendor per channel, not one vendor for everything.
5. Recovery: drain the backlog by priority, under rate limits, dropping expired messages, so we do not blast members with stale alerts or trip the vendor's throttle.

### 9.5 Who owns observing the overall state of notifications per member?

Split it by question:

| Question | Owner | How |
|---|---|---|
| What happened to each message to this member? Which channels work for them? | **Notification platform** | It is the system of record for delivery: member timeline API and support tool, per-member reachability (e.g. all push tokens invalid, email hard-bouncing, SMS carrier-rejected) |
| Is the platform healthy for everyone? | **Notification platform on-call** | Aggregate SLOs per vendor, channel, template |
| Did the member get what they needed for the business flow (did they see the OTP, act on the fraud alert)? | **Domain service** | Subscribes to `notification.status` and decides next steps (resend, another channel, show in-app, call the member) |
| Is the member's contact data correct? | **User / member service** | The platform emits `member.contact_unreachable` (hard bounce, invalid number) and the member team prompts the member to update it |

**The answer to give:** the platform owns the *delivery* state per member and makes it observable (timeline, reachability, events). It does not own the *business* meaning; each domain service owns whether its own flow succeeded. The platform should not guess whether a failed "transfer completed" text needs a retry by phone call.

---

## 10. Common follow-ups

1. **Why not let each service call Twilio directly?** Duplicated vendor code, no central consent or opt-out, no single audit, vendor lock-in, no failover.
2. **How do you handle SMS STOP?** Vendor inbound webhook, record opt-out in Preferences with source and time, confirm with the required reply, suppress future non-exempt SMS.
3. **Member changes phone mid-flight?** We fetch contact at send time; plus notify the old number about the change.
4. **What if User Service is down?** Dispatcher retries with backoff; a short cache covers brief blips; critical messages could carry a cached contact with a strict TTL. Never send to a contact you could not verify is current for SECURITY messages.
5. **Multi-region?** Intake API active-active; Kafka per region with mirroring; deliveries processed in the member's home region to keep per-member order; vendors are global.
6. **Cost control?** SMS segment estimation at publish time, push preferred over SMS where the member has the app, per-template budgets.
7. **Testing?** Fake vendor adapters in non-prod that record calls and emit webhooks; contract tests per adapter; a seed list of internal test members in prod for canaries.
8. **In-app inbox later?** It is a fourth channel: a worker writing to an inbox store instead of calling a vendor. The design does not change.

---

## 11. What's expected by level

- **Mid-level**: async API with a queue, channel workers, vendor adapters, templates in a table, status in a DB.
- **Senior**: idempotency at every hop, outbox, provider router with breakers and failover, priority lanes, monotonic status from out-of-order webhooks, retry topics and DLQ, versioned templates with approval.
- **Staff**: timeout-as-unknown with reconciliation against vendor read APIs, consent and compliance categories, owning the push token registry for logout and failover, zero-downtime migration plan, ownership boundaries between platform and domain services, cost and vendor-reputation tradeoffs.

---

## 12. Pacing for a 60-minute round

Finish a simple, complete design by minute 50, keep 10 for a deep dive.

| Minutes | What |
|---|---|
| 0 to 5 | Requirements, out of scope, categories (SECURITY, TRANSACTIONAL, REGULATORY, MARKETING) |
| 5 to 8 | Quick estimates; say "vendors are the bottleneck" |
| 8 to 12 | Entities and the `POST /notifications` + `GET` APIs |
| 12 to 30 | Draw: API, store + outbox, Kafka, Dispatcher, channel queues, workers, router, adapters, callback ingester, status |
| 30 to 40 | Templates (UI and code, same versioned artifact) and audit |
| 40 to 50 | Duplicates and timeouts, failover |
| 50 to 60 | Whichever stretch question they pick |

**Chime-flavoured points to say out loud** (themes this interviewer has written about publicly): keep **failed attempts** and **full vendor responses**; a DB write and an external call are **not atomic**, so design for the gap; **adapters** around each vendor; routing as **versioned config**, not constants; small plain objects for each step so each is easy to test.
