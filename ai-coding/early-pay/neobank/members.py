"""Members and the deposit account each one owns."""
from __future__ import annotations

import threading
from dataclasses import dataclass


@dataclass(frozen=True)
class Member:
    id: str
    legal_name: str  # as verified at sign-up, e.g. "Jane Doe"
    account_id: str  # ledger account
    account_number: str  # what employers put on direct deposits. Sensitive: log only the last 4.
    status: str = "open"  # open | closed
    early_pay_enabled: bool = True  # member opted in to getting paid early


class MemberDirectory:
    def __init__(self) -> None:
        self._by_id: dict[str, Member] = {}
        self._by_account_number: dict[str, Member] = {}
        self._lock = threading.Lock()

    def add(self, member: Member) -> None:
        with self._lock:
            self._by_id[member.id] = member
            self._by_account_number[member.account_number] = member

    def get(self, member_id: str) -> Member | None:
        with self._lock:
            return self._by_id.get(member_id)

    def by_account_number(self, account_number: str) -> Member | None:
        with self._lock:
            return self._by_account_number.get(account_number)
