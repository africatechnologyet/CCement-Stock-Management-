"""
Admin-only handlers: /adduser, /users, /adjust, /set_low_stock,
/add_recipient, /recipients, /del_recipient, /audit
"""
import re
import secrets
from datetime import datetime, timedelta
from aiogram import BaseMiddleware, Router, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton, CallbackQuery

from database.models import UserRole, AdjustmentType
from database.queries import (
    AsyncSessionLocal,
    get_user_by_telegram_id,
    create_user,
    get_all_users,
    add_adjustment,
    set_setting,
    get_low_stock_threshold,
    add_recipient,
    list_recipients,
    remove_recipient,
    get_audit_logs,
    add_audit_log,
    get_audit_logs_count,
    get_active_cement_factors,
    set_cement_grade_factor,
    get_material_threshold, get_mix_design, set_mix_factor, get_admixture_sg,
    update_user_role, deactivate_user, create_invite,
)
from keyboards.reply import (
    main_menu, cancel_kb, adjustment_type_kb, back_kb, back_confirm_kb,
    group_type_kb, confirm_kb, role_selection_kb, material_kb, grade_kb
)
from utils import materials as M
from keyboards.pagination import pagination_kb
from utils.alerts import check_and_send_low_stock_alert
from utils.formatters import fmt_kg, fmt_dt
from utils.logger import logger

router = Router()

def _is_admin(db_user):
    return db_user and db_user.is_active and db_user.role == UserRole.ADMIN

class AdminAccessMiddleware(BaseMiddleware):
    """Re-check admin authority on every admin-router update, including FSM steps."""
    async def __call__(self, handler, event, data):
        db_user = data.get("db_user")
        if not _is_admin(db_user):
            state = data.get("state")
            if state is not None:
                await state.clear()
            if isinstance(event, Message):
                await event.answer("❌ Admin access required. Your administrator access may have changed.")
            elif isinstance(event, CallbackQuery):
                await event.answer("Admin access required.", show_alert=True)
            return
        return await handler(event, data)


# Every route in this module is administrative. This also protects confirmation
# steps if an administrator is demoted or deactivated mid-workflow.
router.message.middleware(AdminAccessMiddleware())
router.callback_query.middleware(AdminAccessMiddleware())


# ========== ADD USER ==========
class AddUserStates(StatesGroup):
    telegram_id = State()
    full_name = State()
    role = State()
    confirm = State()

@router.message(Command("adduser"))
async def cmd_adduser(message: Message, state: FSMContext, db_user):
    if not _is_admin(db_user):
        await message.answer("❌ Admin only.")
        return
    await state.clear()
    await state.set_state(AddUserStates.telegram_id)
    await message.answer(
        "👤 <b>Add New User</b>\n\nStep 1/3 — Enter Telegram ID:",
        parse_mode="HTML", reply_markup=cancel_kb()
    )

@router.message(AddUserStates.telegram_id)
async def adduser_telegram_id(message: Message, state: FSMContext, db_user):
    if message.text in ("❌ Cancel", "🔙 Back"):
        await state.clear()
        await message.answer("🏠 Main Menu", reply_markup=main_menu(db_user.role))
        return
    try:
        tid = int(message.text.strip())
    except ValueError:
        await message.answer("⚠️ Invalid ID.")
        return
    async with AsyncSessionLocal() as session:
        existing = await get_user_by_telegram_id(session, tid)
    if existing:
        await message.answer(f"⚠️ User {existing.full_name} already registered.", reply_markup=main_menu(db_user.role))
        await state.clear()
        return
    await state.update_data(telegram_id=tid)
    await state.set_state(AddUserStates.full_name)
    await message.answer("Step 2/3 — Enter Full Name:", reply_markup=back_kb())

@router.message(AddUserStates.full_name)
async def adduser_full_name(message: Message, state: FSMContext):
    if message.text == "🔙 Back":
        await state.set_state(AddUserStates.telegram_id)
        await message.answer("Step 1/3 — Enter Telegram ID:", reply_markup=cancel_kb())
        return
    full_name = message.text.strip()
    if not full_name:
        await message.answer("⚠️ Name cannot be empty.")
        return
    await state.update_data(full_name=full_name)
    await state.set_state(AddUserStates.role)
    await message.answer("Step 3/3 — Select Role:", reply_markup=role_selection_kb())

ROLE_MAP = {"🏪 Storekeeper": UserRole.STOREKEEPER, "⚙️ Operator": UserRole.OPERATOR, "📊 Management": UserRole.MANAGEMENT, "🔑 Admin": UserRole.ADMIN}
@router.message(AddUserStates.role)
async def adduser_role(message: Message, state: FSMContext):
    if message.text == "🔙 Back":
        await state.set_state(AddUserStates.full_name)
        await message.answer("Step 2/3 — Enter Full Name:", reply_markup=back_kb())
        return
    role = ROLE_MAP.get(message.text)
    if not role:
        await message.answer("⚠️ Use the buttons.")
        return
    await state.update_data(role=role)
    data = await state.get_data()
    await state.set_state(AddUserStates.confirm)
    await message.answer(f"📋 Confirm New User\n━━━━━━━━━━━━━━━━━━\n🆔 ID: {data['telegram_id']}\n👤 Name: {data['full_name']}\n🎭 Role: {role.value.title()}\n━━━━━━━━━━━━━━━━━━\nConfirm?", reply_markup=back_confirm_kb())

@router.message(AddUserStates.confirm)
async def adduser_confirm(message: Message, state: FSMContext, db_user):
    if message.text == "🔙 Back":
        await state.set_state(AddUserStates.role)
        await message.answer("Select Role:", reply_markup=role_selection_kb())
        return
    if message.text != "✅ Confirm":
        await state.clear()
        await message.answer("❌ Cancelled.", reply_markup=main_menu(db_user.role))
        return
    data = await state.get_data()
    await state.clear()
    async with AsyncSessionLocal() as session:
        await create_user(session, data["telegram_id"], data["full_name"], data["role"], created_by=message.from_user.id)
        await add_audit_log(session, message.from_user.id, "USER_ADDED", f"Added {data['full_name']} as {data['role'].value}", user_id=db_user.id)
    await message.answer(f"✅ User {data['full_name']} added.", reply_markup=main_menu(db_user.role))


# ========== USERS LIST ==========
@router.message(Command("users"))
@router.message(F.text == "👥 Users")
async def cmd_users(message: Message, db_user):
    if not _is_admin(db_user):
        await message.answer("❌ Admin only.")
        return
    async with AsyncSessionLocal() as session:
        users = await get_all_users(session)
    if not users:
        await message.answer("No users.", reply_markup=main_menu(db_user.role))
        return
    lines = ["👥 Registered Users:\n"]
    for u in users:
        status = "✅" if u.is_active else "❌"
        lines.append(f"{status} {u.full_name} | {u.role.value.title()} | ID: {u.telegram_id}")
    await message.answer("\n".join(lines), parse_mode="HTML", reply_markup=main_menu(db_user.role))


# ========== STOCK ADJUSTMENT ==========
class AdjustStates(StatesGroup):
    adj_type = State()
    material = State()
    quantity = State()
    reason = State()
    confirm = State()

def _adj_qty_prompt(material):
    return f"Enter <b>{M.label(material)}</b> quantity ({M.unit_word(material)}):"

@router.message(Command("adjust"))
@router.message(F.text == "⚙️ Adjust Stock")
async def cmd_adjust(message: Message, state: FSMContext, db_user):
    if not _is_admin(db_user):
        await message.answer("❌ Admin only.")
        return
    await state.clear()
    await state.set_state(AdjustStates.adj_type)
    await message.answer("Select adjustment type:", reply_markup=adjustment_type_kb())

@router.message(AdjustStates.adj_type)
async def adjust_type(message: Message, state: FSMContext, db_user):
    if not message.text or message.text.startswith("/") or message.text == "❌ Cancel":
        await state.clear()
        await message.answer("🏠 Main Menu", reply_markup=main_menu(db_user.role))
        return
    if message.text == "➕ Add Stock":
        adj_type = AdjustmentType.ADD
    elif message.text == "➖ Deduct Stock":
        adj_type = AdjustmentType.DEDUCT
    else:
        await message.answer("⚠️ Choose Add or Deduct.")
        return
    await state.update_data(adj_type=adj_type.value)
    await state.set_state(AdjustStates.material)
    await message.answer("Select Material:", reply_markup=material_kb())

@router.message(AdjustStates.material)
async def adjust_material(message: Message, state: FSMContext, db_user):
    if not message.text or message.text.startswith("/") or message.text == "❌ Cancel":
        await state.clear()
        await message.answer("🏠 Main Menu", reply_markup=main_menu(db_user.role))
        return
    if message.text == "🔙 Back":
        await state.set_state(AdjustStates.adj_type)
        await message.answer("Select adjustment type:", reply_markup=adjustment_type_kb())
        return
    material = M.material_from_text(message.text)
    if not material:
        await message.answer("⚠️ Choose a material using the buttons.", reply_markup=material_kb())
        return
    await state.update_data(material=material)
    await state.set_state(AdjustStates.quantity)
    await message.answer(_adj_qty_prompt(material), parse_mode="HTML", reply_markup=back_kb())

@router.message(AdjustStates.quantity)
async def adjust_quantity(message: Message, state: FSMContext, db_user):
    if not message.text or message.text.startswith('/') or message.text == "❌ Cancel":
        await state.clear()
        await message.answer("🏠 Main Menu", reply_markup=main_menu(db_user.role))
        return
    if message.text == "🔙 Back":
        await state.set_state(AdjustStates.material)
        await message.answer("Select Material:", reply_markup=material_kb())
        return
    material = (await state.get_data())["material"]
    try:
        qty = float(message.text.strip().replace(",",""))
        if qty <= 0: raise ValueError
    except ValueError:
        await message.answer(f"⚠️ Invalid quantity. Enter {M.label(material)} in {M.unit_word(material)}.")
        return
    await state.update_data(quantity=qty)
    await state.set_state(AdjustStates.reason)
    await message.answer("Enter Reason:", reply_markup=back_kb())

@router.message(AdjustStates.reason)
async def adjust_reason(message: Message, state: FSMContext, db_user):
    if not message.text or message.text == "❌ Cancel":
        await state.clear()
        await message.answer("🏠 Main Menu", reply_markup=main_menu(db_user.role))
        return
    data = await state.get_data()
    if message.text == "🔙 Back":
        await state.set_state(AdjustStates.quantity)
        await message.answer(_adj_qty_prompt(data["material"]), parse_mode="HTML", reply_markup=back_kb())
        return
    await state.update_data(reason=message.text.strip())
    data = await state.get_data()
    material = data["material"]
    emoji = "➕" if data["adj_type"] == AdjustmentType.ADD.value else "➖"
    await state.set_state(AdjustStates.confirm)
    await message.answer(f"📋 Confirm Adjustment\n📦 Material: {M.name_with_unit(material)}\nType: {emoji} {data['adj_type'].title()}\n"
                         f"Qty: {M.fmt_qty(data['quantity'], material)}\nReason: {data['reason']}\nConfirm?", reply_markup=back_confirm_kb())

@router.message(AdjustStates.confirm)
async def adjust_confirm(message: Message, state: FSMContext, db_user, bot):
    if message.text == "🔙 Back":
        await state.set_state(AdjustStates.reason)
        await message.answer("Enter Reason:", reply_markup=back_kb())
        return
    if message.text != "✅ Confirm":
        await state.clear()
        await message.answer("❌ Cancelled.", reply_markup=main_menu(db_user.role))
        return
    data = await state.get_data()
    await state.clear()
    material = data["material"]
    try:
        async with AsyncSessionLocal() as session:
            adj, new_stock = await add_adjustment(session, db_user.id, AdjustmentType(data["adj_type"]), data["quantity"], data["reason"], material)
            await add_audit_log(session, message.from_user.id, "STOCK_ADJUSTED",
                                f"Material: {M.label(material)}, Type: {data['adj_type']}, Qty: {M.fmt_qty(data['quantity'], material)}, Reason: {data['reason']}", user_id=db_user.id)
        await message.answer(f"✅ {M.label(material)} adjusted! New {M.label(material)} balance: <b>{M.fmt_qty(new_stock, material)}</b>",
                             parse_mode="HTML", reply_markup=main_menu(db_user.role))
        await check_and_send_low_stock_alert(bot, new_stock, material)
    except Exception as e:
        await message.answer(f"❌ Error: {e}", reply_markup=main_menu(db_user.role))


# ========== SET LOW STOCK (per material) ==========
class SetLowStockStates(StatesGroup):
    material = State()
    value = State()

@router.message(Command("set_low_stock"))
@router.message(F.text == "🔔 Set Min Level")
async def cmd_set_low_stock(message: Message, state: FSMContext, db_user):
    if not _is_admin(db_user):
        await message.answer("❌ Admin only.")
        return
    await state.clear()
    await state.set_state(SetLowStockStates.material)
    await message.answer("🔔 Set minimum level — Select Material:", reply_markup=material_kb(back=False))

@router.message(SetLowStockStates.material)
async def set_low_stock_material(message: Message, state: FSMContext, db_user):
    if not message.text or message.text.startswith('/') or message.text in ("❌ Cancel", "🔙 Back"):
        await state.clear()
        await message.answer("🏠 Main Menu", reply_markup=main_menu(db_user.role))
        return
    material = M.material_from_text(message.text)
    if not material:
        await message.answer("⚠️ Choose a material using the buttons.", reply_markup=material_kb(back=False))
        return
    async with AsyncSessionLocal() as session:
        current = await get_material_threshold(session, material)
    await state.update_data(material=material)
    await state.set_state(SetLowStockStates.value)
    await message.answer(f"Current {M.label(material)} minimum: {M.fmt_qty(current, material)}\nEnter new minimum in {M.unit_word(material)}:", reply_markup=cancel_kb())

@router.message(SetLowStockStates.value)
async def set_low_stock_value(message: Message, state: FSMContext, db_user):
    if not message.text or message.text.startswith('/') or message.text in ("❌ Cancel", "🔙 Back"):
        await state.clear()
        await message.answer("🏠 Main Menu", reply_markup=main_menu(db_user.role))
        return
    material = (await state.get_data())["material"]
    try:
        val = float(message.text.strip().replace(",",""))
        if val < 0: raise ValueError
    except ValueError:
        await message.answer("⚠️ Invalid number.")
        return
    await state.clear()
    async with AsyncSessionLocal() as session:
        await set_setting(session, M.MATERIALS[material]["threshold_key"], str(val), updated_by=message.from_user.id)
        await add_audit_log(session, message.from_user.id, "LOW_STOCK_THRESHOLD_SET", f"{M.label(material)} threshold = {M.fmt_qty(val, material)}", user_id=db_user.id)
    await message.answer(f"✅ {M.label(material)} minimum set to {M.fmt_qty(val, material)}.", reply_markup=main_menu(db_user.role))


# ========== ADD RECIPIENT ==========
class AddRecipientStates(StatesGroup):
    telegram_id = State()
    label = State()
    is_group = State()

@router.message(Command("add_recipient"))
async def cmd_add_recipient(message: Message, state: FSMContext, db_user):
    if not _is_admin(db_user):
        await message.answer("❌ Admin only.")
        return
    await state.clear()
    await state.set_state(AddRecipientStates.telegram_id)
    await message.answer("Step 1/2 — Enter Telegram ID (negative for group):", reply_markup=cancel_kb())

@router.message(AddRecipientStates.telegram_id)
async def add_recipient_id(message: Message, state: FSMContext, db_user):
    if message.text in ("❌ Cancel", "🔙 Back"):
        await state.clear()
        await message.answer("🏠 Main Menu", reply_markup=main_menu(db_user.role))
        return
    try:
        tid = int(message.text.strip())
    except ValueError:
        await message.answer("⚠️ Invalid ID.")
        return
    await state.update_data(telegram_id=tid)
    await state.set_state(AddRecipientStates.label)
    await message.answer("Step 2/2 — Enter Label:", reply_markup=back_kb())

@router.message(AddRecipientStates.label)
async def add_recipient_label(message: Message, state: FSMContext):
    if message.text == "🔙 Back":
        await state.set_state(AddRecipientStates.telegram_id)
        await message.answer("Step 1/2 — Enter Telegram ID:", reply_markup=cancel_kb())
        return
    await state.update_data(label=message.text.strip())
    await state.set_state(AddRecipientStates.is_group)
    await message.answer("Is this a group?", reply_markup=group_type_kb())

@router.message(AddRecipientStates.is_group)
async def add_recipient_type(message: Message, state: FSMContext, db_user):
    if message.text == "🔙 Back":
        await state.set_state(AddRecipientStates.label)
        await message.answer("Step 2/2 — Enter Label:", reply_markup=back_kb())
        return
    is_group = message.text == "👥 Group"
    data = await state.get_data()
    await state.clear()
    async with AsyncSessionLocal() as session:
        await add_recipient(session, data["telegram_id"], data["label"], is_group, added_by=message.from_user.id)
        await add_audit_log(session, message.from_user.id, "RECIPIENT_ADDED", f"Label: {data['label']}, ID: {data['telegram_id']}", user_id=db_user.id)
    await message.answer(f"✅ Recipient {data['label']} added.", reply_markup=main_menu(db_user.role))


# ========== LIST RECIPIENTS ==========
@router.message(Command("recipients"))
@router.message(F.text == "📋 Recipients")
async def cmd_recipients(message: Message, db_user):
    if not _is_admin(db_user):
        await message.answer("❌ Admin only.")
        return
    async with AsyncSessionLocal() as session:
        recs = await list_recipients(session)
    if not recs:
        await message.answer("No recipients.", reply_markup=main_menu(db_user.role))
        return
    lines = ["📋 Alert Recipients:\n"]
    for r in recs:
        status = "✅" if r.is_active else "❌"
        type_str = "Group" if r.is_group else "Individual"
        lines.append(f"{status} {r.label} | {type_str} | ID: {r.telegram_id}")
    await message.answer("\n".join(lines), parse_mode="HTML", reply_markup=main_menu(db_user.role))


# ========== REMOVE RECIPIENT ==========
class DelRecipientStates(StatesGroup):
    confirm = State()

@router.message(Command("del_recipient"))
@router.message(F.text == "🗑️ Remove Recipient")
async def cmd_del_recipient(message: Message, state: FSMContext, db_user):
    if not _is_admin(db_user):
        await message.answer("❌ Admin only.")
        return
    async with AsyncSessionLocal() as session:
        recipients = await list_recipients(session)
        if not recipients:
            await message.answer("No recipients.", reply_markup=main_menu(db_user.role))
            return
    kb = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=f"{r.label} (ID: {r.telegram_id})")] for r in recipients] + [[KeyboardButton(text="❌ Cancel")]], resize_keyboard=True)
    await state.set_state(DelRecipientStates.confirm)
    await state.update_data(recipients=recipients)
    await message.answer("Select recipient to deactivate:", reply_markup=kb)

@router.message(DelRecipientStates.confirm)
async def del_recipient_confirm(message: Message, state: FSMContext, db_user):
    if message.text == "❌ Cancel":
        await state.clear()
        await message.answer("🏠 Main Menu", reply_markup=main_menu(db_user.role))
        return
    match = re.search(r"ID: (\d+)", message.text)
    if not match:
        await message.answer("⚠️ Invalid selection.")
        return
    tid = int(match.group(1))
    async with AsyncSessionLocal() as session:
        success = await remove_recipient(session, tid)
        if success:
            await add_audit_log(session, message.from_user.id, "RECIPIENT_REMOVED", f"Removed ID {tid}", user_id=db_user.id)
            await message.answer(f"✅ Recipient deactivated.", reply_markup=main_menu(db_user.role))
        else:
            await message.answer("❌ Not found.")
    await state.clear()


# ========== AUDIT LOG (WITH PAGINATION) ==========
@router.message(Command("audit"))
@router.message(F.text == "🕵️ Audit Log")
async def cmd_audit(message: Message, state: FSMContext, db_user):
    if not _is_admin(db_user):
        await message.answer("❌ Admin only.")
        return
    await state.update_data(audit_page=1, db_user=db_user)
    await show_audit_page(message, 1, state)

async def show_audit_page(message: Message, page: int, state: FSMContext, callback_query: CallbackQuery = None):
    data = await state.get_data()
    db_user = data.get("db_user")
    if not db_user:
        return
    limit = 10
    offset = (page - 1) * limit
    async with AsyncSessionLocal() as session:
        logs = await get_audit_logs(session, offset=offset, limit=limit)
        total = await get_audit_logs_count(session)
    if not logs:
        text = "No audit logs found."
    else:
        lines = ["🕵️ <b>Audit Log</b>\n"]
        for log in logs:
            lines.append(f"🔹 {fmt_dt(log.timestamp)} | TG:{log.telegram_id}\n   {log.action}" + (f"\n   {log.details}" if log.details else ""))
        text = "\n\n".join(lines)
    total_pages = (total + limit - 1) // limit
    kb = pagination_kb(page, total_pages, "audit")
    if callback_query:
        await callback_query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        await callback_query.answer()
    else:
        await message.answer(text, parse_mode="HTML", reply_markup=kb)

@router.callback_query(lambda c: c.data and c.data.startswith("audit_"))
async def audit_page_callback(callback: CallbackQuery, state: FSMContext):
    page = int(callback.data.split("_")[1])
    await show_audit_page(callback.message, page, state, callback_query=callback)


# ========== MIX DESIGN (all materials) ==========
class CementFactorStates(StatesGroup):
    grade = State()
    material = State()
    factor = State()

@router.message(Command("cement_factors"))
@router.message(Command("mix_design"))
@router.message(F.text == "🧱 Cement Factors")
@router.message(F.text == "🧪 Mix Design")
async def cmd_cement_factors(message: Message, state: FSMContext, db_user):
    if not _is_admin(db_user):
        await message.answer("❌ Admin only.")
        return
    await state.clear()
    async with AsyncSessionLocal() as session:
        design = await get_mix_design(session)
        sg = await get_admixture_sg(session)
    if not design:
        body = "No mix design configured yet."
    else:
        short = {"cement": "Cem", "sand": "Sand", "agg00": "#00", "agg01": "#01", "agg02": "#02", "admixture": "Adm"}
        lines = []
        for grade, d in design.items():
            parts = [f"{short[m]} {d[m]['design']:g}" if m in d else f"{short[m]} —" for m in M.MATERIAL_KEYS]
            lines.append(f"<b>{grade}</b>: " + " · ".join(parts))
        body = "\n".join(lines)
    await message.answer(
        "🧪 <b>Approved Mix Design</b> (kg per m³)\n"
        "Cem=Cement, #00/#01/#02=Aggregates, Adm=Admixture\n━━━━━━━━━━━━━━━━━━━━━━\n"
        + body +
        f"\n━━━━━━━━━━━━━━━━━━━━━━\nAdmixture is stocked in litres: kg ÷ {sg:g} (specific gravity).\n"
        "Use ✏️ Set Mix Factor (/set_factor) to change an approved value.",
        parse_mode="HTML",
        reply_markup=main_menu(db_user.role)
    )

@router.message(Command("set_factor"))
@router.message(F.text == "✏️ Set Cement Factor")
@router.message(F.text == "✏️ Set Mix Factor")
async def cmd_set_factor(message: Message, state: FSMContext, db_user):
    if not _is_admin(db_user):
        await message.answer("❌ Admin only.")
        return
    await state.clear()
    async with AsyncSessionLocal() as session:
        grades = list((await get_mix_design(session)).keys()) or M.APPROVED_GRADES
    await state.set_state(CementFactorStates.grade)
    await message.answer(
        "Select or type the concrete grade (for example C25).\n"
        "Only change values that have been approved.",
        reply_markup=grade_kb(grades)
    )

@router.message(CementFactorStates.grade)
async def cement_factor_grade(message: Message, state: FSMContext, db_user):
    if not message.text or message.text in ("❌ Cancel", "🔙 Back") or message.text.startswith("/"):
        await state.clear()
        await message.answer("Cancelled.", reply_markup=main_menu(db_user.role))
        return
    grade = message.text.strip().upper().replace("-", "")
    if not grade.startswith("C") or not grade[1:].isdigit():
        await message.answer("⚠️ Enter a grade such as C25.")
        return
    await state.update_data(grade=grade)
    await state.set_state(CementFactorStates.material)
    await message.answer(f"Grade <b>{grade}</b> — Select Material:", parse_mode="HTML", reply_markup=material_kb())

@router.message(CementFactorStates.material)
async def cement_factor_material(message: Message, state: FSMContext, db_user):
    if not message.text or message.text == "❌ Cancel" or message.text.startswith("/"):
        await state.clear()
        await message.answer("Cancelled.", reply_markup=main_menu(db_user.role))
        return
    if message.text == "🔙 Back":
        await cmd_set_factor(message, state, db_user)
        return
    material = M.material_from_text(message.text)
    if not material:
        await message.answer("⚠️ Choose a material using the buttons.", reply_markup=material_kb())
        return
    data = await state.get_data()
    await state.update_data(material=material)
    await state.set_state(CementFactorStates.factor)
    note = " (approved weight; the bot converts it to litres for stock)" if material == "admixture" else ""
    await message.answer(
        f"Enter <b>{M.label(material)}</b> for <b>{data['grade']}</b> in kg/m³{note}.",
        parse_mode="HTML",
        reply_markup=cancel_kb()
    )

@router.message(CementFactorStates.factor)
async def cement_factor_value(message: Message, state: FSMContext, db_user):
    if not message.text or message.text in ("❌ Cancel", "🔙 Back") or message.text.startswith("/"):
        await state.clear()
        await message.answer("Cancelled.", reply_markup=main_menu(db_user.role))
        return
    data = await state.get_data()
    material = data["material"]
    try:
        factor = float(message.text.strip().replace(",", ""))
        low = 0 if material != "cement" else 1e-9
        if not low <= factor <= (2000 if material == "cement" else 3000):
            raise ValueError
    except ValueError:
        await message.answer("⚠️ Enter a valid number in kg/m³.")
        return
    await state.clear()
    try:
        async with AsyncSessionLocal() as session:
            old_value, current = await set_mix_factor(session, data["grade"], material, factor, message.from_user.id)
            previous_label = f"{old_value:g} kg/m³" if old_value is not None else "not configured"
            await add_audit_log(
                session,
                message.from_user.id,
                "MIX_FACTOR_UPDATED" if material != "cement" else "CEMENT_FACTOR_UPDATED",
                f"{data['grade']} {M.label(material)}: {previous_label} -> {factor:g} kg/m³",
                user_id=db_user.id
            )
        await message.answer(
            f"✅ <b>{data['grade']} {M.label(material)} saved.</b>\n"
            f"Previous: {previous_label}\n"
            f"Current: <b>{factor:g} kg/m³</b>\n\n"
            "This change applies to future trips only. Historical records are not recalculated.",
            parse_mode="HTML",
            reply_markup=main_menu(db_user.role)
        )
    except Exception as exc:
        logger.exception("Could not save mix factor")
        await message.answer(
            f"❌ Could not save value: {str(exc)}",
            reply_markup=main_menu(db_user.role)
        )


# ========== USER MANAGEMENT: CHANGE ROLE / REMOVE / INVITE ==========
class ChangeRoleStates(StatesGroup):
    telegram_id = State()
    role = State()
    confirm = State()

class RemoveUserStates(StatesGroup):
    telegram_id = State()
    confirm = State()

class InviteUserStates(StatesGroup):
    role = State()

@router.message(Command("change_role"))
@router.message(F.text == "🔄 Change User Role")
async def cmd_change_role(message: Message, state: FSMContext, db_user):
    if not _is_admin(db_user):
        await message.answer("❌ Admin only.")
        return
    await state.clear()
    await state.set_state(ChangeRoleStates.telegram_id)
    await message.answer("Enter the Telegram ID of the user whose role you want to change:", reply_markup=cancel_kb())

@router.message(ChangeRoleStates.telegram_id)
async def change_role_id(message: Message, state: FSMContext, db_user):
    if message.text in ("❌ Cancel", "🔙 Back"):
        await state.clear(); await message.answer("Cancelled.", reply_markup=main_menu(db_user.role)); return
    try:
        tid = int(message.text.strip())
    except (ValueError, AttributeError):
        await message.answer("⚠️ Enter a valid numeric Telegram ID."); return
    if tid == message.from_user.id:
        await message.answer("⚠️ You cannot change your own administrator role here."); return
    async with AsyncSessionLocal() as session:
        target = await get_user_by_telegram_id(session, tid)
    if target is None:
        await message.answer("❌ User not found."); return
    await state.update_data(target_id=tid, target_name=target.full_name, old_role=target.role.value)
    await state.set_state(ChangeRoleStates.role)
    await message.answer(f"User: {target.full_name}\nCurrent role: {target.role.value.title()}\nSelect the new role:", reply_markup=role_selection_kb())

@router.message(ChangeRoleStates.role)
async def change_role_select(message: Message, state: FSMContext, db_user):
    if message.text == "❌ Cancel":
        await state.clear(); await message.answer("Cancelled.", reply_markup=main_menu(db_user.role)); return
    role = ROLE_MAP.get(message.text)
    if role is None:
        await message.answer("⚠️ Choose a role using the buttons."); return
    data = await state.get_data()
    if data.get("old_role") == role.value:
        await state.clear(); await message.answer("That user already has this role.", reply_markup=main_menu(db_user.role)); return
    if data.get("old_role") == UserRole.ADMIN.value and role != UserRole.ADMIN:
        async with AsyncSessionLocal() as session:
            active_admins = [u for u in await get_all_users(session) if u.is_active and u.role == UserRole.ADMIN]
        if len(active_admins) <= 1:
            await message.answer("⚠️ The last active admin cannot be demoted."); return
    await state.update_data(new_role=role.value)
    await state.set_state(ChangeRoleStates.confirm)
    await message.answer(f"Confirm role change?\n{data['target_name']}: {data['old_role'].title()} → {role.value.title()}\n\nReply ✅ Confirm to apply.", reply_markup=back_confirm_kb())

@router.message(ChangeRoleStates.confirm)
async def change_role_confirm(message: Message, state: FSMContext, db_user):
    if message.text != "✅ Confirm":
        await state.clear(); await message.answer("Cancelled.", reply_markup=main_menu(db_user.role)); return
    data = await state.get_data(); await state.clear()
    role = UserRole(data["new_role"])
    async with AsyncSessionLocal() as session:
        ok = await update_user_role(session, data["target_id"], role)
        if ok: await add_audit_log(session, message.from_user.id, "USER_ROLE_CHANGED", f"User {data['target_id']}: {data['old_role']} -> {role.value}", user_id=db_user.id)
    await message.answer("✅ User role updated." if ok else "❌ User not found.", reply_markup=main_menu(db_user.role))

@router.message(Command("remove_user"))
@router.message(F.text == "🗑️ Remove User")
async def cmd_remove_user(message: Message, state: FSMContext, db_user):
    if not _is_admin(db_user):
        await message.answer("❌ Admin only."); return
    await state.clear(); await state.set_state(RemoveUserStates.telegram_id)
    await message.answer("Enter the Telegram ID of the user to remove access:", reply_markup=cancel_kb())

@router.message(RemoveUserStates.telegram_id)
async def remove_user_id(message: Message, state: FSMContext, db_user):
    if message.text in ("❌ Cancel", "🔙 Back"):
        await state.clear(); await message.answer("Cancelled.", reply_markup=main_menu(db_user.role)); return
    try: tid = int(message.text.strip())
    except (ValueError, AttributeError):
        await message.answer("⚠️ Enter a valid numeric Telegram ID."); return
    if tid == message.from_user.id:
        await message.answer("⚠️ You cannot remove your own access."); return
    async with AsyncSessionLocal() as session:
        target = await get_user_by_telegram_id(session, tid)
        users = await get_all_users(session)
    if target is None or not target.is_active:
        await message.answer("❌ Active user not found."); return
    if target.role == UserRole.ADMIN and sum(1 for u in users if u.is_active and u.role == UserRole.ADMIN) <= 1:
        await message.answer("⚠️ The last active admin cannot be removed."); return
    await state.update_data(target_id=tid, target_name=target.full_name)
    await state.set_state(RemoveUserStates.confirm)
    await message.answer(f"⚠️ Remove access for {target.full_name} (ID: {tid})?\nTheir account history will be retained.\n\nReply ✅ Confirm to deactivate.", reply_markup=back_confirm_kb())

@router.message(RemoveUserStates.confirm)
async def remove_user_confirm(message: Message, state: FSMContext, db_user):
    if message.text != "✅ Confirm":
        await state.clear(); await message.answer("Cancelled.", reply_markup=main_menu(db_user.role)); return
    data = await state.get_data(); await state.clear()
    async with AsyncSessionLocal() as session:
        ok = await deactivate_user(session, data["target_id"])
        if ok: await add_audit_log(session, message.from_user.id, "USER_DEACTIVATED", f"Deactivated {data['target_name']} ({data['target_id']})", user_id=db_user.id)
    await message.answer("✅ User access removed. Historical records retained." if ok else "❌ User not found.", reply_markup=main_menu(db_user.role))

@router.message(Command("create_invite"))
@router.message(F.text == "🔗 Create Invite Link")
async def cmd_create_invite(message: Message, state: FSMContext, db_user):
    if not _is_admin(db_user):
        await message.answer("❌ Admin only."); return
    await state.clear(); await state.set_state(InviteUserStates.role)
    await message.answer("Select the role for this invitation. The link can be used once and expires after 24 hours.", reply_markup=role_selection_kb())

@router.message(InviteUserStates.role)
async def create_invite_role(message: Message, state: FSMContext, db_user):
    if message.text == "❌ Cancel":
        await state.clear(); await message.answer("Cancelled.", reply_markup=main_menu(db_user.role)); return
    role = ROLE_MAP.get(message.text)
    if role is None:
        await message.answer("⚠️ Choose a role using the buttons."); return
    token = secrets.token_urlsafe(24)
    expires = datetime.utcnow() + timedelta(hours=24)
    async with AsyncSessionLocal() as session:
        await create_invite(session, token, role, message.from_user.id, expires)
        await add_audit_log(session, message.from_user.id, "INVITE_CREATED", f"Created one-time {role.value} invite; expires in 24h", user_id=db_user.id)
    bot_info = await message.bot.get_me()
    link = f"https://t.me/{bot_info.username}?start={token}"
    await state.clear()
    await message.answer(f"🔗 <b>{role.value.title()} invitation</b>\n\n<code>{link}</code>\n\n⏳ Expires in 24 hours. One use only. Share privately.", parse_mode="HTML", reply_markup=main_menu(db_user.role))
