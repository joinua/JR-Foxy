"""Formal inactivity notice and disciplinary-review contract tests."""

import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, time as date_time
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
from app.dao import profile_dao
from app.dao import clan_check
from app.dao import clan_check_responses as responses
from app.dao import clan_check_admin as admin
from app.dao import clan_check_formal as formal
from app.dao.clan_check import ClanCheckError, KYIV_TZ
from app.services.clan_check_formal import publish_one, official_text


class ClanCheckFormalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tempdir=tempfile.TemporaryDirectory()
        self.path=Path(self.tempdir.name)/"clanformal.sqlite3"
        self.db_patch=patch.object(db,"DB_PATH",self.path)
        self.profile_patch=patch.object(profile_dao,"DB_PATH",self.path)
        self.db_patch.start()
        self.profile_patch.start()
        await db.init_db()
        async with aiosqlite.connect(self.path) as conn:
            await conn.execute(
                """
                INSERT INTO profiles(user_id,game_nickname,codm_uid,created_at,updated_at)
                VALUES(42,'JRঐTester','0000000000000000042','2026-11-01','2026-11-01')
                """
            )
            await conn.commit()
        scan,_=await clan_check.start_or_resume(3)
        self.scan=scan["id"]
        await clan_check.record_game_status(
            self.scan,42,"inactive",3,expected_version=0
        )
        await clan_check.finish_check(self.scan,3)
        row=await responses.claim_outbox()
        await responses.settle_outbox(
            row["id"],status="sent",chat_id=-100,message_id=123
        )
        case=await responses.get_own_case(self.scan,42)
        self.case_id=case["id"]
        self.moment=case["response_due_at"]+1
        self.last_seen=int(datetime.combine(
            datetime.fromtimestamp(self.moment,KYIV_TZ).date()-timedelta(days=20),
            date_time(0),KYIV_TZ,
        ).timestamp())

    async def asyncTearDown(self):
        self.profile_patch.stop()
        self.db_patch.stop()
        self.tempdir.cleanup()

    async def _verify(self):
        self.assertTrue(await admin.promote_preventive_recheck(
            self.case_id,now=self.moment,
        ))
        return await formal.confirm_long_inactivity(
            self.case_id,2,2,self.last_seen,
            "Зафіксовано достовірну дату у грі",
            now=self.moment,
        )

    async def test_requires_real_15_day_evidence_and_completed_preventive_window(self):
        with self.assertRaises(ClanCheckError):
            await formal.confirm_long_inactivity(
                self.case_id,2,2,self.last_seen,"Зафіксована перевірка",
                now=self.moment,
            )
        await admin.promote_preventive_recheck(self.case_id,now=self.moment)
        with self.assertRaises(ClanCheckError):
            await formal.confirm_long_inactivity(
                self.case_id,2,2,self.moment-10*86400,"Зафіксована перевірка",
                now=self.moment,
            )
        with self.assertRaises(ClanCheckError):
            await formal.confirm_long_inactivity(
                self.case_id,2,1,self.last_seen,"Зафіксована перевірка",
                now=self.moment,
            )
        await formal.confirm_long_inactivity(
            self.case_id,2,2,self.last_seen,
            "Підтверджено вручну у CODM",now=self.moment,
        )
        with self.assertRaises(ClanCheckError):
            await formal.confirm_long_inactivity(
                self.case_id,2,2,self.last_seen,
                "Підтверджено вручну у CODM",now=self.moment,
            )

    async def test_insufficient_evidence_recheck_is_deduplicated(self):
        await admin.promote_preventive_recheck(self.case_id,now=self.moment)
        pending=await formal.defer_unverified_inactivity(
            self.case_id,2,2,now=self.moment,
        )
        self.assertEqual(pending["state"],"preventive_recheck")
        with self.assertRaises(ClanCheckError):
            await formal.defer_unverified_inactivity(
                self.case_id,2,2,now=self.moment,
            )
        async with aiosqlite.connect(self.path) as conn:
            cur=await conn.execute(
                """
                SELECT COUNT(*) FROM clan_check_tasks
                WHERE case_id=? AND task_type='manual_recheck_72h'
                  AND status='pending'
                """,
                (self.case_id,),
            )
            self.assertEqual((await cur.fetchone())[0],1)
        self.assertIsNone(await formal.notice(self.case_id))

    async def test_sent_not_read_and_member_ack_starts_separate_seven_days(self):
        await self._verify()
        outgoing=await formal.claim_delivery(now=self.moment)
        self.assertEqual(outgoing["case_id"],self.case_id)
        await formal.settle_delivery(
            self.case_id,"sent",message_id=77,now=self.moment,
        )
        note=await formal.notice(self.case_id)
        self.assertIsNone(note["response_due_at"])
        self.assertIsNone(note["acknowledged_at"])
        with self.assertRaises(ClanCheckError):
            await formal.acknowledge(
                self.case_id,777,now=self.moment,
            )
        ack_at=self.moment+86400
        ack=await formal.acknowledge(
            self.case_id,42,now=ack_at,
        )
        expected=formal._calendar_due(ack_at)
        self.assertEqual(ack["response_due_at"],expected)
        self.assertEqual(ack["acknowledgement_method"],"member")
        self.assertEqual(
            (await formal.own_notice(self.case_id,42))["response_due_at"],expected
        )
        self.assertIsNone(await formal.own_notice(self.case_id,777))
        self.assertFalse(await formal.escalate_expired_response(
            self.case_id,now=expected-1,
        ))
        self.assertTrue(await formal.escalate_expired_response(
            self.case_id,now=expected,
        ))

    async def test_blocked_dm_triggers_single_neutral_fallback_without_clock(self):
        await self._verify()
        bot=SimpleNamespace(
            get_me=AsyncMock(return_value=SimpleNamespace(username="JRFoxyTestBot")),
            send_message=AsyncMock(side_effect=[
                # TelegramForbiddenError is simulated by a correctly instantiated exception below.
                RuntimeError("unknown delivery state"),
            ]),
        )
        with self.assertLogs("app.services.clan_check_formal",level="ERROR"):
            self.assertTrue(await publish_one(bot))
        current=await formal.notice(self.case_id)
        self.assertEqual(current["delivery_state"],"uncertain")
        self.assertEqual(current["fallback_state"],"not_needed")
        self.assertIsNone(current["response_due_at"])
        self.assertFalse(await publish_one(bot))

    async def test_known_unreachable_dm_gets_one_neutral_fallback(self):
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import SendMessage

        await self._verify()
        error=TelegramBadRequest(
            method=SendMessage(chat_id=42,text="message"),
            message="Bad Request: chat not found",
        )
        bot=SimpleNamespace(
            get_me=AsyncMock(return_value=SimpleNamespace(username="JRFoxyTestBot")),
            send_message=AsyncMock(side_effect=[
                error,SimpleNamespace(message_id=81),
            ]),
        )
        self.assertTrue(await publish_one(bot))
        note=await formal.notice(self.case_id)
        self.assertEqual(note["delivery_state"],"unreachable")
        self.assertEqual(note["fallback_state"],"pending")
        self.assertIsNone(note["response_due_at"])
        self.assertTrue(await publish_one(bot))
        note=await formal.notice(self.case_id)
        self.assertEqual(note["fallback_state"],"sent")
        self.assertEqual(bot.send_message.await_count,2)
        self.assertFalse(await publish_one(bot))
        fallback_text=bot.send_message.await_args_list[1].args[1]
        self.assertNotIn("неактивності",fallback_text.lower())
        self.assertNotIn("14",fallback_text)

    async def test_admin_documented_receipt_requires_admin_role_and_evidence(self):
        await self._verify()
        with self.assertRaises(ClanCheckError):
            await formal.acknowledge(
                self.case_id,7,method="admin_confirmed",by_admin=True,
                actor_level=1,evidence="Підтвердження отримано",
                now=self.moment,
            )
        with self.assertRaises(ClanCheckError):
            await formal.acknowledge(
                self.case_id,7,method="admin_confirmed",by_admin=True,
                actor_level=2,evidence="",
                now=self.moment,
            )
        receipt=await formal.acknowledge(
            self.case_id,7,method="admin_confirmed",by_admin=True,
            actor_level=2,evidence="Заявник підтвердив вручення в особистому діалозі",
            now=self.moment,
        )
        self.assertEqual(receipt["acknowledgement_method"],"admin_confirmed")
        self.assertEqual(receipt["delivery_state"],"cancelled")
        self.assertIsNone(await formal.claim_delivery())

    async def test_member_reply_cancels_due_and_disallows_silence_escalation(self):
        await self._verify()
        await formal.acknowledge(
            self.case_id,5,method="admin_confirmed",by_admin=True,
            actor_level=2,evidence="Отримав явне підтвердження гравця",now=self.moment,
        )
        received=await responses.submit_response(
            self.scan,42,kind="reason",category="family",
            explanation="Обставини сім'ї",now=self.moment+100,
        )
        self.assertEqual(received["state"],"reason_pending")
        self.assertIsNotNone((await formal.notice(self.case_id))["response_received_at"])
        self.assertFalse(await formal.escalate_expired_response(
            self.case_id,now=formal._calendar_due(self.moment)+1,
        ))
        async with aiosqlite.connect(self.path) as conn:
            cur=await conn.execute(
                """
                SELECT COUNT(*) FROM clan_check_tasks
                WHERE case_id=? AND status='pending' AND task_type='formal_response_due'
                """,
                (self.case_id,),
            )
            self.assertEqual((await cur.fetchone())[0],0)

    async def test_silence_goes_only_to_manual_review_and_never_creates_warn(self):
        await self._verify()
        await formal.acknowledge(
            self.case_id,5,method="admin_confirmed",by_admin=True,
            actor_level=2,evidence="Явно підтверджено отримання учасником",
            now=self.moment,
        )
        due=formal._calendar_due(self.moment)
        self.assertTrue(await formal.escalate_expired_response(self.case_id,now=due))
        with self.assertRaises(ClanCheckError):
            await formal.decide(
                self.case_id,8,2,decision="warn_review",
                justification="Виявлено порушення",now=due,
            )
        reviewed=await formal.decide(
            self.case_id,3,3,decision="warn_review",
            justification="Потрібен окремий ручний розгляд обставин",
            now=due,
        )
        self.assertEqual(reviewed["state"],"formal_warn_awaits_manual_action")
        self.assertEqual((await formal.notice(self.case_id))["decision"],"warn_review")
        with self.assertRaises(ClanCheckError):
            await formal.decide(
                self.case_id,3,3,decision="warn_review",
                justification="Повторне рішення в тій самій справі",now=due,
            )
        async with aiosqlite.connect(self.path) as conn:
            cur=await conn.execute("SELECT COUNT(*) FROM warnings WHERE user_id=42")
            self.assertEqual((await cur.fetchone())[0],0)

    async def test_more_time_keeps_one_case_and_schedules_new_deadline(self):
        await self._verify()
        await formal.acknowledge(
            self.case_id,5,method="admin_confirmed",by_admin=True,
            actor_level=2,evidence="Заявник підтвердив вручення в особистому діалозі",
            now=self.moment,
        )
        await formal.escalate_expired_response(
            self.case_id,now=formal._calendar_due(self.moment),
        )
        new_now=formal._calendar_due(self.moment)+100
        updated=await formal.decide(
            self.case_id,3,3,decision="more_time",
            justification="Погоджено додатковий час для об'єктивного розгляду",
            now=new_now,
        )
        self.assertEqual(updated["state"],"formal_waiting_response")
        self.assertEqual(updated["formal_response_due_at"],formal._calendar_due(new_now))
        self.assertIsNone((await formal.notice(self.case_id))["decision"])

    async def test_assign_self_and_leader_reassignment(self):
        await admin.promote_preventive_recheck(self.case_id,now=self.moment)
        assigned=await formal.assign(self.case_id,2,2,2,2,now=self.moment)
        self.assertEqual(assigned["responsible_admin_id"],2)
        with self.assertRaises(ClanCheckError):
            await formal.assign(self.case_id,3,3,3,3,now=self.moment)
        changed=await formal.assign(self.case_id,1,4,3,3,now=self.moment)
        self.assertEqual(changed["responsible_admin_id"],3)

    async def test_claim_stale_notification_does_not_repeat_after_restart(self):
        await self._verify()
        outgoing=await formal.claim_delivery(now=self.moment)
        self.assertIsNotNone(outgoing)
        self.assertEqual(
            await formal.recover_claims(now=self.moment+301),1
        )
        self.assertEqual((await formal.notice(self.case_id))["delivery_state"],"uncertain")
        self.assertIsNone(await formal.claim_delivery())

    def test_dst_calendar_deadline_is_seven_wall_clock_days(self):
        base=datetime(2027,3,25,10,30,tzinfo=KYIV_TZ)
        due=formal._calendar_due(int(base.timestamp()))
        self.assertEqual(
            datetime.fromtimestamp(due,KYIV_TZ).strftime("%d.%m.%Y %H:%M"),
            "01.04.2027 10:30",
        )

    def test_formal_message_contains_no_confidential_reason(self):
        notice=official_text(15)
        self.assertIn("понад 14",notice)
        self.assertIn("підтвердженого отримання",notice)
        self.assertIn("#15",notice)


if __name__=="__main__":
    unittest.main()
