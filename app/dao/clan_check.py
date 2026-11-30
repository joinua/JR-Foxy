"""Persistent foundation for joint CODM ↔ Telegram clan reconciliations.

CODM roster and last login are manually verified by admins. Telegram membership
is a separate observation and must never be inferred from profile existence.
No disciplinary decisions are made in this module.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import aiosqlite

from app.core import db as core_db
from app.dao.profile_dao import list_profiles_for_audit


KYIV_TZ = ZoneInfo("Europe/Kyiv")
GAME_STATUSES = frozenset({"present", "inactive", "absent"})
TELEGRAM_STATUSES = frozenset({"member", "absent", "unknown"})


class ClanCheckError(Exception):
    """Invalid check transition or conflicting concurrent edit."""


class CooldownError(ClanCheckError):
    def __init__(self, available_at: int):
        super().__init__("A new reconciliation is not yet allowed")
        self.available_at = available_at


async def ensure_schema(db: aiosqlite.Connection) -> None:
    """Create additive tables and indexes. Never rewrite existing profiles."""
    await db.executescript(
        """
        CREATE TABLE IF NOT EXISTS clan_checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            status TEXT NOT NULL DEFAULT 'active'
                CHECK(status IN ('active', 'completed', 'cancelled')),
            started_by INTEGER NOT NULL,
            started_at INTEGER NOT NULL,
            finished_at INTEGER,
            finished_by INTEGER,
            cancelled_at INTEGER,
            cancelled_by INTEGER,
            cancel_reason TEXT,
            notification_status TEXT NOT NULL DEFAULT 'not_due'
                CHECK(notification_status IN (
                    'not_due', 'pending', 'sending', 'uncertain',
                    'sent', 'not_needed', 'failed'
                ))
        );
        CREATE UNIQUE INDEX IF NOT EXISTS uq_clan_check_active
            ON clan_checks(status) WHERE status='active';
        CREATE INDEX IF NOT EXISTS idx_clan_checks_finished
            ON clan_checks(status, finished_at DESC);

        CREATE TABLE IF NOT EXISTS clan_check_members (
            check_id INTEGER NOT NULL REFERENCES clan_checks(id),
            user_id INTEGER NOT NULL,
            nickname_snapshot TEXT,
            codm_uid_snapshot TEXT,
            telegram_username_snapshot TEXT,
            telegram_name_snapshot TEXT,
            game_status TEXT NOT NULL DEFAULT 'unchecked'
                CHECK(game_status IN ('unchecked', 'present', 'inactive', 'absent')),
            telegram_status TEXT NOT NULL DEFAULT 'unknown'
                CHECK(telegram_status IN ('unknown', 'member', 'absent')),
            telegram_checked_at INTEGER,
            checked_by INTEGER,
            checked_at INTEGER,
            version INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(check_id, user_id)
        );
        CREATE INDEX IF NOT EXISTS idx_clan_check_members_status
            ON clan_check_members(check_id, game_status);

        CREATE TABLE IF NOT EXISTS clan_check_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            check_id INTEGER REFERENCES clan_checks(id),
            user_id INTEGER,
            actor_id INTEGER,
            action TEXT NOT NULL,
            old_value TEXT,
            new_value TEXT,
            created_at INTEGER NOT NULL,
            detail TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_clan_check_audit_case
            ON clan_check_audit(check_id, created_at);

        CREATE TABLE IF NOT EXISTS clan_absence_cases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            source_check_id INTEGER REFERENCES clan_checks(id),
            state TEXT NOT NULL DEFAULT 'preventive',
            category TEXT,
            explanation TEXT,
            proposed_return_at INTEGER,
            approved_return_at INTEGER,
            next_contact_at INTEGER,
            responsible_admin_id INTEGER,
            approved_by INTEGER,
            formal_notice_at INTEGER,
            formal_response_due_at INTEGER,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            closed_at INTEGER,
            closed_reason TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_clan_absence_user_state
            ON clan_absence_cases(user_id, state);
        CREATE INDEX IF NOT EXISTS idx_clan_absence_due
            ON clan_absence_cases(state, next_contact_at);

        CREATE TABLE IF NOT EXISTS clan_check_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            case_id INTEGER REFERENCES clan_absence_cases(id),
            check_id INTEGER REFERENCES clan_checks(id),
            task_type TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending', 'sending', 'done', 'uncertain', 'cancelled')),
            due_at INTEGER NOT NULL,
            responsible_id INTEGER,
            dedupe_key TEXT NOT NULL UNIQUE,
            created_at INTEGER NOT NULL,
            closed_at INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_clan_check_tasks_due
            ON clan_check_tasks(status, due_at);

        CREATE TABLE IF NOT EXISTS clan_check_outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            check_id INTEGER NOT NULL REFERENCES clan_checks(id),
            kind TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending', 'sending', 'uncertain', 'sent', 'failed', 'skipped')),
            attempt_count INTEGER NOT NULL DEFAULT 0,
            telegram_chat_id INTEGER,
            telegram_message_id INTEGER,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            UNIQUE(check_id, kind)
        );
        """
    )


def _record(row: aiosqlite.Row | None) -> dict | None:
    return dict(row) if row is not None else None


def _next_allowed(last_finished: int) -> int:
    end = datetime.fromtimestamp(last_finished, KYIV_TZ)
    return int((end + timedelta(days=7)).timestamp())


async def get_active_check() -> dict | None:
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM clan_checks WHERE status='active' LIMIT 1"
        )
        return _record(await cur.fetchone())


async def get_check(check_id: int) -> dict | None:
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM clan_checks WHERE id=?", (check_id,))
        return _record(await cur.fetchone())


async def start_or_resume(actor_id: int, *, is_leader: bool = False,
                          now: int | None = None) -> tuple[dict, bool]:
    """Atomic single-active-check reservation and 7-calendar-day cooldown."""
    snapshot = await list_profiles_for_audit()
    if not snapshot:
        raise ClanCheckError("Немає відомих профілів для звірки.")
    moment = int(time.time()) if now is None else int(now)
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT * FROM clan_checks WHERE status='active'")
        existing = await cur.fetchone()
        if existing:
            return dict(existing), False

        cur = await db.execute(
            "SELECT finished_at FROM clan_checks WHERE status='completed' "
            "ORDER BY finished_at DESC LIMIT 1"
        )
        previous = await cur.fetchone()
        if previous and previous[0] is not None:
            available = _next_allowed(int(previous[0]))
            if moment < available and not is_leader:
                raise CooldownError(available)

        cur = await db.execute(
            "INSERT INTO clan_checks(started_by,started_at) VALUES (?,?)",
            (actor_id, moment),
        )
        check_id = int(cur.lastrowid)
        deduped = {int(r["user_id"]): r for r in snapshot if r.get("user_id") is not None}
        for user_id, row in deduped.items():
            name = row.get("telegram_full_name") or " ".join(
                p for p in (row.get("call_first_name"), row.get("call_last_name")) if p
            ).strip()
            await db.execute(
                """
                INSERT INTO clan_check_members (
                    check_id, user_id, nickname_snapshot, codm_uid_snapshot,
                    telegram_username_snapshot, telegram_name_snapshot
                ) VALUES (?,?,?,?,?,?)
                """,
                (
                    check_id, user_id, row.get("game_nickname"), row.get("codm_uid"),
                    row.get("telegram_username") or row.get("call_username"), name,
                ),
            )
        await db.execute(
            """
            INSERT INTO clan_check_audit
                (check_id,actor_id,action,created_at,detail)
            VALUES (?,?,'started',?,?)
            """,
            (check_id, actor_id, moment, f"members={len(deduped)}"),
        )
        await db.commit()
        cur = await db.execute("SELECT * FROM clan_checks WHERE id=?", (check_id,))
        return dict(await cur.fetchone()), True


async def list_members(check_id: int, *, offset: int = 0,
                       limit: int = 10) -> list[dict]:
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """
            SELECT * FROM clan_check_members WHERE check_id=?
            ORDER BY CASE WHEN NULLIF(TRIM(nickname_snapshot),'') IS NULL
                THEN 1 ELSE 0 END,
                nickname_snapshot COLLATE NOCASE, user_id
            LIMIT ? OFFSET ?
            """,
            (check_id, limit, offset),
        )
        return [dict(row) for row in await cur.fetchall()]


async def get_member(check_id: int, user_id: int) -> dict | None:
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM clan_check_members WHERE check_id=? AND user_id=?",
            (check_id, user_id),
        )
        return _record(await cur.fetchone())


async def summary(check_id: int) -> dict:
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        cur = await db.execute(
            """
            SELECT COUNT(*),
              SUM(CASE WHEN game_status='unchecked' THEN 1 ELSE 0 END),
              SUM(CASE WHEN game_status='present' THEN 1 ELSE 0 END),
              SUM(CASE WHEN game_status='inactive' THEN 1 ELSE 0 END),
              SUM(CASE WHEN game_status='absent' THEN 1 ELSE 0 END),
              SUM(CASE WHEN telegram_status='member' THEN 1 ELSE 0 END),
              SUM(CASE WHEN telegram_status='absent' THEN 1 ELSE 0 END),
              SUM(CASE WHEN telegram_status='unknown' THEN 1 ELSE 0 END)
            FROM clan_check_members WHERE check_id=?
            """,
            (check_id,),
        )
        row = await cur.fetchone()
        keys = ("total", "unchecked", "present", "inactive", "absent",
                "tg_member", "tg_absent", "tg_unknown")
        return dict(zip(keys, (int(x or 0) for x in row)))


async def record_game_status(
    check_id: int, user_id: int, status: str, actor_id: int, *,
    expected_version: int, now: int | None = None
) -> dict:
    """CAS update; only the original verifier can correct a completed choice."""
    if status not in GAME_STATUSES:
        raise ValueError("Invalid CODM status")
    moment = int(time.time()) if now is None else int(now)
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            """SELECT m.*, c.status AS check_status
               FROM clan_check_members m JOIN clan_checks c ON c.id=m.check_id
               WHERE m.check_id=? AND m.user_id=?""",
            (check_id, user_id),
        )
        row = await cur.fetchone()
        if not row or row["check_status"] != "active":
            raise ClanCheckError("Звірка вже недоступна для редагування.")
        if row["version"] != expected_version:
            raise ClanCheckError("Статус уже оновлено іншим адміністратором.")
        previous = row["game_status"]
        if previous != "unchecked" and row["checked_by"] != actor_id:
            raise ClanCheckError("Виправити позначку може лише її автор.")
        if previous == status:
            return dict(row)
        cur = await db.execute(
            """
            UPDATE clan_check_members
            SET game_status=?, checked_by=?, checked_at=?, version=version+1
            WHERE check_id=? AND user_id=? AND version=?
            """,
            (status, actor_id, moment, check_id, user_id, expected_version),
        )
        if cur.rowcount != 1:
            raise ClanCheckError("Статус змінився під час перевірки.")
        await db.execute(
            """
            INSERT INTO clan_check_audit(
                check_id,user_id,actor_id,action,old_value,new_value,created_at
            ) VALUES (?,?,?,'game_status',?,?,?)
            """,
            (check_id, user_id, actor_id, previous, status, moment),
        )
        await db.commit()
        cur = await db.execute(
            "SELECT * FROM clan_check_members WHERE check_id=? AND user_id=?",
            (check_id, user_id),
        )
        return dict(await cur.fetchone())


async def record_telegram_status(
    check_id: int, user_id: int, status: str, actor_id: int, *,
    now: int | None = None
) -> None:
    if status not in TELEGRAM_STATUSES:
        raise ValueError("Invalid Telegram status")
    moment = int(time.time()) if now is None else int(now)
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            """SELECT m.telegram_status, c.status FROM clan_check_members m
               JOIN clan_checks c ON c.id=m.check_id
               WHERE m.check_id=? AND m.user_id=?""",
            (check_id, user_id),
        )
        row = await cur.fetchone()
        if not row or row[1] != "active":
            raise ClanCheckError("Звірка вже недоступна для редагування.")
        await db.execute(
            """
            UPDATE clan_check_members
            SET telegram_status=?, telegram_checked_at=?
            WHERE check_id=? AND user_id=?
            """,
            (status, moment, check_id, user_id),
        )
        await db.execute(
            """
            INSERT INTO clan_check_audit(
                check_id,user_id,actor_id,action,old_value,new_value,created_at
            ) VALUES (?,?,?,'telegram_status',?,?,?)
            """,
            (check_id, user_id, actor_id, row[0], status, moment),
        )
        await db.commit()


async def correct_nickname(
    check_id: int, user_id: int, nickname: str, actor_id: int
) -> None:
    """Correct check snapshot and existing profile together, preserving identity."""
    nickname = nickname.strip()
    if not 1 <= len(nickname) <= 64:
        raise ValueError("Nickname must be 1..64 characters")
    moment = int(time.time())
    iso_now = datetime.fromtimestamp(moment, KYIV_TZ).isoformat()
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            """SELECT m.nickname_snapshot, c.status FROM clan_check_members m
               JOIN clan_checks c ON c.id=m.check_id
               WHERE m.check_id=? AND m.user_id=?""",
            (check_id, user_id),
        )
        row = await cur.fetchone()
        if not row or row[1] != "active":
            raise ClanCheckError("Редагування доступне лише під час звірки.")
        await db.execute(
            """
            INSERT OR IGNORE INTO profiles (user_id,created_at,updated_at)
            VALUES (?,?,?)
            """,
            (user_id, iso_now, iso_now),
        )
        await db.execute(
            """
            UPDATE profiles SET game_nickname=?, nickname_updated_at=?, updated_at=?
            WHERE user_id=?
            """,
            (nickname, iso_now, iso_now, user_id),
        )
        await db.execute(
            "UPDATE clan_check_members SET nickname_snapshot=? WHERE check_id=? AND user_id=?",
            (nickname, check_id, user_id),
        )
        await db.execute(
            """
            INSERT INTO clan_check_audit(
                check_id,user_id,actor_id,action,old_value,new_value,created_at
            ) VALUES (?,?,?,'nickname_corrected',?,?,?)
            """,
            (check_id, user_id, actor_id, row[0], nickname, moment),
        )
        await db.commit()


async def finish_check(check_id: int, actor_id: int, *, now: int | None = None) -> dict:
    """Finish once; reserve at most one publication (delivery runs separately)."""
    moment = int(time.time()) if now is None else int(now)
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT * FROM clan_checks WHERE id=?", (check_id,))
        check = await cur.fetchone()
        if not check or check["status"] != "active":
            raise ClanCheckError("Звірка вже завершена або скасована.")
        cur = await db.execute(
            "SELECT COUNT(*) FROM clan_check_members "
            "WHERE check_id=? AND game_status='unchecked'",
            (check_id,),
        )
        if (await cur.fetchone())[0]:
            raise ClanCheckError("Перед завершенням перевірте кожного учасника.")
        cur = await db.execute(
            "SELECT COUNT(*) FROM clan_check_members "
            "WHERE check_id=? AND game_status='inactive'",
            (check_id,),
        )
        inactive = int((await cur.fetchone())[0])
        notification = "pending" if inactive else "not_needed"
        await db.execute(
            """UPDATE clan_checks
               SET status='completed',finished_at=?,finished_by=?,notification_status=?
               WHERE id=?""",
            (moment, actor_id, notification, check_id),
        )
        if inactive:
            # The initial invitation and the open episode are committed atomically.
            from app.dao.clan_check_responses import create_preventive_cases
            await create_preventive_cases(db, check_id, moment)
            cur = await db.execute(
                """SELECT COUNT(*) FROM clan_absence_cases
                   WHERE source_check_id=? AND state='preventive' AND closed_at IS NULL""",
                (check_id,),
            )
            newly_unanswered = int((await cur.fetchone())[0])
            if not newly_unanswered:
                notification = "not_needed"
                await db.execute(
                    "UPDATE clan_checks SET notification_status='not_needed' WHERE id=?",
                    (check_id,),
                )
        if notification == "pending":
            await db.execute(
                """INSERT OR IGNORE INTO clan_check_outbox
                   (check_id,kind,created_at,updated_at)
                   VALUES (?,'inactive_group_reminder',?,?)""",
                (check_id, moment, moment),
            )
        await db.execute(
            """INSERT INTO clan_check_audit(check_id,actor_id,action,created_at)
               VALUES (?,?,'completed',?)""",
            (check_id, actor_id, moment),
        )
        await db.commit()
        cur = await db.execute("SELECT * FROM clan_checks WHERE id=?", (check_id,))
        return dict(await cur.fetchone())


async def cancel_check(
    check_id: int, actor_id: int, *, actor_is_leader: bool, reason: str
) -> None:
    """Only the leader can cancel; do not erase snapshots or independent cases."""
    if not actor_is_leader:
        raise ClanCheckError("Скасувати звірку може лише лідер.")
    reason = reason.strip()
    if not reason:
        raise ValueError("Потрібна причина скасування.")
    moment = int(time.time())
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            """UPDATE clan_checks SET status='cancelled',cancelled_by=?,
               cancelled_at=?,cancel_reason=?
               WHERE id=? AND status='active'""",
            (actor_id, moment, reason, check_id),
        )
        if cur.rowcount != 1:
            raise ClanCheckError("Немає активної звірки для скасування.")
        await db.execute(
            """INSERT INTO clan_check_audit
               (check_id,actor_id,action,created_at,detail)
               VALUES (?,?,'cancelled',?,?)""",
            (check_id, actor_id, moment, reason),
        )
        await db.commit()
