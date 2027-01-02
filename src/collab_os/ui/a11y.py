"""Shared Qt accessibility announcements and semantic label-binding helpers."""

from __future__ import annotations

import time
from collections.abc import Callable

from PySide6 import QtGui
from PySide6.QtGui import QAccessible, QAccessibleEvent
from PySide6.QtWidgets import QLabel, QWidget

try:
    from shiboken6 import isValid as _is_valid
except ImportError:  # pragma: no cover - shiboken6 ships with PySide6

    def _is_valid(obj: object) -> bool:
        return obj is not None


QAccessibleAnnouncementEvent = getattr(QtGui, "QAccessibleAnnouncementEvent", None)


def _normalize_text(text: str) -> str:
    return " ".join(text.split())


def bind_label(
    label: QLabel,
    target: QWidget,
    *,
    name: str | None = None,
    description: str | None = None,
) -> QLabel:
    """Pair a QLabel with its target widget via buddy and accessible metadata."""
    label.setBuddy(target)
    accessible_name = _normalize_text(label.text() if name is None else name)
    if accessible_name:
        target.setAccessibleName(accessible_name)
    if description is not None:
        target.setAccessibleDescription(_normalize_text(description))
    return label


class StatusAnnouncer:
    """Emits deduplicated Qt accessibility announcements on a focusable window."""

    def __init__(
        self,
        target: QWidget,
        *,
        cooldown_ms: int = 800,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._target = target
        self._cooldown_sec = max(0.0, cooldown_ms / 1000.0)
        self._clock = clock
        self._recent: dict[tuple[str, bool], float] = {}

    @property
    def target(self) -> QWidget:
        return self._target

    def announce(self, message: str, *, assertive: bool = False) -> bool:
        """Emit an announcement event unless empty, invalid, or within cooldown."""
        if self._target is None or not _is_valid(self._target):
            return False
        text = _normalize_text(message)
        if not text:
            return False
        now = self._clock()
        self._prune_recent(now)
        key = (text, bool(assertive))
        last_ts = self._recent.get(key)
        if last_ts is not None and (now - last_ts) < self._cooldown_sec:
            return False
        self._recent[key] = now

        event_cls = QAccessibleAnnouncementEvent
        if event_cls is not None:
            event = event_cls(self._target, text)
            politeness = (
                QAccessible.AnnouncementPoliteness.Assertive
                if assertive
                else QAccessible.AnnouncementPoliteness.Polite
            )
            event.setPoliteness(politeness)
            QAccessible.updateAccessibility(event)
            return True

        fallback_type = QAccessible.Event.Alert if assertive else QAccessible.Event.NameChanged
        QAccessible.updateAccessibility(QAccessibleEvent(self._target, fallback_type))
        return True

    def announce_polite(self, message: str) -> bool:
        return self.announce(message, assertive=False)

    def announce_assertive(self, message: str) -> bool:
        return self.announce(message, assertive=True)

    def _prune_recent(self, now: float) -> None:
        if not self._recent:
            return
        cutoff = now - self._cooldown_sec
        expired = [key for key, ts in self._recent.items() if ts <= cutoff]
        for key in expired:
            del self._recent[key]
