"""Early Pay: credit members' paychecks as soon as the bank tells us they're coming.

THIS IS THE FILE YOU IMPLEMENT. See README.md for the requirements and
docs/cobalt_ach_api.md for the bank's API. You may add helpers, modules and
fields, but keep the public names below because the tests import them.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .clock import Clock
from .ledger import Ledger
from .members import MemberDirectory
from .notifications import Notifier


class DepositStatus(str, Enum):
    HELD = "held"  # belongs to a member, not eligible for Early Pay: credit it when it settles
    EARLY = "early"  # credited to the member before settlement
    SETTLED = "settled"  # credited to the member, and the bank has settled it
    REVERSED = "reversed"  # the payer pulled it back; any money we credited has been taken back
    RETURNED = "returned"  # we sent it back to the payer (no such account, account closed)


@dataclass
class Deposit:
    entry_id: str  # the bank's ACH entry id
    member_id: str | None  # None if the account number matched no member
    amount_cents: int
    company_name: str
    status: DepositStatus
    hold_reason: str | None = None  # why a HELD deposit wasn't paid early (see README)
    return_code: str | None = None  # R02 / R03 for RETURNED deposits


class SyncError(Exception):
    """The bank couldn't be reached (or refused us) after retries. Safe to call sync() again later."""


class EarlyPayService:
    def __init__(self, *, ledger: Ledger, members: MemberDirectory, notifier: Notifier, transport,
                 api_key: str, clock: Clock):
        """
        transport: object with request(method, path, headers, body, timeout) -> HttpResponse,
                   may raise neobank.cobalt_fake.TransportTimeout
        """
        self.ledger = ledger
        self.members = members
        self.notifier = notifier
        self.transport = transport
        self.api_key = api_key
        self.clock = clock

    def sync(self) -> None:
        """Pull every new event from the bank's feed and apply it. A scheduler calls this every minute."""
        raise NotImplementedError

    def get_deposit(self, entry_id: str) -> Deposit:
        """Raise KeyError if we've never seen this entry."""
        raise NotImplementedError

    def deposits_for(self, member_id: str) -> list[Deposit]:
        raise NotImplementedError
