"""Existing feature: send money to another member instantly (internal book transfer)."""
from __future__ import annotations

import itertools

from .ledger import Ledger

_ids = itertools.count(1)


class P2PService:
    def __init__(self, ledger: Ledger, accounts: dict[str, str]):
        self._ledger = ledger
        self._accounts = accounts  # user_id -> account_id

    def send(self, from_user: str, to_user: str, amount_cents: int, memo: str = "") -> str:
        if from_user == to_user:
            raise ValueError("cannot send money to yourself")
        src = self._accounts[from_user]
        dst = self._accounts[to_user]
        ref = f"p2p_{next(_ids)}"
        self._ledger.post(src, -amount_cents, f"Sent to {to_user} {memo}".strip(), ref)
        self._ledger.post(dst, amount_cents, f"Received from {from_user} {memo}".strip(), ref)
        return ref
