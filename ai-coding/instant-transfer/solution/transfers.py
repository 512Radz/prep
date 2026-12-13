"""Reference solution for neobank/transfers.py. SPOILERS: finish the exercise before reading."""
from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import logging
import random
import threading
import uuid
from dataclasses import dataclass
from enum import Enum
from urllib.parse import quote

from neobank.cards import CardVault, LinkedCard
from neobank.clock import Clock
from neobank.ledger import InsufficientFunds, Ledger
from neobank.railpay_fake import HttpResponse, TransportTimeout

log = logging.getLogger(__name__)

MIN_AMOUNT = 100              # $1.00
MAX_AMOUNT = 250_000          # $2,500.00 per transfer
DAILY_LIMIT = 500_000         # $5,000.00 per user, rolling 24h
DAY_SECONDS = 24 * 3600
FEE_BPS, FEE_MIN, FEE_MAX = 150, 25, 1_500
MAX_ATTEMPTS = 3
BACKOFF_BASE = 0.2            # seconds; 0.2, 0.4 (+ jitter)
REQUEST_TIMEOUT = 2.0         # seconds per attempt
MAX_RETRY_AFTER = 10.0        # don't let the provider park a user request for minutes
WEBHOOK_TOLERANCE = 300       # seconds


class TransferStatus(str, Enum):
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class Transfer:
    id: str
    user_id: str
    account_id: str
    card_id: str
    amount_cents: int
    fee_cents: int
    status: TransferStatus
    client_request_id: str
    created_at: float
    provider_payout_id: str | None = None
    failure_reason: str | None = None
    hold_id: str | None = None          # added: internal
    needs_review: bool = False           # added: ambiguous outcome, reconcile before touching money


class TransferError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


class _Outcome(Enum):
    DONE = "done"            # transfer reached a terminal state or a known pending payout
    AMBIGUOUS = "ambiguous"  # we cannot know whether RailPay created the payout


class InstantTransferService:
    def __init__(self, *, ledger: Ledger, cards: CardVault, accounts: dict[str, str], transport,
                 api_key: str, webhook_secret: str, clock: Clock):
        self.ledger = ledger
        self.cards = cards
        self.accounts = accounts
        self.transport = transport
        self.api_key = api_key
        self.webhook_secret = webhook_secret
        self.clock = clock
        # In production these are DB tables with unique constraints:
        #   transfers(id PK, UNIQUE(user_id, client_request_id))
        #   webhook_events(event_id PK)
        self._transfers: dict[str, Transfer] = {}
        self._by_request: dict[tuple[str, str], str] = {}
        self._seen_events: set[str] = set()
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ fees
    def quote_fee(self, amount_cents: int) -> int:
        fee = (amount_cents * FEE_BPS + 5_000) // 10_000  # integer round-half-up, no floats
        return min(max(fee, FEE_MIN), FEE_MAX)

    # ---------------------------------------------------------------- create
    def create_transfer(self, user_id: str, card_id: str, amount_cents: int, client_request_id: str) -> Transfer:
        transfer, card, created = self._reserve(user_id, card_id, amount_cents, client_request_id)
        if created:
            # The provider call happens outside the lock: never hold a lock across network I/O.
            self._submit(transfer, card)
        return self.get_transfer(transfer.id)

    def _reserve(self, user_id, card_id, amount_cents, client_request_id) -> tuple[Transfer, LinkedCard, bool]:
        """Validate, place the hold and persist the transfer row atomically. Returns (transfer, card, created)."""
        with self._lock:
            existing_id = self._by_request.get((user_id, client_request_id))
            if existing_id:
                t = self._transfers[existing_id]
                if (t.card_id, t.amount_cents) != (card_id, amount_cents):
                    raise TransferError("idempotency_conflict", "client_request_id reused with different parameters")
                return t, self.cards.get(card_id), False

            if not isinstance(amount_cents, int) or isinstance(amount_cents, bool) \
                    or not MIN_AMOUNT <= amount_cents <= MAX_AMOUNT:
                raise TransferError("invalid_amount")
            card = self.cards.get(card_id)
            if card is None or card.user_id != user_id:
                raise TransferError("card_not_found")  # same error either way: don't leak other users' card ids
            if not card.instant_eligible:
                raise TransferError("card_not_eligible")
            if self._sent_last_24h(user_id) + amount_cents > DAILY_LIMIT:
                raise TransferError("limit_exceeded")

            fee = self.quote_fee(amount_cents)
            account_id = self.accounts[user_id]
            transfer_id = f"it_{uuid.uuid4().hex}"
            try:
                hold = self.ledger.place_hold(account_id, amount_cents + fee, reference=transfer_id)
            except InsufficientFunds:
                raise TransferError("insufficient_funds") from None

            t = Transfer(id=transfer_id, user_id=user_id, account_id=account_id, card_id=card_id,
                         amount_cents=amount_cents, fee_cents=fee, status=TransferStatus.PROCESSING,
                         client_request_id=client_request_id, created_at=self.clock.now(), hold_id=hold.id)
            self._transfers[t.id] = t
            self._by_request[(user_id, client_request_id)] = t.id
            log.info("instant transfer %s created user=%s amount=%d fee=%d card=..%s",
                     t.id, user_id, amount_cents, fee, card.last4)
            return t, card, True

    def _sent_last_24h(self, user_id: str) -> int:
        since = self.clock.now() - DAY_SECONDS
        return sum(t.amount_cents for t in self._transfers.values()
                   if t.user_id == user_id and t.created_at > since and t.status != TransferStatus.FAILED)

    # ---------------------------------------------------------- provider call
    def _submit(self, t: Transfer, card: LinkedCard) -> _Outcome:
        body = json.dumps({"amount": t.amount_cents, "currency": "USD",
                           "destination": card.provider_token, "reference": t.id}).encode()
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json",
                   "Idempotency-Key": t.id}  # stable across retries AND across reconcile resubmits
        saw_timeout = False
        for attempt in range(1, MAX_ATTEMPTS + 1):
            delay = BACKOFF_BASE * 2 ** (attempt - 1) * (1 + random.random() * 0.25)
            try:
                resp = self.transport.request("POST", "/v1/payouts", headers, body, timeout=REQUEST_TIMEOUT)
            except TransportTimeout:
                saw_timeout = True
                log.warning("instant transfer %s attempt %d timed out", t.id, attempt)
            else:
                if resp.status in (200, 201):
                    self._apply_payout(t.id, resp.json())
                    return _Outcome.DONE
                if resp.status == 402:
                    code = (resp.json() or {}).get("error", {}).get("code", "card_declined")
                    self._fail(t.id, f"declined:{code}")
                    return _Outcome.DONE
                if resp.status == 429 or resp.status >= 500:
                    log.warning("instant transfer %s attempt %d got %d", t.id, attempt, resp.status)
                    delay = max(delay, min(_retry_after(resp), MAX_RETRY_AFTER))
                elif resp.status == 409:
                    # Same key, different body: a bug on our side. A payout may exist, so don't release money.
                    log.error("instant transfer %s idempotency conflict at provider", t.id)
                    return self._mark_ambiguous(t.id)
                else:
                    # 400/401/404: a bug or config problem. Retrying won't help; nothing was created.
                    log.error("instant transfer %s rejected by provider status=%d", t.id, resp.status)
                    self._fail(t.id, f"provider_rejected:{resp.status}")
                    return _Outcome.DONE
            if attempt < MAX_ATTEMPTS:
                self.clock.sleep(delay)

        if saw_timeout:
            # At least one attempt may have created the payout. Keep the hold, let webhook/reconcile decide.
            return self._mark_ambiguous(t.id)
        self._fail(t.id, "provider_unavailable")  # every attempt got 429/5xx: nothing was processed
        return _Outcome.DONE

    def _mark_ambiguous(self, transfer_id: str) -> _Outcome:
        with self._lock:
            t = self._transfers[transfer_id]
            if t.status == TransferStatus.PROCESSING and t.provider_payout_id is None:
                t.needs_review = True
                log.warning("instant transfer %s outcome unknown; holding funds until reconciled", t.id)
        return _Outcome.AMBIGUOUS

    # ------------------------------------------------------ state transitions
    def _apply_payout(self, transfer_id: str, payout: dict) -> None:
        with self._lock:
            t = self._transfers[transfer_id]
            if payout.get("amount") != t.amount_cents:
                log.error("instant transfer %s amount mismatch with payout %s", t.id, payout.get("id"))
                t.needs_review = True
                return
            if t.provider_payout_id is None:
                t.provider_payout_id = payout.get("id")
            status = payout.get("status")
            if status == "succeeded":
                self._complete(transfer_id)
            elif status == "failed":
                self._fail(transfer_id, f"payout_failed:{payout.get('failure_code', 'unknown')}")
            # "pending": stay PROCESSING, the webhook will finish it

    def _complete(self, transfer_id: str) -> None:
        with self._lock:
            t = self._transfers[transfer_id]
            if t.status != TransferStatus.PROCESSING:
                return  # terminal states are final; duplicates and late events are no-ops
            card = self.cards.get(t.card_id)
            self.ledger.capture_hold(t.hold_id, [
                (t.amount_cents, f"Instant transfer to card ..{card.last4}"),
                (t.fee_cents, "Instant transfer fee"),
            ])
            t.status = TransferStatus.COMPLETED
            t.needs_review = False
            log.info("instant transfer %s completed payout=%s", t.id, t.provider_payout_id)

    def _fail(self, transfer_id: str, reason: str) -> None:
        with self._lock:
            t = self._transfers[transfer_id]
            if t.status != TransferStatus.PROCESSING:
                return
            self.ledger.release_hold(t.hold_id)
            t.status = TransferStatus.FAILED
            t.failure_reason = reason
            t.needs_review = False
            log.info("instant transfer %s failed reason=%s", t.id, reason)

    # ------------------------------------------------------------------ read
    def get_transfer(self, transfer_id: str) -> Transfer:
        with self._lock:
            t = self._transfers.get(transfer_id)
            if t is None:
                raise KeyError(transfer_id)
            return dataclasses.replace(t)  # a copy, so callers can't mutate our state

    # --------------------------------------------------------------- webhook
    def handle_webhook(self, headers: dict[str, str], body: bytes) -> int:
        signature = next((v for k, v in headers.items() if k.lower() == "railpay-signature"), None)
        if not self._verify_signature(signature, body):
            log.warning("rejected webhook with invalid signature")
            return 400
        try:
            event = json.loads(body)
            event_id, event_type = event["id"], event["type"]
            payout = event["data"]["object"]
        except (ValueError, KeyError, TypeError):
            return 400

        with self._lock:
            if event_id in self._seen_events:
                return 200
            # Match on OUR reference, not the payout id: after an ambiguous timeout we never learned the id.
            t = self._transfers.get(payout.get("reference", ""))
            if t is None:
                log.warning("webhook %s for unknown reference", event_id)
            elif event_type in ("payout.succeeded", "payout.failed"):
                self._apply_payout(t.id, payout)
            self._seen_events.add(event_id)
        return 200

    def _verify_signature(self, header: str | None, body: bytes) -> bool:
        if not header:
            return False
        timestamp, candidates = None, []
        for part in header.split(","):
            key, _, value = part.strip().partition("=")
            if key == "t":
                timestamp = value
            elif key == "v1":
                candidates.append(value)
        try:
            ts = int(timestamp)
        except (TypeError, ValueError):
            return False
        if abs(self.clock.now() - ts) > WEBHOOK_TOLERANCE:
            return False  # replay protection
        expected = hmac.new(self.webhook_secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
        return any(hmac.compare_digest(expected, c) for c in candidates)

    # ------------------------------------------------------------- reconcile
    def reconcile_processing(self) -> int:
        """Run periodically (e.g. every minute). Resolves PROCESSING transfers whose outcome we don't know."""
        with self._lock:
            stuck = [dataclasses.replace(t) for t in self._transfers.values()
                     if t.status == TransferStatus.PROCESSING and t.provider_payout_id is None]
        resolved = 0
        for t in stuck:
            try:
                resp = self.transport.request("GET", f"/v1/payouts?reference={quote(t.id)}",
                                              {"Authorization": f"Bearer {self.api_key}"}, None,
                                              timeout=REQUEST_TIMEOUT)
            except TransportTimeout:
                continue
            if resp.status != 200:
                continue
            payouts = resp.json().get("data", [])
            if payouts:
                self._apply_payout(t.id, payouts[0])
            else:
                # Provably never created. Resubmitting with the SAME idempotency key is safe;
                # if the provider's 24h key window has passed, failing the transfer is the safer choice.
                if self.clock.now() - t.created_at < DAY_SECONDS - 3600:
                    self._submit(t, self.cards.get(t.card_id))
                else:
                    self._fail(t.id, "expired_unconfirmed")
            if self.get_transfer(t.id).status != TransferStatus.PROCESSING or \
                    self.get_transfer(t.id).provider_payout_id:
                resolved += 1
        return resolved


def _retry_after(resp: HttpResponse) -> float:
    value = next((v for k, v in resp.headers.items() if k.lower() == "retry-after"), None)
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return 0.0
