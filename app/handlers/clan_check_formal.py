"""Manual, role-gated official inactivity review in private JR-Foxy chats."""

from __future__ import annotations

import logging
from datetime import datetime
from html import escape

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message,
)

from app.core.access import get_effective_admin_level
from app.core.bot import bot
from app.dao import clan_check_formal as formal
from app.dao import clan_check_admin as approvals
from app.dao import clan_check_responses as responses
from app.dao.clan_check import ClanCheckError, KYIV_TZ
from app.handlers.clan_check_responses import _own_keyboard
from app.services.clan_check_formal import official_keyboard, official_text

router = Router()
logger = logging.getLogger(__name__)


class FormalForm(StatesGroup):
    last_activity = State()
    evidence = State()
    external_receipt = State()
    decision_reason = State()


DECISION_LABELS = {
    "no_action": "✅ Без санкцій, залишити під контролем",
    "more_time": "⏳ Дати ще 7 календарних днів",
    "recheck": "🔎 Призначити повторну перевірку CODM",
    "warn_review": "⚠️ Передати на окремий ручний розгляд WARN",
}

STATE_LABELS = {
    "preventive_recheck": "повторно перевірити CODM",
    "formal_notice_pending": "офіційне звернення очікує підтвердження отримання",
    "formal_waiting_response": "погоджений семиденний строк відповіді",
    "formal_review": "справа на ручному дисциплінарному розгляді",
    "formal_recheck_required": "потрібна повторна перевірка",
    "formal_warn_awaits_manual_action": "WARN можливий лише за окремим ручним рішенням",
    "monitoring": "без санкцій, подальший контроль",
}


def _private(chat) -> bool:
    return bool(chat and getattr(chat.type, "value", chat.type) == "private")


def _date(timestamp: int | None) -> str:
    if timestamp is None:
        return "—"
    return datetime.fromtimestamp(timestamp, KYIV_TZ).strftime("%d.%m.%Y %H:%M")


def _admin_buttons(case: dict, notice: dict | None, level: int) -> InlineKeyboardMarkup:
    case_id, state = int(case["id"]), case["state"]
    rows = []
    if level >= 2 and case["responsible_admin_id"] is None:
        rows.append([InlineKeyboardButton(
            text="👤 Взяти справу на себе", callback_data=f"ccf:take:{case_id}",
        )])
    if state == "preventive_recheck" and level >= 2:
        rows.append([InlineKeyboardButton(
            text="🔎 Підтвердити понад 14 днів (за доказами)",
            callback_data=f"ccf:verify:{case_id}",
        )])
    if state == "preventive_recheck" and level >= 2:
        rows.append([InlineKeyboardButton(
            text="⏳ Понад 14 днів не доведено — перевірити через 72 год",
            callback_data=f"ccf:defer:{case_id}",
        )])
    if state == "formal_notice_pending" and level >= 2:
        rows.append([InlineKeyboardButton(
            text="📨 Підтвердити фактичний контакт з гравцем",
            callback_data=f"ccf:external:{case_id}",
        )])
    if level >= 2 and state in (
        "preventive_recheck", "formal_notice_pending",
        "formal_waiting_response", "formal_review",
        "formal_recheck_required", "formal_warn_awaits_manual_action", "monitoring",
    ):
        rows.append([InlineKeyboardButton(
            text="🎮 Фактично повернувся в CODM — перевірено",
            callback_data=f"ccf:verify_return:{case_id}",
        )])
    if state == "formal_review" and level >= 3:
        for decision, label in DECISION_LABELS.items():
            rows.append([InlineKeyboardButton(
                text=label, callback_data=f"ccf:decision:{case_id}:{decision}",
            )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _show_admin_case(message: Message, case_id: int,
                           actor_id: int, level: int) -> None:
    case = await responses.get_case_for_admin(case_id, actor_id, level)
    if case is None:
        await message.answer("⛔ Справа недоступна.")
        return
    note = await formal.notice(case_id)
    lines = [
        f"🔐 <b>Контроль офіційного звернення #{case_id}</b>",
        f"👤 <a href=\"tg://user?id={case['user_id']}\">Гравець</a>",
        f"📌 Статус: {escape(STATE_LABELS.get(case['state'],case['state']))}",
        f"👮 Відповідальний: {case['responsible_admin_id'] or 'не призначено'}",
    ]
    if note:
        lines += [
            f"🔎 Повторна перевірка: {_date(note['verified_at'])}",
            f"📨 Надсилання: {escape(note['delivery_state'])}",
            f"💬 Підтверджене отримання: {_date(note['acknowledged_at'])}",
            f"⏳ Строк відповіді: {_date(note['response_due_at'])}",
            f"📥 Отримано відповідь: {_date(note['response_received_at'])}",
        ]
    lines += [
        "",
        "⚠️ Позначка CODM «7 днів тому» не доводить понад 14 днів.",
        "Тільки достовірна повторна перевірка може запустити офіційну процедуру.",
        "Жодного автоматичного WARN або виключення.",
    ]
    buttons = _admin_buttons(case, note, level)
    await message.answer(
        "\n".join(lines),parse_mode="HTML",
        reply_markup=buttons if buttons.inline_keyboard else None,
    )


@router.message(Command("clanformal"))
async def list_formal_reviews(message: Message) -> None:
    if not message.from_user or not _private(message.chat):
        await message.answer("🔐 Команда доступна лише приватно в JR-Foxy.")
        return
    level = await get_effective_admin_level(message.from_user.id)
    if level < 2:
        await message.answer("⛔ Потрібен адміністративний рівень 2–4.")
        return
    cases = await formal.list_notices()
    if not cases:
        await message.answer("✅ Справ для повторної або формальної перевірки немає.")
        return
    rows = []
    for case in cases:
        nickname = (case["game_nickname"] or f"Учасник {case['user_id']}")[:36]
        rows.append([InlineKeyboardButton(
            text=f"📋 #{case['case_id']} {nickname}",
            callback_data=f"ccf:case:{case['case_id']}",
        )])
    await message.answer(
        "🦊 <b>Офіційні звернення — Joker Recon</b>\n"
        "Перевірка понад 14 днів і надсилання офіційного повідомлення "
        "виконуються тільки після підтвердження адміністрації.",
        parse_mode="HTML",reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.message(Command("clanassign"))
async def leader_assign(message: Message) -> None:
    if not message.from_user or not _private(message.chat):
        return
    level = await get_effective_admin_level(message.from_user.id)
    if level < 4:
        await message.answer("⛔ Перепризначення доступне лише лідеру.")
        return
    parts = (message.text or "").split()
    if len(parts) != 3 or not all(part.isdecimal() for part in parts[1:]):
        await message.answer("Формат: /clanassign ID_справи Telegram_ID_адміністратора")
        return
    case_id, user_id = int(parts[1]), int(parts[2])
    target_level = await get_effective_admin_level(user_id)
    try:
        await formal.assign(case_id, message.from_user.id, level, user_id, target_level)
    except ClanCheckError as exc:
        await message.answer(f"⚠️ {exc}")
        return
    await message.answer("✅ Відповідального призначено. Історія змін збережена.")


async def show_own_formal_notice(message: Message, case_id: int) -> None:
    """Deep-link only identifies the case; the real Telegram actor is verified."""
    if not message.from_user or not _private(message.chat):
        await message.answer("🔐 Відкрий повідомлення приватно в JR-Foxy.")
        return
    case = await formal.own_notice(case_id, message.from_user.id)
    if not case:
        await message.answer("Це офіційне звернення недоступне твоєму акаунту.")
        return
    if case["closed_at"] is not None:
        await message.answer("Цю справу вже завершено.")
        return
    if case["response_received_at"] is not None:
        await message.answer("✅ Твою відповідь уже отримано, вона на розгляді.")
        return
    if case["state"] not in ("formal_notice_pending", "formal_waiting_response"):
        await message.answer("Це звернення вже передано на інший етап перевірки.")
        return
    text = official_text(case_id)
    if case["acknowledged_at"] is not None:
        text += f"\n\n📅 Строк твоєї відповіді: {_date(case['response_due_at'])} (Київ)."
    await message.answer(text,parse_mode="HTML",reply_markup=official_keyboard(case_id))


@router.callback_query(F.data.startswith("ccf:"))
async def formal_actions(query: CallbackQuery, state: FSMContext) -> None:
    if not query.from_user or not query.message or not _private(query.message.chat):
        await query.answer("Ця функція доступна приватно.",show_alert=True)
        return
    parts = (query.data or "").split(":")
    if len(parts) < 3 or not parts[2].isdecimal():
        await query.answer("Недійсна кнопка.",show_alert=True)
        return
    action, case_id = parts[1], int(parts[2])
    user_id = query.from_user.id
    if action in ("ack","answer"):
        case = await formal.own_notice(case_id,user_id)
        if not case:
            await query.answer("Це не твоє звернення.",show_alert=True)
            return
        try:
            if action == "ack":
                updated = await formal.acknowledge(case_id,user_id)
                await query.message.answer(
                    "✅ Отримання офіційного повідомлення підтверджено.\n"
                    f"📅 Строк відповіді: {_date(updated['response_due_at'])} (Київ).\n"
                    "Це не попередження і не автоматична санкція."
                )
            else:
                await query.message.answer(
                    "🦊 Обери відповідь на офіційне звернення. "
                    "Інформація буде доступна тільки уповноваженій адміністрації.",
                    reply_markup=_own_keyboard(int(case["source_check_id"])),
                )
        except ClanCheckError as exc:
            await query.answer(f"⚠️ {exc}",show_alert=True)
            return
        await query.answer()
        return

    level = await get_effective_admin_level(user_id)
    if level < 2:
        await query.answer("Недостатньо повноважень.",show_alert=True)
        return
    case = await responses.get_case_for_admin(case_id,user_id,level)
    if case is None:
        await query.answer("Справу не знайдено.",show_alert=True)
        return
    try:
        if action == "case":
            await _show_admin_case(query.message,case_id,user_id,level)
        elif action == "take":
            await formal.assign(case_id,user_id,level,user_id,level)
            await query.message.answer("✅ Справу взято на контроль.")
        elif action == "verify_return":
            await query.message.answer(
                "🎮 Чи підтверджуєш ТІЛЬКИ після фактичної перевірки в COD Mobile, "
                "що гравець повернувся? Це закриє справу, але не видалить історію.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(
                        text="✅ Так, я перевірив(-ла) CODM",
                        callback_data=f"ccf:confirm_return:{case_id}",
                    )
                ]]),
            )
        elif action == "confirm_return":
            closed = await approvals.confirm_codm_return(case_id,user_id,level)
            await query.message.answer(
                "✅ Реальне повернення підтверджено: справу закрито без WARN."
            )
            try:
                await bot.send_message(
                    int(closed["user_id"]),
                    "🎮 Joker Recon: адміністрація підтвердила твоє повернення до CODM. "
                    "Справу про неактивність закрито."
                )
            except TelegramAPIError:
                logger.warning("Could not send ClanCheck return confirmation")
        elif action == "defer":
            await formal.defer_unverified_inactivity(case_id,user_id,level)
            await query.message.answer(
                "⏳ Даних недостатньо для офіційного звернення. "
                "Заплановано повторну перевірку CODM через 72 години. WARN не створено."
            )
        elif action == "verify":
            if case["state"]!="preventive_recheck":
                raise ClanCheckError("Ця справа вже не очікує повторної перевірки.")
            await state.set_state(FormalForm.last_activity)
            await state.update_data(formal_case_id=case_id)
            await query.message.answer(
                "🎮 Вкажи <b>достовірно підтверджену дату останнього входу в CODM</b> "
                "у форматі ДД.ММ.РРРР.\n"
                "Не виводь її з позначки «7 днів тому»: вона не доводить 15 днів.\n"
                "Якщо дата невідома, не починай офіційне звернення.",
                parse_mode="HTML",
            )
        elif action == "external":
            if case["state"]!="formal_notice_pending":
                raise ClanCheckError("Офіційне звернення вже не очікує підтвердження.")
            await state.set_state(FormalForm.external_receipt)
            await state.update_data(formal_case_id=case_id)
            await query.message.answer(
                "📨 Підтверди ФАКТИЧНИЙ контакт із гравцем (наприклад, "
                "його пряма відповідь на повідомлення). "
                "Вкажи короткий метод і факт підтвердження (8–220 символів).\n"
                "Самого статусу «відправлено» у Telegram недостатньо. "
                "Не записуй приватних або конфіденційних деталей."
            )
        elif action == "decision":
            if level < 3 or case["state"]!="formal_review":
                raise ClanCheckError("Рішення доступне тільки рівням 3–4 після перевірки.")
            if len(parts)!=4 or parts[3] not in DECISION_LABELS:
                raise ClanCheckError("Невідоме рішення.")
            choice=parts[3]
            await state.set_state(FormalForm.decision_reason)
            await state.update_data(formal_case_id=case_id,formal_decision=choice)
            text=(
                f"Обрано: {DECISION_LABELS[choice]}\n"
                "Надішли коротке службове обґрунтування (8–300 символів). "
                "Мовчання гравця саме по собі не доводить порушення."
            )
            if choice=="warn_review":
                text+=(
                    "\n⚠️ Це лише передавання на окрему ручну процедуру. "
                    "Поточна команда /warn може викликати автоматичне "
                    "виключення на третьому активному попередженні. "
                    "Жодного WARN ця дія не видає."
                )
            await query.message.answer(text)
        else:
            raise ClanCheckError("Невідома дія.")
    except ClanCheckError as exc:
        await query.answer(f"⚠️ {exc}",show_alert=True)
        return
    await query.answer()


def _parse_past_date(value: str) -> int:
    try:
        if len(value.strip()) != 10:
            raise ValueError
        date = datetime.strptime(value.strip(),"%d.%m.%Y").date()
        return int(datetime.combine(date,datetime.min.time(),KYIV_TZ).timestamp())
    except ValueError as exc:
        raise ClanCheckError("Вкажи реальну дату у форматі ДД.ММ.РРРР.") from exc


@router.message(Command("cancel"),FormalForm.last_activity)
@router.message(Command("cancel"),FormalForm.evidence)
@router.message(Command("cancel"),FormalForm.external_receipt)
@router.message(Command("cancel"),FormalForm.decision_reason)
async def cancel_form(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Введення скасовано.")


@router.message(FormalForm.last_activity,F.text)
async def save_verified_date(message: Message,state: FSMContext) -> None:
    if not message.from_user or not _private(message.chat):
        return
    if await get_effective_admin_level(message.from_user.id)<2:
        await state.clear()
        return
    try:
        last_seen=_parse_past_date(message.text or "")
        today=datetime.now(KYIV_TZ).date()
        if (today-datetime.fromtimestamp(last_seen,KYIV_TZ).date()).days<=14:
            raise ClanCheckError("Потрібно підтвердити понад 14 календарних днів.")
    except ClanCheckError as exc:
        await message.answer(f"⚠️ {exc}")
        return
    current=await state.get_data()
    await state.set_state(FormalForm.evidence)
    await state.update_data(formal_case_id=current["formal_case_id"],
                            formal_last_seen=last_seen)
    await message.answer(
        "🔎 Коротко опиши джерело та результат реальної перевірки CODM "
        "(8–250 символів). Не надсилай документів або особистих даних."
    )


@router.message(FormalForm.evidence,F.text)
@router.message(FormalForm.external_receipt,F.text)
@router.message(FormalForm.decision_reason,F.text)
async def save_formal_action(message: Message,state: FSMContext) -> None:
    if not message.from_user or not _private(message.chat):
        return
    level=await get_effective_admin_level(message.from_user.id)
    if level<2:
        await state.clear()
        return
    data=await state.get_data()
    current=await state.get_state()
    reason=(message.text or "").strip()
    try:
        case_id=int(data["formal_case_id"])
        if current==FormalForm.evidence.state:
            await formal.confirm_long_inactivity(
                case_id,message.from_user.id,level,
                int(data["formal_last_seen"]),reason,
            )
            text=(
                "✅ Понад 14 днів неактивності підтверджено за наданими відомостями. "
                "Створено офіційне звернення. Його доставлення потребує підтвердження "
                "отримання гравцем перед запуском семиденного строку."
            )
        elif current==FormalForm.external_receipt.state:
            await formal.acknowledge(
                case_id,message.from_user.id,method="admin_confirmed",
                by_admin=True,actor_level=level,evidence=reason,
            )
            text=(
                "✅ Реальне отримання зафіксовано. Офіційний семиденний "
                "строк почався, а факт контакту внесено в аудит."
            )
        elif current==FormalForm.decision_reason.state:
            if level<3:
                raise ClanCheckError("Рішення доступне лише рівням 3–4.")
            choice=str(data["formal_decision"])
            await formal.decide(
                case_id,message.from_user.id,level,
                decision=choice,justification=reason,
            )
            text=(
                "✅ Рішення щодо формального розгляду зафіксовано. "
                + ("WARN не видавався. Для цього потрібна окрема ручна процедура."
                   if choice=="warn_review" else "Автоматичних санкцій немає.")
            )
        else:
            raise ClanCheckError("Неправильний стан введення.")
    except (ClanCheckError,ValueError,KeyError) as exc:
        await message.answer(f"⚠️ {exc}")
        return
    await state.clear()
    await message.answer(text)


@router.message(FormalForm.last_activity)
@router.message(FormalForm.evidence)
@router.message(FormalForm.external_receipt)
@router.message(FormalForm.decision_reason)
async def reject_formal_attachments(message: Message) -> None:
    if not message.from_user or not _private(message.chat):
        return
    removed=False
    try:
        await message.delete()
        removed=True
    except TelegramAPIError:
        logger.warning("Could not delete unexpected ClanCheck formal attachment")
    await message.answer(
        "🔐 У цьому розділі приймаємо лише короткий текст. "
        + ("Вкладення видалено." if removed else "Видали вкладення самостійно.")
    )
