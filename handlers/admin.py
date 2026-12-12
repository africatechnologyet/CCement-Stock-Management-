"""
Admin-only handlers: users, invites, stock adjustment, minimum levels,
mix design, alert recipients and audit log. (CoBuilt style guide UI.)
"""
import secrets
from datetime import datetime, timedelta
from aiogram import BaseMiddleware, Router, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, CallbackQuery

from database.models import UserRole, AdjustmentType
from database.queries import (
    AsyncSessionLocal,
    get_user_by_telegram_id,
    create_user,
    get_all_users,
    add_adjustment,
    set_setting,
    add_recipient,
    list_recipients,
    remove_recipient,
    get_audit_logs,
    add_audit_log,
    get_audit_logs_count,
    get_material_threshold, get_mix_design, set_mix_factor, get_admixture_sg,
    update_user_role, deactivate_user, create_invite,
)
from keyboards.menus import ROLE_NAMES
from utils import materials as M
from utils.alerts import check_and_send_low_stock_alert
from utils.ui_style import (
    DIVIDER, MATERIAL_ICON, MATERIAL_SHORT, btn, confirm_rows, cut, error, material_rows, nav_buttons,
    qty as fmt_qty, row, safe, screen, show, status_dot, stock_level, success, table, timestamp, tip,
    title, typing, unit_of, when, wrap,
)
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
                await event.answer(error("Admins only", "Your admin access may have changed."))
            elif isinstance(event, CallbackQuery):
                await event.answer("Admins only.", show_alert=True)
            return
        return await handler(event, data)


# Every route in this module is administrative. This also protects confirmation
# steps if an administrator is demoted or deactivated mid-workflow.
router.message.middleware(AdminAccessMiddleware())
router.callback_query.middleware(AdminAccessMiddleware())

TEXT = (F.text, ~F.text.startswith("/"))   # typed answers; slash commands pass through
STEP_NAV = [[btn("⬅️ Back", "back"), btn("🏠 Home", "home")]]
ROLE_BTNS = [[btn("📦 Storekeeper", "role:storekeeper"), btn("🏗️ Operator", "role:operator")],
             [btn("📊 Management", "role:management"), btn("⚙️ Admin", "role:admin")]]
ROLE_FROM_KEY = {"storekeeper": UserRole.STOREKEEPER, "operator": UserRole.OPERATOR,
                 "management": UserRole.MANAGEMENT, "admin": UserRole.ADMIN}

def _head(icon, name, step=None, total=None, sub=None):
    s = sub if step is None else f"Step {step} of {total} · {sub}"
    return f"{title(icon, name)}\n<i>{safe(s)}</i>\n{DIVIDER}"

async def _home(target, state, db_user, note=None):
    from handlers.common import send_home
    await state.clear()
    await send_home(target, db_user, note)


# ═════════════════════════ USERS ═════════════════════════
async def users_screen(target, note=None):
    await typing(target)
    async with AsyncSessionLocal() as session:
        users = await get_all_users(session)
    if users:
        rows = [row(None, f"{'Name':<15}{'Role':>12}")]
        for u in users:
            dot = "🟢" if u.is_active else "🔴"
            rows.append(row(dot, f"{cut(u.full_name, 15):<15}{ROLE_NAMES.get(u.role, u.role.value):>12}"))
        ids = "\n".join(f"<code>{u.telegram_id}</code> {safe(cut(u.full_name, 16))}" for u in users)
        body = table(rows) + "\n🟢 active  🔴 switched off\n" + \
               f"<b>Telegram IDs</b>\n<blockquote expandable>{ids}</blockquote>"
    else:
        body = tip("No users yet.")
    if note:
        body = f"{note}\n\n{body}"
    await show(target, screen(title("⚙️", "Users"), f"{len(users)} registered", body, stamp=True),
               nav_buttons(btn("⚙️ Invite Link", "m:invite"), btn("⚙️ Add User", "m:adduser"),
                           btn("⚙️ Change Role", "m:role"), btn("❌ Remove User", "m:rmuser")))

@router.message(Command("users"))
@router.message(F.text == "👥 Users")
async def cmd_users(message: Message, state: FSMContext, db_user):
    await state.clear()
    await users_screen(message)

@router.callback_query(F.data == "m:users")
async def cb_users(cb: CallbackQuery, state: FSMContext, db_user):
    await state.clear()
    await users_screen(cb)


# ---------- Add user (by Telegram ID) ----------
class AddUserStates(StatesGroup):
    telegram_id = State()
    full_name = State()
    role = State()
    confirm = State()

async def adduser_ask_id(target, state):
    await state.set_state(AddUserStates.telegram_id)
    await show(target, _head("⚙️", "Add User", 1, 3, "Telegram ID") + "\n" +
               tip("Type the person's numeric Telegram ID."), [[btn("⬅️ Back", "m:users"), btn("🏠 Home", "home")]])

async def adduser_ask_name(target, state):
    await state.set_state(AddUserStates.full_name)
    await show(target, _head("⚙️", "Add User", 2, 3, "Full name") + "\n" + tip("Type their full name."), STEP_NAV)

async def adduser_ask_role(target, state):
    await state.set_state(AddUserStates.role)
    await show(target, _head("⚙️", "Add User", 3, 3, "Role"), ROLE_BTNS + STEP_NAV)

@router.message(Command("adduser"))
async def cmd_adduser(message: Message, state: FSMContext, db_user):
    await state.clear()
    await adduser_ask_id(message, state)

@router.callback_query(F.data == "m:adduser")
async def cb_adduser(cb: CallbackQuery, state: FSMContext, db_user):
    await state.clear()
    await adduser_ask_id(cb, state)

@router.message(AddUserStates.telegram_id, *TEXT)
async def adduser_telegram_id(message: Message, state: FSMContext, db_user):
    try:
        tid = int(message.text.strip())
    except ValueError:
        await message.answer(error("Not a valid ID", "Type numbers only, e.g. 561353960.")); return
    async with AsyncSessionLocal() as session:
        existing = await get_user_by_telegram_id(session, tid)
    if existing:
        await state.clear()
        await users_screen(message, error("Already registered", f"{existing.full_name} has this ID."))
        return
    await state.update_data(telegram_id=tid)
    await adduser_ask_name(message, state)

@router.message(AddUserStates.full_name, *TEXT)
async def adduser_full_name(message: Message, state: FSMContext):
    full_name = message.text.strip()
    if not full_name:
        await message.answer(error("Name needed", "Type their full name.")); return
    await state.update_data(full_name=full_name)
    await adduser_ask_role(message, state)

@router.callback_query(AddUserStates.role, F.data.startswith("role:"))
async def adduser_role(cb: CallbackQuery, state: FSMContext):
    role = ROLE_FROM_KEY.get(cb.data.split(":", 1)[1])
    if not role:
        await cb.answer(); return
    await state.update_data(role=role.value)
    data = await state.get_data()
    await state.set_state(AddUserStates.confirm)
    body = table([row(None, f"{'Name':<6}{cut(data['full_name'], 21):>21}"),
                  row(None, f"{'ID':<6}{data['telegram_id']:>21}"),
                  row(None, f"{'Role':<6}{ROLE_NAMES[role]:>21}")])
    await show(cb, screen(title("⚙️", "Add This User?"), "Check, then confirm", body), confirm_rows(yes="adduser:yes"))

@router.callback_query(AddUserStates.full_name, F.data == "back")
async def adduser_back1(cb, state: FSMContext): await adduser_ask_id(cb, state)
@router.callback_query(AddUserStates.role, F.data == "back")
async def adduser_back2(cb, state: FSMContext): await adduser_ask_name(cb, state)
@router.callback_query(AddUserStates.confirm, F.data == "back")
async def adduser_back3(cb, state: FSMContext): await adduser_ask_role(cb, state)

@router.callback_query(AddUserStates.confirm, F.data == "adduser:yes")
async def adduser_confirm(cb: CallbackQuery, state: FSMContext, db_user):
    data = await state.get_data()
    await state.clear()
    role = UserRole(data["role"])
    async with AsyncSessionLocal() as session:
        await create_user(session, data["telegram_id"], data["full_name"], role, created_by=cb.from_user.id)
        await add_audit_log(session, cb.from_user.id, "USER_ADDED", f"Added {data['full_name']} as {role.value}", user_id=db_user.id)
    await users_screen(cb, success(f"{safe(cut(data['full_name'], 20))} added as {ROLE_NAMES[role]}."))


# ---------- Pick a user (for role change / removal) ----------
async def _user_pick(target, purpose, db_user):
    async with AsyncSessionLocal() as session:
        users = [u for u in await get_all_users(session) if u.is_active and u.telegram_id != db_user.telegram_id]
    head = title("⚙️", "Change Role") if purpose == "role" else title("❌", "Remove User")
    if not users:
        await show(target, screen(head, "No other active users"), nav_buttons(back="m:users")); return
    rows = [[btn(f"⚙️ {cut(u.full_name, 20)}", f"pick{purpose}:{u.telegram_id}")] for u in users]
    await show(target, screen(head, "Choose a user"), rows + [[btn("⬅️ Back", "m:users"), btn("🏠 Home", "home")]])

class ChangeRoleStates(StatesGroup):
    telegram_id = State()
    role = State()
    confirm = State()

class RemoveUserStates(StatesGroup):
    telegram_id = State()
    confirm = State()

@router.message(Command("change_role"))
@router.message(F.text == "🔄 Change User Role")
async def cmd_change_role(message: Message, state: FSMContext, db_user):
    await state.clear(); await _user_pick(message, "role", db_user)

@router.callback_query(F.data == "m:role")
async def cb_change_role(cb: CallbackQuery, state: FSMContext, db_user):
    await state.clear(); await _user_pick(cb, "role", db_user)

@router.callback_query(F.data.startswith("pickrole:"))
async def change_role_pick(cb: CallbackQuery, state: FSMContext, db_user):
    tid = int(cb.data.split(":", 1)[1])
    if tid == cb.from_user.id:
        await cb.answer("You cannot change your own role.", show_alert=True); return
    async with AsyncSessionLocal() as session:
        target = await get_user_by_telegram_id(session, tid)
    if target is None:
        await show(cb, error("User not found", "Pick another user."), nav_buttons(back="m:role")); return
    await state.clear()
    await state.update_data(target_id=tid, target_name=target.full_name, old_role=target.role.value)
    await state.set_state(ChangeRoleStates.role)
    body = table([row(None, f"{'User':<8}{cut(target.full_name, 19):>19}"),
                  row(None, f"{'Now':<8}{ROLE_NAMES[target.role]:>19}")])
    await show(cb, screen(title("⚙️", "Change Role"), "Choose the new role", body),
               ROLE_BTNS + [[btn("⬅️ Back", "m:role"), btn("🏠 Home", "home")]])

@router.callback_query(ChangeRoleStates.role, F.data.startswith("role:"))
async def change_role_select(cb: CallbackQuery, state: FSMContext, db_user):
    role = ROLE_FROM_KEY.get(cb.data.split(":", 1)[1])
    if role is None:
        await cb.answer(); return
    data = await state.get_data()
    if data.get("old_role") == role.value:
        await cb.answer("They already have this role.", show_alert=True); return
    if data.get("old_role") == UserRole.ADMIN.value and role != UserRole.ADMIN:
        async with AsyncSessionLocal() as session:
            active_admins = [u for u in await get_all_users(session) if u.is_active and u.role == UserRole.ADMIN]
        if len(active_admins) <= 1:
            await cb.answer("The last active admin cannot be demoted.", show_alert=True); return
    await state.update_data(new_role=role.value)
    await state.set_state(ChangeRoleStates.confirm)
    body = table([row(None, f"{'User':<8}{cut(data['target_name'], 19):>19}"),
                  row(None, f"{'From':<8}{ROLE_NAMES[UserRole(data['old_role'])]:>19}"),
                  row(None, f"{'To':<8}{ROLE_NAMES[role]:>19}")])
    await show(cb, screen(title("⚙️", "Change Role?"), "Check, then confirm", body), confirm_rows(yes="role:yes"))

@router.callback_query(ChangeRoleStates.confirm, F.data == "back")
async def change_role_back(cb: CallbackQuery, state: FSMContext, db_user):
    await state.set_state(ChangeRoleStates.role)
    await show(cb, screen(title("⚙️", "Change Role"), "Choose the new role"),
               ROLE_BTNS + [[btn("⬅️ Back", "m:role"), btn("🏠 Home", "home")]])

@router.callback_query(ChangeRoleStates.confirm, F.data == "role:yes")
async def change_role_confirm(cb: CallbackQuery, state: FSMContext, db_user):
    data = await state.get_data(); await state.clear()
    role = UserRole(data["new_role"])
    async with AsyncSessionLocal() as session:
        ok = await update_user_role(session, data["target_id"], role)
        if ok: await add_audit_log(session, cb.from_user.id, "USER_ROLE_CHANGED", f"User {data['target_id']}: {data['old_role']} -> {role.value}", user_id=db_user.id)
    await users_screen(cb, success(f"{safe(cut(data['target_name'], 18))} is now {ROLE_NAMES[role]}.") if ok
                       else error("User not found", "Nothing was changed."))

@router.message(Command("remove_user"))
@router.message(F.text == "🗑️ Remove User")
async def cmd_remove_user(message: Message, state: FSMContext, db_user):
    await state.clear(); await _user_pick(message, "rm", db_user)

@router.callback_query(F.data == "m:rmuser")
async def cb_remove_user(cb: CallbackQuery, state: FSMContext, db_user):
    await state.clear(); await _user_pick(cb, "rm", db_user)

@router.callback_query(F.data.startswith("pickrm:"))
async def remove_user_pick(cb: CallbackQuery, state: FSMContext, db_user):
    tid = int(cb.data.split(":", 1)[1])
    if tid == cb.from_user.id:
        await cb.answer("You cannot remove your own access.", show_alert=True); return
    async with AsyncSessionLocal() as session:
        target = await get_user_by_telegram_id(session, tid)
        users = await get_all_users(session)
    if target is None or not target.is_active:
        await show(cb, error("Active user not found", "Pick another user."), nav_buttons(back="m:rmuser")); return
    if target.role == UserRole.ADMIN and sum(1 for u in users if u.is_active and u.role == UserRole.ADMIN) <= 1:
        await cb.answer("The last active admin cannot be removed.", show_alert=True); return
    await state.clear()
    await state.update_data(target_id=tid, target_name=target.full_name)
    await state.set_state(RemoveUserStates.confirm)
    body = (table([row(None, f"{'User':<8}{cut(target.full_name, 19):>19}"),
                   row(None, f"{'Role':<8}{ROLE_NAMES[target.role]:>19}")]) +
            f"\nID <code>{tid}</code>\n" + tip("Their history is kept."))
    await show(cb, screen(title("⚠️", "Remove Access?"), "They will lose access", body),
               confirm_rows(yes="rmuser:yes", no="m:rmuser", back="m:rmuser"))

@router.callback_query(RemoveUserStates.confirm, F.data == "rmuser:yes")
async def remove_user_confirm(cb: CallbackQuery, state: FSMContext, db_user):
    data = await state.get_data(); await state.clear()
    async with AsyncSessionLocal() as session:
        ok = await deactivate_user(session, data["target_id"])
        if ok: await add_audit_log(session, cb.from_user.id, "USER_DEACTIVATED", f"Deactivated {data['target_name']} ({data['target_id']})", user_id=db_user.id)
    await users_screen(cb, success(f"{safe(cut(data['target_name'], 18))} removed.\n<i>Their history is kept.</i>") if ok
                       else error("User not found", "Nothing was changed."))


# ---------- Invite link ----------
class InviteUserStates(StatesGroup):
    role = State()

async def invite_screen(target, state):
    await state.clear()
    await state.set_state(InviteUserStates.role)
    await show(target, screen(title("⚙️", "Invite Link"), "Choose the role",
                              tip("One use only. Expires in 24 hours.")),
               ROLE_BTNS + [[btn("⬅️ Back", "m:users"), btn("🏠 Home", "home")]])

@router.message(Command("create_invite"))
@router.message(F.text == "🔗 Create Invite Link")
async def cmd_create_invite(message: Message, state: FSMContext, db_user):
    await invite_screen(message, state)

@router.callback_query(F.data == "m:invite")
async def cb_create_invite(cb: CallbackQuery, state: FSMContext, db_user):
    await invite_screen(cb, state)

@router.callback_query(InviteUserStates.role, F.data.startswith("role:"))
async def create_invite_role(cb: CallbackQuery, state: FSMContext, db_user):
    role = ROLE_FROM_KEY.get(cb.data.split(":", 1)[1])
    if role is None:
        await cb.answer(); return
    token = secrets.token_urlsafe(24)
    expires = datetime.utcnow() + timedelta(hours=24)
    async with AsyncSessionLocal() as session:
        await create_invite(session, token, role, cb.from_user.id, expires)
        await add_audit_log(session, cb.from_user.id, "INVITE_CREATED", f"Created one-time {role.value} invite; expires in 24h", user_id=db_user.id)
    bot_info = await cb.bot.get_me()
    link = f"https://t.me/{bot_info.username}?start={token}"
    await state.clear()
    await show(cb, screen(title("⚙️", f"{ROLE_NAMES[role]} Invite"), "Tap the link to copy it",
                          f"<code>{safe(link)}</code>\n" + tip("One use · expires in 24 h.\nShare it privately."), stamp=True),
               nav_buttons(btn("⚙️ New Invite", "m:invite"), back="m:users"))


# ═════════════════════ STOCK ADJUSTMENT ═════════════════════
class AdjustStates(StatesGroup):
    adj_type = State()
    material = State()
    quantity = State()
    reason = State()
    confirm = State()

def _adj_so_far(data):
    rows = []
    if data.get("adj_type"):
        rows.append(row(None, "Add to stock" if data["adj_type"] == AdjustmentType.ADD.value else "Deduct from stock"))
    if data.get("material"):
        m = data["material"]; rows.append(row(MATERIAL_ICON[m], f"{M.label(m)} ({unit_of(m)})"))
    if data.get("quantity"):
        rows.append(row(None, f"{'Quantity':<9}{fmt_qty(data['quantity'], data['material']):>17}"))
    return table(rows) if rows else ""

async def adj_ask_type(target, state):
    await state.set_state(AdjustStates.adj_type)
    await show(target, _head("⚙️", "Adjust Stock", 1, 4, "Add or deduct"),
               [[btn("📦 Add", "adj:add"), btn("⚠️ Deduct", "adj:deduct")],
                [btn("⬅️ Back", "home"), btn("🏠 Home", "home")]])

async def adj_ask_material(target, state):
    await state.set_state(AdjustStates.material)
    data = await state.get_data()
    await show(target, _head("⚙️", "Adjust Stock", 2, 4, "Material") + "\n" + _adj_so_far(data),
               material_rows(M.MATERIAL_KEYS) + STEP_NAV)

async def adj_ask_qty(target, state, note=None):
    await state.set_state(AdjustStates.quantity)
    data = await state.get_data(); m = data["material"]
    text = _head("⚙️", "Adjust Stock", 3, 4, f"Quantity in {unit_of(m)}") + "\n" + _adj_so_far(data) + "\n" + \
        tip(f"Type the amount in {M.unit_word(m)}.")
    await show(target, f"{note}\n{text}" if note else text, STEP_NAV)

async def adj_ask_reason(target, state):
    await state.set_state(AdjustStates.reason)
    data = await state.get_data()
    await show(target, _head("⚙️", "Adjust Stock", 4, 4, "Reason") + "\n" + _adj_so_far(data) + "\n" +
               tip("Type the reason, e.g. stock count."), STEP_NAV)

@router.message(Command("adjust"))
@router.message(F.text == "⚙️ Adjust Stock")
async def cmd_adjust(message: Message, state: FSMContext, db_user):
    await state.clear(); await adj_ask_type(message, state)

@router.callback_query(F.data == "m:adjust")
async def cb_adjust(cb: CallbackQuery, state: FSMContext, db_user):
    await state.clear(); await adj_ask_type(cb, state)

@router.callback_query(AdjustStates.adj_type, F.data.startswith("adj:"))
async def adjust_type(cb: CallbackQuery, state: FSMContext):
    adj_type = AdjustmentType.ADD if cb.data == "adj:add" else AdjustmentType.DEDUCT
    await state.update_data(adj_type=adj_type.value)
    await adj_ask_material(cb, state)

@router.callback_query(AdjustStates.material, F.data.startswith("mat:"))
async def adjust_material(cb: CallbackQuery, state: FSMContext):
    material = cb.data.split(":", 1)[1]
    if material not in M.MATERIALS:
        await cb.answer(); return
    await state.update_data(material=material)
    await adj_ask_qty(cb, state)

@router.message(AdjustStates.quantity, *TEXT)
async def adjust_quantity(message: Message, state: FSMContext):
    material = (await state.get_data())["material"]
    try:
        qty = float(message.text.strip().replace(",", ""))
        if qty <= 0: raise ValueError
    except ValueError:
        await adj_ask_qty(message, state, error("Not a valid quantity", f"Type a number in {M.unit_word(material)}."))
        return
    await state.update_data(quantity=qty)
    await adj_ask_reason(message, state)

@router.message(AdjustStates.reason, *TEXT)
async def adjust_reason(message: Message, state: FSMContext):
    await state.update_data(reason=message.text.strip())
    data = await state.get_data()
    await state.set_state(AdjustStates.confirm)
    body = _adj_so_far(data) + f"\n<i>Reason:</i> {safe(cut(data['reason'], 60))}"
    await show(message, screen(title("⚙️", "Confirm Adjustment"), "Check, then confirm", body),
               confirm_rows(yes="adj:yes"))

@router.callback_query(AdjustStates.adj_type, F.data == "back")
async def adj_back0(cb, state: FSMContext, db_user): await _home(cb, state, db_user)
@router.callback_query(AdjustStates.material, F.data == "back")
async def adj_back1(cb, state: FSMContext): await adj_ask_type(cb, state)
@router.callback_query(AdjustStates.quantity, F.data == "back")
async def adj_back2(cb, state: FSMContext): await adj_ask_material(cb, state)
@router.callback_query(AdjustStates.reason, F.data == "back")
async def adj_back3(cb, state: FSMContext): await adj_ask_qty(cb, state)
@router.callback_query(AdjustStates.confirm, F.data == "back")
async def adj_back4(cb, state: FSMContext): await adj_ask_reason(cb, state)

@router.callback_query(AdjustStates.confirm, F.data == "adj:yes")
async def adjust_confirm(cb: CallbackQuery, state: FSMContext, db_user, bot):
    data = await state.get_data()
    await state.clear()
    material = data["material"]
    await typing(cb)
    try:
        async with AsyncSessionLocal() as session:
            adj, new_stock = await add_adjustment(session, db_user.id, AdjustmentType(data["adj_type"]), data["quantity"], data["reason"], material)
            await add_audit_log(session, cb.from_user.id, "STOCK_ADJUSTED",
                                f"Material: {M.label(material)}, Type: {data['adj_type']}, Qty: {M.fmt_qty(data['quantity'], material)}, Reason: {data['reason']}", user_id=db_user.id)
            minimum = await get_material_threshold(session, material)
    except ValueError as e:
        msg = str(e)
        action = "Enter a smaller amount." if "insufficient" in msg.lower() or "cannot deduct" in msg.lower() else "Check the details and try again."
        reason = "Not enough stock" if "insufficient" in msg.lower() or "cannot deduct" in msg.lower() else "Not saved"
        await show(cb, error(reason, action), nav_buttons(btn("⚙️ Try Again", "m:adjust")))
        return
    except Exception:
        logger.exception("Adjustment failed")
        await show(cb, error("Not saved", "Please try again. If it repeats, check the logs."), nav_buttons(btn("⚙️ Try Again", "m:adjust")))
        return
    dot = status_dot(stock_level(new_stock, minimum)).strip() or None
    sign = "+" if data["adj_type"] == AdjustmentType.ADD.value else "−"
    body = table([row(MATERIAL_ICON[material], f"{'Change':<9}{sign + fmt_qty(data['quantity'], material):>17}"),
                  row(dot, f"{'Balance':<9}{fmt_qty(new_stock, material):>17}")])
    await show(cb, success(f"{MATERIAL_ICON[material]} {safe(MATERIAL_SHORT[material])} adjusted.\n{body}\n{timestamp()}"),
               nav_buttons(btn("⚙️ Adjust More", "m:adjust"), btn("📦 Stock", "m:stock")))
    await check_and_send_low_stock_alert(bot, new_stock, material)


# ═════════════════════ MINIMUM LEVELS ═════════════════════
class SetLowStockStates(StatesGroup):
    material = State()
    value = State()

async def minlvl_ask_material(target, state):
    await state.set_state(SetLowStockStates.material)
    await show(target, _head("⚙️", "Minimum Level", 1, 2, "Material") + "\n" +
               tip("Below this level the alert is sent."),
               material_rows(M.MATERIAL_KEYS) + [[btn("⬅️ Back", "home"), btn("🏠 Home", "home")]])

async def minlvl_ask_value(target, state, note=None):
    await state.set_state(SetLowStockStates.value)
    data = await state.get_data(); m = data["material"]
    async with AsyncSessionLocal() as session:
        current = await get_material_threshold(session, m)
    body = table([row(MATERIAL_ICON[m], f"{M.label(m)} ({unit_of(m)})"),
                  row(None, f"{'Now':<9}{fmt_qty(current, m):>17}")]) + "\n" + \
        tip(f"Type the new minimum in {M.unit_word(m)}.")
    text = _head("⚙️", "Minimum Level", 2, 2, "New value") + "\n" + body
    await show(target, f"{note}\n{text}" if note else text, STEP_NAV)

@router.message(Command("set_low_stock"))
@router.message(F.text == "🔔 Set Min Level")
async def cmd_set_low_stock(message: Message, state: FSMContext, db_user):
    await state.clear(); await minlvl_ask_material(message, state)

@router.callback_query(F.data == "m:minlvl")
async def cb_set_low_stock(cb: CallbackQuery, state: FSMContext, db_user):
    await state.clear(); await minlvl_ask_material(cb, state)

@router.callback_query(SetLowStockStates.material, F.data.startswith("mat:"))
async def set_low_stock_material(cb: CallbackQuery, state: FSMContext):
    material = cb.data.split(":", 1)[1]
    if material not in M.MATERIALS:
        await cb.answer(); return
    await state.update_data(material=material)
    await minlvl_ask_value(cb, state)

@router.callback_query(SetLowStockStates.material, F.data == "back")
async def minlvl_back0(cb, state: FSMContext, db_user): await _home(cb, state, db_user)
@router.callback_query(SetLowStockStates.value, F.data == "back")
async def minlvl_back1(cb, state: FSMContext): await minlvl_ask_material(cb, state)

@router.message(SetLowStockStates.value, *TEXT)
async def set_low_stock_value(message: Message, state: FSMContext, db_user):
    material = (await state.get_data())["material"]
    try:
        val = float(message.text.strip().replace(",", ""))
        if val < 0: raise ValueError
    except ValueError:
        await minlvl_ask_value(message, state, error("Not a valid number", f"Type the minimum in {M.unit_word(material)}."))
        return
    await state.clear()
    async with AsyncSessionLocal() as session:
        await set_setting(session, M.MATERIALS[material]["threshold_key"], str(val), updated_by=message.from_user.id)
        await add_audit_log(session, message.from_user.id, "LOW_STOCK_THRESHOLD_SET", f"{M.label(material)} threshold = {M.fmt_qty(val, material)}", user_id=db_user.id)
    await show(message, success(f"{MATERIAL_ICON[material]} {safe(MATERIAL_SHORT[material])} minimum:\n<b>{fmt_qty(val, material)}</b>"),
               nav_buttons(btn("⚙️ Min Level", "m:minlvl"), btn("📦 Stock", "m:stock")))


# ═════════════════════ ALERT RECIPIENTS ═════════════════════
class AddRecipientStates(StatesGroup):
    telegram_id = State()
    label = State()
    is_group = State()

class DelRecipientStates(StatesGroup):
    confirm = State()

async def alerts_screen(target, note=None):
    async with AsyncSessionLocal() as session:
        recs = await list_recipients(session)
    if recs:
        rows = [row(None, f"{'Name':<16}{'Type':>11}")]
        for r in recs:
            rows.append(row("🟢" if r.is_active else "🔴", f"{cut(r.label, 16):<16}{'Group' if r.is_group else 'Person':>11}"))
        ids = "\n".join(f"<code>{r.telegram_id}</code> {safe(cut(r.label, 16))}" for r in recs)
        body = table(rows) + "\n🟢 receiving  🔴 removed\n" + \
            f"<b>Telegram IDs</b>\n<blockquote expandable>{ids}</blockquote>"
    else:
        body = tip("No one gets alerts yet. Admins always get them.")
    if note:
        body = f"{note}\n\n{body}"
    await show(target, screen(title("⚙️", "Low-Stock Alerts"), "Who gets the alerts", body, stamp=True),
               nav_buttons(btn("⚙️ Add Recipient", "m:addrecip"), btn("❌ Remove", "m:rmrecip")))

@router.message(Command("recipients"))
@router.message(F.text == "📋 Recipients")
async def cmd_recipients(message: Message, state: FSMContext, db_user):
    await state.clear(); await alerts_screen(message)

@router.callback_query(F.data == "m:alerts")
async def cb_alerts(cb: CallbackQuery, state: FSMContext, db_user):
    await state.clear(); await alerts_screen(cb)

async def recip_ask_id(target, state):
    await state.set_state(AddRecipientStates.telegram_id)
    await show(target, _head("⚙️", "Add Recipient", 1, 3, "Telegram ID") + "\n" +
               tip("Type the ID. Groups start with −."),
               [[btn("⬅️ Back", "m:alerts"), btn("🏠 Home", "home")]])

async def recip_ask_label(target, state):
    await state.set_state(AddRecipientStates.label)
    await show(target, _head("⚙️", "Add Recipient", 2, 3, "Name") + "\n" + tip("Type a name for this chat."), STEP_NAV)

async def recip_ask_type(target, state):
    await state.set_state(AddRecipientStates.is_group)
    await show(target, _head("⚙️", "Add Recipient", 3, 3, "Group or person"),
               [[btn("📍 Group", "rtype:group"), btn("👷 Person", "rtype:person")]] + STEP_NAV)

@router.message(Command("add_recipient"))
async def cmd_add_recipient(message: Message, state: FSMContext, db_user):
    await state.clear(); await recip_ask_id(message, state)

@router.callback_query(F.data == "m:addrecip")
async def cb_add_recipient(cb: CallbackQuery, state: FSMContext, db_user):
    await state.clear(); await recip_ask_id(cb, state)

@router.message(AddRecipientStates.telegram_id, *TEXT)
async def add_recipient_id(message: Message, state: FSMContext, db_user):
    try:
        tid = int(message.text.strip().replace("−", "-"))
    except ValueError:
        await message.answer(error("Not a valid ID", "Type numbers only.")); return
    await state.update_data(telegram_id=tid)
    await recip_ask_label(message, state)

@router.message(AddRecipientStates.label, *TEXT)
async def add_recipient_label(message: Message, state: FSMContext):
    await state.update_data(label=message.text.strip())
    await recip_ask_type(message, state)

@router.callback_query(AddRecipientStates.label, F.data == "back")
async def recip_back1(cb, state: FSMContext): await recip_ask_id(cb, state)
@router.callback_query(AddRecipientStates.is_group, F.data == "back")
async def recip_back2(cb, state: FSMContext): await recip_ask_label(cb, state)

@router.callback_query(AddRecipientStates.is_group, F.data.startswith("rtype:"))
async def add_recipient_type(cb: CallbackQuery, state: FSMContext, db_user):
    is_group = cb.data == "rtype:group"
    data = await state.get_data()
    await state.clear()
    async with AsyncSessionLocal() as session:
        await add_recipient(session, data["telegram_id"], data["label"], is_group, added_by=cb.from_user.id)
        await add_audit_log(session, cb.from_user.id, "RECIPIENT_ADDED", f"Label: {data['label']}, ID: {data['telegram_id']}", user_id=db_user.id)
    await alerts_screen(cb, success(f"{safe(cut(data['label'], 20))} will get alerts."))

@router.message(Command("del_recipient"))
@router.message(F.text == "🗑️ Remove Recipient")
async def cmd_del_recipient(message: Message, state: FSMContext, db_user):
    await state.clear(); await _recip_pick(message)

@router.callback_query(F.data == "m:rmrecip")
async def cb_del_recipient(cb: CallbackQuery, state: FSMContext, db_user):
    await state.clear(); await _recip_pick(cb)

async def _recip_pick(target):
    async with AsyncSessionLocal() as session:
        recipients = [r for r in await list_recipients(session) if r.is_active]
    if not recipients:
        await show(target, screen(title("❌", "Remove Recipient"), "No active recipients"), nav_buttons(back="m:alerts")); return
    rows = [[btn(f"⚙️ {cut(r.label, 20)}", f"pickrecip:{r.telegram_id}")] for r in recipients]
    await show(target, screen(title("❌", "Remove Recipient"), "Choose who to remove"),
               rows + [[btn("⬅️ Back", "m:alerts"), btn("🏠 Home", "home")]])

@router.callback_query(F.data.startswith("pickrecip:"))
async def del_recipient_pick(cb: CallbackQuery, state: FSMContext):
    tid = int(cb.data.split(":", 1)[1])
    await state.clear()
    await state.update_data(recip_id=tid)
    await state.set_state(DelRecipientStates.confirm)
    await show(cb, screen(title("⚠️", "Stop Alerts?"), "They will stop getting alerts",
                          f"ID <code>{tid}</code>"),
               confirm_rows(yes="rmrecip:yes", no="m:alerts", back="m:rmrecip"))

@router.callback_query(DelRecipientStates.confirm, F.data == "rmrecip:yes")
async def del_recipient_confirm(cb: CallbackQuery, state: FSMContext, db_user):
    tid = (await state.get_data())["recip_id"]
    await state.clear()
    async with AsyncSessionLocal() as session:
        ok = await remove_recipient(session, tid)
        if ok:
            await add_audit_log(session, cb.from_user.id, "RECIPIENT_REMOVED", f"Removed ID {tid}", user_id=db_user.id)
    await alerts_screen(cb, success("Recipient removed.") if ok else error("Not found", "Nothing was changed."))


# ═════════════════════ AUDIT LOG ═════════════════════
AUDIT_PAGE = 8

async def audit_screen(target, page):
    await typing(target)
    offset = (page - 1) * AUDIT_PAGE
    async with AsyncSessionLocal() as session:
        logs = await get_audit_logs(session, offset=offset, limit=AUDIT_PAGE)
        total = await get_audit_logs_count(session)
    pages = max(1, (total + AUDIT_PAGE - 1) // AUDIT_PAGE)
    if logs:
        items = []
        for lg in logs:
            item = f"<b>{when(lg.timestamp)}</b> · <code>{lg.telegram_id}</code>\n{safe(cut(lg.action, 28))}"
            if lg.details:
                item += f"\n<i>{safe(wrap(cut(lg.details, 120), 28))}</i>"
            items.append(item)
        body = f"<blockquote expandable>" + "\n\n".join(items) + "</blockquote>"
    else:
        body = tip("No actions logged yet.")
    nav = []
    if page < pages: nav.append(btn("📊 Older", f"audit:{page + 1}"))
    if page > 1:     nav.append(btn("📊 Newer", f"audit:{page - 1}"))
    await show(target, screen(title("📊", "Audit Log"), f"Page {page} of {pages} · {total} actions", body, stamp=True),
               ([nav] if nav else []) + [[btn("⬅️ Back", "home"), btn("🏠 Home", "home")]])

@router.message(Command("audit"))
@router.message(F.text == "🕵️ Audit Log")
async def cmd_audit(message: Message, state: FSMContext, db_user):
    await state.clear(); await audit_screen(message, 1)

@router.callback_query(F.data == "m:audit")
async def cb_audit(cb: CallbackQuery, state: FSMContext, db_user):
    await state.clear(); await audit_screen(cb, 1)

@router.callback_query(F.data.startswith("audit:"))
async def audit_page_callback(cb: CallbackQuery):
    await audit_screen(cb, int(cb.data.split(":", 1)[1]))


# ═════════════════════ MIX DESIGN ═════════════════════
class CementFactorStates(StatesGroup):
    grade = State()
    material = State()
    factor = State()
    confirm = State()

async def mix_screen(target, note=None):
    await typing(target)
    async with AsyncSessionLocal() as session:
        design = await get_mix_design(session)
        sg = await get_admixture_sg(session)
    if not design:
        body = tip("No mix design yet.")
    else:
        def v(d, m):
            return f"{d[m]['design']:.0f}" if m in d and m != "admixture" else (f"{d[m]['design']:g}" if m in d else "—")
        t1 = [row(None, f"{'Grade':<6}{'Cem':>6}{'Sand':>6}{'#00':>6}")]
        t2 = [row(None, f"{'Grade':<6}{'#01':>6}{'#02':>6}{'Adm':>6}")]
        for g, d in design.items():
            t1.append(row(None, f"{g:<6}{v(d,'cement'):>6}{v(d,'sand'):>6}{v(d,'agg00'):>6}"))
            t2.append(row(None, f"{g:<6}{v(d,'agg01'):>6}{v(d,'agg02'):>6}{v(d,'admixture'):>6}"))
        body = (f"<b>🧱 Cement · 🏖 Sand · 🪨 #00</b>\n{table(t1)}\n"
                f"<b>🪨 #01 · 🪨 #02 · 🧪 Admix</b>\n{table(t2)}\n"
                f"<i>kg per m³. Admixture is\nstocked in litres: kg ÷ {sg:g}.</i>")
    if note:
        body = f"{note}\n\n{body}"
    await show(target, screen(title("⚙️", "Mix Design"), "Approved values per m³", body, stamp=True),
               nav_buttons(btn("⚙️ Change Value", "m:setmix")))

@router.message(Command("cement_factors"))
@router.message(Command("mix_design"))
@router.message(F.text == "🧱 Cement Factors")
@router.message(F.text == "🧪 Mix Design")
async def cmd_cement_factors(message: Message, state: FSMContext, db_user):
    await state.clear(); await mix_screen(message)

@router.callback_query(F.data == "m:mix")
async def cb_mix(cb: CallbackQuery, state: FSMContext, db_user):
    await state.clear(); await mix_screen(cb)

async def mix_ask_grade(target, state):
    await state.set_state(CementFactorStates.grade)
    async with AsyncSessionLocal() as session:
        grades = list((await get_mix_design(session)).keys()) or M.APPROVED_GRADES
    rows = [[btn(f"🏗️ {g}", f"grade:{g}") for g in grades[i:i + 3]] for i in range(0, len(grades), 3)]
    await show(target, _head("⚙️", "Change Mix Value", 1, 3, "Grade") + "\n" +
               tip("Only change approved values."),
               rows + [[btn("⬅️ Back", "m:mix"), btn("🏠 Home", "home")]])

async def mix_ask_material(target, state):
    await state.set_state(CementFactorStates.material)
    grade = (await state.get_data())["grade"]
    await show(target, _head("⚙️", "Change Mix Value", 2, 3, f"Material for {grade}"),
               material_rows(M.MATERIAL_KEYS) + STEP_NAV)

async def mix_ask_value(target, state, note=None):
    await state.set_state(CementFactorStates.factor)
    data = await state.get_data(); m = data["material"]
    async with AsyncSessionLocal() as session:
        cur = (await get_mix_design(session)).get(data["grade"], {}).get(m)
    now = f"{cur['design']:g} kg/m³" if cur else "not set"
    body = table([row("🏗️", data["grade"]), row(MATERIAL_ICON[m], M.label(m)),
                  row(None, f"{'Now':<9}{now:>17}")])
    hint = "Type kg per m³ (approved weight)." if m == "admixture" else "Type kg per m³."
    text = _head("⚙️", "Change Mix Value", 3, 3, "New value") + "\n" + body + "\n" + tip(hint)
    await show(target, f"{note}\n{text}" if note else text, STEP_NAV)

@router.message(Command("set_factor"))
@router.message(F.text == "✏️ Set Cement Factor")
@router.message(F.text == "✏️ Set Mix Factor")
async def cmd_set_factor(message: Message, state: FSMContext, db_user):
    await state.clear(); await mix_ask_grade(message, state)

@router.callback_query(F.data == "m:setmix")
async def cb_set_factor(cb: CallbackQuery, state: FSMContext, db_user):
    await state.clear(); await mix_ask_grade(cb, state)

@router.callback_query(CementFactorStates.grade, F.data.startswith("grade:"))
async def cement_factor_grade(cb: CallbackQuery, state: FSMContext):
    await state.update_data(grade=cb.data.split(":", 1)[1])
    await mix_ask_material(cb, state)

@router.message(CementFactorStates.grade, *TEXT)
async def cement_factor_grade_typed(message: Message, state: FSMContext):
    grade = message.text.strip().upper().replace("-", "")
    if not grade.startswith("C") or not grade[1:].isdigit():
        await message.answer(error("Not a valid grade", "Tap a grade, or type one like C25.")); return
    await state.update_data(grade=grade)
    await mix_ask_material(message, state)

@router.callback_query(CementFactorStates.material, F.data.startswith("mat:"))
async def cement_factor_material(cb: CallbackQuery, state: FSMContext):
    material = cb.data.split(":", 1)[1]
    if material not in M.MATERIALS:
        await cb.answer(); return
    await state.update_data(material=material)
    await mix_ask_value(cb, state)

@router.callback_query(CementFactorStates.material, F.data == "back")
async def mix_back1(cb, state: FSMContext): await mix_ask_grade(cb, state)
@router.callback_query(CementFactorStates.factor, F.data == "back")
async def mix_back2(cb, state: FSMContext): await mix_ask_material(cb, state)
@router.callback_query(CementFactorStates.confirm, F.data == "back")
async def mix_back3(cb, state: FSMContext): await mix_ask_value(cb, state)

@router.message(CementFactorStates.factor, *TEXT)
async def cement_factor_value(message: Message, state: FSMContext, db_user):
    data = await state.get_data()
    material = data["material"]
    try:
        factor = float(message.text.strip().replace(",", ""))
        low = 0 if material != "cement" else 1e-9
        if not low <= factor <= (2000 if material == "cement" else 3000):
            raise ValueError
    except ValueError:
        await mix_ask_value(message, state, error("Not a valid value", "Type kg per m³, e.g. 320."))
        return
    await state.update_data(factor=factor)
    await state.set_state(CementFactorStates.confirm)
    new_txt = f"{factor:g} kg/m³"
    body = table([row("🏗️", data["grade"]), row(MATERIAL_ICON[material], M.label(material)),
                  row(None, f"{'New':<9}{new_txt:>17}")]) + "\n" + \
        tip("Applies to future trips only.")
    await show(message, screen(title("⚙️", "Save Mix Value?"), "Check, then confirm", body),
               confirm_rows(yes="mix:yes"))

@router.callback_query(CementFactorStates.confirm, F.data == "mix:yes")
async def cement_factor_confirm(cb: CallbackQuery, state: FSMContext, db_user):
    data = await state.get_data()
    await state.clear()
    material = data["material"]; factor = data["factor"]
    try:
        async with AsyncSessionLocal() as session:
            old_value, current = await set_mix_factor(session, data["grade"], material, factor, cb.from_user.id)
            previous_label = f"{old_value:g} kg/m³" if old_value is not None else "not configured"
            await add_audit_log(
                session,
                cb.from_user.id,
                "MIX_FACTOR_UPDATED" if material != "cement" else "CEMENT_FACTOR_UPDATED",
                f"{data['grade']} {M.label(material)}: {previous_label} -> {factor:g} kg/m³",
                user_id=db_user.id
            )
    except Exception:
        logger.exception("Could not save mix factor")
        await show(cb, error("Value not saved", "Check the grade and number, then try again."),
                   nav_buttons(btn("⚙️ Try Again", "m:setmix"), back="m:mix"))
        return
    prev = f"{old_value:g}" if old_value is not None else "not set"
    await mix_screen(cb, success(f"{safe(data['grade'])} {safe(M.label(material))}: {prev} → {factor:g} kg/m³"))
