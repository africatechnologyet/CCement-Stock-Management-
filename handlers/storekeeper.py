from aiogram import Router, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, CallbackQuery
from datetime import datetime
import asyncio
from database.models import UserRole
from database.queries import (
    AsyncSessionLocal, add_receipt, get_receipts, get_receipts_count, add_audit_log, get_all_users,
    get_material_usage, get_material_usage_count, get_adjustments, get_adjustments_count,
)
from keyboards.reply import main_menu, cancel_kb, back_kb, confirm_kb, material_kb
from keyboards.pagination import pagination_kb
from utils import materials as M
from utils.alerts import check_and_send_low_stock_alert
from utils.formatters import fmt_dt
from utils.logger import logger

router = Router()

class ReceiptStates(StatesGroup):
    supplier = State()
    truck = State()
    material = State()
    quantity = State()
    confirm = State()

class HistoryStates(StatesGroup):
    material = State()

def _require_role(db_user, *roles):
    return db_user and db_user.is_active and db_user.role in roles

def _qty_prompt(material):
    return f"Step 4/4 — Quantity of <b>{M.label(material)}</b> ({M.unit_word(material)}):"

@router.message(Command("receive"))
@router.message(F.text == "📥 Receive")
async def cmd_receive(message: Message, state: FSMContext, db_user):
    allowed = [UserRole.ADMIN, UserRole.STOREKEEPER]
    if not _require_role(db_user, *allowed):
        await message.answer("❌ Access denied.")
        return
    await state.clear()
    await state.set_state(ReceiptStates.material)
    await message.answer("📥 New Receipt\nStep 1/4 — Select Material:", reply_markup=material_kb(back=False))

@router.message(ReceiptStates.material)
async def receive_material(message: Message, state: FSMContext, db_user):
    if not message.text or message.text.startswith('/') or message.text in ("❌ Cancel", "🔙 Back"):
        await state.clear()
        await message.answer("🏠 Main Menu", reply_markup=main_menu(db_user.role))
        return
    material = M.material_from_text(message.text)
    if not material:
        await message.answer("⚠️ Choose a material using the buttons.", reply_markup=material_kb(back=False))
        return
    await state.update_data(material=material)
    await state.set_state(ReceiptStates.supplier)
    await message.answer(f"📦 {M.name_with_unit(material)}\nStep 2/4 — Supplier Name:", reply_markup=back_kb())

@router.message(ReceiptStates.supplier)
async def receive_supplier(message: Message, state: FSMContext, db_user):
    if not message.text or message.text.startswith('/') or message.text == "❌ Cancel":
        await state.clear()
        await message.answer("🏠 Main Menu", reply_markup=main_menu(db_user.role))
        return
    if message.text == "🔙 Back":
        await state.set_state(ReceiptStates.material)
        await message.answer("Step 1/4 — Select Material:", reply_markup=material_kb(back=False))
        return
    await state.update_data(supplier=message.text.strip())
    await state.set_state(ReceiptStates.truck)
    await message.answer("Step 3/4 — Truck Plate Number:", reply_markup=back_kb())

@router.message(ReceiptStates.truck)
async def receive_truck(message: Message, state: FSMContext, db_user):
    if not message.text or message.text.startswith('/') or message.text == "❌ Cancel":
        await state.clear()
        await message.answer("🏠 Main Menu", reply_markup=main_menu(db_user.role))
        return
    if message.text == "🔙 Back":
        await state.set_state(ReceiptStates.supplier)
        await message.answer("Step 2/4 — Supplier Name:", reply_markup=back_kb())
        return
    await state.update_data(truck=message.text.strip().upper())
    material = (await state.get_data())["material"]
    await state.set_state(ReceiptStates.quantity)
    await message.answer(_qty_prompt(material), parse_mode="HTML", reply_markup=back_kb())

@router.message(ReceiptStates.quantity)
async def receive_quantity(message: Message, state: FSMContext, db_user):
    if not message.text or message.text.startswith('/') or message.text == "❌ Cancel":
        await state.clear()
        await message.answer("🏠 Main Menu", reply_markup=main_menu(db_user.role))
        return
    if message.text == "🔙 Back":
        await state.set_state(ReceiptStates.truck)
        await message.answer("Step 3/4 — Truck Plate Number:", reply_markup=back_kb())
        return
    data = await state.get_data()
    material = data["material"]
    try:
        qty = float(message.text.strip().replace(",",""))
        if qty <= 0: raise ValueError
    except ValueError:
        await message.answer(f"⚠️ Invalid quantity. Enter {M.label(material)} in {M.unit_word(material)}.")
        return
    await state.update_data(quantity=qty)
    await state.set_state(ReceiptStates.confirm)
    await message.answer(
        f"📋 Confirm Receipt\n📦 Material: {M.name_with_unit(material)}\n🏭 Supplier: {data['supplier']}\n"
        f"🚚 Truck: {data['truck']}\n⚖️ Quantity: {M.fmt_qty(qty, material)}\nConfirm?",
        reply_markup=confirm_kb())

@router.message(ReceiptStates.confirm)
async def receive_confirm(message: Message, state: FSMContext, db_user, bot):
    data = await state.get_data()
    if message.text == "🔙 Back":
        await state.set_state(ReceiptStates.quantity)
        await message.answer(_qty_prompt(data["material"]), parse_mode="HTML", reply_markup=back_kb())
        return
    if message.text != "✅ Confirm":
        await state.clear()
        await message.answer("❌ Cancelled.", reply_markup=main_menu(db_user.role))
        return
    await state.clear()
    material = data["material"]
    name = M.label(material)
    try:
        async with AsyncSessionLocal() as session:
            receipt, new_stock = await add_receipt(session, db_user.id, data["supplier"], data["truck"], data["quantity"], material)
            await add_audit_log(session, message.from_user.id, "RECEIPT_ADDED",
                                f"Material: {name}, Supplier: {data['supplier']}, Qty: {M.fmt_qty(data['quantity'], material)}", user_id=db_user.id)

            notif_text = (f"🚛 <b>New {name} Truck Received</b>\n━━━━━━━━━━━━━━━━━━━━━━\n📦 Material: <b>{name}</b>\n🏭 Supplier: <b>{data['supplier']}</b>\n"
                          f"🚚 Truck: <b>{data['truck']}</b>\n⚖️ Quantity: <b>{M.fmt_qty(data['quantity'], material)}</b>\n"
                          f"📊 New {name} Balance: <b>{M.fmt_qty(new_stock, material)}</b>\n👤 Recorded by: {db_user.full_name}\n🕐 {fmt_dt(datetime.utcnow())}")
            async def notify():
                async with AsyncSessionLocal() as ns:
                    for u in await get_all_users(ns):
                        if u.role == UserRole.ADMIN and u.is_active:
                            try:
                                await bot.send_message(u.telegram_id, notif_text, parse_mode="HTML")
                            except Exception as e:
                                logger.warning(f"Notify {u.telegram_id} failed: {e}")
            asyncio.create_task(notify())

        await message.answer(
            f"✅ {name} receipt recorded!\n⚖️ Received: {M.fmt_qty(data['quantity'], material)}\n"
            f"📊 New {name} balance: <b>{M.fmt_qty(new_stock, material)}</b>",
            parse_mode="HTML", reply_markup=main_menu(db_user.role))
        await check_and_send_low_stock_alert(bot, new_stock, material)
    except Exception as e:
        await message.answer(f"❌ Error: {e}", reply_markup=main_menu(db_user.role))


# ========== HISTORY (per material) ==========
@router.message(Command("history"))
@router.message(F.text == "📜 History")
async def cmd_history(message: Message, state: FSMContext, db_user):
    if not (db_user and db_user.is_active):
        await message.answer("❌ Access denied.")
        return
    await state.clear()
    await state.set_state(HistoryStates.material)
    await message.answer("📜 History — Select Material:", reply_markup=material_kb(back=False))

@router.message(HistoryStates.material)
async def history_material(message: Message, state: FSMContext, db_user):
    if not message.text or message.text.startswith('/') or message.text == "❌ Cancel":
        await state.clear()
        await message.answer("🏠 Main Menu", reply_markup=main_menu(db_user.role))
        return
    material = M.material_from_text(message.text)
    if not material:
        await message.answer("⚠️ Choose a material using the buttons.", reply_markup=material_kb(back=False))
        return
    await state.set_state(None)
    await state.update_data(page=1, db_user=db_user, history_material=material)
    await message.answer(f"📜 {M.label(material)} history:", reply_markup=main_menu(db_user.role))
    await show_history_page(message, 1, state)

def _usage_line(u, material):
    extra = ""
    if u["m3"]:
        extra = f" | {u['m3']:g} m³" + (f" {u['grade']}" if u["grade"] else "") + (f" @ {u['per_m3']:g} {M.unit(material)}/m³" if u["per_m3"] else "")
    return f"#{u['id']} | {fmt_dt(u['timestamp'])}\n   {M.fmt_qty(u['quantity'], material)}{extra}\n   Stock after: {M.fmt_qty(u['stock_after'], material)}"

async def show_history_page(message: Message, page: int, state: FSMContext, callback_query: CallbackQuery = None):
    data = await state.get_data()
    db_user = data.get("db_user")
    material = data.get("history_material", "cement")
    if not db_user: return
    name = M.label(material)
    limit, offset = 5, (page-1)*5
    async with AsyncSessionLocal() as session:
        if db_user.role == UserRole.STOREKEEPER:
            records = await get_receipts(session, user_id=db_user.id, offset=offset, limit=limit, material=material)
            total = await get_receipts_count(session, user_id=db_user.id, material=material)
            title = f"📜 Recent {name} Receipts"
            lines = [f"#{r.id} | {fmt_dt(r.timestamp)}\n   {M.fmt_qty(r.quantity_kg, material)} from {r.supplier_name} ({r.truck_number})\n   Stock after: {M.fmt_qty(r.stock_after, material)}" for r in records]
        elif db_user.role == UserRole.OPERATOR:
            records = await get_material_usage(session, material, user_id=db_user.id, offset=offset, limit=limit)
            total = await get_material_usage_count(session, material, user_id=db_user.id)
            title = f"📜 Recent {name} Consumptions"
            lines = [_usage_line(u, material) for u in records]
        else:
            receipts = await get_receipts(session, offset=offset, limit=limit, material=material)
            usage = await get_material_usage(session, material, offset=offset, limit=limit)
            adjustments = await get_adjustments(session, offset=offset, limit=limit, material=material)
            total = max(await get_receipts_count(session, material=material),
                        await get_material_usage_count(session, material),
                        await get_adjustments_count(session, material=material))
            title = f"📜 Recent {name} Transactions"
            lines = []
            if receipts:
                lines += ["Receipts:"] + [f"  📥 #{r.id} {fmt_dt(r.timestamp)} | {M.fmt_qty(r.quantity_kg, material)} from {r.supplier_name} → {M.fmt_qty(r.stock_after, material)}" for r in receipts]
            if usage:
                lines += ["\nConsumptions:"] + [f"  📤 #{u['id']} {fmt_dt(u['timestamp'])} | {M.fmt_qty(u['quantity'], material)}" + (f" | {u['m3']:g} m³ {u['grade'] or ''}" if u["m3"] else "") + f" → {M.fmt_qty(u['stock_after'], material)}" for u in usage]
            if adjustments:
                lines += ["\nAdjustments:"] + [f"  {'➕' if a.adjustment_type.value == 'add' else '➖'} #{a.id} {fmt_dt(a.timestamp)} | {M.fmt_qty(a.quantity_kg, material)} ({a.reason}) → {M.fmt_qty(a.stock_after, material)}" for a in adjustments]
    if not lines: text = f"No {name} records found."
    else: text = f"{title}\n\n" + "\n".join(lines)
    total_pages = (total + limit - 1) // limit
    kb = pagination_kb(page, total_pages, "history")
    if callback_query:
        await callback_query.message.edit_text(text, reply_markup=kb)
        await callback_query.answer()
    else:
        await message.answer(text, reply_markup=kb)

@router.callback_query(lambda c: c.data and c.data.startswith("history_"))
async def history_page_callback(callback: CallbackQuery, state: FSMContext):
    page = int(callback.data.split("_")[1])
    await show_history_page(callback.message, page, state, callback_query=callback)
