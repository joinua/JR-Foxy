"""Persistence for the preventive inactivity outreach, without automatic sanctions.

Exactly one open inactivity episode per person. User responses have audit metadata
only: confidential free-form text is not written into the audit table.
"""

from __future__ import annotations

import time
from datetime import datetime
from zoneinfo import ZoneInfo

import aiosqlite

from app.core import db as core_db
from app.dao.clan_check import ClanCheckError

KYIV = ZoneInfo("Europe/Kyiv")
REASON_CATEGORIES = frozenset({
    "service", "health", "family", "work", "connectivity", "other"
})
CASE_STATES = frozenset({
    "preventive", "return_date_pending", "reason_pending",
    "return_verification_pending",
})


async def ensure_schema(db: aiosqlite.Connection) -> None:
    """Additive guards; this is the first release of these tables."""
    await db.executescript(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_clan_absence_open_episode
        ON clan_absence_cases(user_id) WHERE closed_at IS NULL;
        """
    )


async def create_preventive_cases(db: aiosqlite.Connection, check_id: int,
                                  now: int) -> None:
    """Called inside the same transaction that completes the check."""
    await db.execute(
        """
        INSERT OR IGNORE INTO clan_absence_cases(
            user_id, source_check_id, state, created_at, updated_at
        )
        SELECT user_id, check_id, 'preventive', ?, ?
        FROM clan_check_members
        WHERE check_id=? AND game_status='inactive'
        """,
        (now, now, check_id),
    )


async def recipients(check_id: int) -> list[dict]:
    """Only fresh, unanswered episodes from this check are mentioned publicly."""
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """
            SELECT m.user_id, m.nickname_snapshot, m.telegram_name_snapshot
            FROM clan_check_members m
            JOIN clan_absence_cases a
              ON a.user_id=m.user_id
             AND a.source_check_id=m.check_id
             AND a.closed_at IS NULL AND a.state='preventive'
            JOIN clan_checks c ON c.id=m.check_id AND c.status='completed'
            WHERE m.check_id=? AND m.game_status='inactive'
            ORDER BY COALESCE(m.nickname_snapshot,m.telegram_name_snapshot) COLLATE NOCASE,
                     m.user_id
            """,
            (check_id,),
        )
        return [dict(row) for row in await cur.fetchall()]


async def claim_outbox() -> dict | None:
    """Atomically claim one unsent publication. Never auto-retry uncertain sends."""
    now = int(time.time())
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            """
            SELECT o.* FROM clan_check_outbox o
            JOIN clan_checks c ON c.id=o.check_id
            WHERE o.status='pending' AND c.status='completed'
            ORDER BY o.id LIMIT 1
            """
        )
        row = await cur.fetchone()
        if not row:
            await db.commit()
            return None
        await db.execute(
            """
            UPDATE clan_check_outbox
            SET status='sending', attempt_count=attempt_count+1, updated_at=?
            WHERE id=? AND status='pending'
            """,
            (now, row["id"]),
        )
        await db.execute(
            "UPDATE clan_checks SET notification_status='sending' WHERE id=?",
            (row["check_id"],),
        )
        await db.commit()
        return dict(row)


async def settle_outbox(
    outbox_id: int, *, status: str,
    chat_id: int | None = None, message_id: int | None = None,
) -> None:
    if status not in ("sent", "uncertain", "failed", "skipped"):
        raise ValueError("Invalid publication result")
    now = int(time.time())
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            """
            UPDATE clan_check_outbox
            SET status=?, telegram_chat_id=?, telegram_message_id=?, updated_at=?
            WHERE id=? AND status='sending'
            """,
            (status, chat_id, message_id, now, outbox_id),
        )
        if cur.rowcount != 1:
            raise ClanCheckError("Publication was already settled or modified")
        await db.execute(
            """
            UPDATE clan_checks SET notification_status=?
            WHERE id=(SELECT check_id FROM clan_check_outbox WHERE id=?)
            """,
            ("not_needed" if status == "skipped" else status, outbox_id),
        )
        if status == "sent":
            from app.dao.clan_check_admin import schedule_preventive_response_deadlines

            cur = await db.execute(
                "SELECT check_id FROM clan_check_outbox WHERE id=?", (outbox_id,)
            )
            linked = await cur.fetchone()
            await schedule_preventive_response_deadlines(
                db, int(linked[0]), now=now
            )
        await db.commit()


async def recover_abandoned_sends(*, older_than: int = 300,
                                  now: int | None = None) -> int:
    """A crash between Telegram send and ACK cannot be retried safely."""
    moment = int(time.time()) if now is None else int(now)
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            """
            UPDATE clan_check_outbox
            SET status='uncertain', updated_at=?
            WHERE status='sending' AND updated_at <= ?
            RETURNING check_id
            """,
            (moment, moment - older_than),
        )
        ids = [r[0] for r in await cur.fetchall()]
        for check_id in ids:
            await db.execute(
                "UPDATE clan_checks SET notification_status='uncertain' WHERE id=?",
                (check_id,),
            )
        await db.commit()
        return len(ids)


async def get_own_case(check_id: int, user_id: int) -> dict | None:
    """Identity verified by caller's Telegram ID; stale old links are denied."""
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """
            SELECT a.* FROM clan_absence_cases a
            JOIN clan_check_members m ON m.check_id=? AND m.user_id=a.user_id
            JOIN clan_checks c ON c.id=m.check_id AND c.status='completed'
            WHERE a.user_id=? AND a.closed_at IS NULL
              AND m.game_status='inactive'
              AND NOT EXISTS (
                  SELECT 1 FROM clan_check_members newer
                  JOIN clan_checks newer_check ON newer_check.id=newer.check_id
                  WHERE newer.user_id=m.user_id
                    AND newer_check.status='completed'
                    AND newer_check.finished_at>c.finished_at
                    AND newer.game_status != 'inactive'
              )
            ORDER BY a.id DESC LIMIT 1
            """,
            (check_id, user_id),
        )
        row = await cur.fetchone()
        return dict(row) if row else None


async def submit_response(
    check_id: int, user_id: int, *,
    kind: str,
    proposed_return_at: int | None = None,
    category: str | None = None,
    explanation: str | None = None,
    now: int | None = None,
) -> dict:
    """Upsert a response to the same inactivity episode; no silent sanction."""
    if kind not in ("date", "reason", "returned"):
        raise ValueError("Invalid response")
    if kind == "date" and (proposed_return_at is None or
                           not isinstance(proposed_return_at, int)):
        raise ValueError("Missing return date")
    if kind == "reason" and category not in REASON_CATEGORIES:
        raise ValueError("Invalid reason category")
    if explanation is not None and len(explanation.strip()) > 500:
        raise ValueError("Explanation is too long")
    moment = int(time.time()) if now is None else int(now)
    new_state = {
        "date": "return_date_pending",
        "reason": "reason_pending",
        "returned": "return_verification_pending",
    }[kind]
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            """
            SELECT a.*, m.game_status, c.status AS check_status
            FROM clan_absence_cases a
            JOIN clan_check_members m ON m.user_id=a.user_id AND m.check_id=?
            JOIN clan_checks c ON c.id=m.check_id
            WHERE a.user_id=? AND a.closed_at IS NULL
              AND NOT EXISTS (
                  SELECT 1 FROM clan_check_members newer
                  JOIN clan_checks nc ON nc.id=newer.check_id
                  WHERE newer.user_id=a.user_id AND nc.status='completed'
                    AND nc.finished_at>c.finished_at
                    AND newer.game_status!='inactive'
              )
            ORDER BY a.id DESC LIMIT 1
            """,
            (check_id, user_id),
        )
        row = await cur.fetchone()
        if (not row or row["check_status"] != "completed"
                or row["game_status"] != "inactive"):
            raise ClanCheckError("Для цього профілю немає актуальної заявки.")
        # A fresh answer supersedes pending checkpoints from an older request.
        await db.execute(
            """
            UPDATE clan_check_tasks SET status='cancelled',closed_at=?
            WHERE case_id=? AND status='pending'
            """,
            (moment, row["id"]),
        )
        cur = await db.execute(
            """
            UPDATE clan_absence_cases SET
                state=?, category=?, explanation=?,
                proposed_return_at=?, approved_return_at=NULL,
                approved_by=NULL, next_contact_at=NULL,
                reviewed_by=NULL,reviewed_at=NULL,updated_at=?,
                task_epoch=task_epoch+1
            WHERE id=? AND closed_at IS NULL
            """,
            (
                new_state,
                category if kind=="reason" else None,
                explanation.strip() if kind=="reason" and explanation else None,
                proposed_return_at if kind=="date" else None,
                moment, row["id"],
            ),
        )
        if cur.rowcount != 1:
            raise ClanCheckError("Ця заявка вже закрита.")
        await db.execute(
            """
            INSERT INTO clan_check_audit(
                check_id,user_id,actor_id,action,old_value,new_value,created_at
            ) VALUES (?,?,?,'member_response',?,?,?)
            """,
            (check_id, user_id, user_id, row["state"], new_state, moment),
        )
        from app.dao.clan_check_formal import note_member_response

        # Mark an actual late or timely answer in the formal process atomically.
        await note_member_response(db, int(row["id"]), moment)
        from app.dao.clan_check_admin import schedule_review_tasks

        await schedule_review_tasks(
            db, int(row["id"]), now=moment, epoch=int(row["task_epoch"]) + 1
        )
        await db.commit()
        cur = await db.execute(
            "SELECT * FROM clan_absence_cases WHERE id=?", (row["id"],)
        )
        return dict(await cur.fetchone())


async def audit_rejected_attachment(check_id: int, user_id: int,
                                    *, deleted: bool) -> None:
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO clan_check_audit(
                check_id,user_id,actor_id,action,created_at,detail
            ) VALUES (?,?,?,'attachment_rejected',?,?)
            """,
            (
                check_id, user_id, user_id, int(time.time()),
                "deleted" if deleted else "deletion_failed",
            ),
        )
        await db.commit()


async def list_pending_cases(limit: int = 10, offset: int = 0) -> list[dict]:
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """
            SELECT a.id, a.user_id, a.state, a.category,
                   a.proposed_return_at, a.updated_at,
                   p.game_nickname, p.telegram_full_name,
                   a.responsible_admin_id
            FROM clan_absence_cases a
            LEFT JOIN profiles p ON p.user_id=a.user_id
            WHERE a.closed_at IS NULL AND a.state != 'preventive'
            ORDER BY a.updated_at DESC, a.id DESC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        )
        return [dict(x) for x in await cur.fetchall()]


async def get_case_for_admin(case_id: int, actor_id: int,
                             actor_level: int) -> dict | None:
    if actor_level < 2:
        return None
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM clan_absence_cases WHERE id=?", (case_id,)
        )
        row = await cur.fetchone()
        if not row:
            return None
        case = dict(row)
        if actor_level < 3 and case["responsible_admin_id"] != actor_id:
            case["explanation"] = None
            case["category"] = None
        return case
