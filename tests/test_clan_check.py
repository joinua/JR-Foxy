"""Tests for the transactional clan-reconciliation foundation."""

import asyncio
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import aiosqlite

os.environ.setdefault("BOT_TOKEN", "123:test")
os.environ.setdefault("BOT_OWNER_ID", "1")
os.environ.setdefault("INVITE_CHAT_ID", "-100")
os.environ.setdefault("ADMIN_LOG_CHAT_ID", "-200")
os.environ.setdefault("FAMILY_CHAT_ID", "-300")

from app.core import db
from app.dao import clan_check as checks
from app.dao import profile_dao


class ClanCheckFoundationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "clan-check.sqlite3"
        self.patch_path = patch.object(db, "DB_PATH", self.path)
        self.patch_path.start()
        self.profile_patch = patch.object(profile_dao, "DB_PATH", self.path)
        self.profile_patch.start()
        await db.init_db()
        async with aiosqlite.connect(self.path) as conn:
            for user_id, nickname in ((101, "JRঐAlpha"), (102, "JRঐBravo"), (103, None)):
                await conn.execute(
                    """
                    INSERT INTO profiles (
                        user_id, game_nickname, codm_uid, status, created_at, updated_at
                    ) VALUES (?, ?, ?, 'active', '2026-11-01', '2026-11-01')
                    """,
                    (user_id, nickname, str(user_id).zfill(19)),
                )
            await conn.commit()

    async def asyncTearDown(self):
        self.profile_patch.stop()
        self.patch_path.stop()
        self.tmp.cleanup()

    async def test_schema_is_idempotent_and_starts_with_one_active_check(self):
        await db.init_db()
        first, created = await checks.start_or_resume(5, now=2_000_000_000)
        second, created_again = await checks.start_or_resume(6, now=2_000_000_100)
        self.assertTrue(created)
        self.assertFalse(created_again)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual((await checks.summary(first["id"]))["total"], 3)

    async def test_concurrent_start_does_not_create_two_open_checks(self):
        one, two = await asyncio.gather(
            checks.start_or_resume(5, now=2_000_000_000),
            checks.start_or_resume(6, now=2_000_000_000),
        )
        self.assertEqual(one[0]["id"], two[0]["id"])
        self.assertEqual(sorted([one[1], two[1]]), [False, True])

    async def test_unchecked_are_last_and_membership_is_independent(self):
        check, _ = await checks.start_or_resume(5)
        rows = await checks.list_members(check["id"])
        self.assertEqual([r["user_id"] for r in rows], [101, 102, 103])
        await checks.record_telegram_status(check["id"], 101, "absent", 5)
        member = await checks.get_member(check["id"], 101)
        self.assertEqual(member["telegram_status"], "absent")
        self.assertEqual(member["game_status"], "unchecked")

    async def test_only_original_verifier_may_correct_with_version(self):
        check, _ = await checks.start_or_resume(5)
        cid = check["id"]
        first = await checks.record_game_status(
            cid, 101, "inactive", 5, expected_version=0
        )
        self.assertEqual(first["version"], 1)
        with self.assertRaises(checks.ClanCheckError):
            await checks.record_game_status(cid, 101, "present", 6, expected_version=1)
        with self.assertRaises(checks.ClanCheckError):
            await checks.record_game_status(cid, 101, "present", 5, expected_version=0)
        corrected = await checks.record_game_status(
            cid, 101, "present", 5, expected_version=1
        )
        self.assertEqual(corrected["version"], 2)
        async with aiosqlite.connect(self.path) as conn:
            cursor = await conn.execute(
                """SELECT old_value,new_value FROM clan_check_audit
                   WHERE check_id=? AND user_id=? AND action='game_status'
                   ORDER BY id""",
                (cid, 101),
            )
            self.assertEqual(
                await cursor.fetchall(),
                [("unchecked", "inactive"), ("inactive", "present")],
            )

    async def test_finish_requires_full_roster_and_reserves_single_reminder(self):
        check, _ = await checks.start_or_resume(5)
        cid = check["id"]
        with self.assertRaises(checks.ClanCheckError):
            await checks.finish_check(cid, 5)
        for user_id, status in ((101, "present"), (102, "inactive"), (103, "absent")):
            await checks.record_game_status(cid, user_id, status, 5, expected_version=0)
        result = await checks.finish_check(cid, 5, now=2_000_000_000)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["notification_status"], "pending")
        with self.assertRaises(checks.ClanCheckError):
            await checks.finish_check(cid, 5)
        async with aiosqlite.connect(self.path) as conn:
            cur = await conn.execute("SELECT COUNT(*) FROM clan_check_outbox WHERE check_id=?", (cid,))
            self.assertEqual((await cur.fetchone())[0], 1)
        with self.assertRaises(checks.CooldownError):
            await checks.start_or_resume(6, now=2_000_000_100)
        new_check, created = await checks.start_or_resume(
            1, is_leader=True, now=2_000_000_100
        )
        self.assertTrue(created)
        self.assertNotEqual(cid, new_check["id"])

    async def test_nickname_correction_updates_profile_and_snapshot(self):
        check, _ = await checks.start_or_resume(5)
        await checks.correct_nickname(check["id"], 103, "JRঐCharlie", 5)
        member = await checks.get_member(check["id"], 103)
        self.assertEqual(member["nickname_snapshot"], "JRঐCharlie")
        async with aiosqlite.connect(self.path) as conn:
            cur = await conn.execute("SELECT game_nickname FROM profiles WHERE user_id=103")
            self.assertEqual((await cur.fetchone())[0], "JRঐCharlie")

    async def test_cancel_requires_leader_and_keeps_history(self):
        check, _ = await checks.start_or_resume(5)
        with self.assertRaises(checks.ClanCheckError):
            await checks.cancel_check(
                check["id"], 5, actor_is_leader=False, reason="Test"
            )
        await checks.cancel_check(
            check["id"], 1, actor_is_leader=True, reason="Wrong roster"
        )
        self.assertEqual((await checks.get_check(check["id"]))["status"], "cancelled")
        self.assertEqual((await checks.summary(check["id"]))["total"], 3)

    async def test_database_enforces_single_active_check(self):
        check, _ = await checks.start_or_resume(5)
        async with aiosqlite.connect(self.path) as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                await conn.execute(
                    "INSERT INTO clan_checks(started_by,started_at) VALUES(?,?)",
                    (6, 2_000_000_001),
                )
        self.assertIsNotNone(await checks.get_check(check["id"]))


if __name__ == "__main__":
    unittest.main()
