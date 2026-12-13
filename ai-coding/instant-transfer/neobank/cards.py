"""External debit cards that members have linked to their account."""
from __future__ import annotations

import threading
from dataclasses import dataclass


@dataclass(frozen=True)
class LinkedCard:
    id: str
    user_id: str
    last4: str
    network: str  # "visa" | "mastercard"
    provider_token: str  # RailPay destination token. Sensitive: never log it or show it to users.
    instant_eligible: bool  # the card network supports push-to-card for this card


class CardVault:
    def __init__(self) -> None:
        self._cards: dict[str, LinkedCard] = {}
        self._lock = threading.Lock()

    def add(self, card: LinkedCard) -> None:
        with self._lock:
            self._cards[card.id] = card

    def get(self, card_id: str) -> LinkedCard | None:
        with self._lock:
            return self._cards.get(card_id)
