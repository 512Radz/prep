"""Instant Transfer: move money from a member's account to their linked debit card.

THIS IS THE FILE YOU IMPLEMENT. See README.md for the requirements and
docs/railpay_api.md for the provider API. You may add helpers, modules and
fields, but keep the public names below because the tests import them.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .cards import CardVault
from .clock import Clock
from .ledger import Ledger


class TransferStatus(str, Enum):
    PROCESSING = "processing"  # money is held, outcome not final yet
    COMPLETED = "completed"  # money left the account (amount + fee posted)
    FAILED = "failed"  # nothing was charged, hold released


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


class TransferError(Exception):
    """Raised when a transfer request is rejected before anything is attempted.

    code is one of: invalid_amount, card_not_found, card_not_eligible,
    limit_exceeded, insufficient_funds, idempotency_conflict
    """

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


class InstantTransferService:
    def __init__(self, *, ledger: Ledger, cards: CardVault, accounts: dict[str, str], transport,
                 api_key: str, webhook_secret: str, clock: Clock):
        """
        accounts:  user_id -> account_id
        transport: object with request(method, path, headers, body, timeout) -> HttpResponse,
                   may raise neobank.railpay_fake.TransportTimeout
        """
        self.ledger = ledger
        self.cards = cards
        self.accounts = accounts
        self.transport = transport
        self.api_key = api_key
        self.webhook_secret = webhook_secret
        self.clock = clock

    def quote_fee(self, amount_cents: int) -> int:
        """Fee in cents for an instant transfer of amount_cents."""
        raise NotImplementedError

    def create_transfer(self, user_id: str, card_id: str, amount_cents: int, client_request_id: str) -> Transfer:
        """Start an instant transfer. Called by the mobile app's POST /instant-transfers handler."""
        raise NotImplementedError

    def get_transfer(self, transfer_id: str) -> Transfer:
        raise NotImplementedError

    def handle_webhook(self, headers: dict[str, str], body: bytes) -> int:
        """Handle a RailPay webhook delivery. Return the HTTP status code to send back."""
        raise NotImplementedError

    def reconcile_processing(self) -> int:
        """Stretch goal: resolve transfers stuck in PROCESSING. Return how many were resolved."""
        raise NotImplementedError
