from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Callable

from .config import AlertConfig
from .notifier import EmailNotifier
from .storage import Storage

log = logging.getLogger(__name__)

MAX_BACKOFF_MINUTES = 360


class BlockBackoff:
    def __init__(self, base_minutes: int, clock: Callable[[], float] = time.monotonic) -> None:
        self.base_minutes = base_minutes
        self.clock = clock
        self.blocks = 0
        self.until = 0.0

    @property
    def remaining_seconds(self) -> float:
        return max(0.0, self.until - self.clock())

    def register_block(self) -> int:
        minutes = min(self.base_minutes * 2**self.blocks, MAX_BACKOFF_MINUTES)
        self.blocks += 1
        self.until = self.clock() + minutes * 60
        return minutes

    def reset(self) -> None:
        self.blocks = 0
        self.until = 0.0


class Alerter:
    def __init__(
        self,
        config: AlertConfig,
        storage: Storage,
        notifier: EmailNotifier,
        enabled: bool = True,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.config = config
        self.storage = storage
        self.notifier = notifier
        self.enabled = enabled and bool(config.recipients)
        self.clock = clock

    def _send(self, subject: str, body: str) -> bool:
        try:
            self.notifier.send_alert(self.config.recipients, subject, body)
        except Exception as exc:
            log.exception("sending alert mail failed: %s", exc)
            return False
        return True

    def trigger(self, kind: str, summary: str, body: str) -> None:
        if not self.enabled:
            return
        now = self.clock()
        last_sent, _ = self.storage.alert_state(kind)
        if last_sent and now - last_sent < timedelta(hours=self.config.min_interval_hours):
            log.debug("alert '%s' throttled (last sent %s)", kind, last_sent.isoformat())
            return
        if self._send(f"[Kleinanzeigen] ALERT: {summary}", body):
            self.storage.record_alert(kind, now)

    def resolve(self, kind: str, summary: str, body: str) -> None:
        if not self.enabled:
            return
        _, active = self.storage.alert_state(kind)
        if active and self._send(f"[Kleinanzeigen] RECOVERED: {summary}", body):
            self.storage.clear_alert(kind)
