"""Private collaborative clan roster reconciliation UI for levels 2–4."""

from __future__ import annotations

from datetime import datetime
from html import escape
from math import ceil

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.core.access import get_effective_admin_level
from app.core.bot import bot
from app.core.config import MAIN_CHAT_ID
from app.dao import clan_check as checks
from app.services.member_tracking import is_current_member

router = Router()

PAGE_SIZE = 10
GAME_ICON = {"unchecked": "▫️", "present": "✅", "inactive": "⏳", "absent": "❌"}
TG_LABEL = {"unknown": "не перевірено", "member": "у головному чаті", "absent": "немає в головному чаті"}
GAME_LABEL = {
    "unchecked": "не перевірено",
    "present": "у CODM (неактивність не виявлена)",
    "inactive": "у CODM, 7 днів без входу",
    "absent": "не знайдено в CODM",
}


class ClanCheckStates(StatesGroup):
    nickname = State()
    cancel_reason = State()


async def _level(user_id: int | None) -> int:
    return await get_effective_admin_level(int(user_id)) if user_id is not None else 0


def _private(chat) -> bool:
    return bool(chat and getattr(chat.type, "value", chat.type) == "private")


async def _authorized(query: CallbackQuery) -> bool:
    if not query.from_user or not query.message or not _private(query.message.chat):
        await query.answer("Ця функція доступна лише в приватному чаті JR-Foxy.", show_alert=True)
        return False
    if await _level(query.from_user.id) < 2:
        await query.answer("Недостатньо повноважень.", show_alert=True)
        return False
    return True


def _display(row: dict) -> str:
    nickname = (row.get("nickname_snapshot") or "").strip()
    return nickname or "⚠️ Без ігрового ніку"


def _menu_keyboard(check_id: int, members: list[dict], page: int,
                   total: int, unchecked: int, active: bool) -> InlineKeyboardMarkup:
    buttons = []
    for row in members:
        name = _display(row)
        label = f"{GAME_ICON[row['game_status']]} {name}"
        if len(label) > 44:
            label = label[:41] + "…"
        buttons.append([InlineKeyboardButton(
            text=label,
            callback_data=f"cc:user:{check_id}:{row['user_id']}:{page}",
        )])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"cc:page:{check_id}:{page-1}"))
    nav.append(InlineKeyboardButton(text=f"{page+1}/{max(1,ceil(total/PAGE_SIZE))}",
                                    callback_data=f"cc:page:{check_id}:{page}"))
    if (page + 1) * PAGE_SIZE < total:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"cc:page:{check_id}:{page+1}"))
    buttons.append(nav)
    if active:
        buttons.append([InlineKeyboardButton(
            text="🔄 Перевірити Telegram (відомі ID)",
            callback_data=f"cc:tgall:{check_id}:{page}",
        )])
        if unchecked == 0:
            buttons.append([InlineKeyboardButton(
                text="🏁 Завершити звірку",
                callback_data=f"cc:finish:{check_id}",
            )])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


async def _menu(check_id: int, page: int) -> tuple[str, InlineKeyboardMarkup]:
    check = await checks.get_check(check_id)
    if not check:
        raise checks.ClanCheckError("Звірку не знайдено.")
    totals = await checks.summary(check_id)
    page = max(0, min(page, max(0, ceil(totals["total"]/PAGE_SIZE)-1)))
    members = await checks.list_members(check_id, offset=page*PAGE_SIZE, limit=PAGE_SIZE)
    checked = totals["total"] - totals["unchecked"]
    state = {"active": "триває", "completed": "завершено", "cancelled": "скасовано"}[check["status"]]
    lines = [
        f"🦊 <b>Звірка Joker Recon #{check_id}</b>",
        f"📌 Статус: <b>{state}</b>",
        f"🔎 Перевірено CODM: <b>{checked}/{totals['total']}</b>",
        f"✅ У CODM: {totals['present']}  ⏳ Неактивні: {totals['inactive']}",
        f"❌ Не знайдено: {totals['absent']}",
        f"💬 У головному TG: {totals['tg_member']}",
        f"🚪 Поза головним TG: {totals['tg_absent']}",
        f"❔ Telegram не перевірено: {totals['tg_unknown']}",
        "",
        "Позначки CODM вносяться адміністрацією вручну.",
        "Статус TG перевіряється лише для відомих боту ID.",
        "",
        "👥 <b>Учасники:</b>",
    ]
    for row in members:
        lines.append(f"{GAME_ICON[row['game_status']]} {escape(_display(row))}")
    if check["status"] == "active" and totals["unchecked"]:
        lines.extend(["", f"⏳ Залишилось перевірити: {totals['unchecked']}."])
    return ("\n".join(lines),
            _menu_keyboard(check_id, members, page, totals["total"],
                           totals["unchecked"], check["status"]=="active"))


async def _edit(query: CallbackQuery, text: str, keyboard: InlineKeyboardMarkup) -> None:
    try:
        await query.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


async def _show_menu(query: CallbackQuery, check_id: int, page: int) -> None:
    text, keyboard = await _menu(check_id, page)
    await _edit(query, text, keyboard)


async def _show_member(query: CallbackQuery, check_id: int,
                       user_id: int, page: int) -> None:
    row = await checks.get_member(check_id, user_id)
    check = await checks.get_check(check_id)
    if row is None or check is None:
        raise checks.ClanCheckError("Профіль не знайдено у цій звірці.")
    buttons = []
    if check["status"] == "active":
        buttons.append([
            InlineKeyboardButton(text="✅ У клані",
                callback_data=f"cc:choose:{check_id}:{user_id}:present:{page}:{row['version']}"),
            InlineKeyboardButton(text="⏳ Неактивний",
                callback_data=f"cc:choose:{check_id}:{user_id}:inactive:{page}:{row['version']}"),
        ])
        buttons.append([InlineKeyboardButton(text="❌ Відсутній у клані",
            callback_data=f"cc:choose:{check_id}:{user_id}:absent:{page}:{row['version']}")])
        buttons.append([
            InlineKeyboardButton(text="🔎 Перевірити Telegram",
                callback_data=f"cc:tg:{check_id}:{user_id}:{page}"),
            InlineKeyboardButton(text="✏️ Вказати нік",
                callback_data=f"cc:nick:{check_id}:{user_id}:{page}"),
        ])
    buttons.append([InlineKeyboardButton(
        text="◀️ До списку", callback_data=f"cc:page:{check_id}:{page}")])
    text = (
        f"🎮 <b>{escape(_display(row))}</b>\n"
        f"🆔 CODM UID: <code>{escape(row['codm_uid_snapshot'] or 'не внесено')}</code>\n"
        f"👤 Telegram ID: <code>{row['user_id']}</code>\n"
        f"📋 CODM: {GAME_ICON[row['game_status']]} {GAME_LABEL[row['game_status']]}\n"
        f"💬 Telegram: {TG_LABEL[row['telegram_status']]}\n"
        f"🛡 Перевірив: {row['checked_by'] or '—'}\n\n"
        "Натисни результат відповідно до даних у грі. "
        "Позначка «⏳» означає, що CODM показує щонайменше 7 днів без входу."
    )
    await _edit(query, text, InlineKeyboardMarkup(inline_keyboard=buttons))


@router.message(Command("clancheck"))
async def clancheck_command(message: Message) -> None:
    if not message.from_user:
        return
    if not _private(message.chat):
        await message.answer("🔐 Використай /clancheck у приватному чаті з JR-Foxy.")
        return
    level = await _level(message.from_user.id)
    if level < 2:
        await message.answer("⛔ Команда доступна рівням 2–4.")
        return
    try:
        check, created = await checks.start_or_resume(
            message.from_user.id, is_leader=level >= 4
        )
        text, keyboard = await _menu(int(check["id"]), 0)
    except checks.CooldownError as exc:
        deadline = datetime.fromtimestamp(exc.available_at, checks.KYIV_TZ)
        await message.answer(
            "⏳ Наступну звірку можна почати після "
            f"{deadline:%d.%m.%Y %H:%M} (Київ). Достроково — лише лідер."
        )
        return
    except checks.ClanCheckError as exc:
        await message.answer(str(exc))
        return
    if created:
        text = "✅ Створено спільну звірку.\n\n" + text
    await message.answer(text, parse_mode="HTML", reply_markup=keyboard)


@router.callback_query(F.data.startswith("cc:"))
async def clancheck_callback(query: CallbackQuery, state: FSMContext) -> None:
    if not await _authorized(query):
        return
    parts = (query.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    try:
        check_id = int(parts[2])
        check = await checks.get_check(check_id)
        if check is None:
            raise checks.ClanCheckError("Звірку не знайдено.")
        if action == "page":
            await _show_menu(query, check_id, int(parts[3]))
        elif action == "user":
            await _show_member(query, check_id, int(parts[3]), int(parts[4]))
        elif action in {"choose", "apply"}:
            user_id, status, page, version = int(parts[3]), parts[4], int(parts[5]), int(parts[6])
            row = await checks.get_member(check_id, user_id)
            if row is None:
                raise checks.ClanCheckError("Гравця не знайдено.")
            if row["game_status"] != "unchecked" and row["checked_by"] != query.from_user.id:
                raise checks.ClanCheckError("Виправити результат може лише адміністратор, який його встановив.")
            if action == "choose" and row["game_status"] != "unchecked" and row["game_status"] != status:
                text = (
                    "⚠️ <b>Підтверди зміну результату</b>\n"
                    f"Гравець: {escape(_display(row))}\n"
                    f"Було: {GAME_LABEL[row['game_status']]}\n"
                    f"Буде: {GAME_LABEL.get(status, 'невідомо')}\n"
                    "Попередній результат збережеться в аудиті."
                )
                keyboard = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Підтвердити",
                        callback_data=f"cc:apply:{check_id}:{user_id}:{status}:{page}:{version}")],
                    [InlineKeyboardButton(text="↩️ Назад",
                        callback_data=f"cc:user:{check_id}:{user_id}:{page}")],
                ])
                await _edit(query, text, keyboard)
            else:
                await checks.record_game_status(
                    check_id, user_id, status, query.from_user.id, expected_version=version
                )
                await _show_menu(query, check_id, page)
        elif action == "tg":
            user_id, page = int(parts[3]), int(parts[4])
            member = await bot.get_chat_member(MAIN_CHAT_ID, user_id)
            if getattr(member.user, "is_bot", False):
                raise checks.ClanCheckError("Цей Telegram-акаунт є ботом, потрібна ручна перевірка.")
            status = "member" if is_current_member(member) else "absent"
            await checks.record_telegram_status(check_id, user_id, status, query.from_user.id)
            await _show_member(query, check_id, user_id, page)
        elif action == "tgall":
            page = int(parts[3])
            await query.answer("Перевіряю відомих боту учасників Telegram…")
            members = await checks.list_members(check_id, limit=10000)
            for member in members:
                try:
                    telegram = await bot.get_chat_member(MAIN_CHAT_ID, int(member["user_id"]))
                    if telegram.user.is_bot:
                        continue
                    status = "member" if is_current_member(telegram) else "absent"
                    await checks.record_telegram_status(
                        check_id, int(member["user_id"]), status, query.from_user.id
                    )
                except (TelegramAPIError, checks.ClanCheckError):
                    # Unknown is not proof that the user left the chat.
                    continue
            await _show_menu(query, check_id, page)
            return
        elif action == "nick":
            user_id, page = int(parts[3]), int(parts[4])
            if check["status"] != "active":
                raise checks.ClanCheckError("Звірку вже закрито.")
            await state.set_state(ClanCheckStates.nickname)
            await state.update_data(check_id=check_id, user_id=user_id, page=page)
            await query.message.answer(
                "✏️ Надішли правильний ігровий нік одним повідомленням "
                "або /cancel, щоб відмовитись."
            )
        elif action == "finish":
            if check["status"] != "active":
                raise checks.ClanCheckError("Цю звірку вже завершено.")
            totals = await checks.summary(check_id)
            if totals["unchecked"]:
                raise checks.ClanCheckError("Спершу перевір усіх гравців.")
            if len(parts) == 3:
                await _edit(query,
                    "🏁 <b>Завершити звірку?</b>\n"
                    f"Перевірено: {totals['total']}\n"
                    f"Неактивні: {totals['inactive']}\n"
                    "Результати будуть зафіксовані, а нагадування зарезервоване для публікації.",
                    InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="✅ Так, завершити",
                            callback_data=f"cc:finish:{check_id}:confirm")],
                        [InlineKeyboardButton(text="↩️ Назад",
                            callback_data=f"cc:page:{check_id}:0")],
                    ]))
            else:
                await checks.finish_check(check_id, query.from_user.id)
                await _show_menu(query, check_id, 0)
        else:
            raise checks.ClanCheckError("Невідома дія звірки.")
    except (ValueError, IndexError):
        await query.answer("Недійсна кнопка. Відкрий /clancheck ще раз.", show_alert=True)
        return
    except checks.ClanCheckError as exc:
        await query.answer(str(exc), show_alert=True)
        return
    except TelegramBadRequest:
        await query.answer("Не вдалося перевірити Telegram. Статус не змінено.", show_alert=True)
        return
    await query.answer()


@router.message(Command("cancel"), ClanCheckStates.nickname)
async def cancel_nickname(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Введення ніку скасовано. Повернися до /clancheck.")


@router.message(ClanCheckStates.nickname)
async def save_clancheck_nickname(message: Message, state: FSMContext) -> None:
    if not message.from_user or not _private(message.chat) or await _level(message.from_user.id) < 2:
        return
    data = await state.get_data()
    try:
        await checks.correct_nickname(
            int(data["check_id"]), int(data["user_id"]),
            message.text or "", message.from_user.id
        )
    except (checks.ClanCheckError, ValueError) as exc:
        await message.answer(f"⚠️ {exc}")
        return
    await state.clear()
    await message.answer(
        "✅ Ігровий нік оновлено у профілі та поточній звірці. "
        "Відкрий /clancheck для продовження."
    )
