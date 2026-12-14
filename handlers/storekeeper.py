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
    get_material_threshold,
)
from utils import materials as M
from utils.alerts import check_and_send_low_stock_alert
from utils.ui_style import (
    DIVIDER, MATERIAL_ICON, MATERIAL_SHORT, btn, confirm_rows, cut, error, material_rows, nav_buttons,
    qty as fmt_qty, row, safe, screen, show, status_dot, stock_level, success, table, timestamp,
    tip, title, typing, unit_of, when,
)
from utils.logger import logger

router = Router()

class ReceiptStates(StatesGroup):
    material = State()
    supplier = State()
    truck = State()
    quantity = State()
    confirm = State()

class HistoryStates(StatesGroup):
    material = State()

NO_ACCESS = error("No access", "Ask an admin for an invite link.")

# One-tap supplier buttons on Step 2, per material. Other suppliers can still be typed.
QUICK_SUPPLIERS = {"cement": ["Lemi", "Dangote"], "sand": ["Tinsae Tesfaye"]}

def _require_role(db_user, *roles):
    return db_user and db_user.is_active and db_user.role in roles

def _mat_line(material):
    return f"{MATERIAL_ICON[material]} {M.label(material)} ({unit_of(material)})"

def _head(step, sub):
    return f"{title('🚛', 'Receive Delivery')}\n<i>Step {step}/4 · {safe(sub)}</i>\n{DIVIDER}"

def _so_far(data):
    rows = []
    if data.get("material"): rows.append(row(MATERIAL_ICON[data["material"]], f"{M.label(data['material'])} ({unit_of(data['material'])})"))
    if data.get("supplier"): rows.append(row(None, cut(data["supplier"], 26)))
    if data.get("truck"):    rows.append(row("🚛", cut(data["truck"], 26)))
    return table(rows) if rows else ""

def _step_rows():
    return [[btn("⬅️ Back", "back"), btn("🏠 Home", "home")]]

# ---- step screens ----
async def ask_material(target, state):
    await state.set_state(ReceiptStates.material)
    await show(target, _head(1, "Choose material"),
               material_rows(M.MATERIAL_KEYS) + [[btn("⬅️ Back", "home"), btn("🏠 Home", "home")]])

async def ask_supplier(target, state):
    await state.set_state(ReceiptStates.supplier)
    data = await state.get_data()
    quick = QUICK_SUPPLIERS.get(data.get("material"), [])
    icon = MATERIAL_ICON.get(data.get("material"), "🚛")
    rows = [[btn(f"{icon} {n}", f"sup:{n}") for n in quick[i:i + 2]] for i in range(0, len(quick), 2)]
    sub = "Tap or type name" if quick else "Type supplier"
    await show(target, f"{_head(2, sub)}\n{_so_far(data)}", rows + _step_rows())

async def ask_truck(target, state):
    await state.set_state(ReceiptStates.truck)
    data = await state.get_data()
    await show(target, f"{_head(3, 'Type truck plate')}\n{_so_far(data)}", _step_rows())

async def ask_quantity(target, state, note=None):
    await state.set_state(ReceiptStates.quantity)
    data = await state.get_data()
    mat = data["material"]
    text = f"{_head(4, f'Type quantity ({unit_of(mat)})')}\n{_so_far(data)}"
    if note:
        text = f"{note}\n{text}"
    await show(target, text, _step_rows())

async def ask_confirm(target, state):
    await state.set_state(ReceiptStates.confirm)
    data = await state.get_data()
    mat = data["material"]
    body = table([
        row(MATERIAL_ICON[mat], f"{M.label(mat)} ({unit_of(mat)})"),
        row(None, f"{'Supplier':<9}{cut(data['supplier'], 17):>17}"),
        row("🚛", f"{'Truck':<9}{cut(data['truck'], 17):>17}"),
        row(None, f"{'Quantity':<9}{fmt_qty(data['quantity'], mat):>17}"),
    ])
    await show(target, screen(title("🚛", "Confirm Delivery"), "Check, then confirm", body),
               confirm_rows(yes="rcv:yes"))

# ---- entry ----
async def start_receive(target, state, db_user):
    if not _require_role(db_user, UserRole.ADMIN, UserRole.STOREKEEPER):
        await show(target, error("Not allowed", "Only storekeepers and admins receive stock."), nav_buttons())
        return
    await state.clear()
    await ask_material(target, state)

@router.message(Command("receive"))
@router.message(F.text == "📥 Receive")
async def cmd_receive(message: Message, state: FSMContext, db_user):
    await start_receive(message, state, db_user)

@router.callback_query(F.data == "m:receive")
async def cb_receive(cb: CallbackQuery, state: FSMContext, db_user):
    await start_receive(cb, state, db_user)

# ---- step handlers ----
@router.callback_query(ReceiptStates.material, F.data.startswith("mat:"))
async def receive_material(cb: CallbackQuery, state: FSMContext):
    material = cb.data.split(":", 1)[1]
    if material not in M.MATERIALS:
        await cb.answer(); return
    await state.update_data(material=material)
    await ask_supplier(cb, state)

@router.message(ReceiptStates.supplier, F.text, ~F.text.startswith("/"))
async def receive_supplier(message: Message, state: FSMContext):
    await state.update_data(supplier=message.text.strip())
    await ask_truck(message, state)

@router.callback_query(ReceiptStates.supplier, F.data.startswith("sup:"))
async def receive_supplier_button(cb: CallbackQuery, state: FSMContext):
    await state.update_data(supplier=cb.data.split(":", 1)[1])
    await ask_truck(cb, state)

@router.message(ReceiptStates.truck, F.text, ~F.text.startswith("/"))
async def receive_truck(message: Message, state: FSMContext):
    await state.update_data(truck=message.text.strip().upper())
    await ask_quantity(message, state)

@router.message(ReceiptStates.quantity, F.text, ~F.text.startswith("/"))
async def receive_quantity(message: Message, state: FSMContext):
    data = await state.get_data()
    material = data["material"]
    try:
        qty = float((message.text or "").strip().replace(",", ""))
        if qty <= 0: raise ValueError
    except ValueError:
        await ask_quantity(message, state, error("Not a valid quantity", f"Type a number in {M.unit_word(material)}."))
        return
    await state.update_data(quantity=qty)
    await ask_confirm(message, state)

@router.message(ReceiptStates.material, F.text, ~F.text.startswith("/"))
async def receive_material_typed(message: Message, state: FSMContext):
    await message.answer(tip("Tap a material button above."))

@router.message(ReceiptStates.confirm, F.text, ~F.text.startswith("/"))
async def receive_confirm_typed(message: Message, state: FSMContext):
    await message.answer(tip("Tap ✅ Confirm or ❌ Cancel above."))

# ---- back ----
@router.callback_query(ReceiptStates.material, F.data == "back")
async def back_from_material(cb, state: FSMContext, db_user):
    from handlers.common import cb_home
    await cb_home(cb, state, db_user)

@router.callback_query(ReceiptStates.supplier, F.data == "back")
async def back_to_material(cb, state: FSMContext):
    await ask_material(cb, state)

@router.callback_query(ReceiptStates.truck, F.data == "back")
async def back_to_supplier(cb, state: FSMContext):
    await ask_supplier(cb, state)

@router.callback_query(ReceiptStates.quantity, F.data == "back")
async def back_to_truck(cb, state: FSMContext):
    await ask_truck(cb, state)

@router.callback_query(ReceiptStates.confirm, F.data == "back")
async def back_to_quantity(cb, state: FSMContext):
    await ask_quantity(cb, state)

# ---- save ----
@router.callback_query(ReceiptStates.confirm, F.data == "rcv:yes")
async def receive_confirm(cb: CallbackQuery, state: FSMContext, db_user, bot):
    if not _require_role(db_user, UserRole.ADMIN, UserRole.STOREKEEPER):
        await state.clear()
        await show(cb, error("Not allowed", "Your access changed."), nav_buttons()); return
    data = await state.get_data()
    await state.clear()
    material = data["material"]
    name = M.label(material)
    icon = MATERIAL_ICON[material]
    await typing(cb)
    try:
        async with AsyncSessionLocal() as session:
            receipt, new_stock = await add_receipt(session, db_user.id, data["supplier"], data["truck"], data["quantity"], material)
            await add_audit_log(session, cb.from_user.id, "RECEIPT_ADDED",
                                f"Material: {name}, Supplier: {data['supplier']}, Qty: {M.fmt_qty(data['quantity'], material)}", user_id=db_user.id)
            minimum = await get_material_threshold(session, material)
    except Exception:
        logger.exception("Receipt save failed")
        await show(cb, error("Delivery not saved", "Please try again. If it repeats, tell an admin."),
                   nav_buttons(btn("🚛 Try Again", "m:receive")))
        return

    dot = status_dot(stock_level(new_stock, minimum)).strip() or None
    rows = [row(icon, f"{'Received':<10}{fmt_qty(data['quantity'], material):>16}"),
            row(dot, f"{'Balance':<10}{fmt_qty(new_stock, material):>16}")]
    summary = (f"{icon} {safe(MATERIAL_SHORT[material])} delivery saved.\n"
               f"Receipt <code>#{receipt.id}</code> · 🚛 <code>{safe(cut(data['truck'], 14))}</code>\n"
               + table(rows))
    await show(cb, success(summary),
               nav_buttons(btn("🚛 Receive More", "m:receive"), btn("📦 Stock", "m:stock")))

    notif = screen(title("🚛", f"{name} Received"), f"Recorded by {cut(db_user.full_name, 20)}",
                   table([row(icon, f"{'Quantity':<10}{fmt_qty(data['quantity'], material):>16}"),
                          row(None, f"{'Balance':<10}{fmt_qty(new_stock, material):>16}")]) +
                   f"\n📍 {safe(cut(data['supplier'], 26))}" +
                   f"\n🚛 <code>{safe(cut(data['truck'], 20))}</code>")
    async def notify():
        async with AsyncSessionLocal() as ns:
            for u in await get_all_users(ns):
                if u.role == UserRole.ADMIN and u.is_active and u.telegram_id != cb.from_user.id:
                    try:
                        await bot.send_message(u.telegram_id, notif)
                    except Exception as e:
                        logger.warning(f"Notify {u.telegram_id} failed: {e}")
    asyncio.create_task(notify())
    await check_and_send_low_stock_alert(bot, new_stock, material)


# ========== HISTORY (per material) ==========
PAGE = 5

async def ask_history_material(target, state):
    await state.set_state(HistoryStates.material)
    await show(target, screen(title("📊", "History"), "Choose a material"),
               material_rows(M.MATERIAL_KEYS) + [[btn("⬅️ Back", "home"), btn("🏠 Home", "home")]])

@router.message(Command("history"))
@router.message(F.text == "📜 History")
async def cmd_history(message: Message, state: FSMContext, db_user):
    if not (db_user and db_user.is_active):
        await message.answer(NO_ACCESS); return
    await state.clear()
    await ask_history_material(message, state)

@router.callback_query(F.data == "m:history")
async def cb_history(cb: CallbackQuery, state: FSMContext, db_user):
    if not (db_user and db_user.is_active):
        await show(cb, NO_ACCESS); return
    await state.clear()
    await ask_history_material(cb, state)

@router.message(HistoryStates.material, F.text, ~F.text.startswith("/"))
async def history_material_typed(message: Message):
    await message.answer(tip("Tap a material button above."))

@router.callback_query(HistoryStates.material, F.data.startswith("mat:"))
async def history_material(cb: CallbackQuery, state: FSMContext, db_user):
    material = cb.data.split(":", 1)[1]
    if material not in M.MATERIALS:
        await cb.answer(); return
    await state.set_state(None)
    await state.update_data(history_material=material)
    await show_history_page(cb, material, 1, db_user)

def _rec_rows(r, material):
    return [row("🚛", f"{when(r.timestamp):<12}{fmt_qty(r.quantity_kg, material):>15}"),
            row(None, f"{cut(r.supplier_name, 13):<13}{cut(r.truck_number, 14):>14}"),
            row(None, f"{'Balance':<10}{fmt_qty(r.stock_after, material):>17}")]

def _use_rows(u, material):
    detail = f"{(u['m3'] or 0):g} m³ {u['grade'] or ''}".strip() if u["m3"] else "Used"
    return [row("🏗️", f"{when(u['timestamp']):<12}{fmt_qty(u['quantity'], material):>15}"),
            row(None, f"{cut(detail, 13):<13}{cut(u['project'] or '', 14):>14}"),
            row(None, f"{'Balance':<10}{fmt_qty(u['stock_after'], material):>17}")]

def _adj_rows(a, material):
    sign = "+" if a.adjustment_type.value == "add" else "−"
    return [row("⚙️", f"{when(a.timestamp):<12}{sign + fmt_qty(a.quantity_kg, material):>15}"),
            row(None, cut(a.reason, 27)),
            row(None, f"{'Balance':<10}{fmt_qty(a.stock_after, material):>17}")]

async def show_history_page(target, material, page, db_user):
    await typing(target)
    name = M.label(material)
    offset = (page - 1) * PAGE
    sections = []
    async with AsyncSessionLocal() as session:
        if db_user.role == UserRole.STOREKEEPER:
            recs = await get_receipts(session, user_id=db_user.id, offset=offset, limit=PAGE, material=material)
            total = await get_receipts_count(session, user_id=db_user.id, material=material)
            if recs: sections.append(("🚛 Deliveries", [x for r in recs for x in _rec_rows(r, material)]))
        elif db_user.role == UserRole.OPERATOR:
            uses = await get_material_usage(session, material, user_id=db_user.id, offset=offset, limit=PAGE)
            total = await get_material_usage_count(session, material, user_id=db_user.id)
            if uses: sections.append(("🏗️ Used in production", [x for u in uses for x in _use_rows(u, material)]))
        else:
            recs = await get_receipts(session, offset=offset, limit=PAGE, material=material)
            uses = await get_material_usage(session, material, offset=offset, limit=PAGE)
            adjs = await get_adjustments(session, offset=offset, limit=PAGE, material=material)
            total = max(await get_receipts_count(session, material=material),
                        await get_material_usage_count(session, material),
                        await get_adjustments_count(session, material=material))
            if recs: sections.append(("🚛 Deliveries", [x for r in recs for x in _rec_rows(r, material)]))
            if uses: sections.append(("🏗️ Used in production", [x for u in uses for x in _use_rows(u, material)]))
            if adjs: sections.append(("⚙️ Adjustments", [x for a in adjs for x in _adj_rows(a, material)]))
    pages = max(1, (total + PAGE - 1) // PAGE)
    if sections:
        body = "\n".join(f"<b>{h}</b>\n{table(rows)}" for h, rows in sections)
    else:
        body = ""
    nav = []
    if page < pages: nav.append(btn("📊 Older", f"hist:{material}:{page + 1}"))
    if page > 1:     nav.append(btn("📊 Newer", f"hist:{material}:{page - 1}"))
    sub = f"{name} ({unit_of(material)}) · page {page}/{pages}" if sections else f"{name} · no records yet"
    await show(target, screen(title("📊", "History"), sub, body),
               ([nav] if nav else []) + [[btn("⬅️ Back", "m:history"), btn("🏠 Home", "home")]])

@router.callback_query(F.data.startswith("hist:"))
async def history_page_callback(cb: CallbackQuery, db_user):
    if not (db_user and db_user.is_active):
        await show(cb, NO_ACCESS); return
    _, material, page = cb.data.split(":")
    if material not in M.MATERIALS:
        await cb.answer(); return
    await show_history_page(cb, material, int(page), db_user)
