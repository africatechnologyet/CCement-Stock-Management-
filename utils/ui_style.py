"""CoBuilt bot style guide — shared formatting helpers for the Stock bot.

Every message is sent with parse_mode="HTML" (set as the bot default in
bot.py). Build all text and buttons with these helpers so every screen
looks the same.
"""
import html
import textwrap
from datetime import datetime

import pytz
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from config import config

# ── Layout ───────────────────────────────────────────────
DIVIDER = "──────────────────────────"
MAX_LINE = 30          # phone width
PARSE = "HTML"
TZ = pytz.timezone(config.TIMEZONE or "Africa/Addis_Ababa")

# ── Colour thresholds (edit these to tune the dots) ──────
# Stock: 🔴 at or below the minimum level (or empty),
#        🟡 up to YELLOW_LIMIT × minimum, 🟢 above that.
STOCK_YELLOW_LIMIT = 1.5
# Producible volume per grade (m³): 🔴 below RED, 🟡 below YELLOW.
PRODUCIBLE_RED_M3 = 20
PRODUCIBLE_YELLOW_M3 = 60

# ── Fixed icons (use only these) ─────────────────────────
#  🏗️ production  🧱 cement  🏖 sand  🪨 aggregate  🧪 admixture
#  🚛 truck/delivery  📍 site  👷 customer  💰 money  📦 stock
#  📊 report  📄 invoice  ⚙️ settings  ✅ success  ❌ error
#  ⚠️ warning  🔄 refresh  💡 tip
MATERIAL_ICON = {"cement": "🧱", "sand": "🏖", "agg00": "🪨", "agg01": "🪨", "agg02": "🪨", "admixture": "🧪"}
MATERIAL_SHORT = {"cement": "Cement", "sand": "Sand", "agg00": "Agg #00", "agg01": "Agg #01",
                  "agg02": "Agg #02", "admixture": "Admix"}


# ── Text helpers ─────────────────────────────────────────
def safe(text) -> str:
    """Escape any user or database text before it goes into HTML."""
    return html.escape("" if text is None else str(text), quote=False)


def title(emoji: str, text: str) -> str:
    return f"{emoji} <b>{safe(text).upper()}</b>"


def subtitle(text: str) -> str:
    return f"<i>{safe(text)}</i>"


def table(rows) -> str:
    """Aligned rows inside <pre> (rows are escaped here)."""
    return "<pre>" + "\n".join(safe(r) for r in rows) + "</pre>"


def row(icon, text: str) -> str:
    """One <pre> row: an emoji + space, or 3 spaces when there is none."""
    return (f"{icon} " if icon else "   ") + text


def cut(text, width: int) -> str:
    text = "" if text is None else str(text)
    return text if len(text) <= width else text[: width - 1] + "…"


def wrap(text, width: int = MAX_LINE) -> str:
    return "\n".join(textwrap.wrap(str(text or ""), width))


def kg(n) -> str:
    return f"{float(n or 0):,.0f} kg"


def m3(n) -> str:
    return f"{float(n or 0):,.1f} m³"


def etb(n) -> str:
    return f"{float(n or 0):,.0f} ETB"


def litres(n) -> str:
    return f"{float(n or 0):,.0f} L"


def qty(n, material: str) -> str:
    """kg for solids, litres for admixture."""
    return litres(n) if material == "admixture" else kg(n)


def unit_of(material: str) -> str:
    return "L" if material == "admixture" else "kg"


def timestamp() -> str:
    return f"🕐 Updated {datetime.now(TZ).strftime('%d %b %Y, %H:%M')}"


def when(dt) -> str:
    """Stored UTC time → '13 Dec 00:52' local."""
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = pytz.utc.localize(dt)
    return dt.astimezone(TZ).strftime("%d %b %H:%M")


def status_dot(level) -> str:
    return {"red": "🔴", "yellow": "🟡", "green": "🟢"}.get(level, "   ")


def stock_level(current: float, minimum: float) -> str:
    if current <= 0 or current <= minimum:
        return "red"
    if current <= minimum * STOCK_YELLOW_LIMIT:
        return "yellow"
    return "green"


def producible_level(m3_value: float) -> str:
    if m3_value < PRODUCIBLE_RED_M3:
        return "red"
    if m3_value < PRODUCIBLE_YELLOW_M3:
        return "yellow"
    return "green"


def screen(head: str, sub: str = None, body: str = "", stamp: bool = False) -> str:
    """title → subtitle → divider → body → timestamp."""
    parts = [head]
    if sub:
        parts.append(subtitle(sub))
    parts.append(DIVIDER)
    if body:
        parts.append(body)
    if stamp:
        parts.append(timestamp())
    return "\n".join(parts)


def error(reason: str, action: str) -> str:
    """❌ short reason (bold) + what to do (italic), wrapped to phone width."""
    return f"❌ <b>{safe(reason)}</b>\n<i>{safe(wrap(action, MAX_LINE))}</i>"


def success(summary: str) -> str:
    return f"✅ <b>Done</b>\n{summary}"


def tip(text: str) -> str:
    """💡 hint in italics, wrapped to phone width."""
    lines = textwrap.wrap(str(text), MAX_LINE - 3) or [""]
    return "💡 <i>" + "\n".join(safe(l) for l in lines) + "</i>"


# ── Buttons ──────────────────────────────────────────────
def btn(label: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=label, callback_data=data)


def nav_buttons(*extra, back: str = "home") -> list:
    """Rows of extra buttons (2 per row) ending with [⬅️ Back] [🏠 Home]."""
    rows = [list(extra[i:i + 2]) for i in range(0, len(extra), 2)]
    rows.append([btn("⬅️ Back", back), btn("🏠 Home", "home")])
    return rows


def kb(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def material_rows(keys, prefix: str = "mat") -> list:
    """Material picker: 2 per row, icon + short name + unit."""
    b = [btn(f"{MATERIAL_ICON[k]} {MATERIAL_SHORT[k]} · {unit_of(k)}", f"{prefix}:{k}") for k in keys]
    return [b[i:i + 2] for i in range(0, len(b), 2)]


def confirm_rows(yes: str = "yes", no: str = "home", back: str = "back") -> list:
    return [[btn("✅ Confirm", yes), btn("❌ Cancel", no)],
            [btn("⬅️ Back", back), btn("🏠 Home", "home")]]


# ── Sending ──────────────────────────────────────────────
async def show(target, text: str, rows=None):
    """Button press → edit that message. Typed message → send a new one.

    The "message is not modified" error (e.g. 🔄 Refresh with no change)
    is ignored.
    """
    markup = kb(rows) if isinstance(rows, list) else rows
    if isinstance(target, CallbackQuery):
        try:
            await target.answer()
        except Exception:
            pass
        if target.message:
            try:
                await target.message.edit_text(text, parse_mode=PARSE, reply_markup=markup,
                                               disable_web_page_preview=True)
                return
            except TelegramBadRequest as e:
                if "not modified" in str(e).lower():
                    return
            await target.message.answer(text, parse_mode=PARSE, reply_markup=markup,
                                        disable_web_page_preview=True)
        return
    await target.answer(text, parse_mode=PARSE, reply_markup=markup, disable_web_page_preview=True)


async def typing(target, action: str = "typing"):
    """Show a chat action before slow work."""
    msg = target.message if isinstance(target, CallbackQuery) else target
    try:
        await msg.bot.send_chat_action(msg.chat.id, action)
    except Exception:
        pass
