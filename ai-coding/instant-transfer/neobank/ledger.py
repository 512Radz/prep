"""A minimal account ledger. All money is integer cents.

posted balance    = sum of posted entries
available balance = posted balance - active holds

Holds reserve money for an operation whose outcome is not known yet
(for example a card authorization or an outbound payout). A hold ends in
exactly one of two ways: it is captured (turned into posted debits) or it is
released (the money becomes available again). Calling release or capture on a
hold that has already ended raises LedgerError.
"""
from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass


class LedgerError(Exception):
    pass


class InsufficientFunds(LedgerError):
    pass


@dataclass
class Entry:
    id: str
    account_id: str
    amount_cents: int  # negative = debit, positive = credit
    description: str
    reference: str


@dataclass
class Hold:
    id: str
    account_id: str
    amount_cents: int
    reference: str
    status: str = "active"  # active | captured | released


class Ledger:
    def __init__(self) -> None:
        self._posted: dict[str, int] = {}
        self._holds: dict[str, Hold] = {}
        self._entries: list[Entry] = []
        self._ids = itertools.count(1)
        self._lock = threading.RLock()

    # -- accounts -----------------------------------------------------------
    def open_account(self, account_id: str, opening_balance_cents: int = 0) -> None:
        with self._lock:
            if account_id in self._posted:
                raise LedgerError(f"account {account_id} already exists")
            self._posted[account_id] = 0
            if opening_balance_cents:
                self._append(account_id, opening_balance_cents, "Opening balance", "opening")

    def posted_balance(self, account_id: str) -> int:
        with self._lock:
            self._require(account_id)
            return self._posted[account_id]

    def available_balance(self, account_id: str) -> int:
        with self._lock:
            self._require(account_id)
            held = sum(
                h.amount_cents
                for h in self._holds.values()
                if h.account_id == account_id and h.status == "active"
            )
            return self._posted[account_id] - held

    def entries(self, account_id: str) -> list[Entry]:
        with self._lock:
            return [e for e in self._entries if e.account_id == account_id]

    # -- postings -----------------------------------------------------------
    def post(self, account_id: str, amount_cents: int, description: str, reference: str) -> Entry:
        """Post a credit (positive) or debit (negative). Debits need available funds."""
        if not isinstance(amount_cents, int) or amount_cents == 0:
            raise LedgerError("amount must be a non-zero integer number of cents")
        with self._lock:
            self._require(account_id)
            if amount_cents < 0 and self.available_balance(account_id) + amount_cents < 0:
                raise InsufficientFunds(account_id)
            return self._append(account_id, amount_cents, description, reference)

    # -- holds --------------------------------------------------------------
    def place_hold(self, account_id: str, amount_cents: int, reference: str) -> Hold:
        if not isinstance(amount_cents, int) or amount_cents <= 0:
            raise LedgerError("hold amount must be a positive integer number of cents")
        with self._lock:
            self._require(account_id)
            if self.available_balance(account_id) < amount_cents:
                raise InsufficientFunds(account_id)
            hold = Hold(f"hold_{next(self._ids)}", account_id, amount_cents, reference)
            self._holds[hold.id] = hold
            return Hold(**vars(hold))

    def get_hold(self, hold_id: str) -> Hold:
        with self._lock:
            return Hold(**vars(self._active_or_any(hold_id)))

    def release_hold(self, hold_id: str) -> None:
        with self._lock:
            hold = self._active(hold_id)
            hold.status = "released"

    def capture_hold(self, hold_id: str, splits: list[tuple[int, str]]) -> list[Entry]:
        """Turn a hold into posted debits.

        splits is a list of (amount_cents, description); the amounts must be
        positive and add up to exactly the hold amount. Each split becomes its
        own statement line, e.g. [(5000, "Transfer"), (75, "Fee")].
        """
        with self._lock:
            hold = self._active(hold_id)
            if not splits or any(a <= 0 for a, _ in splits):
                raise LedgerError("splits must be positive amounts")
            if sum(a for a, _ in splits) != hold.amount_cents:
                raise LedgerError("splits must add up to the hold amount")
            hold.status = "captured"
            return [self._append(hold.account_id, -a, d, hold.reference) for a, d in splits]

    # -- internals ----------------------------------------------------------
    def _append(self, account_id: str, amount_cents: int, description: str, reference: str) -> Entry:
        entry = Entry(f"ent_{next(self._ids)}", account_id, amount_cents, description, reference)
        self._entries.append(entry)
        self._posted[account_id] += amount_cents
        return entry

    def _require(self, account_id: str) -> None:
        if account_id not in self._posted:
            raise LedgerError(f"unknown account {account_id}")

    def _active_or_any(self, hold_id: str) -> Hold:
        if hold_id not in self._holds:
            raise LedgerError(f"unknown hold {hold_id}")
        return self._holds[hold_id]

    def _active(self, hold_id: str) -> Hold:
        hold = self._active_or_any(hold_id)
        if hold.status != "active":
            raise LedgerError(f"hold {hold_id} is already {hold.status}")
        return hold
