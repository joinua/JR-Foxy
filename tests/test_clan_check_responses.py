"""Regression tests for JR-Foxy preventive reminders and private replies."""

import os
import tempfile
import unittest
from datetime import date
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
from app.dao import clan_check as checks, profile_dao
from app.dao import clan_check_responses as responses
from app.handlers.clan_check_responses import parse_return_date
from app.services.clan_check_notifications import publish_one, render_public_reminder


class ClanCheckResponsesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "responses.db"
        self.db_patch = patch.object(db, "DB_PATH", self.path)
        self.profile_patch = patch.object(profile_dao, "DB_PATH", self.path)
        self.db_patch.start()
        self.profile_patch.start()
        await db.init_db()
        async with aiosqlite.connect(self.path) as conn:
            for uid, nick in ((20, "JRঐAlpha"), (30, "JRঐBravo")):
                await conn.execute(
                    "INSERT INTO profiles(user_id,game_nickname,codm_uid,created_at,updated_at) VALUES(?,?,?,?,?)",
                    (uid, nick, str(uid).zfill(19), "2026-11-01", "2026-11-01"),
                )
            await conn.commit()
        check, _ = await checks.start_or_resume(1)
        self.cid = check["id"]
        await checks.record_game_status(self.cid, 20, "inactive", 1, expected_version=0)
        await checks.record_game_status(self.cid, 30, "present", 1, expected_version=0)
        await checks.finish_check(self.cid, 1)

    async def asyncTearDown(self):
        self.profile_patch.stop()
        self.db_patch.stop()
        self.tmp.cleanup()

    async def test_single_case_and_single_outbox(self):
        self.assertEqual(len(await responses.recipients(self.cid)), 1)
        self.assertIsNotNone(await responses.get_own_case(self.cid, 20))
        self.assertIsNone(await responses.get_own_case(self.cid, 30))
        row = await responses.claim_outbox()
        self.assertIsNotNone(row)
        self.assertIsNone(await responses.claim_outbox())
        await responses.settle_outbox(row["id"], status="sent", chat_id=-100, message_id=55)
        self.assertIsNone(await responses.claim_outbox())

    async def test_successful_reminder_is_once_only(self):
        bot = SimpleNamespace(
            get_me=AsyncMock(return_value=SimpleNamespace(username="JRFoxyTestBot")),
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=71)),
        )
        self.assertTrue(await publish_one(bot))
        bot.send_message.assert_awaited_once()
        args, kwargs = bot.send_message.await_args
        self.assertIn("JRঐAlpha", args[1])
        self.assertNotIn("JRঐBravo", args[1])
        self.assertIn("ccreturn_", kwargs["reply_markup"].inline_keyboard[0][0].url)
        self.assertFalse(await publish_one(bot))

    async def test_uncertain_delivery_is_not_resent(self):
        bot = SimpleNamespace(
            get_me=AsyncMock(return_value=SimpleNamespace(username="JRFoxyTestBot")),
            send_message=AsyncMock(side_effect=RuntimeError("unknown outcome")),
        )
        with self.assertLogs("app.services.clan_check_notifications", level="ERROR"):
            self.assertTrue(await publish_one(bot))
        self.assertFalse(await publish_one(bot))
        bot.send_message.assert_awaited_once()
        async with aiosqlite.connect(self.path) as conn:
            cur = await conn.execute(
                "SELECT status FROM clan_check_outbox WHERE check_id=?", (self.cid,),
            )
            self.assertEqual((await cur.fetchone())[0], "uncertain")

    async def test_abandoned_sending_is_not_retried(self):
        row = await responses.claim_outbox()
        async with aiosqlite.connect(self.path) as conn:
            await conn.execute("UPDATE clan_check_outbox SET updated_at=1 WHERE id=?", (row["id"],))
            await conn.commit()
        self.assertEqual(await responses.recover_abandoned_sends(now=1000), 1)
        self.assertIsNone(await responses.claim_outbox())

    async def test_private_reason_is_redacted_and_audited_without_content(self):
        case = await responses.submit_response(
            self.cid, 20, kind="reason", category="family",
            explanation="Приватна обставина",
        )
        self.assertEqual(case["state"], "reason_pending")
        unassigned = await responses.get_case_for_admin(case["id"], 777, 2)
        self.assertIsNone(unassigned["explanation"])
        supervisor = await responses.get_case_for_admin(case["id"], 1, 3)
        self.assertEqual(supervisor["explanation"], "Приватна обставина")
        updated = await responses.submit_response(self.cid, 20, kind="returned")
        self.assertEqual(updated["id"], case["id"])
        self.assertIsNone(updated["explanation"])
        async with aiosqlite.connect(self.path) as conn:
            cur = await conn.execute("SELECT old_value,new_value,detail FROM clan_check_audit WHERE action='member_response'")
            self.assertNotIn("Приватна обставина", str(await cur.fetchall()))

    async def test_all_responded_before_publication_skips_message(self):
        await responses.submit_response(self.cid, 20, kind="returned")
        bot = SimpleNamespace(get_me=AsyncMock(), send_message=AsyncMock())
        self.assertTrue(await publish_one(bot))
        bot.send_message.assert_not_awaited()
        async with aiosqlite.connect(self.path) as conn:
            cur = await conn.execute("SELECT status FROM clan_check_outbox WHERE check_id=?", (self.cid,))
            self.assertEqual((await cur.fetchone())[0], "skipped")

    def test_nickname_escaping_in_public_message(self):
        rendered = render_public_reminder(
            1, [{"user_id": 20, "nickname_snapshot": "A&B"}]
        )
        self.assertIn("A&amp;B", rendered)

    def test_strict_kyiv_date_input(self):
        self.assertIsInstance(parse_return_date("30.11.2026", today=date(2026, 11, 30)), int)
        for raw in ("31.11.2026", "30/11/2026", "29.11.2026", "30.11.2028"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_return_date(raw, today=date(2026, 11, 30))


if __name__ == "__main__":
    unittest.main()
