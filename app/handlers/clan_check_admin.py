"""Role-checked private admin actions for inactivity responses."""

from __future__ import annotations

import logging
import time
from datetime import datetime
from html import escape

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.core.access import get_effective_admin_level
from app.core.bot import bot
from app.dao import clan_check_admin as decisions
from app.dao import clan_check_responses as responses
from app.dao.clan_check import ClanCheckError, KYIV_TZ
from app.handlers.clan_check_responses import (
    REASON_LABELS, STATE_LABELS, parse_return_date,
)

logger = logging.getLogger(__name__)
router = Router()


class AdminDecision(StatesGroup):
    reason_contact_date = State()


def _private(chat) -> bool:
    return bool(chat and getattr(chat.type, "value", chat.type) == "private")


def case_actions_keyboard(case: dict, level: int) -> InlineKeyboardMarkup:
    """Only render actions authorized for the current server-side role."""
    case_id, state = int(case["id"]), str(case["state"])
    rows = []
    if level >= 3 and state == "return_date_pending":
        rows.append([InlineKeyboardButton(
            text="✅ Погодити дату повернення",
            callback_data=f"cca:approve_date:{case_id}",
        )])
    if level >= 3 and state == "reason_pending":
        rows.append([InlineKeyboardButton(
            text="🛡️ Погодити причину та призначити контакт",
            callback_data=f"cca:approve_reason:{case_id}",
        )])
    if level >= 2 and state in (
        "return_verification_pending", "return_recheck_pending", "approved_absence",
    ):
        rows.append([InlineKeyboardButton(
            text="🎮 Підтвердити повернення у CODM",
            callback_data=f"cca:verify_return:{case_id}",
        )])
    if level >= 2 and state in ("return_verification_pending", "return_recheck_pending"):
        rows.append([InlineKeyboardButton(
            text="🔄 Повернення не підтверджено — перевірити повторно",
            callback_data=f"cca:recheck:{case_id}",
        )])
    if level >= 2 and state in (
        "preventive_recheck", "formal_notice_pending",
        "formal_waiting_response", "formal_review",
        "formal_recheck_required", "formal_warn_awaits_manual_action", "monitoring",
    ):
        rows.append([InlineKeyboardButton(
            text="📨 Перевірити офіційне звернення",
            callback_data=f"ccf:case:{case_id}",
        )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def show_admin_case(message: Message, case_id: int, level: int,
                          actor_id: int) -> None:
    case = await responses.get_case_for_admin(case_id, actor_id, level)
    if not case:
        await message.answer("⛔ Справу не знайдено або доступ заборонено.")
        return
    state = STATE_LABELS.get(case["state"], case["state"])
    lines = [
        f"📋 <b>Справа про неактивність #{case['id']}</b>",
        f"👤 <a href=\"tg://user?id={int(case['user_id'])}\">Учасник клану</a>",
        f"📌 Статус: {escape(state)}",
    ]
    if case["proposed_return_at"]:
        date = datetime.fromtimestamp(case["proposed_return_at"], KYIV_TZ)
        lines.append(f"📅 Запропонована дата: {date:%d.%m.%Y}")
    if case["approved_return_at"]:
        date = datetime.fromtimestamp(case["approved_return_at"], KYIV_TZ)
        lines.append(f"✅ Погоджена дата: {date:%d.%m.%Y}")
    if case["next_contact_at"]:
        date = datetime.fromtimestamp(case["next_contact_at"], KYIV_TZ)
        lines.append(f"📞 Наступний контроль: {date:%d.%m.%Y %H:%M}")
    if case["response_due_at"] and case["state"] in ("preventive", "preventive_recheck"):
        date = datetime.fromtimestamp(case["response_due_at"], KYIV_TZ)
        lines.append(f"⏳ Профілактична відповідь: до {date:%d.%m.%Y %H:%M}")
    if case.get("category") and (level >= 3 or case["responsible_admin_id"] == actor_id):
        lines.append(f"🛡️ Категорія: {escape(REASON_LABELS.get(case['category'], 'Інша'))}")
    if case.get("explanation") and (level >= 3 or case["responsible_admin_id"] == actor_id):
        lines.append(f"🔐 Особисте пояснення: {escape(case['explanation'])}")
    lines.extend(["", "Зміна статусу не створює автоматичних попереджень."])
    keyboard = case_actions_keyboard(case, level)
    await message.answer("\n".join(lines), parse_mode="HTML",
                         reply_markup=keyboard if keyboard.inline_keyboard else None)


async def _notify_player(user_id: int, text: str) -> None:
    try:
        await bot.send_message(user_id, text)
    except TelegramAPIError:
        logger.warning("Cannot deliver ClanCheck decision to Telegram user %s", user_id)


@router.callback_query(F.data.startswith("cca:"))
async def review_action(query: CallbackQuery, state: FSMContext) -> None:
    if not query.from_user or not query.message or not _private(query.message.chat):
        await query.answer("Рішення доступні лише у приватному чаті.", show_alert=True)
        return
    level = await get_effective_admin_level(query.from_user.id)
    if level < 2:
        await query.answer("Недостатньо повноважень.", show_alert=True)
        return
    parts = (query.data or "").split(":")
    if len(parts) != 3 or not parts[2].isdecimal():
        await query.answer("Некоректна дія.", show_alert=True)
        return
    action, case_id = parts[1], int(parts[2])
    try:
        case = await responses.get_case_for_admin(case_id, query.from_user.id, level)
        if case is None:
            raise ClanCheckError("Справу не знайдено.")
        if action == "show":
            await show_admin_case(query.message, case_id, level, query.from_user.id)
        elif action == "approve_reason":
            if level < 3 or case["state"] != "reason_pending":
                raise ClanCheckError("Погодження недоступне або справа вже змінилася.")
            await state.set_state(AdminDecision.reason_contact_date)
            await state.update_data(clan_case_id=case_id)
            await query.message.answer(
                "🛡️ Для погодження поважної причини вкажи дату наступного контакту "
                "в форматі ДД.ММ.РРРР.\n"
                "Це <b>не</b> обов'язкова дата повернення до гри.\n"
                "Введи /cancel, щоб відмовитись.",
                parse_mode="HTML",
            )
        elif action == "approve_date":
            if level < 3 or case["state"] != "return_date_pending":
                raise ClanCheckError("Ця дата вже не очікує погодження.")
            await query.message.answer(
                "📆 Підтверди погодження запропонованої дати повернення. "
                "Після погодження JR-Foxy поставить нагадування.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(
                        text="✅ Підтвердити погодження",
                        callback_data=f"cca:confirm_date:{case_id}",
                    ),
                ]]),
            )
        elif action == "confirm_date":
            updated = await decisions.approve_return_date(case_id, query.from_user.id, level)
            await query.message.answer(
                "✅ Дату погоджено. Наступна перевірка й нагадування поставлені в чергу."
            )
            await _notify_player(
                updated["user_id"],
                "✅ Joker Recon погодив запропоновану дату повернення. "
                "У погоджений день адміністрація перевірить активність у CODM.",
            )
        elif action == "verify_return":
            if case["state"] not in (
                "return_verification_pending", "return_recheck_pending", "approved_absence",
            ):
                raise ClanCheckError("Для цієї справи підтвердження зараз недоступне.")
            await query.message.answer(
                "🎮 Ти особисто перевірив(-ла) COD Mobile та підтверджуєш, "
                "що гравець фактично повернувся до гри? "
                "Не підтверджуй лише за повідомленням у Telegram.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(
                        text="✅ Так, перевірив(-ла) CODM",
                        callback_data=f"cca:confirm_return:{case_id}",
                    ),
                ]]),
            )
        elif action == "confirm_return":
            updated = await decisions.confirm_codm_return(case_id, query.from_user.id, level)
            await query.message.answer(
                "✅ Повернення до CODM підтверджено. Справу закрито, "
                "очікувані нагадування скасовано. Історія залишилася в аудиті."
            )
            await _notify_player(
                updated["user_id"],
                "🎮 Повернення до гри підтверджено адміністрацією Joker Recon. "
                "Контроль цієї відсутності завершено.",
            )
        elif action == "recheck":
            await decisions.request_codm_recheck(case_id, query.from_user.id, level)
            await query.message.answer(
                "🔄 Повернення не підтверджено. Справа залишається відкритою; "
                "заплановано контроль через 24 та 72 години. WARN не застосовано."
            )
        else:
            raise ClanCheckError("Невідома адміністративна дія.")
    except (ClanCheckError, ValueError) as exc:
        await query.answer(f"⚠️ {exc}", show_alert=True)
        return
    await query.answer()


@router.message(Command("cancel"), AdminDecision.reason_contact_date)
async def cancel_admin_date(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Введення дати контакту скасовано.")


@router.message(AdminDecision.reason_contact_date, F.text)
async def save_admin_contact_date(message: Message, state: FSMContext) -> None:
    if not message.from_user or not _private(message.chat):
        return
    level = await get_effective_admin_level(message.from_user.id)
    if level < 3:
        await state.clear()
        await message.answer("⛔ Погодження причини доступне рівням 3–4.")
        return
    data = await state.get_data()
    try:
        contact_at = parse_return_date(message.text or "")
        case_id = int(data["clan_case_id"])
        case = await decisions.approve_reason(
            case_id, message.from_user.id, level, next_contact_at=contact_at
        )
    except (ClanCheckError, KeyError, ValueError) as exc:
        await message.answer(f"⚠️ {exc}")
        return
    await state.clear()
    when = datetime.fromtimestamp(case["next_contact_at"], KYIV_TZ)
    await message.answer(
        "✅ Поважну причину погоджено. "
        f"Наступний контакт: {when:%d.%m.%Y %H:%M} (Київ).\n"
        "Ця дата не є вимогою повернутися до CODM."
    )
    await _notify_player(
        case["user_id"],
        "🛡️ Joker Recon погодив твою поважну причину відсутності. "
        f"Наступний контакт із адміністрацією: {when:%d.%m.%Y}. "
        "Не потрібно надсилати документи.",
    )
