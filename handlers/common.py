from aiogram import Router, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery, ReplyKeyboardRemove
from sqlalchemy import select
from database.models import UserRole, User
from database.queries import AsyncSessionLocal, create_user, get_all_stocks, get_producible_volumes, add_audit_log, redeem_invite
from keyboards.menus import main_menu_rows, main_menu_text, ROLE_NAMES
from utils import materials as M
from utils.ui_style import (
    MATERIAL_ICON, MATERIAL_SHORT, PRODUCIBLE_RED_M3, PRODUCIBLE_YELLOW_M3, btn, error, nav_buttons, producible_level, row, screen, show,
    status_dot, stock_level, table, tip, title, typing,
)
from utils.logger import logger

router = Router()

NO_ACCESS = error("No access", "Ask an admin for an invite link.")


async def _drop_old_keyboard(message: Message):
    """Remove the old bottom keyboard from earlier versions of the bot."""
    try:
        m = await message.answer("…", reply_markup=ReplyKeyboardRemove())
        await m.delete()
    except Exception:
        pass


async def send_home(target, db_user, note=None):
    await show(target, main_menu_text(db_user, note), main_menu_rows(db_user.role))


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext, db_user):
    await state.clear()
    if db_user and db_user.is_active:
        await _drop_old_keyboard(message)
        await send_home(message, db_user)
        return
    if db_user and not db_user.is_active:
        await message.answer(error("Account switched off", "Ask an admin to turn it back on."))
        return
    args = message.text.split(maxsplit=1)
    token = args[1].strip() if len(args) > 1 else None
    async with AsyncSessionLocal() as session:
        all_users = (await session.execute(select(User))).scalars().all()
    if not all_users:
        async with AsyncSessionLocal() as session:
            user = await create_user(session, message.from_user.id, message.from_user.full_name, UserRole.ADMIN, message.from_user.username)
            await add_audit_log(session, message.from_user.id, "SELF_REGISTERED_ADMIN", f"First admin: {user.full_name}", user.id)
        await _drop_old_keyboard(message)
        await send_home(message, user, "✅ <b>Done</b>\nYou are the first Admin.")
        logger.info(f"First admin auto-registered: {message.from_user.id}")
        return
    if token:
        async with AsyncSessionLocal() as session:
            role, status = await redeem_invite(session, token, message.from_user.id, message.from_user.full_name, message.from_user.username)
            user = None
            if status == "ok":
                user = await session.scalar(select(User).where(User.telegram_id == message.from_user.id))
                await add_audit_log(session, message.from_user.id, "REGISTERED_VIA_INVITE_LINK", f"Registered as {role.value}", user.id if user else None)
        if status == "ok":
            await _drop_old_keyboard(message)
            await send_home(message, user, f"✅ <b>Done</b>\nWelcome! You joined as {ROLE_NAMES.get(role, role.value)}.")
            return
        if status == "registered":
            await message.answer(error("Already registered", "Ask an admin to restore your access."))
            return
        await message.answer(error("Invite not valid", "It may be used or expired. Ask for a new one."))
        return
    await message.answer(screen(title("📦", "CoBuilt Stock"), "Materials, deliveries & stock", NO_ACCESS))


@router.callback_query(F.data == "home")
async def cb_home(cb: CallbackQuery, state: FSMContext, db_user):
    await state.clear()
    if not (db_user and db_user.is_active):
        await show(cb, NO_ACCESS)
        return
    await send_home(cb, db_user)


@router.callback_query(F.data == "back")
async def cb_back_fallback(cb: CallbackQuery, state: FSMContext, db_user):
    """A Back with no step to return to goes Home."""
    await cb_home(cb, state, db_user)


@router.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery):
    await cb.answer()


# ========== STOCK STATUS ==========
async def stock_screen(target, db_user):
    await typing(target)
    async with AsyncSessionLocal() as session:
        stocks = await get_all_stocks(session)
    rows = [row(None, f"{'Item':<8}{'Stock':>11}{'Min':>8}")]
    for mat, (current, minimum) in stocks.items():
        dot = status_dot(stock_level(current, minimum))
        rows.append(row(dot.strip() or None, f"{MATERIAL_SHORT[mat]:<8}{current:>11,.0f}{minimum:>8,.0f}"))
    body = (table(rows) + "\n<i>kg · Admix in litres</i>\n"
            "🔴 at/below min  🟡 near min\n🟢 healthy")
    await show(target, screen(title("📦", "Material Stock"), "Balance and minimum level", body, stamp=True),
               nav_buttons(btn("🔄 Refresh", "m:stock"), btn("🏗️ Producible", "m:prod")))


@router.message(Command("stock"))
@router.message(F.text == "📦 Stock Status")
async def cmd_stock(message: Message, state: FSMContext, db_user):
    if not db_user or not db_user.is_active:
        await message.answer(NO_ACCESS)
        return
    await state.clear()
    await stock_screen(message, db_user)


@router.callback_query(F.data == "m:stock")
async def cb_stock(cb: CallbackQuery, state: FSMContext, db_user):
    if not db_user or not db_user.is_active:
        await show(cb, NO_ACCESS); return
    await state.clear()
    await stock_screen(cb, db_user)


# ========== PRODUCIBLE VOLUME ==========
async def producible_screen(target, db_user):
    await typing(target)
    async with AsyncSessionLocal() as session:
        rows_data, _stocks = await get_producible_volumes(session)
    if not rows_data:
        await show(target, screen(title("🏗️", "Producible Volume"), "No complete mix design",
                                  tip("Ask an admin to set the mix design."), stamp=True), nav_buttons())
        return
    rows = [row(None, f"{'Grade':<6}{'m³':>9}  {'Runs out':<9}")]
    for grade, vol, lim in rows_data:
        dot = status_dot(producible_level(vol))
        rows.append(row(dot.strip() or None, f"{grade:<6}{vol:>9,.1f}  {MATERIAL_SHORT[lim]:<9}"))
    body = (table(rows) + "\n" + tip("Each grade alone — not added together.") +
            f"\n🔴 under {PRODUCIBLE_RED_M3} m³  🟡 under {PRODUCIBLE_YELLOW_M3} m³")
    await show(target, screen(title("🏗️", "Producible Volume"), "Current stock ÷ mix design", body, stamp=True),
               nav_buttons(btn("🔄 Refresh", "m:prod"), btn("📦 Stock", "m:stock")))


@router.message(Command("producible"))
@router.message(F.text == "🏗️ Producible Volume")
async def cmd_producible(message: Message, state: FSMContext, db_user):
    if not db_user or not db_user.is_active:
        await message.answer(NO_ACCESS)
        return
    await state.clear()
    await producible_screen(message, db_user)


@router.callback_query(F.data == "m:prod")
async def cb_producible(cb: CallbackQuery, state: FSMContext, db_user):
    if not db_user or not db_user.is_active:
        await show(cb, NO_ACCESS); return
    await state.clear()
    await producible_screen(cb, db_user)


# ========== CANCEL / HOME BY TEXT ==========
@router.message(Command("cancel"))
@router.message(Command("menu"))
@router.message(F.text == "❌ Cancel")
async def cmd_cancel(message: Message, state: FSMContext, db_user):
    had_step = await state.get_state() is not None
    await state.clear()
    if not (db_user and db_user.is_active):
        await message.answer(NO_ACCESS)
        return
    await send_home(message, db_user, "❌ <b>Cancelled</b>\n<i>Nothing was saved.</i>" if had_step else None)
