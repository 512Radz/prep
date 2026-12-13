"""Shared test setup. Set TRANSFERS_IMPL=solution.transfers to run against the reference solution."""
from __future__ import annotations

import importlib
import os
from types import SimpleNamespace

from neobank.cards import CardVault, LinkedCard
from neobank.clock import FakeClock
from neobank.ledger import Ledger
from neobank.railpay_fake import FakeRailPay

transfers = importlib.import_module(os.environ.get("TRANSFERS_IMPL", "neobank.transfers"))

API_KEY = "sk_test_51abc"
WEBHOOK_SECRET = "whsec_test_123"
ALICE_TOKEN = "tok_visa_alice_4242_SENSITIVE"


def make_world(*, settlement: str = "immediate", balance_cents: int = 1_000_000) -> SimpleNamespace:
    clock = FakeClock()
    ledger = Ledger()
    ledger.open_account("acct_alice", balance_cents)
    ledger.open_account("acct_bob", 0)
    cards = CardVault()
    cards.add(LinkedCard("card_alice", "alice", "4242", "visa", ALICE_TOKEN, True))
    cards.add(LinkedCard("card_alice_old", "alice", "1881", "mastercard", "tok_mc_alice_1881", False))
    cards.add(LinkedCard("card_bob", "bob", "5555", "mastercard", "tok_mc_bob_5555", True))
    provider = FakeRailPay(api_key=API_KEY, webhook_secret=WEBHOOK_SECRET, clock=clock, settlement=settlement)
    service = transfers.InstantTransferService(
        ledger=ledger, cards=cards, accounts={"alice": "acct_alice", "bob": "acct_bob"},
        transport=provider, api_key=API_KEY, webhook_secret=WEBHOOK_SECRET, clock=clock,
    )
    return SimpleNamespace(clock=clock, ledger=ledger, cards=cards, provider=provider, service=service,
                           Status=transfers.TransferStatus, TransferError=transfers.TransferError)


def deliver_all(world) -> list[int]:
    return [world.service.handle_webhook(w.headers, w.body) for w in world.provider.drain_webhooks()]
