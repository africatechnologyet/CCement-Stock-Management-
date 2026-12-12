from datetime import datetime, timedelta
from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import Message, BufferedInputFile
import pytz
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment
from database.models import UserRole
from database.queries import AsyncSessionLocal, get_daily_summary, get_monthly_summary, get_monthly_details, get_material_period_summary, get_all_stocks
from utils import materials as M
from keyboards.reply import main_menu
from utils.formatters import stock_status_text
from config import config

router = Router()
TZ = pytz.timezone(config.TIMEZONE)
REPORT_ROLES = [UserRole.ADMIN, UserRole.MANAGEMENT]

@router.message(Command("report_daily"))
@router.message(F.text == "📊 Daily Report")
async def cmd_report_daily(message: Message, db_user):
    if not (db_user and db_user.is_active and db_user.role in REPORT_ROLES):
        await message.answer("❌ Access denied.")
        return
    local_now = datetime.now(TZ)
    local_date = local_now.date()
    start_local = datetime(local_date.year, local_date.month, local_date.day, 0, 0, 0)
    end_local = start_local + timedelta(days=1)
    start_utc = TZ.localize(start_local).astimezone(pytz.UTC).replace(tzinfo=None)
    end_utc = TZ.localize(end_local).astimezone(pytz.UTC).replace(tzinfo=None)
    async with AsyncSessionLocal() as session:
        summary = await get_daily_summary(session, start_utc, end_utc)
        per_mat = await get_material_period_summary(session, start_utc, end_utc)
        stocks = await get_all_stocks(session)
    date_str = local_date.strftime("%d-%b-%Y")
    text = (f"📊 <b>DAILY MATERIAL REPORT</b>\n━━━━━━━━━━━━━━━━━━━━━━\n📅 Date: <b>{date_str}</b>\n"
            f"📐 Concrete poured: <b>{summary['cubic_meters']:,.1f} m³</b>\n━━━━━━━━━━━━━━━━━━━━━━\n")
    blocks = []
    for mat, d in per_mat.items():
        net = d["received"] - d["consumed"] + d["adjusted_add"] - d["adjusted_deduct"]
        block = (f"{M.MATERIALS[mat]['emoji']} <b>{M.label(mat)}</b>\n"
                 f"   📥 Received {M.fmt_qty(d['received'], mat)} · 📤 Used {M.fmt_qty(d['consumed'], mat)}\n")
        if d["adjusted_add"] or d["adjusted_deduct"]:
            block += f"   ➕ {M.fmt_qty(d['adjusted_add'], mat)} · ➖ {M.fmt_qty(d['adjusted_deduct'], mat)}\n"
        block += (f"   📊 Net {'+' if net >= 0 else ''}{M.fmt_qty(net, mat)} · 📦 Closing <b>{M.fmt_qty(d['closing'], mat)}</b> "
                  f"{stock_status_text(d['closing'], stocks[mat][1])}")
        blocks.append(block)
    text += "\n".join(blocks)
    await message.answer(text, parse_mode="HTML", reply_markup=main_menu(db_user.role))

@router.message(Command("report_monthly"))
@router.message(F.text == "📈 Monthly Report")
async def cmd_report_monthly(message: Message, db_user):
    if not (db_user and db_user.is_active and db_user.role in REPORT_ROLES):
        await message.answer("❌ Access denied.")
        return
    now = datetime.now(TZ)
    year, month = now.year, now.month
    async with AsyncSessionLocal() as session:
        details = await get_monthly_details(session, year, month)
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
    month_name = datetime(year, month, 1).strftime("%B_%Y")
    lines = [f"{M.label(m)}: in {M.fmt_qty(d['received'], m)} · used {M.fmt_qty(d['consumed'], m)} · closing {M.fmt_qty(d['closing'], m)}" for m, d in per_mat.items()]
    await message.answer_document(
        BufferedInputFile(buf.read(), filename=f"material_report_{month_name}.xlsx"),
        caption=f"📈 Monthly material report for {month_name}\n" + "\n".join(lines),
        reply_markup=main_menu(db_user.role)
    )
