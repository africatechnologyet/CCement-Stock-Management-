"""Inline main menu and shared screens for the Stock bot (CoBuilt style)."""
from database.models import UserRole
from utils.ui_style import btn, safe, screen, title, cut

ROLE_NAMES = {UserRole.ADMIN: "Admin", UserRole.STOREKEEPER: "Storekeeper",
              UserRole.OPERATOR: "Operator", UserRole.MANAGEMENT: "Management"}


def main_menu_rows(role) -> list:
    rows = [[btn("📦 Stock", "m:stock"), btn("🏗️ Producible", "m:prod")]]
    if role == UserRole.ADMIN:
        rows += [
            [btn("🚛 Receive", "m:receive"), btn("⚙️ Adjust Stock", "m:adjust")],
            [btn("⚙️ Min Level", "m:minlvl"), btn("⚙️ Mix Design", "m:mix")],
            [btn("📊 Daily Report", "m:daily"), btn("📊 Monthly Report", "m:monthly")],
            [btn("📊 History", "m:history"), btn("📊 Audit Log", "m:audit")],
            [btn("⚙️ Users", "m:users"), btn("⚙️ Alerts", "m:alerts")],
        ]
    elif role == UserRole.STOREKEEPER:
        rows += [[btn("🚛 Receive", "m:receive"), btn("📊 History", "m:history")]]
    elif role == UserRole.OPERATOR:
        rows += [[btn("📊 History", "m:history")]]
    elif role == UserRole.MANAGEMENT:
        rows += [[btn("📊 Daily Report", "m:daily"), btn("📊 Monthly Report", "m:monthly")]]
    return rows


def main_menu_text(db_user, note: str = None) -> str:
    body = (f"Signed in as <b>{safe(cut(db_user.full_name, 18))}</b>\n"
            f"<i>Role: {ROLE_NAMES.get(db_user.role, safe(db_user.role))}</i>")
    if note:
        body = f"{note}\n\n{body}"
    return screen(title("📦", "CoBuilt Stock"), "Materials, deliveries & stock", body)
