from __future__ import annotations

import fcntl
import json
import time
from pathlib import Path

from .captcha import CaptchaSolveError, CaptchaSolver

DAY_SECONDS = 24 * 60 * 60


class BudgetedCaptchaSolver:
    """Restrict paid requests without changing how verification works."""

    def __init__(
        self,
        solver: CaptchaSolver,
        path: Path,
        *,
        daily_limit: int,
        minimum_interval: int,
    ) -> None:
        self._solver = solver
        self._path = path
        self._daily_limit = daily_limit
        self._minimum_interval = minimum_interval

    def _reserve_attempt(self) -> None:
        if self._daily_limit <= 0:
            raise CaptchaSolveError("paid verification attempts are disabled by the budget")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.with_suffix(".lock").open("a", encoding="utf-8") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                now = int(time.time())
                try:
                    stored = json.loads(self._path.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    stored = []
                if not isinstance(stored, list) or not all(
                    type(timestamp) is int and timestamp >= 0 for timestamp in stored
                ):
                    raise ValueError("invalid paid-attempt ledger")

                recent = [timestamp for timestamp in stored if timestamp > now - DAY_SECONDS]
                if len(recent) >= self._daily_limit:
                    raise CaptchaSolveError("rolling 24-hour paid verification budget reached")
                if stored and now - max(stored) < self._minimum_interval:
                    raise CaptchaSolveError("waiting one poll interval between paid attempts")

                # Commit before the call: provider failures and timeouts may still incur charges.
                replacement = self._path.with_suffix(".tmp")
                replacement.write_text(json.dumps([*recent, now]), encoding="utf-8")
                replacement.replace(self._path)
        except (OSError, ValueError) as exc:
            raise CaptchaSolveError("cannot safely record paid verification attempts") from exc

    def solve_recaptcha_v2(self, *, website_url: str, site_key: str) -> str:
        self._reserve_attempt()
        return self._solver.solve_recaptcha_v2(website_url=website_url, site_key=site_key)
