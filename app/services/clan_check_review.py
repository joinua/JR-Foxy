"""Deadline dispatcher for the ClanCheck administrative review.

Messages have no sensitive reason text. Ambiguous Telegram results never trigger
automatic re-sending or disciplinary actions.
"""

from __future__ import annotations

import logging

from aiogram.exceptions import TelegramForbiddenError

from app.core.config import ADMIN_LOG_CHAT_ID, BOT_OWNER_ID
from app.dao import clan_check_admin as dao
from app.dao import clan_check_formal as formal

logger = logging.getLogger(__name__)

_TASK_LABELS = {
    "preventive_response_due": "Сім днів без відповіді — потрібна ручна перевірка CODM",
    "review_24h": "Відповідь очікує розгляду понад 24 години",
    "review_72h": "Відповідь очікує розгляду понад 72 години — ескалація рівням 3–4",
    "approved_return_due": "Настала погоджена дата повернення — перевірити CODM",
    "approved_return_followup_24h": "Погоджена дата повернення минула: перевірка прострочена на 24 години",
    "approved_return_followup_72h": "Погоджена дата повернення минула: повторне нагадування через 72 години",
    "approved_contact_due": "Настала дата наступного контакту — потрібно зв'язатися з гравцем",
    "approved_contact_followup_72h": "Контакт не підтверджено через 72 години",
    "approved_contact_escalation_7d": "Контакт не підтверджено через 7 днів — передати лідеру",
    "verify_recheck_24h": "Потрібна повторна перевірка повернення у CODM (24 години)",
    "verify_recheck_72h": "Потрібна повторна перевірка повернення у CODM (72 години)",
    "manual_recheck_72h": "Понад 14 днів не підтверджено: повторити ручну перевірку CODM",
    "formal_contact_24h": "Офіційне повідомлення не підтверджено через 24 години: зв'язатися з учасником",
    "formal_contact_72h": "Офіційне повідомлення не підтверджено через 72 години: ескалація",
    "formal_response_due": "Сім днів від підтвердженого отримання минули: потрібен ручний розгляд",
    "formal_review_24h": "Формальний розгляд очікує рішення понад 24 години",
    "formal_review_72h": "Формальний розгляд очікує рішення понад 72 години",
    "formal_review_escalate_7d": "Формальний розгляд прострочено на 7 днів: ескалація лідеру",
}


def _still_applicable(ctx: dict) -> bool:
    if ctx["closed_at"] is not None:
        return False
    task = ctx["task_type"]
    state = ctx["case_state"]
    if task == "preventive_response_due":
        return state == "preventive"
    if task.startswith("review_"):
        return state in {"return_date_pending", "reason_pending"}
    if task.startswith("approved_return"):
        return state == "approved_absence" and ctx["approved_return_at"] is not None
    if task.startswith("approved_contact"):
        return (state == "approved_absence"
                and ctx["approved_return_at"] is None
                and ctx["next_contact_at"] is not None
                and (ctx["last_contact_at"] is None
                     or ctx["last_contact_at"] < ctx["next_contact_at"]))
    if task.startswith("verify_recheck_"):
        return state == "return_recheck_pending"
    if task=="manual_recheck_72h":
        return state=="preventive_recheck"
    if task.startswith("formal_contact_"):
        return state == "formal_notice_pending"
    if task == "formal_response_due":
        return state == "formal_waiting_response"
    if task.startswith("formal_review_"):
        return state == "formal_review"
    return False


async def dispatch_one(bot) -> bool:
    """One reservation and at most one dispatch per tick. Do not blindly retry."""
    reserved = await dao.claim_due_task()
    if reserved is None:
        return False
    task_id = int(reserved["id"])
    try:
        ctx = await dao.task_context(task_id)
        if ctx is None or not _still_applicable(ctx):
            await dao.mark_task_result(task_id)
            return True
        task_type = ctx["task_type"]
        if task_type == "preventive_response_due":
            if not await dao.promote_preventive_recheck(int(ctx["case_id"])):
                await dao.mark_task_result(task_id)
                return True

        if task_type == "formal_response_due":
            if not await formal.escalate_expired_response(int(ctx["case_id"])):
                await dao.mark_task_result(task_id)
                return True

        if task_type in {"approved_return_due", "approved_contact_due"}:
            # The user may have blocked the bot. That is not an admission of guilt.
            try:
                await bot.send_message(
                    int(ctx["user_id"]),
                    "🦊 Joker Recon — настав погоджений день повернення або контакту.\n"
                    "Повідом будь ласка адміністрацію, якщо обставини змінилися. "
                    "Жодне покарання автоматично не застосовується.",
                )
            except TelegramForbiddenError:
                logger.info(
                    "ClanCheck direct reminder blocked: case_id=%s",
                    ctx["case_id"],
                )

        label = _TASK_LABELS[task_type]
        assigned = ctx.get("responsible_admin_id")
        assigned_text = (
            f'👮 Відповідальний: <a href="tg://user?id={int(assigned)}">адміністратор</a>\n'
            if assigned is not None else "👮 Відповідальний: ще не призначений\n"
        )
        leader_text = (
            f'🚨 <a href="tg://user?id={BOT_OWNER_ID}">Лідер</a>: потрібне рішення.\n'
            if task_type=="formal_review_escalate_7d" else ""
        )
        await bot.send_message(
            ADMIN_LOG_CHAT_ID,
            f"🦊 <b>Контроль активності JR</b>\n"
            f"📋 Справа #{int(ctx['case_id'])}\n"
            f"👤 <a href=\"tg://user?id={int(ctx['user_id'])}\">Учасник клану</a>\n"
            f"🔎 {label}\n"
            + assigned_text
            + leader_text
            + "⚠️ Жодних автоматичних попереджень. Рішення потребує ручної перевірки.\n"
            "🔐 Відкрити приватно: /clanresponses",
            parse_mode="HTML",
        )
        await dao.mark_task_result(task_id)
    except Exception:
        # Partial delivery or lost ACK is not safely repeatable via the Bot API.
        logger.exception("ClanCheck task outcome uncertain, manual inspection needed",
                         extra={"task_id": task_id})
        try:
            await dao.mark_task_result(task_id, uncertain=True)
        except Exception:
            logger.exception("Could not settle uncertain ClanCheck task")
    return True
