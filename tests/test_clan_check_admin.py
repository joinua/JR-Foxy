"""ClanCheck approvals, explicit CODM confirmation, and deadline audit tests."""

import os
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta, time as clock
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiosqlite

os.environ.setdefault("BOT_TOKEN", "123:test")
os.environ.setdefault("BOT_OWNER_ID", "1")
os.environ.setdefault("INVITE_CHAT_ID", "-100")
os.environ.setdefault("ADMIN_LOG_CHAT_ID", "-200")
os.environ.setdefault("FAMILY_CHAT_ID", "-300")

from app.core import db
from app.dao import clan_check, clan_check_admin as admin, clan_check_responses as responses
from app.dao import profile_dao
from app.dao.clan_check import ClanCheckError, KYIV_TZ
from app.handlers.clan_check_admin import case_actions_keyboard
from app.services.clan_check_review import dispatch_one


class ClanCheckAdminDecisionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.path = Path(self.tempdir.name) / "clancheck_admin.db"
        self.db_patch = patch.object(db, "DB_PATH", self.path)
        self.profile_patch = patch.object(profile_dao, "DB_PATH", self.path)
        self.db_patch.start()
        self.profile_patch.start()
        await db.init_db()
        async with aiosqlite.connect(self.path) as conn:
            await conn.execute(
                """
                INSERT INTO profiles(user_id,game_nickname,codm_uid,created_at,updated_at)
                VALUES(42,'JRঐPlayer','0000000000000000042','2026-01-01','2026-01-01')
                """
            )
            await conn.commit()
        check, _ = await clan_check.start_or_resume(1)
        self.check_id = int(check["id"])
        await clan_check.record_game_status(
            self.check_id, 42, "inactive", 1, expected_version=0
        )
        await clan_check.finish_check(self.check_id, 1)

    async def asyncTearDown(self):
        self.profile_patch.stop()
        self.db_patch.stop()
        self.tempdir.cleanup()

    async def _tasks(self, case_id: int) -> list[tuple[str, str, int]]:
        async with aiosqlite.connect(self.path) as conn:
            cur = await conn.execute(
                """
                SELECT task_type,status,due_at FROM clan_check_tasks
                WHERE case_id=? ORDER BY id
                """,
                (case_id,),
            )
            return await cur.fetchall()

    async def _respond_date(self) -> tuple[dict, int]:
        future = datetime.now(KYIV_TZ).date() + timedelta(days=5)
        stamp = int(datetime.combine(future, clock(0), KYIV_TZ).timestamp())
        case = await responses.submit_response(
            self.check_id, 42, kind="date", proposed_return_at=stamp
        )
        return case, stamp

    async def test_schema_reinitializes_without_losing_cases(self):
        existing = await responses.get_own_case(self.check_id, 42)
        await db.init_db()
        self.assertEqual((await responses.get_own_case(self.check_id, 42))["id"], existing["id"])
        async with aiosqlite.connect(self.path) as conn:
            cur = await conn.execute("PRAGMA table_info(clan_check_tasks)")
            self.assertIn("claimed_at", {x[1] for x in await cur.fetchall()})

    async def test_date_approval_requires_level_three_and_schedules_return(self):
        case, stamp = await self._respond_date()
        with self.assertRaises(ClanCheckError):
            await admin.approve_return_date(case["id"], actor_id=2, actor_level=2)
        approved = await admin.approve_return_date(case["id"], actor_id=3, actor_level=3)
        self.assertEqual(approved["state"], "approved_absence")
        self.assertEqual(approved["approved_by"], 3)
        self.assertEqual(approved["approved_return_at"], stamp)
        self.assertEqual(
            {t[0] for t in await self._tasks(case["id"]) if t[1] == "pending"},
            {"approved_return_due", "approved_return_followup_24h",
             "approved_return_followup_72h"},
        )
        with self.assertRaises(ClanCheckError):
            await admin.approve_return_date(case["id"], actor_id=3, actor_level=3)

    async def test_reason_approval_sets_contact_not_forced_return(self):
        case = await responses.submit_response(
            self.check_id, 42, kind="reason", category="work", explanation="Особисте"
        )
        future = datetime.now(KYIV_TZ).date() + timedelta(days=3)
        at = int(datetime.combine(future, clock(0), KYIV_TZ).timestamp())
        with self.assertRaises(ClanCheckError):
            await admin.approve_reason(case["id"], 2, 2, next_contact_at=at)
        approved = await admin.approve_reason(case["id"], 3, 3, next_contact_at=at)
        self.assertEqual(approved["state"], "approved_absence")
        self.assertIsNone(approved["approved_return_at"])
        self.assertEqual(
            {t[0] for t in await self._tasks(case["id"]) if t[1] == "pending"},
            {"approved_contact_due", "approved_contact_followup_72h",
             "approved_contact_escalation_7d"},
        )

    async def test_codm_verified_return_closes_case_without_warning(self):
        case = await responses.submit_response(self.check_id, 42, kind="returned")
        with self.assertRaises(ClanCheckError):
            await admin.confirm_codm_return(case["id"], 42, 0)
        closed = await admin.confirm_codm_return(case["id"], 2, 2)
        self.assertEqual(closed["state"], "closed")
        self.assertEqual(closed["closed_reason"], "codm_verified_return")
        self.assertIsNotNone(closed["closed_at"])
        self.assertIsNone(await responses.get_own_case(self.check_id, 42))
        self.assertFalse(any(t[1] == "pending" for t in await self._tasks(case["id"])))
        async with aiosqlite.connect(self.path) as conn:
            cur = await conn.execute(
                "SELECT COUNT(*) FROM warnings WHERE user_id=42"
            )
            self.assertEqual((await cur.fetchone())[0], 0)

    async def test_failed_return_verification_keeps_case_open(self):
        case = await responses.submit_response(self.check_id, 42, kind="returned")
        updated = await admin.request_codm_recheck(case["id"], 2, 2)
        self.assertEqual(updated["state"], "return_recheck_pending")
        self.assertIsNone(updated["closed_at"])
        self.assertEqual(
            {x[0] for x in await self._tasks(case["id"]) if x[1] == "pending"},
            {"verify_recheck_24h", "verify_recheck_72h"},
        )

    async def test_seven_day_preventive_clock_starts_on_confirmed_send(self):
        case = await responses.get_own_case(self.check_id, 42)
        self.assertIsNone(case["response_due_at"])
        message = await responses.claim_outbox()
        self.assertIsNotNone(message)
        await responses.settle_outbox(message["id"], status="sent", chat_id=-100, message_id=123)
        updated = await responses.get_own_case(self.check_id, 42)
        self.assertTrue(updated["response_due_at"] >= int(time.time()) + 7*86400 - 5)
        tasks = await self._tasks(updated["id"])
        self.assertIn("preventive_response_due", {t[0] for t in tasks})
        self.assertFalse(await admin.promote_preventive_recheck(updated["id"]))
        self.assertTrue(await admin.promote_preventive_recheck(
            updated["id"], now=updated["response_due_at"] + 1
        ))
        self.assertEqual(
            (await responses.get_own_case(self.check_id, 42))["state"],
            "preventive_recheck",
        )

    async def test_seven_calendar_days_preserves_kyiv_wall_time_across_dst(self):
        from app.dao import clan_check_responses

        message = await responses.claim_outbox()
        before_change = datetime(2027, 3, 25, 10, 30, tzinfo=KYIV_TZ)
        with patch.object(clan_check_responses.time, "time", return_value=int(before_change.timestamp())):
            await responses.settle_outbox(
                message["id"], status="sent", chat_id=-100, message_id=444
            )
        case = await responses.get_own_case(self.check_id, 42)
        after_change = datetime.fromtimestamp(case["response_due_at"], KYIV_TZ)
        self.assertEqual(after_change.strftime("%Y-%m-%d %H:%M"), "2027-04-01 10:30")

    async def test_admin_keyboard_respects_levels(self):
        case, _ = await self._respond_date()
        low = case_actions_keyboard(case, 2)
        high = case_actions_keyboard(case, 3)
        self.assertEqual(low.inline_keyboard, [])
        self.assertEqual(len(high.inline_keyboard), 1)

    async def test_due_task_is_claimed_once_and_no_duplicate_notification(self):
        case, _ = await self._respond_date()
        async with aiosqlite.connect(self.path) as conn:
            await conn.execute(
                "UPDATE clan_check_tasks SET due_at=0 WHERE case_id=? AND task_type='review_24h'",
                (case["id"],),
            )
            await conn.commit()
        bot = SimpleNamespace(send_message=AsyncMock())
        self.assertTrue(await dispatch_one(bot))
        bot.send_message.assert_awaited_once()
        self.assertNotIn("Особисте", str(bot.send_message.await_args))
        tasks = await self._tasks(case["id"])
        self.assertEqual(
            [t[1] for t in tasks if t[0] == "review_24h"],
            ["done"],
        )

    async def test_same_second_responses_keep_current_reminders(self):
        future = datetime.now(KYIV_TZ).date() + timedelta(days=5)
        stamp = int(datetime.combine(future, clock(0), KYIV_TZ).timestamp())
        timestamp = int(time.time())
        first = await responses.submit_response(
            self.check_id, 42, kind="date", proposed_return_at=stamp,
            now=timestamp,
        )
        second = await responses.submit_response(
            self.check_id, 42, kind="date", proposed_return_at=stamp,
            now=timestamp,
        )
        self.assertEqual(first["id"], second["id"])
        tasks = await self._tasks(first["id"])
        self.assertEqual(
            {item[0] for item in tasks if item[1] == "pending"},
            {"review_24h", "review_72h"},
        )
        self.assertEqual(second["task_epoch"], first["task_epoch"] + 1)

    async def test_same_date_reapproval_requeues_tasks(self):
        case, stamp = await self._respond_date()
        await admin.approve_return_date(case["id"], 3, 3)
        await responses.submit_response(
            self.check_id, 42, kind="date", proposed_return_at=stamp,
        )
        await admin.approve_return_date(case["id"], 3, 3)
        tasks = await self._tasks(case["id"])
        self.assertEqual(
            {item[0] for item in tasks if item[1] == "pending"},
            {"approved_return_due", "approved_return_followup_24h",
             "approved_return_followup_72h"},
        )

    async def test_crashed_send_requires_manual_review(self):
        case, _ = await self._respond_date()
        async with aiosqlite.connect(self.path) as conn:
            await conn.execute(
                "UPDATE clan_check_tasks SET due_at=0 WHERE case_id=? AND task_type='review_24h'",
                (case["id"],),
            )
            await conn.commit()
        task = await admin.claim_due_task()
        self.assertIsNotNone(task)
        self.assertEqual(await admin.recover_abandoned_tasks(now=int(time.time())+301), 1)
        current = await self._tasks(case["id"])
        self.assertEqual(
            [x[1] for x in current if x[0] == "review_24h"],
            ["uncertain"],
        )
        self.assertIsNone(await admin.claim_due_task())
