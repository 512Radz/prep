"""Push notifications to the mobile app. In tests this just records what was sent."""
from __future__ import annotations

import threading
from dataclasses import dataclass


@dataclass(frozen=True)
class Notification:
    member_id: str
    kind: str  # early_pay | deposit_received | deposit_reversed
    text: str


class Notifier:
    def __init__(self) -> None:
        self.sent: list[Notification] = []
        self._lock = threading.Lock()

    def send(self, member_id: str, kind: str, text: str) -> None:
        with self._lock:
            self.sent.append(Notification(member_id, kind, text))

    def of_kind(self, kind: str) -> list[Notification]:
        with self._lock:
            return [n for n in self.sent if n.kind == kind]
