"""Formatting for the monthly statement PDF and the activity feed in the app."""
from __future__ import annotations

from .ledger import Ledger


def format_usd(cents: int) -> str:
    """1234567 -> "$12,345.67", -5 -> "-$0.05"."""
    dollars, rem = divmod(cents, 100)
    return f"${dollars:,}.{rem:02d}"


def statement_lines(ledger: Ledger, account_id: str) -> list[str]:
    lines = [f"{e.description:<40}{format_usd(e.amount_cents):>16}" for e in ledger.entries(account_id)]
    lines.append(f"{'Balance':<40}{format_usd(ledger.balance(account_id)):>16}")
    return lines
