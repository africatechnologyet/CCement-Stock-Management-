from datetime import datetime, timedelta
from aiogram import Router, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery, BufferedInputFile
import pytz
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment
from database.models import UserRole
from database.queries import AsyncSessionLocal, get_period_cubic_meters, get_daily_summary, get_monthly_summary, get_monthly_details, get_material_period_summary, get_all_stocks
from utils import materials as M
from utils.ui_style import (
    MATERIAL_SHORT, btn, error, kb, m3, nav_buttons, row, screen, show, status_dot, stock_level,
    table, tip, title, typing, unit_of,
)
from utils.logger import logger
from config import config

router = Router()
TZ = pytz.timezone(config.TIMEZONE)
REPORT_ROLES = [UserRole.ADMIN, UserRole.MANAGEMENT]
NOT_ALLOWED = error("Not allowed", "Reports are for admins and management.")


def _allowed(db_user):
    return db_user and db_user.is_active and db_user.role in REPORT_ROLES


# ========== DAILY ==========
async def daily_screen(target):
    await typing(target)
    local_now = datetime.now(TZ)
    local_date = local_now.date()
    start_local = datetime(local_date.year, local_date.month, local_date.day, 0, 0, 0)
    end_local = start_local + timedelta(days=1)
    start_utc = TZ.localize(start_local).astimezone(pytz.UTC).replace(tzinfo=None)
    end_utc = TZ.localize(end_local).astimezone(pytz.UTC).replace(tzinfo=None)
    async with AsyncSessionLocal() as session:
        poured_m3 = await get_period_cubic_meters(session, start_utc, end_utc)
        per_mat = await get_material_period_summary(session, start_utc, end_utc)
        stocks = await get_all_stocks(session)

    moves = [row(None, f"{'Item':<8}{'In':>9}{'Used':>9}")]
    bal = [row(None, f"{'Item':<8}{'Net':>9}{'Closing':>9}")]
    adj_rows = [row(None, f"{'Item':<8}{'Added':>9}{'Taken':>9}")]
    any_adj = False
    for mat, d in per_mat.items():
        name = MATERIAL_SHORT[mat]
        moves.append(row(None, f"{name:<8}{d['received']:>9,.0f}{d['consumed']:>9,.0f}"))
        net = d["received"] - d["consumed"] + d["adjusted_add"] - d["adjusted_deduct"]
        dot = status_dot(stock_level(d["closing"], stocks[mat][1])).strip() or None
        bal.append(row(dot, f"{name:<8}{net:>+9,.0f}{d['closing']:>9,.0f}"))
        if d["adjusted_add"] or d["adjusted_deduct"]:
            any_adj = True
            adj_rows.append(row(None, f"{name:<8}{d['adjusted_add']:>9,.0f}{d['adjusted_deduct']:>9,.0f}"))

    poured = table([row("🏗️", f"{'Poured':<10}{m3(poured_m3):>14}")])
    body = (f"{poured}\n<b>🚛 Received and used</b>\n{table(moves)}\n"
            + (f"<b>⚙️ Adjustments</b>\n{table(adj_rows)}\n" if any_adj else "")
            + f"<b>📦 Balance</b>\n{table(bal)}\n"
            "<i>kg · Admix in litres</i>\n🔴 at/below min  🟡 near min")
    await show(target, screen(title("📊", "Daily Report"), local_date.strftime("%d %b %Y"), body, stamp=True),
               nav_buttons(btn("🔄 Refresh", "m:daily"), btn("📊 Monthly Report", "m:monthly")))


@router.message(Command("report_daily"))
@router.message(F.text == "📊 Daily Report")
async def cmd_report_daily(message: Message, state: FSMContext, db_user):
    if not _allowed(db_user):
        await message.answer(NOT_ALLOWED); return
    await state.clear()
    await daily_screen(message)


@router.callback_query(F.data == "m:daily")
async def cb_report_daily(cb: CallbackQuery, state: FSMContext, db_user):
    if not _allowed(db_user):
        await show(cb, NOT_ALLOWED, nav_buttons()); return
    await state.clear()
    await daily_screen(cb)


# ========== MONTHLY (Excel) ==========
async def send_monthly(target):
    msg = target.message if isinstance(target, CallbackQuery) else target
    if isinstance(target, CallbackQuery):
        await target.answer("Preparing the file…")
    await typing(target, "upload_document")
    now = datetime.now(TZ)
    year, month = now.year, now.month
    try:
        async with AsyncSessionLocal() as session:
            details = await get_monthly_details(session, year, month)
            summary = await get_monthly_summary(session, year, month)
            start = datetime(year, month, 1)
            end = datetime(year + 1, 1, 1) if month == 12 else datetime(year, month + 1, 1)
            per_mat = await get_material_period_summary(session, start, end)
            stocks = await get_all_stocks(session)
        def local(ts):
            return ts.replace(tzinfo=pytz.UTC).astimezone(TZ).strftime("%Y-%m-%d %H:%M")
        wb = Workbook()
        ws0 = wb.active
        ws0.title = "Summary"
        ws0.append(["Material", "Unit", "Received", "Consumed", "Adjusted (+)", "Adjusted (-)", "Closing Stock", "Min Level"])
        for mat, d in per_mat.items():
            ws0.append([M.label(mat), M.unit_word(mat), d["received"], d["consumed"], d["adjusted_add"], d["adjusted_deduct"], d["closing"], stocks[mat][1]])
        ws1 = wb.create_sheet("Receipts")
        ws1.append(["Date", "Material", "Unit", "Supplier Name", "Truck Plate", "Quantity", "Balance After"])
        for r in details["receipts"]:
            mat = r.material or "cement"
            ws1.append([local(r.timestamp), M.label(mat), M.unit_word(mat), r.supplier_name, r.truck_number, r.quantity_kg, r.stock_after])
        ws2 = wb.create_sheet("Cement Consumption")
        ws2.append(["Date", "Project Name", "Concrete Grade", "m³", "Cement Used (kg)", "kg/m³"])
        for c in details["consumptions"]:
            ws2.append([local(c.timestamp), c.project_name or "", c.concrete_grade or "", c.cubic_meters or 0, c.quantity_kg, c.kg_per_m3 or 0])
        ws3 = wb.create_sheet("Other Materials Used")
        ws3.append(["Date", "Material", "Unit", "Project Name", "Concrete Grade", "m³", "Quantity Used", "Per m³", "Balance After"])
        for u in details["material_usage"]:
            ws3.append([local(u.timestamp), M.label(u.material), M.unit_word(u.material), u.project_name or "", u.concrete_grade or "",
                        u.cubic_meters or 0, u.quantity, u.qty_per_m3, u.stock_after])
        ws4 = wb.create_sheet("Adjustments")
        ws4.append(["Date", "Material", "Unit", "Type", "Quantity", "Reason", "Balance After"])
        for a in details["adjustments"]:
            mat = a.material or "cement"
            ws4.append([local(a.timestamp), M.label(mat), M.unit_word(mat), a.adjustment_type.value.title(), a.quantity_kg, a.reason, a.stock_after])
        for ws in [ws0, ws1, ws2, ws3, ws4]:
            for cell in ws[1]:
                cell.font = Font(bold=True)
                cell.alignment = Alignment(horizontal="center")
            for col in ws.columns:
                ws.column_dimensions[col[0].column_letter].width = max(12, min(40, max(len(str(c.value or "")) for c in col) + 2))
        import io
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
    except Exception:
        logger.exception("Monthly report failed")
        await msg.answer(error("Report not ready", "Please try again in a minute."))
        return
    month_name = datetime(year, month, 1).strftime("%B_%Y")
    rows = [row(None, f"{'Item':<8}{'In':>9}{'Used':>9}")]
    for m, d in per_mat.items():
        rows.append(row(None, f"{MATERIAL_SHORT[m]:<8}{d['received']:>9,.0f}{d['consumed']:>9,.0f}"))
    caption = screen(title("📊", "Monthly Report"), datetime(year, month, 1).strftime("%B %Y"),
                     table(rows) + "\n<i>kg · Admix in litres</i>", stamp=True)
    await msg.answer_document(
        BufferedInputFile(buf.read(), filename=f"material_report_{month_name}.xlsx"),
        caption=caption,
        reply_markup=None,
    )
    await msg.answer(tip("The Excel file is above."),
                     reply_markup=kb(nav_buttons(btn("📊 Daily Report", "m:daily"))))


@router.message(Command("report_monthly"))
@router.message(F.text == "📈 Monthly Report")
async def cmd_report_monthly(message: Message, state: FSMContext, db_user):
    if not _allowed(db_user):
        await message.answer(NOT_ALLOWED); return
    await state.clear()
    await send_monthly(message)


@router.callback_query(F.data == "m:monthly")
async def cb_report_monthly(cb: CallbackQuery, state: FSMContext, db_user):
    if not _allowed(db_user):
        await show(cb, NOT_ALLOWED, nav_buttons()); return
    await state.clear()
    await send_monthly(cb)
