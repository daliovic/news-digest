"""The `source_proposals` table (spec 4.3 and 10): one row per candidate URL the source finder returned.

Statuses: `proposed` (the app check passed; waits for Accept or Reject), `accepted` (added to sources.json),
`rejected` (never proposed again) and `failed` (the app check refused it; a later search may check it again).
"""

import sqlite3
from dataclasses import dataclass

STATUSES = ("proposed", "accepted", "rejected", "failed")
KEPT = ("proposed", "accepted", "rejected")  # a URL in one of these is never checked or stored again


@dataclass(frozen=True)
class Proposal:
    id: int
    url: str
    feed_url: str | None
    title: str | None
    site_name: str
    area: str
    section: str
    language: str
    reason: str
    check_ok: bool
    check_detail: str
    items: int | None
    recent_items: int | None
    status: str
    job_id: int | None
    created_at: str
    decided_at: str | None

    @property
    def name(self) -> str:
        """The source name to use in sources.json: the feed's own title, else the site name."""
        return (self.title or "").strip() or self.site_name

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Proposal":
        return cls(**dict(row) | {"check_ok": bool(row["check_ok"])})


@dataclass(frozen=True)
class NewProposal:
    """What a finder job stores for one checked candidate."""

    url: str  # normalized
    feed_url: str | None
    title: str | None
    site_name: str
    area: str
    section: str
    language: str
    reason: str
    check_ok: bool
    check_detail: str
    items: int | None
    recent_items: int | None


def known(conn: sqlite3.Connection) -> dict[str, str]:
    """Every stored URL (normalized) with its status."""
    return {r["url"]: r["status"] for r in conn.execute("SELECT url, status FROM source_proposals")}


def known_feed_urls(conn: sqlite3.Connection) -> dict[str, str]:
    """The feed URLs (after redirects) of proposals that are pending, accepted or rejected, with their status. A
    rejected feed must not come back under another candidate URL that leads to it."""
    rows = conn.execute(
        "SELECT feed_url, status FROM source_proposals WHERE status IN ('proposed', 'accepted', 'rejected')"
    )
    return {r["feed_url"]: r["status"] for r in rows if r["feed_url"]}


def store(conn: sqlite3.Connection, p: NewProposal, *, job_id: int | None, now: str) -> str:
    """Insert a checked candidate as `proposed` (check passed) or `failed`. A URL stored as `failed` before is
    replaced (it was checked again); a URL that is proposed, accepted or rejected is never changed here.
    Returns the status the URL has afterwards."""
    status = "proposed" if p.check_ok else "failed"
    values = (
        p.feed_url,
        p.title,
        p.site_name,
        p.area,
        p.section,
        p.language,
        p.reason,
        int(p.check_ok),
        p.check_detail,
        p.items,
        p.recent_items,
        status,
        job_id,
        now,
    )
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT status FROM source_proposals WHERE url = ?", (p.url,)).fetchone()
        if row is not None and row["status"] in KEPT:
            conn.execute("COMMIT")
            return row["status"]
        if row is None:
            conn.execute(
                "INSERT INTO source_proposals (feed_url, title, site_name, area, section, language, reason, "
                "check_ok, check_detail, items, recent_items, status, job_id, created_at, url) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (*values, p.url),
            )
        else:
            conn.execute(
                "UPDATE source_proposals SET feed_url = ?, title = ?, site_name = ?, area = ?, section = ?, "
                "language = ?, reason = ?, check_ok = ?, check_detail = ?, items = ?, recent_items = ?, status = ?, "
                "job_id = ?, created_at = ?, decided_at = NULL WHERE url = ?",
                (*values, p.url),
            )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return status


def pending(conn: sqlite3.Connection) -> list[Proposal]:
    """Proposals that wait for Accept or Reject, oldest first."""
    rows = conn.execute("SELECT * FROM source_proposals WHERE status = 'proposed' ORDER BY id")
    return [Proposal.from_row(r) for r in rows]


def get(conn: sqlite3.Connection, proposal_id: int) -> Proposal | None:
    row = conn.execute("SELECT * FROM source_proposals WHERE id = ?", (proposal_id,)).fetchone()
    return Proposal.from_row(row) if row else None


def decide(conn: sqlite3.Connection, proposal_id: int, status: str, now: str) -> bool:
    """Mark a pending proposal `accepted` or `rejected`. False when it is not pending (or does not exist)."""
    if status not in ("accepted", "rejected"):
        raise ValueError(f"not a decision: {status!r}")
    cur = conn.execute(
        "UPDATE source_proposals SET status = ?, decided_at = ? WHERE id = ? AND status = 'proposed'",
        (status, now, proposal_id),
    )
    return cur.rowcount == 1
