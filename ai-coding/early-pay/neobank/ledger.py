"""A minimal account ledger. All money is integer cents.

balance = sum of posted entries. Entries are never edited or deleted: a
mistake or a reversal is corrected by posting a new entry.

Debits normally can't take a balance below zero. System-initiated debits that
the member can't refuse (for example taking back a deposit the payer
reversed) pass allow_negative=True: the balance goes negative and the
Collections team recovers it.
"""
from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass


class LedgerError(Exception):
    pass


class InsufficientFunds(LedgerError):
    pass


@dataclass(frozen=True)
class Entry:
    id: str
    account_id: str
    amount_cents: int  # negative = debit, positive = credit
    description: str
    reference: str


class Ledger:
    def __init__(self) -> None:
        self._balances: dict[str, int] = {}
        self._entries: list[Entry] = []
        self._ids = itertools.count(1)
        self._lock = threading.RLock()

    def open_account(self, account_id: str, opening_balance_cents: int = 0) -> None:
        with self._lock:
            if account_id in self._balances:
                raise LedgerError(f"account {account_id} already exists")
            self._balances[account_id] = 0
            if opening_balance_cents:
                self._append(account_id, opening_balance_cents, "Opening balance", "opening")

    def balance(self, account_id: str) -> int:
        with self._lock:
            self._require(account_id)
            return self._balances[account_id]

    def entries(self, account_id: str) -> list[Entry]:
        with self._lock:
            return [e for e in self._entries if e.account_id == account_id]

    def find(self, reference: str) -> list[Entry]:
        """All entries posted with this reference, oldest first."""
        with self._lock:
            return [e for e in self._entries if e.reference == reference]

    def post(self, account_id: str, amount_cents: int, description: str, reference: str,
             *, allow_negative: bool = False) -> Entry:
        """Post a credit (positive) or a debit (negative)."""
        if not isinstance(amount_cents, int) or isinstance(amount_cents, bool) or amount_cents == 0:
            raise LedgerError("amount must be a non-zero integer number of cents")
        with self._lock:
            self._require(account_id)
            if amount_cents < 0 and not allow_negative and self._balances[account_id] + amount_cents < 0:
                raise InsufficientFunds(account_id)
            return self._append(account_id, amount_cents, description, reference)

    def _append(self, account_id: str, amount_cents: int, description: str, reference: str) -> Entry:
        entry = Entry(f"ent_{next(self._ids)}", account_id, amount_cents, description, reference)
        self._entries.append(entry)
        self._balances[account_id] += amount_cents
        return entry

    def _require(self, account_id: str) -> None:
        if account_id not in self._balances:
            raise LedgerError(f"unknown account {account_id}")
