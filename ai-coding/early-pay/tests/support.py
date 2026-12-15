"""Shared test setup. Set EARLY_PAY_IMPL=solution.early_pay to run against the reference solution."""
from __future__ import annotations

import importlib
import os
from types import SimpleNamespace

from neobank.clock import FakeClock
from neobank.cobalt_fake import FakeCobaltBank
from neobank.ledger import Ledger
from neobank.members import Member, MemberDirectory
from neobank.notifications import Notifier

early_pay = importlib.import_module(os.environ.get("EARLY_PAY_IMPL", "neobank.early_pay"))

API_KEY = "sk_test_cobalt_7f3a"
JANE_ACCT = "000123456789"  # Jane Doe: opted in
SAM_ACCT = "000987654321"  # Samuel Okafor: opted out of Early Pay
PAT_ACCT = "000555000111"  # Pat Lee: account closed
NOBODY_ACCT = "000999999999"  # no such member
JANE_START = 10_000  # $100.00


def make_world(*, api_key: str = API_KEY, page_size: int = 3) -> SimpleNamespace:
    clock = FakeClock()
    ledger = Ledger()
    ledger.open_account("acct_jane", JANE_START)
    ledger.open_account("acct_sam", 0)
    ledger.open_account("acct_pat", 0)
    members = MemberDirectory()
    members.add(Member("jane", "Jane Doe", "acct_jane", JANE_ACCT))
    members.add(Member("sam", "Samuel Okafor", "acct_sam", SAM_ACCT, early_pay_enabled=False))
    members.add(Member("pat", "Pat Lee", "acct_pat", PAT_ACCT, status="closed"))
    notifier = Notifier()
    bank = FakeCobaltBank(api_key=API_KEY, clock=clock, page_size=page_size)
    service = early_pay.EarlyPayService(ledger=ledger, members=members, notifier=notifier,
                                        transport=bank, api_key=api_key, clock=clock)
    return SimpleNamespace(clock=clock, ledger=ledger, members=members, notifier=notifier, bank=bank,
                           service=service, Status=early_pay.DepositStatus, SyncError=early_pay.SyncError)


def pay_jane(w, amount: str = "1500.00", **kw) -> str:
    kw.setdefault("receiver_name", "JANE DOE")
    return w.bank.add_entry(account_number=JANE_ACCT, amount=amount, **kw)
