"""Local daily TTS request counter in the `tts_usage` table (spec sections 4.3 and 7).

- The count is per provider and model, per day in the provider's quota zone (`[tts] quota_reset`; Gemini resets
  at midnight Pacific).
- Every attempt is written before the request is sent, so a failure, a timeout or a crash still counts.
- A per-day 429 from the provider sets that day's count to the cap (a 'day_exhausted' row), because the provider
  knows about use the app does not see (another app with the same key). A per-minute 429 leaves the count as it is.
- The UI calls this number the "local count".
"""

import datetime as dt
import sqlite3
from zoneinfo import ZoneInfo

from .base import Clock, QuotaExceeded, QuotaStatus


class QuotaCounter:
    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        provider: str,
        model: str,
        cap: int,
        reset_zone: str,
        clock: Clock | None = None,
    ):
        if cap < 1:
            raise ValueError("cap must be at least 1")
        self.conn = conn
        self.provider = provider
        self.model = model
        self.cap = cap
        self.zone = ZoneInfo(reset_zone)
        self.clock = clock or Clock()

    def day(self) -> str:
        return self._local_now().date().isoformat()

    def resets_at(self) -> dt.datetime:
        """The next midnight in the quota zone."""
        local = self._local_now()
        tomorrow = local.date() + dt.timedelta(days=1)
        return dt.datetime.combine(tomorrow, dt.time(0), tzinfo=self.zone)

    def status(self) -> QuotaStatus:
        return QuotaStatus(self.day(), self._used(self.day()), self.cap, self.resets_at())

    def ensure(self, requests: int) -> QuotaStatus:
        """Refuse (QuotaExceeded, scope "local") when `requests` more attempts would pass the cap today."""
        status = self.status()
        if requests > status.left:
            raise QuotaExceeded(
                f"{requests} TTS request(s) needed but only {status.left} of {self.cap} left today (local count); "
                f"the count resets at {_when(status.resets_at)}",
                scope="local",
                resets_at=status.resets_at,
            )
        return status

    def record_attempt(self, job_id: int | None = None) -> int:
        """Write one attempt (ok is NULL while it is in flight) before the request is sent. Returns its row id.

        The cap is checked again inside the write lock, so two processes cannot both take the last request.
        """
        day = self.day()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            used = self._used(day)
            if used >= self.cap:
                raise QuotaExceeded(
                    f"no TTS requests left today ({used} of {self.cap}, local count); "
                    f"the count resets at {_when(self.resets_at())}",
                    scope="local",
                    resets_at=self.resets_at(),
                )
            cur = self.conn.execute(
                "INSERT INTO tts_usage (provider, model, day, job_id, ok, created_at, kind) "
                "VALUES (?, ?, ?, ?, NULL, ?, 'request')",
                (self.provider, self.model, day, job_id, self._stamp()),
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return int(cur.lastrowid)

    def last_request_at(self) -> dt.datetime | None:
        """When the latest attempt for this provider and model was written (any day), or None."""
        row = self.conn.execute(
            "SELECT created_at FROM tts_usage WHERE provider = ? AND model = ? AND kind = 'request' "
            "ORDER BY id DESC LIMIT 1",
            (self.provider, self.model),
        ).fetchone()
        return dt.datetime.fromisoformat(row[0]) if row else None

    def seconds_until_next(self, min_interval_s: float) -> float:
        """How long to wait so this request starts `min_interval_s` after the last one, also from an earlier job.

        Never more than `min_interval_s`, so a wall clock that moved back (or a stored time in the future) cannot
        make the job sleep for that whole gap.
        """
        last = self.last_request_at()
        if last is None:
            return 0.0
        gap = (last + dt.timedelta(seconds=min_interval_s) - self.clock.now()).total_seconds()
        return min(min_interval_s, max(0.0, gap))

    def finish(
        self,
        attempt_id: int,
        *,
        ok: bool,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cost_usd: float | None = None,
    ) -> None:
        self.conn.execute(
            "UPDATE tts_usage SET ok = ?, input_tokens = ?, output_tokens = ?, cost_usd = ? WHERE id = ?",
            (1 if ok else 0, input_tokens, output_tokens, cost_usd, attempt_id),
        )

    def mark_day_exhausted(self, job_id: int | None = None) -> None:
        """A per-day 429: today's count becomes the cap."""
        self.conn.execute(
            "INSERT INTO tts_usage (provider, model, day, job_id, ok, created_at, kind) "
            "VALUES (?, ?, ?, ?, 0, ?, 'day_exhausted')",
            (self.provider, self.model, self.day(), job_id, self._stamp()),
        )

    def _used(self, day: str) -> int:
        row = self.conn.execute(
            "SELECT SUM(kind = 'request'), MAX(kind = 'day_exhausted') FROM tts_usage "
            "WHERE provider = ? AND model = ? AND day = ?",
            (self.provider, self.model, day),
        ).fetchone()
        requests, exhausted = int(row[0] or 0), bool(row[1])
        return max(requests, self.cap) if exhausted else requests

    def _local_now(self) -> dt.datetime:
        return self.clock.now().astimezone(self.zone)

    def _stamp(self) -> str:
        return self.clock.now().astimezone(self.zone).isoformat(timespec="milliseconds")


def _when(moment: dt.datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M %Z")
