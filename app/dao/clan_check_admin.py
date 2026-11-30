"""Administrative decisions and recoverable oversight tasks for ClanCheck.

No operation in this module issues or invokes disciplinary warnings.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, time as clock_time
from zoneinfo import ZoneInfo

import aiosqlite

from app.core import db as core_db
from app.dao.clan_check import ClanCheckError

KYIV = ZoneInfo("Europe/Kyiv")
DAY = 86400


def _ts_at_10(timestamp: int) -> int:
    day = datetime.fromtimestamp(timestamp, KYIV).date()
    return int(datetime.combine(day, clock_time(10, 0), KYIV).timestamp())


async def ensure_schema(db: aiosqlite.Connection) -> None:
    """Add fields on deployments that may already contain staged check tables."""
    task_cols = await db.execute("PRAGMA table_info(clan_check_tasks)")
    task_fields = {row[1] for row in await task_cols.fetchall()}
    if "claimed_at" not in task_fields:
        await db.execute("ALTER TABLE clan_check_tasks ADD COLUMN claimed_at INTEGER")
    cur = await db.execute("PRAGMA table_info(clan_absence_cases)")
    fields = {row[1] for row in await cur.fetchall()}
    for name, definition in {
        "response_due_at": "INTEGER",
        "reviewed_at": "INTEGER",
        "reviewed_by": "INTEGER",
        "last_contact_at": "INTEGER",
        "task_epoch": "INTEGER NOT NULL DEFAULT 0",
    }.items():
        if name not in fields:
            await db.execute(
                f"ALTER TABLE clan_absence_cases ADD COLUMN {name} {definition}"
            )


async def _schedule(db: aiosqlite.Connection, case_id: int,
                    name: str, due_at: int, *, key: str, now: int) -> None:
    await db.execute(
        """
        INSERT OR IGNORE INTO clan_check_tasks(
            case_id,task_type,due_at,dedupe_key,created_at
        ) VALUES(?,?,?,?,?)
        """,
        (case_id, name, due_at, key, now),
    )


async def schedule_review_tasks(db: aiosqlite.Connection, case_id: int,
                                *, now: int, epoch: int) -> None:
    """Called in the same transaction as the participant's updated response."""
    await db.execute(
        """
        UPDATE clan_check_tasks SET status='cancelled',closed_at=?
        WHERE case_id=? AND status='pending' AND task_type LIKE 'review_%'
        """,
        (now, case_id),
    )
    for hours in (24, 72):
        await _schedule(
            db, case_id, f"review_{hours}h", now + hours * 3600,
            key=f"case:{case_id}:review:{epoch}:{hours}", now=now,
        )


async def schedule_preventive_response_deadlines(
    db: aiosqlite.Connection, check_id: int, *, now: int
) -> None:
    """Seven calendar days start only after the bot knows its post was sent."""
    cur = await db.execute(
        """
        SELECT id FROM clan_absence_cases
        WHERE source_check_id=? AND closed_at IS NULL AND state='preventive'
        """,
        (check_id,),
    )
    case_ids = [int(row[0]) for row in await cur.fetchall()]
    # Calendar days preserve Kyiv wall time across DST, unlike 7*86400 seconds.
    due = int((datetime.fromtimestamp(now, KYIV) + timedelta(days=7)).timestamp())
    for case_id in case_ids:
        await db.execute(
            """
            UPDATE clan_absence_cases SET response_due_at=?
            WHERE id=? AND response_due_at IS NULL
            """,
            (due, case_id),
        )
        await _schedule(
            db, case_id, "preventive_response_due", due,
            key=f"case:{case_id}:preventive:{check_id}", now=now,
        )


async def _load_open(db: aiosqlite.Connection, case_id: int) -> aiosqlite.Row:
    db.row_factory = aiosqlite.Row
    cur = await db.execute(
        "SELECT * FROM clan_absence_cases WHERE id=? AND closed_at IS NULL",
        (case_id,),
    )
    case = await cur.fetchone()
    if not case:
        raise ClanCheckError("Справу закрито або не знайдено.")
    return case


async def _close_pending_tasks(db: aiosqlite.Connection, case_id: int,
                               now: int) -> None:
    await db.execute(
        """
        UPDATE clan_check_tasks
        SET status='cancelled',closed_at=?
        WHERE case_id=? AND status='pending'
        """,
        (now, case_id),
    )


async def approve_return_date(
    case_id: int, actor_id: int, actor_level: int, *,
    now: int | None = None,
) -> dict:
    if actor_level < 3:
        raise ClanCheckError("Погоджувати дати можуть лише рівні 3–4.")
    moment = int(time.time()) if now is None else int(now)
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await _load_open(db, case_id)
        if row["state"] != "return_date_pending" or not row["proposed_return_at"]:
            raise ClanCheckError("Немає актуальної дати для погодження.")
        requested = int(row["proposed_return_at"])
        if datetime.fromtimestamp(requested, KYIV).date() < datetime.fromtimestamp(moment, KYIV).date():
            raise ClanCheckError("Запропонована дата минула. Потрібна нова дата.")
        due = max(moment, _ts_at_10(requested))
        await _close_pending_tasks(db, case_id, moment)
        await db.execute(
            """
            UPDATE clan_absence_cases SET state='approved_absence',
              approved_return_at=?,next_contact_at=?,approved_by=?,
              reviewed_by=?,reviewed_at=?,updated_at=?,
              task_epoch=task_epoch+1
            WHERE id=?
            """,
            (requested, due, actor_id, actor_id, moment, moment, case_id),
        )
        for name, offset in (("approved_return_due", 0),
                             ("approved_return_followup_24h", DAY),
                             ("approved_return_followup_72h", 3 * DAY)):
            await _schedule(
                db, case_id, name, due + offset,
                key=f"case:{case_id}:return:{int(row['task_epoch'])+1}:{name}", now=moment,
            )
        await db.execute(
            """
            INSERT INTO clan_check_audit(
                check_id,user_id,actor_id,action,old_value,new_value,created_at
            ) VALUES (?,?,?,'approve_return_date',?,?,?)
            """,
            (row["source_check_id"], row["user_id"], actor_id,
             row["state"], "approved_absence", moment),
        )
        await db.commit()
        cur = await db.execute("SELECT * FROM clan_absence_cases WHERE id=?", (case_id,))
        return dict(await cur.fetchone())


async def approve_reason(
    case_id: int, actor_id: int, actor_level: int,
    *, next_contact_at: int, now: int | None = None,
) -> dict:
    """Next contact date is not a forced return date."""
    if actor_level < 3:
        raise ClanCheckError("Погоджувати причини можуть лише рівні 3–4.")
    moment = int(time.time()) if now is None else int(now)
    if datetime.fromtimestamp(next_contact_at, KYIV).date() < datetime.fromtimestamp(moment, KYIV).date():
        raise ClanCheckError("Дата наступного контакту не може бути в минулому.")
    due = max(moment, _ts_at_10(next_contact_at))
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await _load_open(db, case_id)
        if row["state"] != "reason_pending" or not row["category"]:
            raise ClanCheckError("Немає актуальної причини для погодження.")
        await _close_pending_tasks(db, case_id, moment)
        await db.execute(
            """
            UPDATE clan_absence_cases SET state='approved_absence',
              approved_return_at=NULL, next_contact_at=?,approved_by=?,
              reviewed_by=?,reviewed_at=?,updated_at=?,
              task_epoch=task_epoch+1
            WHERE id=?
            """,
            (due, actor_id, actor_id, moment, moment, case_id),
        )
        seven_calendar_days = int(
            (datetime.fromtimestamp(due, KYIV) + timedelta(days=7)).timestamp()
        )
        for name, scheduled in (("approved_contact_due", due),
                                ("approved_contact_followup_72h", due + 3*DAY),
                                ("approved_contact_escalation_7d", seven_calendar_days)):
            await _schedule(
                db, case_id, name, scheduled,
                key=f"case:{case_id}:contact:{int(row['task_epoch'])+1}:{name}", now=moment,
            )
        await db.execute(
            """
            INSERT INTO clan_check_audit(
                check_id,user_id,actor_id,action,old_value,new_value,created_at
            ) VALUES (?,?,?,'approve_reason',?,?,?)
            """,
            (row["source_check_id"], row["user_id"], actor_id,
             row["state"], "approved_absence", moment),
        )
        await db.commit()
        cur = await db.execute("SELECT * FROM clan_absence_cases WHERE id=?", (case_id,))
        return dict(await cur.fetchone())


async def confirm_codm_return(
    case_id: int, actor_id: int, actor_level: int, *, now: int | None = None
) -> dict:
    """Operator explicitly observed CODM return; Telegram claim alone is insufficient."""
    if actor_level < 2:
        raise ClanCheckError("Підтверджувати CODM можуть лише рівні 2–4.")
    moment = int(time.time()) if now is None else int(now)
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await _load_open(db, case_id)
        if row["state"] not in (
            "return_verification_pending", "return_recheck_pending",
            "approved_absence",
        ):
            raise ClanCheckError("Спочатку потрібне звернення про повернення або дата перевірки.")
        await db.execute(
            """
            UPDATE clan_absence_cases SET state='closed',
                closed_at=?, closed_reason='codm_verified_return',
                reviewed_by=?,reviewed_at=?,updated_at=?
            WHERE id=? AND closed_at IS NULL
            """,
            (moment, actor_id, moment, moment, case_id),
        )
        await _close_pending_tasks(db, case_id, moment)
        await db.execute(
            """
            INSERT INTO clan_check_audit(
                check_id,user_id,actor_id,action,old_value,new_value,created_at
            ) VALUES (?,?,?,'codm_return_verified',?,?,?)
            """,
            (row["source_check_id"], row["user_id"], actor_id,
             row["state"], "closed", moment),
        )
        await db.commit()
        cur = await db.execute("SELECT * FROM clan_absence_cases WHERE id=?", (case_id,))
        return dict(await cur.fetchone())


async def request_codm_recheck(
    case_id: int, actor_id: int, actor_level: int, *, now: int | None = None
) -> dict:
    """A failed verification keeps the episode open; no WARN is issued."""
    if actor_level < 2:
        raise ClanCheckError("Перевіряти CODM можуть лише рівні 2–4.")
    moment = int(time.time()) if now is None else int(now)
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await _load_open(db, case_id)
        if row["state"] not in ("return_verification_pending", "return_recheck_pending"):
            raise ClanCheckError("Спочатку потрібне повідомлення учасника про повернення.")
        await _close_pending_tasks(db, case_id, moment)
        await db.execute(
            "UPDATE clan_absence_cases SET state='return_recheck_pending',updated_at=?,task_epoch=task_epoch+1 WHERE id=?",
            (moment, case_id),
        )
        for hours in (24, 72):
            await _schedule(
                db, case_id, f"verify_recheck_{hours}h", moment + hours * 3600,
                key=f"case:{case_id}:verify:{int(row['task_epoch'])+1}:{hours}", now=moment,
            )
        await db.execute(
            """
            INSERT INTO clan_check_audit(
                check_id,user_id,actor_id,action,old_value,new_value,created_at
            ) VALUES (?,?,?,'codm_return_not_confirmed',?,?,?)
            """,
            (row["source_check_id"], row["user_id"], actor_id,
             row["state"], "return_recheck_pending", moment),
        )
        await db.commit()
        cur = await db.execute("SELECT * FROM clan_absence_cases WHERE id=?", (case_id,))
        return dict(await cur.fetchone())


async def confirm_contact(
    case_id: int, actor_id: int, actor_level: int, *, now: int | None = None
) -> dict:
    """Contact restored != returned to the game; approval remains unchanged."""
    if actor_level < 2:
        raise ClanCheckError("Підтвердження контакту доступне рівням 2–4.")
    moment = int(time.time()) if now is None else int(now)
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await _load_open(db, case_id)
        if row["state"] != "approved_absence" or row["approved_return_at"] is not None:
            raise ClanCheckError("Справу не переведено в режим погодженої причини.")
        await _close_pending_tasks(db, case_id, moment)
        await db.execute(
            """
            UPDATE clan_absence_cases
               SET last_contact_at=?,next_contact_at=NULL,updated_at=?
            WHERE id=?
            """,
            (moment, moment, case_id),
        )
        await db.execute(
            """
            INSERT INTO clan_check_audit(
                check_id,user_id,actor_id,action,old_value,new_value,created_at
            ) VALUES (?,?,?,'contact_restored',?,? ,?)
            """,
            (row["source_check_id"], row["user_id"], actor_id, "pending", "confirmed", moment),
        )
        await db.commit()
        cur = await db.execute("SELECT * FROM clan_absence_cases WHERE id=?", (case_id,))
        return dict(await cur.fetchone())


async def promote_preventive_recheck(case_id: int, *, now: int | None = None) -> bool:
    """Seven days without response => administrative recheck, never a formal notice."""
    moment = int(time.time()) if now is None else int(now)
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        cur = await db.execute(
            """
            UPDATE clan_absence_cases SET state='preventive_recheck',updated_at=?
            WHERE id=? AND state='preventive' AND closed_at IS NULL
              AND response_due_at IS NOT NULL AND response_due_at<=?
            """,
            (moment, case_id, moment),
        )
        await db.commit()
        return cur.rowcount == 1


async def claim_due_task(*, now: int | None = None) -> dict | None:
    moment = int(time.time()) if now is None else int(now)
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            """
            SELECT * FROM clan_check_tasks
            WHERE status='pending' AND due_at<=?
            ORDER BY due_at,id LIMIT 1
            """,
            (moment,),
        )
        task = await cur.fetchone()
        if not task:
            await db.commit()
            return None
        await db.execute(
            "UPDATE clan_check_tasks SET status='sending',claimed_at=? WHERE id=? AND status='pending'",
            (moment, task["id"]),
        )
        await db.commit()
        return dict(task)


async def mark_task_result(task_id: int, *, uncertain: bool = False,
                           now: int | None = None) -> None:
    moment = int(time.time()) if now is None else int(now)
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        cur = await db.execute(
            """
            UPDATE clan_check_tasks SET status=?,closed_at=?,claimed_at=NULL
            WHERE id=? AND status='sending'
            """,
            ("uncertain" if uncertain else "done", moment, task_id),
        )
        await db.commit()
        if cur.rowcount != 1:
            raise ClanCheckError("Це завдання вже змінено.")


async def recover_abandoned_tasks(*, older_than: int = 300,
                                  now: int | None = None) -> int:
    """Sending may have succeeded before the crash: manual inspection, no retry."""
    moment = int(time.time()) if now is None else int(now)
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        cur = await db.execute(
            """
            UPDATE clan_check_tasks SET status='uncertain',closed_at=?,claimed_at=NULL
            WHERE status='sending'
              AND claimed_at IS NOT NULL AND claimed_at<=?
            """,
            (moment, moment - older_than),
        )
        await db.commit()
        return cur.rowcount


async def task_context(task_id: int) -> dict | None:
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """
            SELECT t.*,a.user_id,a.state AS case_state,a.closed_at,
                   a.next_contact_at,a.approved_return_at,a.response_due_at
            FROM clan_check_tasks t
            JOIN clan_absence_cases a ON a.id=t.case_id
            WHERE t.id=?
            """,
            (task_id,),
        )
        row = await cur.fetchone()
        return dict(row) if row else None
