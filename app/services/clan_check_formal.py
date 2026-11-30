"""Official ClanCheck notification delivery with an explicit receipt requirement.

A successful Telegram send is never treated as proof that the player read it.
"""

from __future__ import annotations

import logging
from html import escape

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.core.config import MAIN_CHAT_ID
from app.dao import clan_check_formal as dao

logger = logging.getLogger(__name__)


def official_text(case_id: int) -> str:
    return (
        "🦊 <b>Joker Recon — офіційне звернення щодо активності</b>\n\n"
        "Після повторної перевірки адміністрація зафіксувала "
        "неактивність у COD Mobile понад 14 календарних днів.\n\n"
        "Просимо повідомити дату повернення, поважну причину або факт "
        "повернення до гри. Жодних документів чи конфіденційних "
        "військових або медичних даних надсилати не потрібно.\n\n"
        "📌 Семиденний строк для відповіді починається лише після "
        "підтвердженого отримання цього звернення. "
        "Відсутність відповіді сама собою не є підставою для WARN.\n\n"
        f"Номер справи: <b>#{case_id}</b>."
    )


def official_keyboard(case_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="✅ Підтверджую отримання",
            callback_data=f"ccf:ack:{case_id}",
        )],
        [InlineKeyboardButton(
            text="📝 Надати відповідь",
            callback_data=f"ccf:answer:{case_id}",
        )],
    ])


async def publish_one(bot) -> bool:
    """Dispatch one private notice or one neutral fallback without unsafe retries."""
    row = await dao.claim_delivery()
    if row:
        case_id, user_id = int(row["case_id"]), int(row["user_id"])
        try:
            posted = await bot.send_message(
                user_id, official_text(case_id), parse_mode="HTML",
                reply_markup=official_keyboard(case_id),
            )
        except TelegramForbiddenError:
            logger.info("ClanCheck official DM blocked, case=%s", case_id)
            await dao.settle_delivery(case_id, "unreachable")
        except TelegramBadRequest as exc:
            # Only definite non-delivery errors warrant the privacy-safe fallback.
            message = str(exc).lower()
            if "chat not found" in message or "user not found" in message:
                await dao.settle_delivery(case_id, "unreachable")
            else:
                logger.warning("Unknown official DM outcome: case=%s", case_id)
                await dao.settle_delivery(case_id, "uncertain")
        except Exception:
            logger.exception("Official ClanCheck DM may have been delivered: case=%s", case_id)
            await dao.settle_delivery(case_id, "uncertain")
        else:
            await dao.settle_delivery(case_id,"sent",message_id=posted.message_id)
        return True

    row = await dao.claim_delivery(fallback=True)
    if not row:
        return False
    case_id, user_id = int(row["case_id"]), int(row["user_id"])
    try:
        username = (await bot.get_me()).username
        if not username:
            raise RuntimeError("Bot username not available")
        message = await bot.send_message(
            MAIN_CHAT_ID,
            "🦊 <b>Joker Recon — прохання зв'язатися з адміністрацією</b>\n"
            f"👤 <a href=\"tg://user?id={user_id}\">Учасник клану</a>, "
            "будь ласка, відкрий приватні повідомлення JR-Foxy. "
            "Це організаційне повідомлення, без публікації особистих даних.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="🔐 Відкрити JR-Foxy",
                    url=f"https://t.me/{username}?start=ccformal_{case_id}",
                )
            ]]),
        )
    except Exception:
        logger.exception("Neutral ClanCheck fallback outcome uncertain: case=%s",case_id)
        await dao.settle_delivery(case_id,"uncertain",fallback=True)
    else:
        await dao.settle_delivery(
            case_id,"sent",fallback=True,message_id=message.message_id
        )
    return True
