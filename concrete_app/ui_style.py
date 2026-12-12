"""CoBuilt bot style guide — shared formatting helpers.

Every message the bot sends is built with these helpers so all screens
look the same. Messages are sent with parse_mode="HTML".
"""
import html
from datetime import datetime

try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo("Africa/Addis_Ababa")
except Exception:  # pragma: no cover - very old Python only
    _TZ = None

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

# ── Layout ───────────────────────────────────────────────
DIVIDER = "──────────────────────────"
MAX_LINE = 30          # phone-width limit for any message line
PARSE = "HTML"

# ── Colour thresholds (change these to tune the dots) ────
# Job activity: days since the last trip on an active job.
JOB_YELLOW_IDLE_DAYS = 2   # 🟡 no trip for this many days
JOB_RED_IDLE_DAYS = 7      # 🔴 no trip for this many days (or never)

# ── Fixed icons (use only these) ─────────────────────────
ICON = {
    "production": "🏗️", "cement": "🧱", "sand": "🏖", "aggregate": "🪨",
    "admixture": "🧪", "truck": "🚛", "site": "📍", "customer": "👷",
    "money": "💰", "stock": "📦", "report": "📊", "invoice": "📄",
    "settings": "⚙️", "ok": "✅", "error": "❌", "warn": "⚠️",
    "refresh": "🔄", "tip": "💡", "time": "🕐",
}


def safe(text) -> str:
    """Escape any user or database text before it goes into HTML."""
    return html.escape("" if text is None else str(text), quote=False)


def title(emoji: str, text: str) -> str:
    return f"{emoji} <b>{safe(text).upper()}</b>"


def subtitle(text: str) -> str:
    return f"<i>{safe(text)}</i>"


def table(rows) -> str:
    """Aligned rows inside <pre>. Rows are escaped here."""
    return "<pre>" + "\n".join(safe(r) for r in rows) + "</pre>"


def kg(n) -> str:
    return f"{float(n or 0):,.0f} kg"


def m3(n) -> str:
    return f"{float(n or 0):,.1f} m³"


def etb(n) -> str:
    return f"{float(n or 0):,.0f} ETB"


def litres(n) -> str:
    return f"{float(n or 0):,.0f} L"


def timestamp() -> str:
    now = datetime.now(_TZ) if _TZ else datetime.now()
    return f"🕐 Updated {now.strftime('%d %b %Y, %H:%M')}"


def status_dot(level) -> str:
    """level: 'red' | 'yellow' | 'green' | anything else = no dot."""
    return {"red": "🔴", "yellow": "🟡", "green": "🟢"}.get(level, "   ")


def row(icon: str, text: str) -> str:
    """A <pre> row: emoji + one space, or 3 spaces when there is no emoji."""
    return (f"{icon} " if icon else "   ") + text


def cut(text, width: int) -> str:
    """Shorten text to fit a column."""
    text = "" if text is None else str(text)
    return text if len(text) <= width else text[: width - 1] + "…"


def btn(label: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(label, callback_data=data)


def nav_buttons(*extra, back: str = "back_main", home: str = "back_main"):
    """Rows of `extra` buttons (max 2 per row) ending with [⬅️ Back] [🏠 Home]."""
    rows = [list(extra[i:i + 2]) for i in range(0, len(extra), 2)]
    rows.append([btn("⬅️ Back", back), btn("🏠 Home", home)])
    return rows


def keyboard(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(rows)


def error(reason: str, action: str) -> str:
    """❌ short reason (bold) + what to do (italic), wrapped to phone width."""
    import textwrap
    return f"❌ <b>{safe(reason)}</b>\n<i>" + "\n".join(safe(l) for l in textwrap.wrap(action, MAX_LINE)) + "</i>"


def success(summary: str) -> str:
    return f"✅ <b>Done</b>\n{summary}"


def screen(head: str, sub: str = None, body: str = "", stamp: bool = False) -> str:
    """title → optional subtitle → divider → body → optional timestamp."""
    parts = [head]
    if sub:
        parts.append(subtitle(sub))
    parts.append(DIVIDER)
    if body:
        parts.append(body)
    if stamp:
        parts.append(timestamp())
    return "\n".join(parts)


def wrap(text: str, width: int = MAX_LINE) -> str:
    """Wrap plain text to phone width (escaped)."""
    import textwrap
    return "\n".join(textwrap.wrap(safe(text), width)) or ""
