import asyncio
import signal
from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand, ErrorEvent
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from config import config
from database.queries import init_db
from handlers import common_router, storekeeper_router, operator_router, reports_router, admin_router
from middlewares.auth import AuthMiddleware
from middlewares.throttling import ThrottlingMiddleware
from utils.logger import logger

async def main():
    config.validate()
    logger.info("Initializing database...")
    await init_db()
    logger.info("Database ready.")
    bot = Bot(token=config.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.message.middleware(AuthMiddleware())
    dp.callback_query.middleware(AuthMiddleware())
    dp.message.middleware(ThrottlingMiddleware())
    dp.callback_query.middleware(ThrottlingMiddleware())
    dp.include_router(admin_router)
    dp.include_router(storekeeper_router)
    dp.include_router(operator_router)
    dp.include_router(reports_router)
    dp.include_router(common_router)

    @dp.errors()
    async def on_error(event: ErrorEvent):
        """Log the real error; show the user a short, friendly message."""
        logger.exception("Unhandled error", exc_info=event.exception)
        upd = event.update
        text = "❌ <b>Something went wrong</b>\n<i>Please try again. If it repeats, tell an admin.</i>"
        try:
            if upd.callback_query:
                await upd.callback_query.answer("Something went wrong. Please try again.", show_alert=True)
            elif upd.message:
                await upd.message.answer(text)
        except Exception:
            pass
        return True

    try:
        await bot.set_my_commands([
            BotCommand(command="start", description="Open the main menu"),
            BotCommand(command="stock", description="Material stock levels"),
            BotCommand(command="producible", description="m³ each grade can make"),
            BotCommand(command="receive", description="Record a delivery"),
            BotCommand(command="history", description="Material history"),
            BotCommand(command="cancel", description="Stop the current step"),
        ])
    except Exception as e:
        logger.warning(f"set_my_commands failed: {e}")

    async def shutdown():
        logger.info("Received shutdown signal, stopping bot...")
        await dp.stop_polling()
        await bot.session.close()
        logger.info("Bot stopped.")

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, lambda: asyncio.create_task(shutdown()))

    logger.info("Starting bot polling...")
    try:
        await dp.start_polling(bot, allowed_updates=["message", "callback_query"])
    except asyncio.CancelledError:
        pass
    finally:
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
