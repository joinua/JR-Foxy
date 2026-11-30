"""Documented formal notice after independently verified >14 days of CODM inactivity.

A mere Telegram send acknowledgement never starts the official response clock.
No automatic warnings or bans are performed here.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import aiosqlite

from app.core import db as core_db
from app.dao.clan_check import ClanCheckError
from app.dao.clan_check_admin import _schedule

KYIV = ZoneInfo("Europe/Kyiv")
DECISIONS = frozenset({"no_action", "more_time", "recheck", "warn_review"})
SEND_STATES = frozenset({"sent", "unreachable", "uncertain"})


def _calendar_due(now: int, days: int = 7) -> int:
    """Kyiv wall-clock calendar days, including DST transitions."""
    return int((datetime.fromtimestamp(now, KYIV) + timedelta(days=days)).timestamp())


def _row(item: aiosqlite.Row | None) -> dict | None:
    return dict(item) if item else None


async def ensure_schema(db: aiosqlite.Connection) -> None:
    await db.executescript(
        """
        CREATE TABLE IF NOT EXISTS clan_formal_notices (
            case_id INTEGER PRIMARY KEY REFERENCES clan_absence_cases(id),
            verified_by INTEGER NOT NULL,
            verified_at INTEGER NOT NULL,
            verified_last_seen_at INTEGER NOT NULL,
            evidence_note TEXT NOT NULL,
            delivery_state TEXT NOT NULL DEFAULT 'pending'
                CHECK(delivery_state IN (
                    'pending','sending','sent','uncertain','unreachable','cancelled'
                )),
            delivery_claimed_at INTEGER,
            sent_at INTEGER,
            telegram_message_id INTEGER,
            fallback_state TEXT NOT NULL DEFAULT 'not_needed'
                CHECK(fallback_state IN (
                    'not_needed','pending','sending','sent','uncertain'
                )),
            fallback_claimed_at INTEGER,
            fallback_message_id INTEGER,
            acknowledged_at INTEGER,
            acknowledgement_method TEXT,
            acknowledged_by INTEGER,
            acknowledgement_note TEXT,
            response_due_at INTEGER,
            response_received_at INTEGER,
            decision TEXT CHECK(decision IS NULL OR decision IN (
                'no_action','recheck','warn_review'
            )),
            decision_reason TEXT,
            decided_by INTEGER,
            decided_at INTEGER,
            version INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_clan_formal_delivery
            ON clan_formal_notices(delivery_state,fallback_state);
        """
    )


async def notice(case_id: int) -> dict | None:
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM clan_formal_notices WHERE case_id=?", (case_id,)
        )
        return _row(await cur.fetchone())


async def own_notice(case_id: int, user_id: int) -> dict | None:
    """Return only the verified owner's non-confidential formal-notice metadata."""
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """
            SELECT n.case_id,n.delivery_state,n.acknowledged_at,
                   n.response_due_at,n.response_received_at,
                   a.source_check_id,a.state,a.closed_at,a.user_id
            FROM clan_formal_notices n
            JOIN clan_absence_cases a ON a.id=n.case_id
            WHERE n.case_id=? AND a.user_id=?
            """,
            (case_id,user_id),
        )
        return _row(await cur.fetchone())


async def list_notices(*, offset: int = 0, limit: int = 10) -> list[dict]:
    """Candidates for follow-up without reading any confidential explanations."""
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """
            SELECT a.id AS case_id,a.user_id,a.state,a.responsible_admin_id,
                   a.response_due_at,
                   p.game_nickname,
                   n.delivery_state,n.fallback_state,n.acknowledged_at,
                   n.response_due_at AS formal_due_at,n.decision
            FROM clan_absence_cases a
            LEFT JOIN profiles p ON p.user_id=a.user_id
            LEFT JOIN clan_formal_notices n ON n.case_id=a.id
            WHERE a.closed_at IS NULL AND a.state IN (
                'preventive_recheck','formal_notice_pending','formal_waiting_response',
                'formal_review','formal_recheck_required',
                'formal_warn_awaits_manual_action','monitoring'
            )
            ORDER BY CASE a.state
                WHEN 'formal_review' THEN 0
                WHEN 'preventive_recheck' THEN 1
                WHEN 'formal_notice_pending' THEN 2 ELSE 3 END,
                a.updated_at,a.id
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        )
        return [dict(row) for row in await cur.fetchall()]


async def _audit(db: aiosqlite.Connection, case: aiosqlite.Row, actor: int,
                 action: str, now: int, detail: str | None = None) -> None:
    await db.execute(
        """
        INSERT INTO clan_check_audit(
            check_id,user_id,actor_id,action,created_at,detail
        ) VALUES(?,?,?,?,?,?)
        """,
        (case["source_check_id"],case["user_id"],actor,action,now,detail),
    )


async def assign(case_id: int, actor_id: int, actor_level: int,
                 assignee_id: int, assignee_level: int,
                 *, now: int | None = None) -> dict:
    """Level 2–3 can claim their own unassigned case; leader can reassign."""
    if actor_level < 2 or assignee_level < 2:
        raise ClanCheckError("Призначення можливе лише адміністраторам рівнів 2–4.")
    moment = int(time.time()) if now is None else int(now)
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "SELECT * FROM clan_absence_cases WHERE id=? AND closed_at IS NULL",
            (case_id,),
        )
        case = await cur.fetchone()
        if not case:
            raise ClanCheckError("Справу закрито або не знайдено.")
        current = case["responsible_admin_id"]
        if actor_level < 4 and (
            assignee_id != actor_id or
            (current is not None and int(current) != actor_id)
        ):
            raise ClanCheckError("Перепризначати справи може лише лідер.")
        await db.execute(
            """
            UPDATE clan_absence_cases
            SET responsible_admin_id=?,updated_at=?
            WHERE id=? AND closed_at IS NULL
            """,
            (assignee_id, moment, case_id),
        )
        await db.execute(
            """
            UPDATE clan_check_tasks SET responsible_id=?
            WHERE case_id=? AND status='pending'
            """,
            (assignee_id,case_id),
        )
        await _audit(db, case, actor_id, "assignee_changed", moment,
                     f"previous={current if current is not None else 'none'};next={assignee_id}")
        await db.commit()
        cur = await db.execute("SELECT * FROM clan_absence_cases WHERE id=?", (case_id,))
        return dict(await cur.fetchone())


async def defer_unverified_inactivity(
    case_id: int, actor_id: int, actor_level: int,
    *, now: int | None = None,
) -> dict:
    """No credible >14-day evidence: repeat manual CODM check in 72 hours."""
    if actor_level < 2:
        raise ClanCheckError("Повторна перевірка доступна рівням 2–4.")
    moment = int(time.time()) if now is None else int(now)
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "SELECT * FROM clan_absence_cases WHERE id=? AND closed_at IS NULL",
            (case_id,),
        )
        case = await cur.fetchone()
        if not case or case["state"] != "preventive_recheck":
            raise ClanCheckError("Справу вже переведено на інший етап.")
        cur = await db.execute(
            """
            SELECT 1 FROM clan_check_tasks
            WHERE case_id=? AND task_type='manual_recheck_72h'
              AND status IN ('pending','sending','uncertain')
            """,
            (case_id,),
        )
        if await cur.fetchone():
            raise ClanCheckError("Повторну перевірку вже заплановано.")
        epoch = int(case["task_epoch"]) + 1
        await db.execute(
            """
            UPDATE clan_absence_cases SET task_epoch=?,updated_at=?,
                responsible_admin_id=COALESCE(responsible_admin_id,?)
            WHERE id=?
            """,
            (epoch,moment,actor_id,case_id),
        )
        await _schedule(
            db,case_id,"manual_recheck_72h",moment+72*3600,
            key=f"case:{case_id}:manual-recheck:{epoch}",now=moment,
        )
        await _audit(db,case,actor_id,"long_inactivity_not_verified",moment)
        await db.commit()
        cur=await db.execute("SELECT * FROM clan_absence_cases WHERE id=?",(case_id,))
        return dict(await cur.fetchone())


async def confirm_long_inactivity(
    case_id: int, actor_id: int, actor_level: int,
    last_seen_at: int, evidence: str, *, now: int | None = None
) -> dict:
    """The admin must independently verify a real date, never extrapolate '7 days'."""
    if actor_level < 2:
        raise ClanCheckError("Перевіряти активність можуть лише рівні 2–4.")
    moment = int(time.time()) if now is None else int(now)
    date_now = datetime.fromtimestamp(moment, KYIV).date()
    date_last = datetime.fromtimestamp(last_seen_at, KYIV).date()
    if (date_now - date_last).days <= 14 or date_last > date_now:
        raise ClanCheckError("Немає підтвердження понад 14 календарних днів.")
    evidence = evidence.strip()
    if not 8 <= len(evidence) <= 250:
        raise ClanCheckError("Потрібен короткий опис джерела перевірки (8–250 символів).")
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "SELECT * FROM clan_absence_cases WHERE id=? AND closed_at IS NULL",
            (case_id,),
        )
        case = await cur.fetchone()
        if not case or case["state"] != "preventive_recheck":
            raise ClanCheckError("Потрібна попередня завершена профілактична перевірка.")
        if case["response_due_at"] is None or int(case["response_due_at"]) > moment:
            raise ClanCheckError("Семиденний строк профілактичної відповіді ще не минув.")
        cur = await db.execute(
            "SELECT 1 FROM clan_formal_notices WHERE case_id=?", (case_id,)
        )
        if await cur.fetchone():
            raise ClanCheckError("Офіційне звернення для цієї справи вже існує.")
        await db.execute(
            """
            INSERT INTO clan_formal_notices(
                case_id,verified_by,verified_at,verified_last_seen_at,evidence_note
            ) VALUES(?,?,?,?,?)
            """,
            (case_id,actor_id,moment,last_seen_at,evidence),
        )
        await db.execute(
            """
            UPDATE clan_absence_cases SET
                state='formal_notice_pending',
                responsible_admin_id=COALESCE(responsible_admin_id,?),
                updated_at=?
            WHERE id=? AND closed_at IS NULL
            """,
            (actor_id,moment,case_id),
        )
        await _audit(db,case,actor_id,"long_inactivity_verified",moment,
                     f"verified_last_seen_at={last_seen_at}")
        await db.commit()
        return dict(case)


async def claim_delivery(*, fallback: bool = False,
                         now: int | None = None) -> dict | None:
    moment = int(time.time()) if now is None else int(now)
    col = "fallback_state" if fallback else "delivery_state"
    claimed = "fallback_claimed_at" if fallback else "delivery_claimed_at"
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            f"""
            SELECT n.*,a.user_id,a.source_check_id,a.state AS case_state
            FROM clan_formal_notices n
            JOIN clan_absence_cases a ON a.id=n.case_id
            WHERE n.{col}='pending' AND a.closed_at IS NULL
              AND a.state='formal_notice_pending'
            ORDER BY n.verified_at,n.case_id LIMIT 1
            """
        )
        row = await cur.fetchone()
        if row:
            await db.execute(
                f"UPDATE clan_formal_notices SET {col}='sending',{claimed}=? "
                f"WHERE case_id=? AND {col}='pending'",
                (moment,row["case_id"]),
            )
        await db.commit()
        return _row(row)


async def settle_delivery(
    case_id: int, state: str, *,
    fallback: bool = False, message_id: int | None = None,
    now: int | None = None
) -> None:
    allowed = {"sent","uncertain"} if fallback else {"sent","uncertain","unreachable"}
    if state not in allowed:
        raise ValueError("Unsupported message disposition")
    moment = int(time.time()) if now is None else int(now)
    col = "fallback_state" if fallback else "delivery_state"
    claimed = "fallback_claimed_at" if fallback else "delivery_claimed_at"
    mid = "fallback_message_id" if fallback else "telegram_message_id"
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            f"""
            UPDATE clan_formal_notices SET {col}=?,{claimed}=NULL,{mid}=?,
              sent_at=CASE WHEN ?=0 AND ?='sent' THEN ? ELSE sent_at END
            WHERE case_id=? AND {col}='sending'
            """,
            (state,message_id,int(fallback),state,moment,case_id),
        )
        if cur.rowcount != 1:
            raise ClanCheckError("Стан відправлення вже змінено.")
        if not fallback and state=="unreachable":
            await db.execute(
                """
                UPDATE clan_formal_notices SET fallback_state='pending'
                WHERE case_id=? AND fallback_state='not_needed'
                """,
                (case_id,),
            )
        if not fallback and state in ("sent", "unreachable"):
            for hours in (24, 72):
                await _schedule(
                    db, case_id, f"formal_contact_{hours}h",
                    moment + hours * 3600,
                    key=f"case:{case_id}:formal:contact:{hours}",
                    now=moment,
                )
        await db.commit()


async def recover_claims(*, older_than: int = 300,
                         now: int | None = None) -> int:
    moment = int(time.time()) if now is None else int(now)
    total = 0
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        for col, claimed in (
            ("delivery_state","delivery_claimed_at"),
            ("fallback_state","fallback_claimed_at"),
        ):
            cur = await db.execute(
                f"""
                UPDATE clan_formal_notices SET {col}='uncertain',{claimed}=NULL
                WHERE {col}='sending' AND {claimed} IS NOT NULL AND {claimed}<=?
                """,
                (moment-older_than,),
            )
            total += cur.rowcount
        await db.commit()
    return total


async def acknowledge(
    case_id: int, actor_id: int,
    *, method: str = "member",
    by_admin: bool = False,
    actor_level: int = 0,
    evidence: str | None = None,
    now: int | None = None,
) -> dict:
    """Start formal seven-day response period only on documented acknowledgement."""
    moment = int(time.time()) if now is None else int(now)
    if method not in ("member", "admin_confirmed"):
        raise ClanCheckError("Невідомий спосіб підтвердження.")
    if by_admin:
        if actor_level < 2:
            raise ClanCheckError("Фактичний контакт підтверджують рівні 2–4.")
        if method != "admin_confirmed" or not evidence or not 8 <= len(evidence.strip()) <= 220:
            raise ClanCheckError("Потрібен підтверджений контакт (8–220 символів).")
    elif method != "member":
        raise ClanCheckError("Користувач підтверджує отримання лише самостійно.")
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            """
            SELECT n.*,a.user_id,a.source_check_id,a.closed_at,a.state AS case_state
            FROM clan_formal_notices n JOIN clan_absence_cases a ON a.id=n.case_id
            WHERE n.case_id=?
            """,
            (case_id,),
        )
        row = await cur.fetchone()
        if not row or row["closed_at"] is not None:
            raise ClanCheckError("Офіційне звернення недоступне.")
        if not by_admin and int(row["user_id"]) != actor_id:
            raise ClanCheckError("Це звернення не належить твоєму профілю.")
        if row["acknowledged_at"] is not None:
            return dict(row)
        if row["case_state"] != "formal_notice_pending":
            raise ClanCheckError("Сповіщення вже не очікує підтвердження.")
        if not by_admin and row["delivery_state"] == "pending":
            raise ClanCheckError("Спершу необхідно відкрити офіційне звернення.")
        due = _calendar_due(moment)
        await db.execute(
            """
            UPDATE clan_formal_notices SET acknowledged_at=?,
                acknowledgement_method=?,acknowledged_by=?,
                acknowledgement_note=?,response_due_at=?,version=version+1
            WHERE case_id=? AND acknowledged_at IS NULL
            """,
            (moment,method,actor_id,evidence.strip() if evidence else None,due,case_id),
        )
        await db.execute(
            """
            UPDATE clan_absence_cases SET state='formal_waiting_response',
                formal_notice_at=?,formal_response_due_at=?,updated_at=?
            WHERE id=? AND state='formal_notice_pending' AND closed_at IS NULL
            """,
            (moment,due,moment,case_id),
        )
        # A verified out-of-band contact must stop any unsent duplicate DM.
        await db.execute(
            """
            UPDATE clan_formal_notices SET delivery_state='cancelled'
            WHERE case_id=? AND delivery_state='pending'
            """,
            (case_id,),
        )
        await db.execute(
            """
            UPDATE clan_check_tasks SET status='cancelled',closed_at=?
            WHERE case_id=? AND status='pending'
              AND task_type LIKE 'formal_contact_%'
            """,
            (moment,case_id),
        )
        await _schedule(
            db,case_id,"formal_response_due",due,
            key=f"case:{case_id}:formal:response:1",now=moment,
        )
        await _audit(db,row,actor_id,"formal_notice_acknowledged",moment,
                     f"method={method}")
        await db.commit()
        cur = await db.execute("SELECT * FROM clan_formal_notices WHERE case_id=?",(case_id,))
        return dict(await cur.fetchone())


async def note_member_response(db: aiosqlite.Connection, case_id: int,
                               moment: int) -> None:
    """Run in submit_response's transaction; a valid answer halts notice deadlines."""
    cur = await db.execute(
        "SELECT delivery_state,response_received_at FROM clan_formal_notices WHERE case_id=?",
        (case_id,),
    )
    row = await cur.fetchone()
    if not row:
        return
    await db.execute(
        """
        UPDATE clan_formal_notices SET
            response_received_at=COALESCE(response_received_at,?),
            delivery_state=CASE WHEN delivery_state='pending'
                THEN 'cancelled' ELSE delivery_state END,
            version=version+1
        WHERE case_id=?
        """,
        (moment,case_id),
    )


async def escalate_expired_response(case_id: int, *, now: int | None = None) -> bool:
    """Overdue creates manual review; silence is never a disciplinary decision."""
    moment = int(time.time()) if now is None else int(now)
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            """
            UPDATE clan_absence_cases SET state='formal_review',updated_at=?
            WHERE id=? AND state='formal_waiting_response'
              AND closed_at IS NULL AND formal_response_due_at<=?
              AND EXISTS (
                SELECT 1 FROM clan_formal_notices n
                WHERE n.case_id=clan_absence_cases.id
                  AND n.acknowledged_at IS NOT NULL
                  AND n.response_received_at IS NULL
              )
            """,
            (moment,case_id,moment),
        )
        if cur.rowcount:
            from app.dao.clan_check_admin import _schedule as schedule
            for name, offset in (
                ("formal_review_24h", 24*3600),
                ("formal_review_72h", 72*3600),
                ("formal_review_escalate_7d", 7*86400),
            ):
                await schedule(
                    db, case_id, name, moment + offset,
                    key=f"case:{case_id}:formal:{name}", now=moment
                )
        await db.commit()
        return cur.rowcount==1


async def decide(
    case_id: int, actor_id: int, actor_level: int,
    *, decision: str, justification: str,
    now: int | None = None,
) -> dict:
    """Manual consideration only; the WARN path never creates a warning."""
    if actor_level < 3:
        raise ClanCheckError("Остаточне рішення приймають лише рівні 3–4.")
    if decision not in DECISIONS:
        raise ClanCheckError("Невідомий варіант рішення.")
    justification = justification.strip()
    if not 8 <= len(justification) <= 300:
        raise ClanCheckError("Для рішення потрібне обґрунтування 8–300 символів.")
    moment = int(time.time()) if now is None else int(now)
    async with aiosqlite.connect(core_db.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            """
            SELECT a.*,n.acknowledged_at,n.response_received_at,
                   n.version AS notice_version
            FROM clan_absence_cases a
            JOIN clan_formal_notices n ON n.case_id=a.id
            WHERE a.id=? AND a.closed_at IS NULL
            """,
            (case_id,),
        )
        row = await cur.fetchone()
        if not row or row["state"]!="formal_review":
            raise ClanCheckError("Немає актуального формального розгляду.")
        if row["acknowledged_at"] is None or row["response_received_at"] is not None:
            raise ClanCheckError("Відсутні передумови для рішення через мовчання.")
        await db.execute(
            "UPDATE clan_check_tasks SET status='cancelled',closed_at=? "
            "WHERE case_id=? AND status='pending'",
            (moment,case_id),
        )
        if decision == "more_time":
            due = _calendar_due(moment)
            next_state = "formal_waiting_response"
            await db.execute(
                """
                UPDATE clan_formal_notices
                SET response_due_at=?,acknowledged_at=?,version=version+1
                WHERE case_id=?
                """,
                (due,moment,case_id),
            )
            await db.execute(
                "UPDATE clan_absence_cases SET state=?,formal_response_due_at=?,updated_at=? "
                "WHERE id=?",
                (next_state,due,moment,case_id),
            )
            await _schedule(
                db,case_id,"formal_response_due",due,
                key=f"case:{case_id}:formal:response:{int(row['notice_version'])+1}",
                now=moment,
            )
        else:
            next_state = {
                "no_action":"monitoring",
                "recheck":"formal_recheck_required",
                "warn_review":"formal_warn_awaits_manual_action",
            }[decision]
            await db.execute(
                """
                UPDATE clan_formal_notices SET decision=?,decision_reason=?,
                    decided_by=?,decided_at=?,version=version+1 WHERE case_id=?
                """,
                (decision,justification,actor_id,moment,case_id),
            )
            await db.execute(
                "UPDATE clan_absence_cases SET state=?,updated_at=? WHERE id=?",
                (next_state,moment,case_id),
            )
        await _audit(db,row,actor_id,"formal_review_decision",moment,
                     f"outcome={decision}")
        await db.commit()
        cur = await db.execute("SELECT * FROM clan_absence_cases WHERE id=?",(case_id,))
        return dict(await cur.fetchone())
