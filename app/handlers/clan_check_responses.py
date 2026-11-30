"""Private member responses to a completed CODM inactivity reconciliation."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from html import escape

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.core.access import get_effective_admin_level
from app.core.bot import bot
from app.core.config import ADMIN_LOG_CHAT_ID
from app.dao import clan_check_responses as dao
from app.dao.clan_check import ClanCheckError, KYIV_TZ

logger = logging.getLogger(__name__)
router = Router()

REASON_LABELS = {
    "service": "Військова служба",
    "health": "Здоров'я",
    "family": "Сімейні обставини",
    "work": "Робота або навчання",
    "connectivity": "Проблеми зі зв'язком",
    "other": "Інша причина",
}
STATE_LABELS = {
    "preventive": "очікується відповідь",
    "return_date_pending": "заявлена дата, очікує погодження",
    "reason_pending": "поважна причина, очікує розгляду",
    "return_verification_pending": "повернення очікує перевірки CODM",
}


class ReturnFlow(StatesGroup):
    date = State()
    explanation = State()


def _private(chat) -> bool:
    return bool(chat and getattr(chat.type, "value", chat.type) == "private")


def _own_keyboard(check_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Скоро повернуся",
            callback_data=f"ccr:pick:{check_id}:date")],
        [InlineKeyboardButton(text="🛡️ Маю поважну причину",
            callback_data=f"ccr:pick:{check_id}:reason")],
        [InlineKeyboardButton(text="🎮 Уже повернувся",
            callback_data=f"ccr:pick:{check_id}:returned")],
    ])


def _reason_keyboard(check_id: int) -> InlineKeyboardMarkup:
    rows = []
    for code, label in REASON_LABELS.items():
        rows.append([InlineKeyboardButton(
            text=label, callback_data=f"ccr:category:{check_id}:{code}"
        )])
    rows.append([InlineKeyboardButton(
        text="↩️ Назад", callback_data=f"ccr:back:{check_id}"
    )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def show_own_return_menu(message: Message, check_id: int) -> None:
    """Used by /start ccreturn_N; URL itself grants no access."""
    if not message.from_user or not _private(message.chat):
        await message.answer("🔐 Відповідь доступна в приватному чаті з JR-Foxy.")
        return
    case = await dao.get_own_case(check_id, message.from_user.id)
    if case is None:
        await message.answer(
            "Ця звірка не має відкритого запиту саме для твого Telegram-профілю. "
            "Якщо це помилка, звернися до адміністрації JR."
        )
        return
    status = STATE_LABELS.get(case["state"], "на розгляді")
    await message.answer(
        "🦊 <b>Joker Recon — повідомлення про активність</b>\n\n"
        "Адміністрація помітила, що в COD Mobile ти давно не заходив(-ла) у гру.\n"
        f"📋 Стан звернення: <b>{escape(status)}</b>\n\n"
        "Обери відповідь. Це не попередження і не автоматичне покарання.",
        parse_mode="HTML", reply_markup=_own_keyboard(check_id),
    )


async def _notify_admin(user_id: int, case: dict) -> None:
    """Do not forward confidential notes or medical/service categories to chat."""
    try:
        await bot.send_message(
            ADMIN_LOG_CHAT_ID,
            "🦊 <b>Відповідь на перевірку активності JR</b>\n"
            f"👤 <a href=\"tg://user?id={int(user_id)}\">Учасник клану</a>\n"
            f"📋 Звернення #{case['id']}\n"
            "🔎 Нову відповідь збережено, потрібен адміністративний розгляд.\n"
            "🔐 Деталі доступні лише в приватному /clanresponses.",
            parse_mode="HTML",
        )
    except TelegramAPIError:
        logger.warning("ClanCheck admin alert failed for case %s", case["id"])


def parse_return_date(value: str, *, today=None) -> int:
    """User picks a Kyiv calendar date, not an exact promise to log in."""
    value = value.strip()
    if not re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", value):
        raise ValueError("Вкажи дату у форматі ДД.ММ.РРРР.")
    try:
        requested = datetime.strptime(value, "%d.%m.%Y").date()
    except ValueError as exc:
        raise ValueError("Такої календарної дати немає.") from exc
    today = today or datetime.now(KYIV_TZ).date()
    if requested < today or requested > today + timedelta(days=365):
        raise ValueError("Дата має бути від сьогодні й не пізніше ніж через рік.")
    # Midnight Kyiv, separately from the agreed response-deadline calculation.
    return int(datetime.combine(requested, datetime.min.time(), KYIV_TZ).timestamp())


@router.callback_query(F.data.startswith("ccr:"))
async def member_return_callback(query: CallbackQuery, state: FSMContext) -> None:
    if not query.message or not _private(query.message.chat):
        await query.answer("Відкрий приватний чат JR-Foxy.", show_alert=True)
        return
    parts = (query.data or "").split(":")
    if len(parts) < 3:
        await query.answer("Недійсна кнопка.", show_alert=True)
        return
    action = parts[1]
    if action in {"admin", "adminpage"}:
        await _admin_callback(query, parts)
        return
    if not query.from_user:
        return
    try:
        check_id = int(parts[2])
        case = await dao.get_own_case(check_id, query.from_user.id)
        if case is None:
            raise ClanCheckError("Це звернення недоступне для твого профілю.")
        if action == "back":
            await state.clear()
            await query.message.answer(
                "🦊 Обери варіант відповіді:", reply_markup=_own_keyboard(check_id)
            )
        elif action == "pick":
            kind = parts[3]
            await state.clear()
            if kind == "date":
                await state.set_state(ReturnFlow.date)
                await state.update_data(check_id=check_id)
                await query.message.answer(
                    "📆 Напиши орієнтовну дату повернення у форматі ДД.ММ.РРРР.\n"
                    "Її має погодити адміністрація рівнів 3–4.\n"
                    "Для скасування введи /cancel."
                )
            elif kind == "reason":
                await query.message.answer(
                    "🛡️ Обери загальну категорію причини. "
                    "Документів і приватних подробиць не потрібно.",
                    reply_markup=_reason_keyboard(check_id),
                )
            elif kind == "returned":
                response = await dao.submit_response(
                    check_id, query.from_user.id, kind="returned"
                )
                await query.message.answer(
                    "🎮 Повідомлення про повернення отримано. "
                    "Адміністрація перевірить фактичний стан у COD Mobile."
                )
                await _notify_admin(query.from_user.id, response)
            else:
                raise ValueError("Unknown answer type")
        elif action == "category":
            category = parts[3]
            if category not in REASON_LABELS:
                raise ValueError("Unknown category")
            await state.clear()
            await state.set_state(ReturnFlow.explanation)
            await state.update_data(check_id=check_id, category=category)
            await query.message.answer(
                f"🛡️ Категорія: <b>{escape(REASON_LABELS[category])}</b>\n\n"
                "Можеш додати коротке необов'язкове текстове пояснення (до 500 символів). "
                "Не надсилай документи, координати, медичні записи чи військову інформацію.\n"
                "Або натисни «Пропустити пояснення».",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(
                        text="✅ Пропустити пояснення",
                        callback_data=f"ccr:skip:{check_id}",
                    )
                ]]),
            )
        elif action == "skip":
            data = await state.get_data()
            if await state.get_state() != ReturnFlow.explanation.state \
                    or data.get("check_id") != check_id:
                raise ClanCheckError("Обери категорію причини ще раз.")
            response = await dao.submit_response(
                check_id, query.from_user.id, kind="reason",
                category=data["category"], explanation=None,
            )
            await state.clear()
            await query.message.answer(
                "✅ Категорію причини отримано. Очікуй на розгляд адміністрації. "
                "Документів додавати не потрібно."
            )
            await _notify_admin(query.from_user.id, response)
        else:
            raise ValueError("Unknown action")
    except (ClanCheckError, ValueError, IndexError) as exc:
        await query.answer(f"⚠️ {exc}", show_alert=True)
        return
    await query.answer()


@router.message(Command("cancel"), ReturnFlow.date)
@router.message(Command("cancel"), ReturnFlow.explanation)
async def cancel_response(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Введення відповіді скасовано. Повернись до кнопки повідомлення.")


@router.message(ReturnFlow.date, F.text)
async def save_return_date(message: Message, state: FSMContext) -> None:
    if not message.from_user or not _private(message.chat):
        return
    try:
        timestamp = parse_return_date(message.text or "")
        data = await state.get_data()
        response = await dao.submit_response(
            int(data["check_id"]), message.from_user.id,
            kind="date", proposed_return_at=timestamp,
        )
    except (ValueError, ClanCheckError, KeyError) as exc:
        await message.answer(f"⚠️ {exc}")
        return
    await state.clear()
    await message.answer(
        "✅ Орієнтовну дату повернення збережено. "
        "Вона ще не погоджена адміністрацією."
    )
    await _notify_admin(message.from_user.id, response)


@router.message(ReturnFlow.explanation, F.text)
async def save_reason_explanation(message: Message, state: FSMContext) -> None:
    if not message.from_user or not _private(message.chat):
        return
    text = (message.text or "").strip()
    if not text or len(text) > 500:
        await message.answer("⚠️ Надішли від 1 до 500 символів або натисни «Пропустити».")
        return
    data = await state.get_data()
    try:
        response = await dao.submit_response(
            int(data["check_id"]), message.from_user.id,
            kind="reason", category=data["category"], explanation=text,
        )
    except (ValueError, ClanCheckError, KeyError) as exc:
        await message.answer(f"⚠️ {exc}")
        return
    await state.clear()
    await message.answer(
        "✅ Пояснення збережено для уповноважених адміністраторів. "
        "Очікуй на розгляд. Документи не потрібні."
    )
    await _notify_admin(message.from_user.id, response)


@router.message(ReturnFlow.explanation)
async def reject_private_attachment(message: Message, state: FSMContext) -> None:
    if not message.from_user or not _private(message.chat):
        return
    data = await state.get_data()
    deleted = False
    try:
        await message.delete()
        deleted = True
    except TelegramAPIError:
        logger.warning("Cannot delete rejected attachment in ClanCheck flow")
    if data.get("check_id"):
        await dao.audit_rejected_attachment(
            int(data["check_id"]), message.from_user.id, deleted=deleted
        )
    await message.answer(
        "🔐 Файл не прийнято і не збережено JR-Foxy. "
        + ("Повідомлення вдалося видалити."
           if deleted else "Бот не зміг видалити повідомлення; видали його самостійно.")
        + "\nНадішли коротке текстове пояснення або натисни «Пропустити»."
    )


@router.message(Command("clanresponses"))
async def clanresponses_command(message: Message) -> None:
    if not message.from_user:
        return
    if not _private(message.chat):
        await message.answer("🔐 Скористайся цією командою в приватному чаті JR-Foxy.")
        return
    level = await get_effective_admin_level(message.from_user.id)
    if level < 2:
        await message.answer("⛔ Команда доступна рівням 2–4.")
        return
    rows = await dao.list_pending_cases()
    if not rows:
        await message.answer("✅ Наразі відповідей, що очікують розгляду, немає.")
        return
    await _render_admin_list(message, rows, 0)


async def _render_admin_list(message: Message, rows: list[dict], page: int) -> None:
    lines = ["🦊 <b>Відповіді гравців на перевірку активності</b>", ""]
    buttons = []
    for case in rows:
        label = escape(case.get("game_nickname") or
                       case.get("telegram_full_name") or "Гравець")
        lines.append(
            f"📋 <b>#{case['id']}</b> — {label}\n"
            f"  {escape(STATE_LABELS.get(case['state'], 'на розгляді'))}"
        )
        buttons.append([InlineKeyboardButton(
            text=f"📋 Відкрити #{case['id']}",
            callback_data=f"ccr:admin:{case['id']}",
        )])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"ccr:adminpage:{page-1}"))
    if len(rows) == 10:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"ccr:adminpage:{page+1}"))
    if nav:
        buttons.append(nav)
    await message.answer(
        "\n".join(lines), parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


async def _admin_callback(query: CallbackQuery, parts: list[str]) -> None:
    if not query.from_user:
        return
    level = await get_effective_admin_level(query.from_user.id)
    if level < 2:
        await query.answer("Недостатньо повноважень.", show_alert=True)
        return
    if parts[1] == "adminpage":
        page = max(0, int(parts[2]))
        rows = await dao.list_pending_cases(offset=page*10)
        if not rows:
            await query.answer("Більше записів немає.", show_alert=True)
            return
        await _render_admin_list(query.message, rows, page)
    else:
        case = await dao.get_case_for_admin(int(parts[2]), query.from_user.id, level)
        if case is None:
            await query.answer("Справу не знайдено або доступ заборонено.", show_alert=True)
            return
        text = (
            f"📋 <b>Відсутність #{case['id']}</b>\n"
            f"👤 <a href=\"tg://user?id={case['user_id']}\">Гравець</a>\n"
            f"Статус: {escape(STATE_LABELS.get(case['state'], 'на розгляді'))}\n"
            "⚠️ Потрібна перевірка адміністрації. Автоматичного WARN немає."
        )
        if level >= 3 or case["responsible_admin_id"] == query.from_user.id:
            text += f"\n🛡️ Категорія: {escape(REASON_LABELS.get(case.get('category'), '—'))}"
            if case.get("explanation"):
                text += f"\n🔐 Пояснення: {escape(case['explanation'])}"
        if case["proposed_return_at"]:
            day = datetime.fromtimestamp(case["proposed_return_at"], KYIV_TZ)
            text += f"\n📅 Запропоновано: {day:%d.%m.%Y} (ще не погоджено)"
        await query.message.answer(text, parse_mode="HTML")
    await query.answer()
