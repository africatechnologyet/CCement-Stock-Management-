"""Material registry and the approved CoBuilt mix design.

Every stocked raw material is defined here once. Cement keeps its original
stock-setting keys so existing balances, alerts and the Concrete bot keep
working unchanged.
"""

# key -> display data. Order here is the order shown in every menu and report.
MATERIALS = {
    "cement": {
        "label": "Cement", "unit": "kg", "emoji": "🧱",
        "stock_key": "current_stock", "threshold_key": "low_stock_threshold",
        "alert_key": "last_low_stock_alert",
    },
    "sand": {
        "label": "Sand", "unit": "kg", "emoji": "🏖️",
        "stock_key": "stock_sand", "threshold_key": "low_stock_threshold_sand",
        "alert_key": "last_low_stock_alert_sand",
    },
    "agg00": {
        "label": "Aggregate #00", "unit": "kg", "emoji": "🪨",
        "stock_key": "stock_agg00", "threshold_key": "low_stock_threshold_agg00",
        "alert_key": "last_low_stock_alert_agg00",
    },
    "agg01": {
        "label": "Aggregate #01", "unit": "kg", "emoji": "🪨",
        "stock_key": "stock_agg01", "threshold_key": "low_stock_threshold_agg01",
        "alert_key": "last_low_stock_alert_agg01",
    },
    "agg02": {
        "label": "Aggregate #02", "unit": "kg", "emoji": "🪨",
        "stock_key": "stock_agg02", "threshold_key": "low_stock_threshold_agg02",
        "alert_key": "last_low_stock_alert_agg02",
    },
    "admixture": {
        "label": "Admixture", "unit": "L", "emoji": "🧪",
        "stock_key": "stock_admixture", "threshold_key": "low_stock_threshold_admixture",
        "alert_key": "last_low_stock_alert_admixture",
    },
}
MATERIAL_KEYS = list(MATERIALS)
NON_CEMENT_KEYS = [k for k in MATERIAL_KEYS if k != "cement"]

# Default minimum levels for materials that had no setting before.
DEFAULT_THRESHOLDS = {
    "sand": 20000.0, "agg00": 20000.0, "agg01": 20000.0, "agg02": 20000.0,
    "admixture": 200.0,
}

# Admixture is dosed in kg in the mix design but stocked in litres.
# Approved document rule: chemical volume = weight (kg) / specific gravity (1.22).
ADMIXTURE_SG_KEY = "admixture_specific_gravity"
DEFAULT_ADMIXTURE_SG = 1.22

# CoBuilt Solutions PLC approved mix design (Lemi OPC), quantity per m³.
# All values in kg/m³ exactly as approved; admixture is converted to litres
# with the specific gravity when stock is deducted. Water is not stocked.
APPROVED_GRADES = ["C5", "C10", "C15", "C20", "C25", "C30", "C35", "C40", "C45", "C50", "C60"]
_APPROVED_ROWS = {
    "cement":    [190, 230, 265, 280, 300, 320, 383, 410, 460, 500, 560],
    "sand":      [341, 500, 432.1, 432, 700, 675, 723, 660, 655, 610, 590],
    "agg00":     [341, 530, 432.1, 432, 310, 245, 188, 225, 235, 200, 210],
    "agg01":     [494, 300, 190.16, 190, 335, 330, 351, 320, 301, 310, 320],
    "agg02":     [741, 700, 746, 760, 635, 670, 652, 650, 645, 640, 640],
    "admixture": [1.54, 1.54, 1.54, 1.54, 6, 6.4, 7.66, 8.2, 9.2, 10, 11.2],
}
APPROVED_MIX_DESIGN = {
    grade: {mat: float(_APPROVED_ROWS[mat][i]) for mat in MATERIAL_KEYS}
    for i, grade in enumerate(APPROVED_GRADES)
}


def label(key):
    return MATERIALS[key]["label"]


def unit(key):
    return MATERIALS[key]["unit"]


def unit_word(key):
    return "litres" if unit(key) == "L" else "kg"


def button_text(key):
    m = MATERIALS[key]
    return f"{m['emoji']} {m['label']} — {unit_word(key)}"


def name_with_unit(key):
    return f"{label(key)} ({unit_word(key)})"


def material_from_text(text):
    """Map a keyboard button (or a typed name) back to a material key."""
    if not text:
        return None
    t = text.strip()
    for key in MATERIAL_KEYS:
        if t == button_text(key):
            return key
    norm = t.lower().replace("#", "").replace(" ", "").replace("aggregate", "agg")
    for key in MATERIAL_KEYS:
        if norm in (key, label(key).lower().replace("#", "").replace(" ", "").replace("aggregate", "agg")):
            return key
    return None


def fmt_qty(value, key):
    if unit(key) == "L":
        return f"{value:,.1f} L"
    return f"{value:,.0f} kg"


def design_unit(key):
    """Unit of the mix-design factor (admixture factors are kept in kg/m³)."""
    return "kg/m³"
