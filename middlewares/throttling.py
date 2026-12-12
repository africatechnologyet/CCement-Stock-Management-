from collections import defaultdict
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict
from aiogram import BaseMiddleware
from aiogram.types import TelegramObject, Message, CallbackQuery

# Minimum gap between two actions from the same person (blocks double taps).
THROTTLE_SECONDS = 0.4

user_last_command = defaultdict(lambda: datetime.min)

class ThrottlingMiddleware(BaseMiddleware):
    async def __call__(self, handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]], event: TelegramObject, data: Dict[str, Any]) -> Any:
        tg_user = None
        if isinstance(event, Message): tg_user = event.from_user
        elif isinstance(event, CallbackQuery): tg_user = event.from_user
        if tg_user:
            now = datetime.utcnow()
            if (now - user_last_command[tg_user.id]).total_seconds() < THROTTLE_SECONDS:
                if isinstance(event, Message):
                    await event.answer("⚠️ <b>Too fast</b>\n<i>Wait a second, then try again.</i>")
                elif isinstance(event, CallbackQuery):
                    await event.answer("Wait a second, then tap again.", show_alert=False)
                return
            user_last_command[tg_user.id] = now
        return await handler(event, data)
