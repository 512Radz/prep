"""Reference solution for the Early Pay exercise. Spoilers."""
from __future__ import annotations

import dataclasses
import json
import logging
import re
import threading
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from urllib.parse import quote

from neobank.clock import Clock
from neobank.cobalt_fake import TransportTimeout
from neobank.ledger import Ledger
from neobank.members import Member, MemberDirectory
from neobank.notifications import Notifier

log = logging.getLogger(__name__)

EARLY_PAY_LIMIT_CENTS = 500_000  # outstanding (credited early, not yet settled) per member
PAYROLL_DESCRIPTIONS = {"PAYROLL", "SALARY", "DIR DEP", "DIRECT DEP"}
MAX_ATTEMPTS = 3
BASE_BACKOFF_SECONDS = 0.5
MAX_RETRY_AFTER_SECONDS = 30.0  # this runs in a background job, not a member's request
REQUEST_TIMEOUT_SECONDS = 10.0
PAGE_LIMIT = 100
_AMOUNT = re.compile(r"\d{1,9}\.\d{2}")


class DepositStatus(str, Enum):
    HELD = "held"
    EARLY = "early"
    SETTLED = "settled"
    REVERSED = "reversed"
    RETURNED = "returned"


@dataclass
class Deposit:
    entry_id: str
    member_id: str | None
    amount_cents: int
    company_name: str
    status: DepositStatus
    hold_reason: str | None = None
    return_code: str | None = None
    credited_cents: int = 0  # money currently on the member's account because of this deposit


class SyncError(Exception):
    pass


class _Retryable(Exception):
    pass


class EarlyPayService:
    def __init__(self, *, ledger: Ledger, members: MemberDirectory, notifier: Notifier, transport,
                 api_key: str, clock: Clock):
        self.ledger = ledger
        self.members = members
        self.notifier = notifier
        self.transport = transport
        self.api_key = api_key
        self.clock = clock
        self._deposits: dict[str, Deposit] = {}  # production: a table, PK entry_id
        self._cursor: str | None = None  # production: a row, updated in the same txn as the page's effects
        self._sync_lock = threading.Lock()  # production: advisory lock / single consumer

    # -- public -------------------------------------------------------------
    def sync(self) -> None:
        with self._sync_lock:
            while True:
                page = self._fetch_page(self._cursor)
                for event in page["data"]:
                    self._apply(event)
                # Only move the cursor once every event on the page has been applied. If anything
                # above raised, the next sync re-reads this page; _apply is idempotent.
                self._cursor = page["next_cursor"]
                if not page["has_more"]:
                    return

    def get_deposit(self, entry_id: str) -> Deposit:
        return dataclasses.replace(self._deposits[entry_id])

    def deposits_for(self, member_id: str) -> list[Deposit]:
        return [dataclasses.replace(d) for d in self._deposits.values() if d.member_id == member_id]

    # -- event handling (a state machine keyed by entry id) -------------------
    def _apply(self, event: dict) -> None:
        entry = event["entry"]
        handler = {
            "entry.created": self._on_created,
            "entry.settled": self._on_settled,
            "entry.reversed": self._on_reversed,
            "entry.returned": self._on_returned,
        }.get(event["type"])
        if handler is None:
            log.warning("ignoring unknown event type %s (%s)", event["type"], event["id"])
            return
        handler(entry, self._deposits.get(entry["id"]))

    def _on_created(self, entry: dict, dep: Deposit | None) -> None:
        if dep is not None:
            return  # duplicate, or a replay arriving after newer events: created is never news
        member, amount = self._route(entry)
        if member is None:
            return
        reason = self._hold_reason(member, entry, amount)
        if reason:
            self._save(entry, member, amount, DepositStatus.HELD, hold_reason=reason)
            log.info("deposit %s held: %s", entry["id"], reason)
            return
        self._credit(entry["id"], member, amount, f"Early Pay: {entry['company_name']}")
        self._save(entry, member, amount, DepositStatus.EARLY, credited=amount)
        self.notifier.send(member.id, "early_pay",
                           f"You got paid early! {_usd(amount)} from {entry['company_name']} is in your account.")

    def _on_settled(self, entry: dict, dep: Deposit | None) -> None:
        if dep is None:
            # We never saw it pending (missed or replayed out of order). It's final money now.
            member, amount = self._route(entry)
            if member is None:
                return
            dep = self._save(entry, member, amount, DepositStatus.HELD, hold_reason="seen_at_settlement")
        if dep.status is DepositStatus.EARLY:
            dep.status = DepositStatus.SETTLED
        elif dep.status is DepositStatus.HELD:
            member = self.members.get(dep.member_id)
            self._credit(dep.entry_id, member, dep.amount_cents, f"Direct deposit: {dep.company_name}")
            dep.credited_cents = dep.amount_cents
            dep.status = DepositStatus.SETTLED
            self.notifier.send(member.id, "deposit_received",
                               f"{_usd(dep.amount_cents)} from {dep.company_name} is in your account.")
        # SETTLED / REVERSED / RETURNED: stale or duplicate, nothing to do.

    def _on_reversed(self, entry: dict, dep: Deposit | None) -> None:
        if dep is None:
            member = self.members.by_account_number(entry["account_number"])
            self._save(entry, member, _parse_amount(entry["amount"]), DepositStatus.REVERSED)
            return
        if dep.status in (DepositStatus.REVERSED, DepositStatus.RETURNED):
            return
        if dep.credited_cents:
            member = self.members.get(dep.member_id)
            ref = f"ach:{dep.entry_id}:reversal"
            if not self.ledger.find(ref):
                # The member can't refuse this: the payer took the money back. Go negative if needed.
                self.ledger.post(member.account_id, -dep.credited_cents, f"Reversal: {dep.company_name}",
                                 ref, allow_negative=True)
            self.notifier.send(member.id, "deposit_reversed",
                               f"{dep.company_name} reversed a deposit of {_usd(dep.credited_cents)}.")
            dep.credited_cents = 0
        dep.status = DepositStatus.REVERSED

    def _on_returned(self, entry: dict, dep: Deposit | None) -> None:
        if dep is None:  # returned by someone else (e.g. ops in the bank portal)
            member = self.members.by_account_number(entry["account_number"])
            self._save(entry, member, _parse_amount(entry["amount"]), DepositStatus.RETURNED)

    # -- decisions ------------------------------------------------------------
    def _route(self, entry: dict) -> tuple[Member | None, int]:
        """Find the member, or return the entry to the payer. (None, amount) means it was returned."""
        amount = _parse_amount(entry["amount"])
        member = self.members.by_account_number(entry["account_number"])
        code = "R03" if member is None else ("R02" if member.status != "open" else None)
        if code is None:
            return member, amount
        self._submit_return(entry["id"], code)
        self._save(entry, member, amount, DepositStatus.RETURNED, return_code=code)
        log.info("returned deposit %s to account %s with %s", entry["id"], _mask(entry["account_number"]), code)
        return None, amount

    def _hold_reason(self, member: Member, entry: dict, amount: int) -> str | None:
        if not member.early_pay_enabled:
            return "opted_out"
        description = " ".join(entry["company_entry_description"].upper().split())
        if entry["sec_code"] != "PPD" or description not in PAYROLL_DESCRIPTIONS:
            return "not_payroll"
        if not names_match(member.legal_name, entry["receiver_name"]):
            return "name_mismatch"
        outstanding = sum(d.credited_cents for d in self._deposits.values()
                          if d.member_id == member.id and d.status is DepositStatus.EARLY)
        if outstanding + amount > EARLY_PAY_LIMIT_CENTS:
            return "over_limit"
        return None

    # -- money ------------------------------------------------------------------
    def _credit(self, entry_id: str, member: Member, amount: int, description: str) -> None:
        # The ledger reference is the idempotency key for money: even if we crash after posting and
        # before saving the deposit row, a retry sees the entry and doesn't post twice.
        ref = f"ach:{entry_id}:credit"
        if not self.ledger.find(ref):
            self.ledger.post(member.account_id, amount, description, ref)

    def _save(self, entry: dict, member: Member | None, amount: int, status: DepositStatus, *,
              hold_reason: str | None = None, return_code: str | None = None, credited: int = 0) -> Deposit:
        dep = Deposit(entry["id"], member.id if member else None, amount, entry["company_name"], status,
                      hold_reason=hold_reason, return_code=return_code, credited_cents=credited)
        self._deposits[entry["id"]] = dep
        return dep

    # -- the bank ---------------------------------------------------------------
    def _fetch_page(self, cursor: str | None) -> dict:
        path = f"/v2/ach/events?limit={PAGE_LIMIT}"
        if cursor is not None:
            path += f"&cursor={quote(cursor, safe='')}"
        resp = self._call("GET", path)
        if resp.status != 200:
            raise SyncError(f"listing events failed with HTTP {resp.status}")
        return resp.json()

    def _submit_return(self, entry_id: str, code: str) -> None:
        # Stable key: a retry after a timeout replays the first attempt instead of returning twice.
        resp = self._call("POST", f"/v2/ach/entries/{entry_id}/returns",
                          body={"reason_code": code}, idempotency_key=f"return-{entry_id}")
        if resp.status == 201:
            return
        error = (resp.json() or {}).get("error", {}).get("type")
        if resp.status == 409 and error == "already_returned":
            return
        # 422 (reversed meanwhile), 4xx bugs: stop here so the cursor doesn't move past this entry.
        # Production: after N failures, dead-letter the event and page someone (Nacha deadline).
        raise SyncError(f"returning {entry_id} failed with HTTP {resp.status} {error}")

    def _call(self, method: str, path: str, *, body: dict | None = None, idempotency_key: str | None = None):
        headers = {"Authorization": f"Bearer {self.api_key}"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        last = "no attempts"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                resp = self.transport.request(method, path, headers, data, timeout=REQUEST_TIMEOUT_SECONDS)
            except TransportTimeout:
                last = "timeout"
                resp = None
            if resp is not None and resp.status != 429 and resp.status < 500:
                return resp
            if resp is not None:
                last = f"HTTP {resp.status}"
            if attempt == MAX_ATTEMPTS:
                break
            delay = BASE_BACKOFF_SECONDS * 2 ** (attempt - 1)
            if resp is not None and resp.status == 429:
                try:
                    delay = max(delay, min(float(resp.headers.get("Retry-After", 0)), MAX_RETRY_AFTER_SECONDS))
                except ValueError:
                    pass
            log.info("%s %s failed (%s), retrying in %.1fs", method, path.split("?")[0], last, delay)
            self.clock.sleep(delay)
        raise SyncError(f"{method} {path.split('?')[0]} failed after {MAX_ATTEMPTS} attempts: {last}")


# -- helpers -----------------------------------------------------------------------
def _parse_amount(text: str) -> int:
    """'1234.56' -> 123456. Decimal, never float: float('4.35') * 100 == 434.99999999999994."""
    if not isinstance(text, str) or not _AMOUNT.fullmatch(text):
        raise ValueError(f"bad ACH amount {text!r}")
    return int(Decimal(text) * 100)


def _name_tokens(name: str) -> list[str]:
    # Letters only; drop initials. "DOE, JANE A." -> ["DOE", "JANE"]
    return [t for t in re.sub(r"[^A-Z]+", " ", name.upper()).split() if len(t) > 1]


def names_match(legal_name: str, receiver_name: str) -> bool:
    legal = _name_tokens(legal_name)
    receiver = set(_name_tokens(receiver_name))
    return len(legal) >= 2 and legal[0] in receiver and legal[-1] in receiver


def _mask(account_number: str) -> str:
    return f"****{account_number[-4:]}"


def _usd(cents: int) -> str:
    return f"${cents // 100:,}.{cents % 100:02d}"
