"""One public, privacy-conscious inactivity reminder per completed roster check."""

from __future__ import annotations

import logging
from html import escape

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.core.config import MAIN_CHAT_ID
from app.dao import clan_check_responses as dao

logger = logging.getLogger(__name__)


def render_public_reminder(check_id: int, members: list[dict]) -> str:
    """Mention only nicknames and TG identities, never reason or case metadata."""
    lines = [
        "🦊 <b>Joker Recon | Перевірка активності</b>",
        "",
        "Під час ручної звірки COD Mobile адміністрація помітила "
        "відсутність входу протягом щонайменше 7 днів у таких гравців:",
        "",
    ]
    for member in members:
        name = str(member.get("nickname_snapshot") or
                   member.get("telegram_name_snapshot") or
                   f"Гравець {member['user_id']}")
        name = escape(name)
        lines.append(
            f"⏳ <a href=\"tg://user?id={int(member['user_id'])}\">{name}</a>"
        )
    lines.extend([
        "",
        "Будь ласка, повідомте JR-Foxy, чи плануєте повернутися до гри, "
        "маєте поважну причину відсутності або вже повернулися.",
        "Це профілактичне уточнення, <b>не попередження</b>.",
        "Особисті пояснення надсилайте лише боту в приватному чаті.",
    ])
    result = "\n".join(lines)
    if len(result) > 3900:
        # Do not send an incomplete list that falsely suggests everyone was mentioned.
        raise ValueError("Reminder exceeds Telegram message limit; manual review required")
    return result


async def publish_one(bot) -> bool:
    """Reserve and send at most one pending outbox record.

    The API may have accepted a message even if the response was lost.
    Therefore every exception after reservation is treated as uncertain,
    requiring manual inspection rather than blind retry.
    """
    row = await dao.claim_outbox()
    if row is None:
        return False
    outbox_id, check_id = int(row["id"]), int(row["check_id"])
    try:
        members = await dao.recipients(check_id)
        if not members:
            await dao.settle_outbox(outbox_id, status="skipped")
            return True
        content = render_public_reminder(check_id, members)
        me = await bot.get_me()
        username = getattr(me, "username", None)
        if not username:
            raise RuntimeError("Bot username is unavailable")
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="🦊 Повідомити про повернення",
                url=f"https://t.me/{username}?start=ccreturn_{check_id}",
            )
        ]])
        posted = await bot.send_message(
            MAIN_CHAT_ID,
            content,
            parse_mode="HTML",
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )
        await dao.settle_outbox(
            outbox_id, status="sent",
            chat_id=MAIN_CHAT_ID, message_id=posted.message_id,
        )
    except Exception:
        logger.exception("ClanCheck publication outcome requires review",
                         extra={"check_id": check_id, "outbox_id": outbox_id})
        try:
            await dao.settle_outbox(outbox_id, status="uncertain")
        except Exception:
            logger.exception("Could not settle uncertain clan check publication")
    return True
