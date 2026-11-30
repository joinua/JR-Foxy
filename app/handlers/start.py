"""Handler for /start command."""

from aiogram import Router
from aiogram.filters import CommandStart
from aiogram.types import Message

router = Router()


@router.message(CommandStart())
async def start_handler(message: Message) -> None:
    """Пишемо текст на нажимання кнопки /start"""

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) == 2 and parts[1].strip().startswith("ccformal_"):
        case_id = parts[1].strip().removeprefix("ccformal_")
        if case_id.isdecimal() and len(case_id) <= 12:
            from app.handlers.clan_check_formal import show_own_formal_notice

            await show_own_formal_notice(message, int(case_id))
        else:
            await message.answer("Некоректне посилання на офіційне звернення.")
        return

    if len(parts) == 2 and parts[1].strip().startswith("ccreturn_"):
        code = parts[1].strip().removeprefix("ccreturn_")
        if code.isdecimal() and len(code) <= 12:
            from app.handlers.clan_check_responses import show_own_return_menu

            await show_own_return_menu(message, int(code))
        else:
            await message.answer("Це посилання для відповіді на звірку некоректне.")
        return

    if len(parts) == 2 and parts[1].strip() == "reliability":
        from app.handlers.events.reliability import show_own_reliability

        await show_own_reliability(message)
        return

    await message.answer(
        "Привіт, я - JRツFoxy.\n"
        "Я помічничка клану JokerRecon CODM.\n"
        "Щоб дізнатися про команди, відправ /help."
    )
