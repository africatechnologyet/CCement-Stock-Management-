"""
Integrated Concrete Logistics Telegram Bot
PostgreSQL | Shared Cement database
"""

import os, logging, io, threading, time, requests, re, asyncio
from http.server import HTTPServer, BaseHTTPRequestHandler
from datetime import datetime, timedelta, date
from typing import Optional

import psycopg2, psycopg2.extras, psycopg2.pool, psycopg2.extensions
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputFile, BotCommand
from telegram.constants import ChatAction
from telegram.error import BadRequest
from ui_style import (
    DIVIDER, PARSE, JOB_YELLOW_IDLE_DAYS, JOB_RED_IDLE_DAYS, btn, cut, error, keyboard, m3, nav_buttons,
    row, safe, screen, status_dot, subtitle, success, table, timestamp, title,
)
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, ConversationHandler, filters, ApplicationHandlerStop, TypeHandler,
)

# ─────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────
BOT_TOKEN     = os.environ["BOT_TOKEN"]
DATABASE_URL  = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
BOT_USERNAME  = os.environ.get("CONCRETE_BOT_USERNAME", "")
# Integrated access is controlled by active users in the Cement database.
PORT          = int(os.environ.get("PORT", 10000))
DB_SCHEMA     = os.environ.get("DB_SCHEMA", "public")
CEMENT_SCHEMA = os.environ.get("CEMENT_SCHEMA", "public")
CEMENT_INTEGRATION_ENABLED = os.environ.get("COBUILT_CEMENT_INTEGRATION_ENABLED", "false").lower() == "true"
for _schema in (DB_SCHEMA, CEMENT_SCHEMA):
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", _schema):
        raise ValueError("Database schema names must be simple PostgreSQL identifiers.")

CONCRETE_GRADES = [
    "C5","C8","C10","C12","C15","C16","C20",
    "C25","C30","C35","C40","C45","C50"
]

# Dates in jobs and reports follow the plant's local day (Addis Ababa by default).
LOCAL_TZ = os.environ.get("TIMEZONE", "Africa/Addis_Ababa")
if re.fullmatch(r"[A-Za-z_]+(/[A-Za-z_+-]+)*", LOCAL_TZ):
    os.environ["TZ"] = LOCAL_TZ
    time.tzset()
else:
    LOCAL_TZ = "UTC"

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.WARNING)
log = logging.getLogger(__name__)

# Conversation states — no overlaps
(ASK_JOB, ASK_GRADE, ASK_PLATE, ASK_PLATE_MANUAL,
 ASK_VOLUME, CONFIRM_TRIP) = range(6)
CONFIRM_SAVE     = 6
ASK_NEW_JOB_NAME = 10
CONFIRM_NEW_JOB  = 11
ASK_NEW_TRUCK    = 20
CONFIRM_NEW_TRUCK = 21
ASK_DATE_FROM    = 30


# ─────────────────────────────────────────────
# HEALTH SERVER  (only used in polling/local mode)
# ─────────────────────────────────────────────
class _Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers()
        self.wfile.write(b"OK")
    def log_message(self, *a): pass

def _start_health():
    HTTPServer(("0.0.0.0", PORT), _Health).serve_forever()


# ─────────────────────────────────────────────
# DATABASE
# ─────────────────────────────────────────────
_pool: Optional[psycopg2.pool.ThreadedConnectionPool] = None

def get_pool():
    global _pool
    if _pool is None or _pool.closed:
        dsn = DATABASE_URL
        if DB_SCHEMA != "public":
            # Create the dedicated Concrete schema before setting search_path.
            bootstrap = psycopg2.connect(DATABASE_URL)
            try:
                with bootstrap.cursor() as cur:
                    cur.execute(f'CREATE SCHEMA IF NOT EXISTS "{DB_SCHEMA}"')
                bootstrap.commit()
            finally:
                bootstrap.close()
            dsn = psycopg2.extensions.make_dsn(
                DATABASE_URL, options=f"-c search_path={DB_SCHEMA} -c timezone={LOCAL_TZ}"
            )
        else:
            dsn = psycopg2.extensions.make_dsn(DATABASE_URL, options=f"-c timezone={LOCAL_TZ}")
        _pool = psycopg2.pool.ThreadedConnectionPool(1, 10, dsn)
    return _pool

def db(sql, params=(), *, one=False, many=False, rc=False):
    conn = get_pool().getconn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            conn.commit()
            if one:  return dict(cur.fetchone()) if cur.rowcount else None
            if many: return [dict(r) for r in cur.fetchall()]
            if rc:   return cur.rowcount
    except Exception:
        conn.rollback(); raise
    finally:
        get_pool().putconn(conn)

def init_db():
    conn = get_pool().getconn()
    try:
        with conn.cursor() as cur:
            # Create tables
            cur.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id   BIGINT PRIMARY KEY,
                    username  TEXT,
                    role      TEXT NOT NULL DEFAULT 'worker',
                    joined_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id         SERIAL PRIMARY KEY,
                    name       TEXT NOT NULL,
                    status     TEXT NOT NULL DEFAULT 'active',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ
                );
                CREATE TABLE IF NOT EXISTS trucks (
                    id       SERIAL PRIMARY KEY,
                    plate    TEXT NOT NULL UNIQUE,
                    added_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                CREATE TABLE IF NOT EXISTS trips (
                    id          SERIAL PRIMARY KEY,
                    user_id     BIGINT NOT NULL,
                    job_name    TEXT NOT NULL,
                    truck_plate TEXT NOT NULL,
                    volume      REAL NOT NULL
                );
            """)
            conn.commit()
            # Safe migrations
            cur.execute("""
                DO $$ BEGIN
                    IF EXISTS (SELECT 1 FROM information_schema.columns
                               WHERE table_name='trips' AND column_name='timestamp') THEN
                        ALTER TABLE trips RENAME COLUMN "timestamp" TO logged_at;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                                   WHERE table_name='trips' AND column_name='logged_at') THEN
                        ALTER TABLE trips ADD COLUMN logged_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                                   WHERE table_name='trips' AND column_name='concrete_grade') THEN
                        ALTER TABLE trips ADD COLUMN concrete_grade TEXT NOT NULL DEFAULT '';
                    END IF;
                END $$;
            """)
            conn.commit()
            # Integrated development installs use a dedicated schema and
            # a Telegram message key to make retried updates idempotent.
            if CEMENT_INTEGRATION_ENABLED:
                cur.execute("""
                    ALTER TABLE trips ADD COLUMN IF NOT EXISTS source_message_id BIGINT;
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_trips_user_source_message
                    ON trips(user_id, source_message_id)
                    WHERE source_message_id IS NOT NULL;
                """)
                conn.commit()
            # Each trip belongs to one job by ID, so jobs with the same name stay separate.
            cur.execute("""
                ALTER TABLE trips ADD COLUMN IF NOT EXISTS job_id BIGINT;
                UPDATE trips t SET job_id = (
                    SELECT j.id FROM jobs j WHERE j.name = t.job_name
                    ORDER BY (j.created_at <= t.logged_at) DESC, j.created_at DESC, j.id DESC LIMIT 1
                ) WHERE t.job_id IS NULL;
                CREATE INDEX IF NOT EXISTS idx_trips_job_id ON trips(job_id);
            """)
            conn.commit()
            # Indexes after columns exist
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_trips_logged ON trips(logged_at);
                CREATE INDEX IF NOT EXISTS idx_trips_job    ON trips(job_name);
                CREATE INDEX IF NOT EXISTS idx_jobs_status  ON jobs(status);
            """)
            conn.commit()
        log.warning("DB ready.")
    finally:
        get_pool().putconn(conn)


# ─────────────────────────────────────────────
# CACHE
# ─────────────────────────────────────────────
_cache: dict = {}
def cget(k): return _cache.get(k)
def cset(k, v): _cache[k] = v
def cdel(*ks): [_cache.pop(k, None) for k in ks]
def cdel_prefix(*ps):
    for k in list(_cache):
        if any(k.startswith(p) for p in ps): del _cache[k]


# ─────────────────────────────────────────────
# DATA LAYER
# ─────────────────────────────────────────────
# Role read by the authorization gate for the update being handled right now.
# Updates are processed one at a time, so this is never shared between updates.
_UPDATE_ROLE = {"uid": None, "role": None}

def get_role(uid) -> Optional[str]:
    """Read live Cement access; never trust a separate Concrete user table/cache."""
    if not CEMENT_INTEGRATION_ENABLED:
        return None
    if _UPDATE_ROLE["uid"] == uid:
        return _UPDATE_ROLE["role"]
    row = db(
        f'SELECT role FROM "{CEMENT_SCHEMA}".users '
        "WHERE telegram_id=%s AND is_active=TRUE",
        (uid,), one=True
    )
    if not row:
        return None
    return str(row["role"]).lower()

def is_admin(uid): return get_role(uid) == "admin"

def get_trucks():
    if cget("trucks") is not None: return cget("trucks")
    rows = db("SELECT * FROM trucks ORDER BY plate", many=True) or []
    cset("trucks", rows); return rows

def add_truck(plate):
    try:
        db("INSERT INTO trucks (plate, added_at) VALUES (%s, NOW())", (plate.upper().strip(),))
        cdel("trucks"); return True
    except: return False

def clear_trucks():
    db("DELETE FROM trucks"); cdel("trucks")

def get_jobs(status=None):
    k = f"jobs_{status}"
    if cget(k) is not None: return cget(k)
    rows = (db("SELECT * FROM jobs WHERE status=%s ORDER BY created_at DESC", (status,), many=True)
            if status else db("SELECT * FROM jobs ORDER BY created_at DESC", many=True)) or []
    cset(k, rows); return rows

def fmt_day(d):
    """Dates shown as e.g. Dec 13/2026."""
    if d is None: return ""
    if isinstance(d, datetime): d = d.date()
    return d.strftime("%b %d/%Y")

def job_label(j):
    """Unique job display: '#7 Adonay — Dec 13/2026' (ID + start date)."""
    if not j: return "Unknown job"
    return f"#{j['id']} {j['name']} — {fmt_day(j.get('created_at'))}"

def trip_job_label(t):
    if t.get("job_id"):
        return f"#{t['job_id']} {t['job_name']} — {fmt_day(t.get('job_created'))}"
    return t["job_name"]

def get_job(jid):
    return db("SELECT * FROM jobs WHERE id=%s", (jid,), one=True)

def add_job(name):
    row = db("INSERT INTO jobs (name, status, created_at) VALUES (%s, 'active', NOW()) RETURNING *", (name,), one=True)
    cdel("jobs_active","jobs_None")
    return row

def set_job_status(jid, status):
    db("UPDATE jobs SET status=%s,updated_at=NOW() WHERE id=%s", (status, jid))
    cdel("jobs_active","jobs_None")

# Stocked materials: (key, stock_settings key, label, unit). Order = lock order.
STOCK_MATERIALS = [
    ("cement",    "current_stock",   "Cement",        "kg"),
    ("sand",      "stock_sand",      "Sand",          "kg"),
    ("agg00",     "stock_agg00",     "Aggregate #00", "kg"),
    ("agg01",     "stock_agg01",     "Aggregate #01", "kg"),
    ("agg02",     "stock_agg02",     "Aggregate #02", "kg"),
    ("admixture", "stock_admixture", "Admixture",     "L"),
]

def _load_grade_design(cur, grade):
    """Active approved mix design for one grade, in stock units per m³.

    Admixture is approved in kg/m³ and stocked in litres (kg ÷ specific gravity).
    """
    g = grade.upper()
    cur.execute(
        f"SELECT id, kg_per_m3 FROM {CEMENT_SCHEMA}.cement_grade_factors "
        "WHERE concrete_grade=%s AND is_active=TRUE "
        "ORDER BY created_at DESC, id DESC LIMIT 1 FOR SHARE",
        (g,)
    )
    row = cur.fetchone()
    if not row:
        raise ValueError(f"No active cement factor is configured for {g}. Ask a Cement Stock administrator.")
    design = {"cement": {"id": row["id"], "per_m3": float(row["kg_per_m3"])}}
    cur.execute(
        f"SELECT DISTINCT ON (material) id, material, qty_per_m3 "
        f"FROM {CEMENT_SCHEMA}.mix_design_factors "
        "WHERE concrete_grade=%s AND is_active=TRUE "
        "ORDER BY material, created_at DESC, id DESC",
        (g,)
    )
    for r in cur.fetchall():
        design[r["material"]] = {"id": r["id"], "per_m3": float(r["qty_per_m3"])}
    missing = [lbl for mat, _k, lbl, _u in STOCK_MATERIALS if mat not in design]
    if missing:
        raise ValueError(f"Approved mix design for {g} is incomplete (missing: {', '.join(missing)}). Ask a Cement Stock administrator.")
    cur.execute(f"SELECT value FROM {CEMENT_SCHEMA}.stock_settings WHERE key='admixture_specific_gravity'")
    sg_row = cur.fetchone()
    try:
        sg = float(sg_row["value"]) if sg_row else 1.22
    except (TypeError, ValueError):
        sg = 1.22
    if sg <= 0:
        sg = 1.22
    design["admixture"]["per_m3"] = design["admixture"]["per_m3"] / sg
    return design

def get_grades():
    """Grade buttons: approved grades with a complete mix design (integrated mode)."""
    if not CEMENT_INTEGRATION_ENABLED:
        return CONCRETE_GRADES
    try:
        rows = db(
            f"SELECT c.concrete_grade AS g FROM {CEMENT_SCHEMA}.cement_grade_factors c "
            "WHERE c.is_active=TRUE AND "
            f"(SELECT COUNT(DISTINCT m.material) FROM {CEMENT_SCHEMA}.mix_design_factors m "
            "  WHERE m.concrete_grade=c.concrete_grade AND m.is_active=TRUE "
            "  AND m.material IN ('sand','agg00','agg01','agg02','admixture')) = 5 "
            "GROUP BY c.concrete_grade",
            many=True
        ) or []
        grades = sorted({r["g"] for r in rows}, key=lambda g: (int(re.sub(r"\D", "", g) or 0), g))
        return grades or CONCRETE_GRADES
    except Exception:
        log.exception("Could not load approved grades; using the built-in list")
        return CONCRETE_GRADES

def save_trip(uid, job, grade, plate, vol, source_message_id=None, job_id=None, project_label=None):
    project_label = project_label or job
    if not CEMENT_INTEGRATION_ENABLED:
        db("INSERT INTO trips (user_id,job_name,concrete_grade,truck_plate,volume,logged_at,job_id) VALUES (%s,%s,%s,%s,%s,NOW(),%s)",
           (uid, job, grade, plate, vol, job_id))
        cdel_prefix("trips_","summary_","breakdown_")
        return None

    # One PostgreSQL transaction spans the Concrete schema and Cement's public
    # schema. Either the trip and its cement ledger/stock update all commit,
    # or none of them do.
    if DB_SCHEMA == "public" or CEMENT_SCHEMA == DB_SCHEMA:
        raise RuntimeError("Integrated mode requires a dedicated Concrete schema separate from the Cement schema.")
    conn = get_pool().getconn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            # Never let a stuck lock freeze the bot: fail fast with a clear error.
            cur.execute("SET LOCAL lock_timeout = '8s'; SET LOCAL statement_timeout = '20s'")
            if source_message_id is not None:
                cur.execute(
                    "SELECT id FROM trips WHERE user_id=%s AND source_message_id=%s",
                    (uid, source_message_id)
                )
                prior_trip = cur.fetchone()
                if prior_trip:
                    conn.rollback()
                    return prior_trip["id"]
            cur.execute(
                f"SELECT id FROM {CEMENT_SCHEMA}.users WHERE telegram_id=%s AND is_active=TRUE",
                (uid,)
            )
            operator = cur.fetchone()
            if not operator:
                raise ValueError("This Concrete Bot user must first be registered as an active Cement Stock user.")
            design = _load_grade_design(cur, grade)
            # Lock every stock row in one fixed order, then check all balances
            # before changing anything: a shortage in any material saves nothing.
            balances = {}
            for mat, stock_key, _label, _unit in STOCK_MATERIALS:
                cur.execute(
                    f"SELECT value FROM {CEMENT_SCHEMA}.stock_settings WHERE key=%s FOR UPDATE",
                    (stock_key,)
                )
                row = cur.fetchone()
                if not row:
                    raise ValueError(f"{_label} stock has not been initialized.")
                balances[mat] = float(row["value"])
            need = {mat: float(vol) * design[mat]["per_m3"] for mat, *_ in STOCK_MATERIALS}
            short = [
                f"{lbl}: needs {need[mat]:,.2f} {unit}, available {balances[mat]:,.2f} {unit}"
                for mat, _k, lbl, unit in STOCK_MATERIALS if need[mat] > balances[mat] + 1e-9
            ]
            if short:
                raise ValueError("Insufficient stock — " + "; ".join(short) + ".")
            cur.execute(
                f"INSERT INTO trips "
                "(user_id,job_name,concrete_grade,truck_plate,volume,logged_at,source_message_id,job_id) "
                "VALUES (%s,%s,%s,%s,%s,NOW(),%s,%s) RETURNING id",
                (uid, job, grade, plate, vol, source_message_id, job_id)
            )
            trip_id = cur.fetchone()["id"]
            note = f"Automatic deduction from Concrete Logistics trip #{trip_id}"
            for mat, stock_key, _label, _unit in STOCK_MATERIALS:
                new_stock = balances[mat] - need[mat]
                cur.execute(
                    f"UPDATE {CEMENT_SCHEMA}.stock_settings "
                    "SET value=%s, updated_at=(NOW() AT TIME ZONE 'UTC') WHERE key=%s",
                    (str(new_stock), stock_key)
                )
                if mat == "cement":
                    cur.execute(
                        f"INSERT INTO {CEMENT_SCHEMA}.consumption "
                        "(operator_id,quantity_kg,cubic_meters,kg_per_m3,project_name,"
                        "concrete_grade,stock_after,note,source_system,source_trip_id,"
                        "factor_version_id,timestamp) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,(NOW() AT TIME ZONE 'UTC'))",
                        (operator["id"], need[mat], vol, design[mat]["per_m3"],
                         project_label, grade.upper(), new_stock, note,
                         "concrete-bot", trip_id, design[mat]["id"])
                    )
                else:
                    cur.execute(
                        f"INSERT INTO {CEMENT_SCHEMA}.material_consumption "
                        "(operator_id,material,quantity,qty_per_m3,cubic_meters,project_name,"
                        "concrete_grade,stock_after,note,source_system,source_trip_id,"
                        "factor_version_id,timestamp) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,(NOW() AT TIME ZONE 'UTC'))",
                        (operator["id"], mat, need[mat], design[mat]["per_m3"], vol,
                         project_label, grade.upper(), new_stock, note,
                         "concrete-bot", trip_id, design[mat]["id"])
                    )
        conn.commit()
        cdel_prefix("trips_","summary_","breakdown_")
        return trip_id
    except Exception:
        conn.rollback()
        raise
    finally:
        get_pool().putconn(conn)

def _custom_dates(period):
    """Custom period key 'r_YYYYMMDD_YYYYMMDD' -> (start, end) dates, else None."""
    m = re.fullmatch(r"r_(\d{8})_(\d{8})", period or "")
    if not m: return None
    return (datetime.strptime(m.group(1), "%Y%m%d").date(),
            datetime.strptime(m.group(2), "%Y%m%d").date())

def custom_key(start, end):
    return f"r_{start:%Y%m%d}_{end:%Y%m%d}"

def period_dates(period):
    t = date.today()
    cd = _custom_dates(period)
    if cd: return cd
    if period == "daily":  return t, t
    if period == "weekly": return t - timedelta(days=t.weekday()), t
    return t.replace(day=1), t

def _range(period):
    t = date.today()
    cd = _custom_dates(period)
    if cd: return "logged_at::date BETWEEN %s AND %s", cd
    if period == "daily":  return "logged_at::date=%s", (t,)
    if period == "weekly":
        m = t - timedelta(days=t.weekday())
        return "logged_at::date>=%s", (m,)
    return "logged_at::date>=%s", (t.replace(day=1),)

def fetch_trips(period):
    k = f"trips_{period}_{date.today()}"
    if cget(k): return cget(k)
    wh, p = _range(period)
    rows = db(f"SELECT t.*, j.created_at AS job_created FROM trips t "
              f"LEFT JOIN jobs j ON j.id = t.job_id WHERE {wh} ORDER BY t.logged_at DESC", p, many=True) or []
    cset(k, rows); return rows

def delete_trips(period):
    if CEMENT_INTEGRATION_ENABLED:
        raise RuntimeError("Trip deletion is disabled in integrated mode. Trips and their cement deductions must remain linked for stock reconciliation.")
    if period == "all": n = db("DELETE FROM trips", rc=True)
    else:
        wh, p = _range(period)
        n = db(f"DELETE FROM trips WHERE {wh}", p, rc=True)
    cdel_prefix("trips_","summary_","breakdown_")
    return n or 0

def job_summary(jid):
    k = f"summary_{jid}"
    if cget(k): return cget(k)
    row = db("SELECT COUNT(*) AS trips, COALESCE(SUM(volume),0) AS vol, "
             "MIN(logged_at) AS first_trip, MAX(logged_at) AS last_trip FROM trips WHERE job_id=%s",
             (jid,), one=True) or {"trips":0,"vol":0}
    cset(k, row); return row

def grade_breakdown(jid):
    k = f"breakdown_{jid}"
    if cget(k) is not None: return cget(k)
    rows = db("""SELECT concrete_grade, COALESCE(SUM(volume),0) AS vol, COUNT(*) AS trips
                 FROM trips WHERE job_id=%s AND concrete_grade!=''
                 GROUP BY concrete_grade ORDER BY vol DESC""",
              (jid,), many=True) or []
    cset(k, rows); return rows



def get_all_users():
    return db("SELECT * FROM users ORDER BY joined_at DESC", many=True) or []

def set_user_role(uid, role):
    db("UPDATE users SET role=%s WHERE user_id=%s", (role, uid))
    cdel(f"role_{uid}")

# ─────────────────────────────────────────────
# REPORTS
# ─────────────────────────────────────────────
def plabel(p):
    a, b = period_dates(p)
    if _custom_dates(p):
        return f"Report — {fmt_day(a)}" if a == b else f"Report — {fmt_day(a)} to {fmt_day(b)}"
    if p=="daily":  return f"Daily Report — {fmt_day(a)}"
    if p=="weekly": return f"Weekly Report — {fmt_day(a)} to {fmt_day(b)}"
    return f"Monthly Report — {fmt_day(a)} to {fmt_day(b)}"

def excel_report(period):
    trips = fetch_trips(period)
    wb = openpyxl.Workbook()
    ws = wb.active; ws.title="Trips"
    hf=Font(bold=True,color="FFFFFF"); hfill=PatternFill("solid",fgColor="1F4E79")
    for c,h in enumerate(["#","Date","Time","Job ID","Job","Job Start Date","Grade","Truck","m³"],1):
        cell=ws.cell(1,c,h); cell.font=hf; cell.fill=hfill
        cell.alignment=Alignment(horizontal="center")
    for i,t in enumerate(trips,2):
        la=t.get("logged_at")
        ws.cell(i,1,i-1); ws.cell(i,2,fmt_day(la)); ws.cell(i,3,la.strftime("%H:%M") if la else "")
        ws.cell(i,4,t.get("job_id") or ""); ws.cell(i,5,t["job_name"]); ws.cell(i,6,fmt_day(t.get("job_created")))
        ws.cell(i,7,t.get("concrete_grade") or "N/A")
        ws.cell(i,8,t["truck_plate"]); ws.cell(i,9,float(t["volume"]))
    for col in ws.columns: ws.column_dimensions[col[0].column_letter].width=20
    a, b = period_dates(period)
    ws.insert_rows(1, 2)
    ws.cell(1,1,f"{plabel(period)}").font=Font(bold=True, size=13)
    def _sh(title,hdrs,data):
        s=wb.create_sheet(title); s.append([plabel(period)]); s.append(hdrs)
        s.cell(1,1).font=Font(bold=True)
        for c in s[2]: c.font=Font(bold=True)
        for row in data: s.append(row)
    jt:dict={}
    for t in trips:
        j=trip_job_label(t)
        if j not in jt: jt[j]=[0.0,0]
        jt[j][0]+=float(t["volume"]); jt[j][1]+=1
    _sh("Jobs",["Job","m³","Trips"],[[n,round(v,2),tr] for n,(v,tr) in sorted(jt.items(),key=lambda x:-x[1][0])])
    gt:dict={}
    for t in trips:
        g=t.get("concrete_grade") or "N/A"
        if g not in gt: gt[g]=[0.0,0]
        gt[g][0]+=float(t["volume"]); gt[g][1]+=1
    dt:dict={}
    for t in sorted(trips, key=lambda x: x["logged_at"]):
        d=fmt_day(t["logged_at"])
        if d not in dt: dt[d]=[0.0,0]
        dt[d][0]+=float(t["volume"]); dt[d][1]+=1
    _sh("By Date",["Date","m³","Trips"],[[d,round(v,2),tr] for d,(v,tr) in dt.items()])
    _sh("Grades",["Grade","m³","Trips"],[[g,round(v,2),tr] for g,(v,tr) in sorted(gt.items(),key=lambda x:-x[1][0])])
    tt2:dict={}
    for t in trips:
        p=t["truck_plate"]
        if p not in tt2: tt2[p]=[0.0,0]
        tt2[p][0]+=float(t["volume"]); tt2[p][1]+=1
    _sh("Trucks",["Rank","Truck","m³","Trips"],
        [[i,pl,round(v,2),tr] for i,(pl,(v,tr)) in enumerate(sorted(tt2.items(),key=lambda x:-x[1][0]),1)])
    buf=io.BytesIO(); wb.save(buf); buf.seek(0); return buf


# ─────────────────────────────────────────────
# UI HELPERS (CoBuilt style guide — see ui_style.py)
# ─────────────────────────────────────────────
ROLE_NAMES = {"admin": "Admin", "operator": "Operator", "management": "Management", "storekeeper": "Storekeeper"}

async def ack(update, text=None, alert=False):
    """Always answer a button press so it stops loading."""
    q = update.callback_query
    if q:
        try:
            await q.answer(text, show_alert=alert)
        except Exception:
            pass

async def show(update, text, rows=None):
    """Edit the current message for button presses; send a new one for typed input."""
    markup = keyboard(rows) if isinstance(rows, list) else rows
    q = update.callback_query
    if q and q.message:
        try:
            await q.edit_message_text(text, parse_mode=PARSE, reply_markup=markup,
                                      disable_web_page_preview=True)
            return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return
            log.warning(f"edit failed, sending new message: {e}")
        await q.message.reply_text(text, parse_mode=PARSE, reply_markup=markup,
                                   disable_web_page_preview=True)
        return
    await update.effective_message.reply_text(text, parse_mode=PARSE, reply_markup=markup,
                                              disable_web_page_preview=True)

async def typing(update, context, action=ChatAction.TYPING):
    try:
        await context.bot.send_chat_action(update.effective_chat.id, action)
    except Exception:
        pass

def short_job(j_or_t, width=13):
    jid = j_or_t.get("job_id") if "job_id" in j_or_t else j_or_t.get("id")
    name = j_or_t.get("job_name") if "job_name" in j_or_t else j_or_t.get("name")
    return cut(f"#{jid} {name}" if jid else name, width)

def job_button(j, prefix):
    return btn(f"📍 #{j['id']} {cut(j['name'], 16)}", f"{prefix}_{j['id']}")

def job_head(j):
    """Two short lines naming a job: name, then ID + start date."""
    return (f"📍 <b>{safe(cut(j['name'], 26))}</b>\n"
            f"<code>#{j['id']}</code> · started {fmt_day(j.get('created_at'))}")

def job_level(summary):
    last = summary.get("last_trip")
    if not last:
        return "red"
    idle = (datetime.now(last.tzinfo) - last).days if last.tzinfo else (datetime.now() - last).days
    if idle >= JOB_RED_IDLE_DAYS:
        return "red"
    if idle >= JOB_YELLOW_IDLE_DAYS:
        return "yellow"
    return "green"


# ─────────────────────────────────────────────
# KEYBOARDS
# ─────────────────────────────────────────────
def home_rows():
    return [[btn("🏠 Home", "back_main")]]

def kb_back():
    return keyboard(nav_buttons())

def kb_main(uid):
    role=get_role(uid)
    admin=role == "admin"; rows=[]
    if role in ("admin", "operator"):
        rows.append([btn("🚛 Log Trip","log_trip"), btn("🏗️ Job Status","job_status")])
    else:
        rows.append([btn("🏗️ Job Status","job_status")])
    rows.append([btn("📊 Reports","menu_reports"), btn("📊 Excel Export","menu_export")])
    if admin:
        rows.append([btn("📍 Add Job","add_job"), btn("🚛 Trucks","manage_trucks")])
        rows.append([btn("✅ Complete Job","complete_job"), btn("❌ Cancel Job","cancel_job")])
        if not CEMENT_INTEGRATION_ENABLED:
            rows.append([btn("❌ Delete Trips","delete_reports_menu")])
    return keyboard(rows)

def main_menu_text(user, role, note=None):
    body = (f"Signed in as <b>{safe(cut(user.first_name, 18))}</b>\n"
            f"<i>Role: {ROLE_NAMES.get(role, safe(role).title())}</i>")
    if note:
        body = f"{note}\n\n{body}"
    return screen(title("🏗️", "Concrete Logistics"), "CoBuilt trips, jobs & reports", body)

def trip_nav(back_to):
    """Trip steps: ⬅️ Back goes one step back, 🏠 Home leaves the trip."""
    return [btn("⬅️ Back", f"tb_{back_to}"), btn("🏠 Home", "tc_cancel")]

def kb_grades():
    grades = get_grades()
    rows = [[btn(f"🏗️ {g}", f"grade_{g}") for g in grades[i:i+3]] for i in range(0, len(grades), 3)]
    rows.append(trip_nav("job"))
    return keyboard(rows)

def kb_volumes():
    vols=["3","4","5","6","7","8","9","10","12"]
    rows=[[btn(f"{v} m³",f"vol_{v}") for v in vols[i:i+3]] for i in range(0,len(vols),3)]
    rows.append(trip_nav("plate"))
    return keyboard(rows)

def kb_confirm():
    return keyboard([[btn("✅ Correct","plate_yes"), btn("🚛 Change","plate_no")],
                     trip_nav("plate")])

def kb_save_trip():
    return keyboard([[btn("✅ Save Trip","tc_save")], trip_nav("volume")])

def kb_trip_done():
    return keyboard(nav_buttons(btn("🚛 New Trip","log_trip"), btn("📊 Reports","menu_reports")))


# ─────────────────────────────────────────────
# SHARED AUTHORIZATION GATE
# ─────────────────────────────────────────────
ADMIN_CALLBACK_PREFIXES = (
    "add_job", "add_truck", "manage_trucks", "clear_trucks",
    "complete_job", "cancel_job", "do_complete_", "do_cancel_", "cfm_complete_", "cfm_cancel_", "jobadd_", "truckadd_",
    "delete_reports_menu", "delask_", "deldo_",
)
TRIP_CALLBACK_PREFIXES = ("log_trip", "tj_", "grade_", "tp_", "plate_", "vol_", "tb_", "tc_")

async def authorization_gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    _UPDATE_ROLE["uid"] = None          # fresh database read for every update
    if user is None:
        raise ApplicationHandlerStop
    role = get_role(user.id)
    _UPDATE_ROLE.update(uid=user.id, role=role)
    msg = update.effective_message
    log.info(f"Update from {user.id} role={role}: "
                f"{(update.callback_query.data if update.callback_query else (msg.text if msg and msg.text else ''))[:40]!r}")
    if role is None:
        if update.callback_query:
            await ack(update, "No access. Ask a Stock bot admin to add you.", alert=True)
        elif update.effective_message:
            await update.effective_message.reply_text(
                error("No access", "Ask a Stock bot admin to add you."), parse_mode=PARSE)
        raise ApplicationHandlerStop
    query = update.callback_query
    if role == "storekeeper":
        if query:
            await ack(update, "Storekeepers use the Stock bot, not this one.", alert=True)
        elif update.effective_message:
            await update.effective_message.reply_text(
                error("Not for storekeepers", "Please use the Stock bot."), parse_mode=PARSE)
        raise ApplicationHandlerStop
    if query and query.data and query.data.startswith(ADMIN_CALLBACK_PREFIXES) and role != "admin":
        await ack(update, "Admins only.", alert=True)
        raise ApplicationHandlerStop
    if query and query.data and query.data.startswith(TRIP_CALLBACK_PREFIXES) and role not in ("admin", "operator"):
        await ack(update, "Only Admins and Operators log trips.", alert=True)
        raise ApplicationHandlerStop


# ─────────────────────────────────────────────
# HANDLERS — /start & navigation
# ─────────────────────────────────────────────
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u=update.effective_user
    role=get_role(u.id)
    if not role:
        await update.message.reply_text(error("No access", "Ask a Stock bot admin to add you."), parse_mode=PARSE)
        return
    await update.message.reply_text(main_menu_text(u, role), parse_mode=PARSE, reply_markup=kb_main(u.id))

async def cmd_cancel_global(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    u=update.effective_user; role=get_role(u.id)
    await update.message.reply_text(
        main_menu_text(u, role, "❌ <b>Cancelled</b>\n<i>Nothing was saved.</i>"),
        parse_mode=PARSE, reply_markup=kb_main(u.id))

async def cb_back_main(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await ack(update)
    q=update.callback_query; uid=q.from_user.id; role=get_role(uid)
    if not role:
        await show(update, error("No access", "Ask a Stock bot admin to add you.")); return
    await show(update, main_menu_text(q.from_user, role), kb_main(uid))

async def cb_noop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await ack(update)


# ─────────────────────────────────────────────
# JOB STATUS
# ─────────────────────────────────────────────
async def cb_job_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await ack(update)
    q=update.callback_query
    if not get_role(q.from_user.id):
        await show(update, error("No access", "Ask a Stock bot admin to add you.")); return
    await typing(update, context)
    jobs=get_jobs(status="active")
    nav=nav_buttons(btn("🔄 Refresh","job_status"))
    if not jobs:
        await show(update, screen(title("🏗️","Active Jobs"), "No active jobs"), nav)
        return
    blocks=[]
    for j in jobs:
        s=job_summary(j["id"]); bd=grade_breakdown(j["id"])
        dot=status_dot(job_level(s))
        rows=[row(dot.strip() or None, f"{'Volume':<9}{m3(s['vol']):>15}"),
              row(None, f"{'Trips':<9}{s['trips']:>15}")]
        for r in bd:
            rows.append(row(None, f"{cut(r['concrete_grade'],9):<9}{m3(r['vol']):>15}"))
        blocks.append(job_head(j) + "\n" + table(rows))
    await show(update, screen(title("🏗️","Active Jobs"), f"{len(jobs)} site(s) in progress",
                              "\n\n".join(blocks)), nav)


# ─────────────────────────────────────────────
# MANAGE TRUCKS
# ─────────────────────────────────────────────
async def _trucks_screen(update, note=None):
    trucks=get_trucks()
    if trucks:
        body=table(row("🚛", t["plate"]) for t in trucks)
        sub=f"{len(trucks)} registered"
    else:
        body=""; sub="No trucks yet"
    if note: body=f"{note}\n\n{body}"
    extra=[btn("🚛 Add Truck","add_truck")]
    if trucks: extra.append(btn("❌ Clear All","clear_trucks"))
    await show(update, screen(title("🚛","Trucks"), sub, body), nav_buttons(*extra))

async def cb_manage_trucks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await ack(update)
    if not is_admin(update.callback_query.from_user.id):
        await show(update, error("Admins only", "Ask an admin to do this."), nav_buttons()); return
    await _trucks_screen(update)

async def cb_clear_trucks_ask(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await ack(update)
    if not is_admin(update.callback_query.from_user.id): return
    trucks=get_trucks()
    if not trucks:
        await _trucks_screen(update); return
    await show(update, screen(title("⚠️","Clear All Trucks?"), f"{len(trucks)} trucks will be removed",
                              table(row("🚛", t["plate"]) for t in trucks)),
               [[btn("✅ Confirm","clear_trucks_yes"), btn("❌ Cancel","manage_trucks")]]
               + nav_buttons(back="manage_trucks"))

async def cb_clear_trucks_do(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await ack(update)
    if not is_admin(update.callback_query.from_user.id): return
    n=len(get_trucks())
    clear_trucks()
    await _trucks_screen(update, success(f"{n} trucks removed."))

def _kb_add_confirm(prefix, back):
    return keyboard([[btn("✅ Confirm", f"{prefix}_yes"), btn("❌ Cancel", f"{prefix}_no")],
                     [btn("⬅️ Back", f"{prefix}_edit"), btn("🏠 Home", f"{prefix}_home")]])

def _kb_add_prompt(prefix):
    return keyboard([[btn("⬅️ Back", f"{prefix}_no"), btn("🏠 Home", f"{prefix}_home")]])

async def conv_truck_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await ack(update)
    if not is_admin(update.callback_query.from_user.id):
        await show(update, error("Admins only", "Ask an admin to do this."), nav_buttons())
        return ConversationHandler.END
    await show(update, screen(title("🚛","Add Truck"), "Type the plate number below"), _kb_add_prompt("truckadd"))
    return ASK_NEW_TRUCK

async def conv_truck_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not is_admin(update.effective_user.id):
        await update.message.reply_text(error("Admin access removed", "This step was cancelled."), parse_mode=PARSE)
        return ConversationHandler.END
    plate=update.message.text.strip().upper()
    context.user_data["new_truck"]=plate
    await show(update, screen(title("🚛","Add This Truck?"), "Check the plate, then confirm",
                              f"Plate: <code>{safe(cut(plate, 22))}</code>"),
               _kb_add_confirm("truckadd", "edit"))
    return CONFIRM_NEW_TRUCK

async def conv_truck_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await ack(update)
    q=update.callback_query
    choice=q.data.replace("truckadd_","")
    if choice=="edit":
        await show(update, screen(title("🚛","Add Truck"), "Type the plate number below"), _kb_add_prompt("truckadd"))
        return ASK_NEW_TRUCK
    plate=context.user_data.pop("new_truck",None)
    if choice=="home":
        await cb_back_main(update, context); return ConversationHandler.END
    if choice!="yes" or not plate:
        await _trucks_screen(update, "❌ <b>Not added</b>\n<i>No truck was saved.</i>")
        return ConversationHandler.END
    if not is_admin(q.from_user.id):
        await show(update, error("Admin access removed", "This step was cancelled."), nav_buttons())
        return ConversationHandler.END
    ok=add_truck(plate)
    note=(success(f"Truck <code>{safe(plate)}</code> added.") if ok else
          f"⚠️ <b>Already registered</b>\n<i>Truck {safe(plate)} is in the list.</i>")
    await _trucks_screen(update, note)
    return ConversationHandler.END


# ─────────────────────────────────────────────
# ADD JOB
# ─────────────────────────────────────────────
async def conv_job_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await ack(update)
    if not is_admin(update.callback_query.from_user.id):
        await show(update, error("Admins only", "Ask an admin to do this."), nav_buttons())
        return ConversationHandler.END
    await show(update, screen(title("📍","Add Job"), "Type the site name below"), _kb_add_prompt("jobadd"))
    return ASK_NEW_JOB_NAME

async def conv_job_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not is_admin(update.effective_user.id):
        await update.message.reply_text(error("Admin access removed", "This step was cancelled."), parse_mode=PARSE)
        return ConversationHandler.END
    name=update.message.text.strip()
    if not name:
        await show(update, screen(title("📍","Add Job"), "Type the site name below"), _kb_add_prompt("jobadd"))
        return ASK_NEW_JOB_NAME
    context.user_data["new_job_name"]=name
    body=table([row("📍", cut(name, 26)), row("🕐", f"Starts {fmt_day(date.today())}")])
    await show(update, screen(title("📍","Add This Job?"), "Check, then confirm", body),
               _kb_add_confirm("jobadd", "edit"))
    return CONFIRM_NEW_JOB

async def conv_job_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await ack(update)
    q=update.callback_query
    choice=q.data.replace("jobadd_","")
    if choice=="edit":
        await show(update, screen(title("📍","Add Job"), "Type the site name below"), _kb_add_prompt("jobadd"))
        return ASK_NEW_JOB_NAME
    name=context.user_data.pop("new_job_name",None)
    if choice in ("home", "no") or not name:
        await cb_back_main(update, context); return ConversationHandler.END
    if not is_admin(q.from_user.id):
        await show(update, error("Admin access removed", "This step was cancelled."), nav_buttons())
        return ConversationHandler.END
    j=add_job(name)
    await show(update, success(f"Job <code>#{j['id']}</code> {safe(cut(name, 20))} added.\n"
                               f"<i>Starts {fmt_day(j.get('created_at'))}</i>"),
               nav_buttons(btn("📍 Add Another","add_job"), btn("🚛 Log Trip","log_trip")))
    return ConversationHandler.END


# ─────────────────────────────────────────────
# COMPLETE / CANCEL JOB
# ─────────────────────────────────────────────
def _job_info(j):
    s=job_summary(j["id"])
    rows=[row("🏗️", f"{'Volume':<9}{m3(s['vol']):>15}"), row(None, f"{'Trips':<9}{s['trips']:>15}")]
    if s.get("last_trip"):
        rows.append(row(None, f"{'First':<9}{fmt_day(s['first_trip']):>15}"))
        rows.append(row(None, f"{'Last':<9}{fmt_day(s['last_trip']):>15}"))
    return job_head(j) + "\n" + table(rows)

async def _job_menu(update, action, note=None):
    await ack(update)
    if not is_admin(update.callback_query.from_user.id):
        await show(update, error("Admins only", "Ask an admin to do this."), nav_buttons()); return
    jobs=get_jobs(status="active")
    head = title("✅","Complete Job") if action=="complete" else title("❌","Cancel Job")
    if not jobs:
        await show(update, screen(head, "No active jobs", note or ""), nav_buttons()); return
    rows=[[job_button(j, "do_complete" if action=="complete" else "do_cancel")] for j in jobs]
    await show(update, screen(head, "Choose a job", note or ""), rows + nav_buttons())

async def _job_ask(update, action):
    await ack(update)
    q=update.callback_query
    if not is_admin(q.from_user.id):
        await show(update, error("Admins only", "Ask an admin to do this."), nav_buttons()); return
    jid=int(q.data.rsplit("_",1)[1])
    j=get_job(jid)
    menu="complete_job" if action=="complete" else "cancel_job"
    if not j or j.get("status")!="active":
        await show(update, error("Job not active", "Pick another job."), nav_buttons(back=menu)); return
    if action=="complete":
        head=title("✅","Complete Job?")
    else:
        head=title("⚠️","Cancel Job?")
    await show(update, screen(head, "Check, then confirm", _job_info(j)),
               [[btn("✅ Confirm", f"cfm_{action}_{jid}"), btn("❌ Cancel", menu)]]
               + nav_buttons(back=menu))

async def _job_do(update, action):
    await ack(update)
    q=update.callback_query
    if not is_admin(q.from_user.id):
        await show(update, error("Admins only", "Ask an admin to do this."), nav_buttons()); return
    jid=int(q.data.rsplit("_",1)[1])
    j=get_job(jid)
    menu="complete_job" if action=="complete" else "cancel_job"
    if not j or j.get("status")!="active":
        await show(update, error("Job not active", "It was already closed."), nav_buttons(back=menu)); return
    set_job_status(jid,"completed" if action=="complete" else "cancelled")
    cdel_prefix("summary_","breakdown_")
    word="completed" if action=="complete" else "cancelled"
    await show(update, success(f"<code>#{jid}</code> {safe(cut(j['name'], 18))} {word}.\n"
                               f"<i>{fmt_day(date.today())}</i>"),
               nav_buttons(btn("🏗️ Job Status","job_status")))

async def cb_complete_menu(update: Update, context: ContextTypes.DEFAULT_TYPE): await _job_menu(update, "complete")
async def cb_cancel_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):   await _job_menu(update, "cancel")
async def cb_do_complete(update: Update, context: ContextTypes.DEFAULT_TYPE):   await _job_ask(update, "complete")
async def cb_do_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):     await _job_ask(update, "cancel")
async def cb_cfm_complete(update: Update, context: ContextTypes.DEFAULT_TYPE):  await _job_do(update, "complete")
async def cb_cfm_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):    await _job_do(update, "cancel")


# ─────────────────────────────────────────────
# DELETE REPORTS (only when stock integration is off)
# ─────────────────────────────────────────────
_PL={"daily":"Today","weekly":"This week","monthly":"This month","all":"All trips ever"}
_DEL_OFF = error("Deleting is turned off", "Trips are linked to stock.")

async def cb_del_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await ack(update)
    if not is_admin(update.callback_query.from_user.id):
        await show(update, error("Admins only", "Ask an admin to do this."), nav_buttons()); return
    if CEMENT_INTEGRATION_ENABLED:
        await show(update, _DEL_OFF, nav_buttons()); return
    await show(update, screen(title("❌","Delete Trips"), "Choose what to delete",
                              "⚠️ <b>This is permanent.</b>"),
               [[btn("❌ Today","delask_daily"), btn("❌ This Week","delask_weekly")],
                [btn("❌ This Month","delask_monthly"), btn("⚠️ All Trips","delask_all")]] + nav_buttons())

async def cb_del_ask(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await ack(update)
    period=update.callback_query.data.replace("delask_","")
    if CEMENT_INTEGRATION_ENABLED:
        await show(update, _DEL_OFF, nav_buttons()); return
    await show(update, screen(title("⚠️","Delete Trips?"), _PL[period], "<b>This cannot be undone.</b>"),
               [[btn("✅ Confirm",f"deldo_{period}"), btn("❌ Cancel","delete_reports_menu")]]
               + nav_buttons(back="delete_reports_menu"))

async def cb_del_do(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await ack(update)
    period=update.callback_query.data.replace("deldo_","")
    if CEMENT_INTEGRATION_ENABLED:
        await show(update, _DEL_OFF, nav_buttons()); return
    n=delete_trips(period)
    await show(update, success(f"{n} trip records deleted."), nav_buttons(back="delete_reports_menu"))


# ─────────────────────────────────────────────
# REPORTS / EXPORT
# ─────────────────────────────────────────────
_PERIOD_BTNS = [("daily","📊 Today"),("weekly","📊 This Week"),("monthly","📊 This Month")]

async def cb_menu_reports(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await ack(update)
    b=[btn(lbl, f"rep_{p}") for p,lbl in _PERIOD_BTNS] + [btn("📊 Custom Dates","rep_custom")]
    await show(update, screen(title("📊","Reports"), "Choose a period"),
               [b[:2], b[2:]] + nav_buttons())

async def cb_menu_export(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await ack(update)
    b=[btn(lbl, f"exp_{p}") for p,lbl in _PERIOD_BTNS] + [btn("📊 Custom Dates","exp_custom")]
    await show(update, screen(title("📊","Excel Export"), "Choose a period"),
               [b[:2], b[2:]] + nav_buttons())

async def cb_text_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await ack(update)
    period=update.callback_query.data.replace("rep_","")
    await typing(update, context)
    extra=[btn("🔄 Refresh", f"rep_{period}"), btn("📊 Excel", f"exp_{period}")]
    back="rep_custom" if _custom_dates(period) else "menu_reports"
    await show(update, report_html(period), [extra] + nav_buttons(back=back))

async def cb_excel_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _send_excel(update, context, update.callback_query.data.replace("exp_",""))

async def _send_excel(update, context, period):
    await ack(update, "Preparing the file…")
    q=update.callback_query
    await typing(update, context, ChatAction.UPLOAD_DOCUMENT)
    a,b=period_dates(period)
    sub=fmt_day(a) if a==b else f"{fmt_day(a)} – {fmt_day(b)}"
    name={"daily":"Daily","weekly":"Weekly","monthly":"Monthly"}.get(period, "Custom")
    fname=f"trips_{period[2:]}.xlsx" if _custom_dates(period) else f"trips_{period}_{date.today()}.xlsx"
    try:
        buf=excel_report(period)
        await context.bot.send_document(
            chat_id=q.message.chat_id,
            document=InputFile(buf,filename=fname),
            caption=screen(title("📊", f"{name} Export"), sub), parse_mode=PARSE)
    except Exception:
        log.exception("Excel export failed")
        await q.message.reply_text(error("Export failed", "Please try again in a minute."),
                                   parse_mode=PARSE, reply_markup=kb_back())


# ─────────────────────────────────────────────
# CUSTOM REPORT PERIOD (quick ranges + calendar)
# ─────────────────────────────────────────────
def _quick_ranges():
    t = date.today()
    first_this = t.replace(day=1)
    last_prev = first_this - timedelta(days=1)
    first_prev = last_prev.replace(day=1)
    return [
        ("Yesterday",  t - timedelta(days=1), t - timedelta(days=1)),
        ("Last 7 Days",  t - timedelta(days=6), t),
        ("Last 30 Days", t - timedelta(days=29), t),
        (f"{first_prev.strftime('%b')} {first_prev.year}", first_prev, last_prev),
        (f"Year {t.year}", date(t.year, 1, 1), t),
    ]

def _parse_date(text):
    """Accepts 01/11/2026, 1-11-2026, 2026-11-01, 01.11.2026, 1/11 (this year) or 'today'."""
    t = (text or "").strip().lower()
    if t in ("today", "now"): return date.today()
    t = t.replace(".", "/").replace("-", "/").replace(" ", "")
    for fmt in ("%d/%m/%Y", "%Y/%m/%d", "%d/%m/%y"):
        try: return datetime.strptime(t, fmt).date()
        except ValueError: pass
    try:
        return datetime.strptime(t, "%d/%m").date().replace(year=date.today().year)
    except ValueError:
        return None

async def cb_custom_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await ack(update)
    mode=update.callback_query.data.split("_",1)[0]          # rep (view) or exp (Excel)
    back="menu_reports" if mode=="rep" else "menu_export"
    b=[btn(f"📊 {lbl}", f"{mode}_{custom_key(a,z)}") for lbl,a,z in _quick_ranges()]
    b.append(btn("📊 Pick Dates", f"{mode}_dates"))
    head=title("📊","Custom Report") if mode=="rep" else title("📊","Custom Export")
    await show(update, screen(head, "Choose the dates"), [b[i:i+2] for i in range(0,len(b),2)] + nav_buttons(back=back))

_MONTHS=["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"]

def _picker_screen(ud, note=None):
    rows=[row(None, f"{'Start':<8}{(fmt_day(ud.get('dt_from')) or 'not set'):>16}"),
          row(None, f"{'End':<8}{(fmt_day(ud.get('dt_to')) or 'not set'):>16}")]
    head=title("📊","Custom Report") if ud.get("dt_mode","rep")=="rep" else title("📊","Custom Export")
    text=screen(head, "Tap a date, or type one", table(rows))
    return f"{note}\n{text}" if note else text

def _picker_kb(ud):
    go=btn("✅ Show Report","dt_go") if ud.get("dt_mode","rep")=="rep" else btn("✅ Export Excel","dt_go")
    return keyboard([[btn("📊 Start Date","dt_set_s"), btn("📊 End Date","dt_set_e")],
                     [go],
                     [btn("⬅️ Back", f"dt_back_{ud.get('dt_mode','rep')}"), btn("🏠 Home","dt_home")]])

def _shift_month(y,m,delta):
    i=y*12+(m-1)+delta
    return i//12, i%12+1

def _calendar_kb(which, y, m, ud):
    """which: 's' (start) or 'e' (end). Future days, and end days before the start, can't be picked."""
    import calendar
    today=date.today(); lo=ud.get("dt_from") if which=="e" else None
    py,pm=_shift_month(y,m,-1); ny,nm=_shift_month(y,m,1)
    nav=[btn("‹", f"dt_nav_{which}_{py}{pm:02d}"), btn(f"{_MONTHS[m-1]} {y}", "dt_noop")]
    if (ny,nm)<=(today.year,today.month):
        nav.append(btn("›", f"dt_nav_{which}_{ny}{nm:02d}"))
    rows=[nav, [btn(d,"dt_noop") for d in ("Mo","Tu","We","Th","Fr","Sa","Su")]]
    chosen=ud.get("dt_from") if which=="s" else ud.get("dt_to")
    for week in calendar.Calendar(firstweekday=0).monthdayscalendar(y,m):
        r=[]
        for day in week:
            if day==0: r.append(btn(" ","dt_noop")); continue
            d=date(y,m,day)
            if d>today or (lo and d<lo): r.append(btn("·","dt_noop"))
            else: r.append(btn(f"[{day}]" if d==chosen else str(day), f"dt_day_{which}_{d:%Y%m%d}"))
        rows.append(r)
    rows.append([btn("📊 Today", f"dt_day_{which}_{today:%Y%m%d}")])
    rows.append([btn("⬅️ Back","dt_back"), btn("🏠 Home","dt_home")])
    return keyboard(rows)

def _calendar_screen(which, ud):
    if which=="s":
        return screen(title("📊","Start Date"), "First day of the report")
    return screen(title("📊","End Date"), f"From {fmt_day(ud.get('dt_from'))}" if ud.get("dt_from") else "Last day of the report")

def _apply_date(ud, which, d):
    """Sets start or end. Returns a short problem text, or None."""
    if d>date.today(): return "That date is in the future."
    if which=="s":
        ud["dt_from"]=d
        if ud.get("dt_to") and ud["dt_to"]<d:
            ud.pop("dt_to",None); return "End date cleared. Pick it again."
    else:
        if ud.get("dt_from") and d<ud["dt_from"]:
            return f"End must be on/after {fmt_day(ud['dt_from'])}."
        ud["dt_to"]=d
    return None

async def conv_dates_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await ack(update)
    ud=context.user_data
    ud["dt_mode"]=update.callback_query.data.split("_",1)[0]
    ud.pop("dt_from",None); ud["dt_to"]=date.today(); ud.pop("dt_pick",None)
    await show(update, _picker_screen(ud), _picker_kb(ud))
    return ASK_DATE_FROM

async def conv_dates_open(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await ack(update)
    ud=context.user_data; which=update.callback_query.data[-1]
    ud["dt_pick"]=which
    cur=(ud.get("dt_from") if which=="s" else ud.get("dt_to")) or ud.get("dt_from") or date.today()
    await show(update, _calendar_screen(which, ud), _calendar_kb(which, cur.year, cur.month, ud))
    return ASK_DATE_FROM

async def conv_dates_nav(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await ack(update)
    _,_,which,ym=update.callback_query.data.split("_")
    y,m=int(ym[:4]),int(ym[4:])
    today=date.today()
    if (y,m)>(today.year,today.month): y,m=today.year,today.month
    await show(update, _calendar_screen(which, context.user_data), _calendar_kb(which, y, m, context.user_data))
    return ASK_DATE_FROM

async def conv_dates_day(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    _,_,which,ds=update.callback_query.data.split("_")
    ud=context.user_data
    warn=_apply_date(ud, which, datetime.strptime(ds,"%Y%m%d").date())
    await ack(update, warn, alert=bool(warn))
    ud.pop("dt_pick",None)
    await show(update, _picker_screen(ud), _picker_kb(ud))
    return ASK_DATE_FROM

async def conv_dates_back(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await ack(update)
    ud=context.user_data; ud.pop("dt_pick",None)
    await show(update, _picker_screen(ud), _picker_kb(ud))
    return ASK_DATE_FROM

async def conv_dates_noop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await ack(update)
    return ASK_DATE_FROM

async def conv_dates_typed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    ud=context.user_data
    d=_parse_date(update.message.text)
    if not d:
        await show(update, _picker_screen(ud, error("Date not understood", "Type it like 01/11/2026.")), _picker_kb(ud))
        return ASK_DATE_FROM
    which=ud.pop("dt_pick",None) or ("s" if not ud.get("dt_from") else "e")
    warn=_apply_date(ud, which, d)
    await show(update, _picker_screen(ud, error("Check the date", warn) if warn else None), _picker_kb(ud))
    return ASK_DATE_FROM

def _clear_dates(ud):
    for k in ("dt_from","dt_to","dt_mode","dt_pick"): ud.pop(k,None)

async def conv_dates_go(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q=update.callback_query; ud=context.user_data
    start,end=ud.get("dt_from"),ud.get("dt_to")
    if not start or not end:
        await ack(update, "Pick the " + ("start" if not start else "end") + " date first.", alert=True)
        return ASK_DATE_FROM
    mode=ud.get("dt_mode","rep")
    _clear_dates(ud)
    period=custom_key(start,end)
    if mode=="exp":
        await _send_excel(update, context, period)
    else:
        await ack(update)
        await typing(update, context)
        await show(update, report_html(period),
                   [[btn("📊 Other Dates","rep_dates"), btn("📊 Excel", f"exp_{period}")]] + nav_buttons(back="menu_reports"))
    return ConversationHandler.END

async def conv_dates_leave(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """⬅️ Back to the custom menu, or 🏠 Home."""
    _clear_dates(context.user_data)
    data=update.callback_query.data
    if data=="dt_home":
        await cb_back_main(update, context)
    else:
        mode=data.rsplit("_",1)[1]
        await ack(update)
        b=[btn(f"📊 {lbl}", f"{mode}_{custom_key(a,z)}") for lbl,a,z in _quick_ranges()]
        b.append(btn("📊 Pick Dates", f"{mode}_dates"))
        head=title("📊","Custom Report") if mode=="rep" else title("📊","Custom Export")
        await show(update, screen(head, "Choose the dates"),
                   [b[i:i+2] for i in range(0,len(b),2)] + nav_buttons(back="menu_reports" if mode=="rep" else "menu_export"))
    return ConversationHandler.END

# ─────────────────────────────────────────────
# LOG TRIP  Job→Grade→Truck→Confirm→Volume→Save
# ─────────────────────────────────────────────
def _trip_head(step, sub):
    return f"{title('🚛','Log Trip')}\n{subtitle(f'Step {step}/4 · {sub}')}\n{DIVIDER}"

def _trip_so_far(ud):
    rows=[]
    if "job" in ud:   rows.append(row("📍", cut(f"#{ud.get('job_id','')} {ud.get('job_name', ud['job'])}", 26)))
    if "grade" in ud: rows.append(row("🏗️", ud["grade"]))
    if "plate" in ud: rows.append(row("🚛", cut(ud["plate"], 26)))
    return table(rows) if rows else ""

async def _ask_job(update, context) -> int:
    jobs=get_jobs(status="active")
    if not jobs:
        await show(update, error("No active jobs", "Ask an admin to add one."), nav_buttons())
        return ConversationHandler.END
    rows=[[job_button(j, "tj")] for j in jobs]
    rows.append([btn("⬅️ Back","tc_cancel"), btn("🏠 Home","tc_cancel")])
    await show(update, _trip_head(1, "Choose site"), rows)
    return ASK_JOB

async def _ask_grade(update, context) -> int:
    await show(update, f"{_trip_head(2, 'Choose grade')}\n{_trip_so_far(context.user_data)}", kb_grades())
    return ASK_GRADE

async def _ask_truck(update, context) -> int:
    trucks=get_trucks()
    b=[btn(f"🚛 {cut(t['plate'], 14)}", f"tp_{t['plate']}") for t in trucks]
    rows=[b[i:i+2] for i in range(0, len(b), 2)]
    rows.append([btn("🚛 Other Plate","tp_manual")])
    rows.append(trip_nav("grade"))
    await show(update, f"{_trip_head(3, 'Choose truck')}\n{_trip_so_far(context.user_data)}", rows)
    return ASK_PLATE

async def _ask_plate_ok(update, context) -> int:
    await show(update, f"{_trip_head(3, 'Is this right?')}\n{_trip_so_far(context.user_data)}", kb_confirm())
    return CONFIRM_TRIP

async def _ask_volume(update, context) -> int:
    await show(update, f"{_trip_head(4, 'Tap or type m³')}\n{_trip_so_far(context.user_data)}", kb_volumes())
    return ASK_VOLUME

async def conv_trip_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await ack(update)
    if not get_role(update.callback_query.from_user.id):
        await show(update, error("No access", "Ask a Stock bot admin to add you.")); return ConversationHandler.END
    context.user_data.clear()
    return await _ask_job(update, context)

async def conv_trip_job(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await ack(update)
    jid=int(update.callback_query.data.replace("tj_",""))
    j=get_job(jid)
    if not j or j.get("status") != "active":
        await ack(update, "That job is no longer active.", alert=True)
        return await _ask_job(update, context)
    context.user_data["job"]=job_label(j); context.user_data["job_name"]=j["name"]; context.user_data["job_id"]=j["id"]
    return await _ask_grade(update, context)

async def conv_trip_grade(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await ack(update)
    context.user_data["grade"]=update.callback_query.data.replace("grade_","")
    return await _ask_truck(update, context)

async def conv_trip_plate_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await ack(update)
    plate=update.callback_query.data.replace("tp_","")
    if plate=="manual":
        await show(update, f"{_trip_head(3, 'Type the plate')}\n{_trip_so_far(context.user_data)}",
                   [trip_nav("plate")])
        return ASK_PLATE_MANUAL
    context.user_data["plate"]=plate
    return await _ask_plate_ok(update, context)

async def conv_trip_plate_manual(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if get_role(update.effective_user.id) not in ("admin", "operator"):
        await update.message.reply_text(error("Trip access removed", "This trip was cancelled."), parse_mode=PARSE)
        return ConversationHandler.END
    context.user_data["plate"]=update.message.text.strip().upper()
    return await _ask_plate_ok(update, context)

async def conv_trip_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await ack(update)
    if update.callback_query.data=="plate_no":
        return await _ask_truck(update, context)
    return await _ask_volume(update, context)

async def conv_trip_nav(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """⬅️ Back and 🏠 Home buttons anywhere in the trip flow."""
    await ack(update)
    target=update.callback_query.data
    needed={"tb_grade":["job"],"tb_plate":["job","grade"],"tb_volume":["job","grade","plate"]}
    if target=="tc_cancel" or any(k not in context.user_data for k in needed.get(target,[])):
        context.user_data.clear()
        u=update.callback_query.from_user
        await show(update, main_menu_text(u, get_role(u.id), "❌ <b>Trip cancelled</b>\n<i>Nothing was saved.</i>"),
                   kb_main(u.id))
        return ConversationHandler.END
    if target=="tb_job":    return await _ask_job(update, context)
    if target=="tb_grade":  return await _ask_grade(update, context)
    if target=="tb_plate":  return await _ask_truck(update, context)
    if target=="tb_volume": return await _ask_volume(update, context)
    return ConversationHandler.END

async def conv_trip_volume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    if q:
        await ack(update)
        raw = q.data.replace("vol_", "")
    else:
        raw = update.message.text.strip().replace(",", ".")
    if get_role(update.effective_user.id) not in ("admin", "operator"):
        await show(update, error("Trip access removed", "This trip was cancelled."))
        context.user_data.clear()
        return ConversationHandler.END
    if "job" not in context.user_data:
        await show(update, error("Trip was interrupted", "Tap 🚛 Log Trip to start again."), nav_buttons())
        return ConversationHandler.END
    try:
        vol=float(raw.lower().replace("m3","").replace("m³","").strip())
        if vol<=0: raise ValueError
    except ValueError:
        await show(update, error("Not a valid volume", "Type a number, e.g. 7.5") + "\n" + DIVIDER, kb_volumes())
        return ASK_VOLUME
    context.user_data["vol"]=vol
    ud=context.user_data
    body=table([row("📍", cut(f"#{ud.get('job_id','')} {ud.get('job_name', ud['job'])}", 26)),
                row("🏗️", f"{'Grade':<8}{cut(ud['grade'], 10):>10}"),
                row("🚛", f"{'Truck':<8}{cut(ud['plate'], 10):>10}"),
                row(None, f"{'Volume':<8}{m3(vol):>10}"),
                row("🕐", f"{'Date':<8}{fmt_day(date.today()):>10}")])
    await show(update, screen(title("🚛","Confirm Trip"), "Check, then save",
                              body), kb_save_trip())
    return CONFIRM_SAVE

_SHORT_RE = re.compile(r"([A-Za-z][A-Za-z #0-9]*): needs ([\d,\.]+) (kg|L), available (-?[\d,\.]+) (kg|L)")
_SHORT_NAMES = {"Cement":"Cement","Sand":"Sand","Aggregate #00":"Agg #00","Aggregate #01":"Agg #01",
                "Aggregate #02":"Agg #02","Admixture":"Admix L"}

def _save_error_html(exc):
    msg=str(exc)
    shorts=_SHORT_RE.findall(msg)
    if shorts:
        rows=[row(None, f"{'Item':<8}{'Need':>10}{'Have':>9}")]
        for name, need, _u1, have, _u2 in shorts:
            n=float(need.replace(",","")); h=float(have.replace(",",""))
            rows.append(row("🔴", f"{_SHORT_NAMES.get(name.strip(), cut(name,8)):<8}{n:>10,.0f}{h:>9,.0f}"))
        return (error("Trip not saved", "Not enough stock. Add stock, then save again.") + "\n" + table(rows))
    if "mix design" in msg.lower() or "cement factor" in msg.lower():
        return error("Trip not saved", "Mix design missing for this grade. Ask a Stock admin.")
    if "registered" in msg.lower():
        return error("Trip not saved", "Your Stock bot account is not active.")
    return error("Trip not saved", "Please try again. If it repeats, tell an admin.")

async def conv_trip_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await ack(update)
    q = update.callback_query
    ud = context.user_data
    if get_role(update.effective_user.id) not in ("admin", "operator"):
        await show(update, error("Trip access removed", "This trip was cancelled."))
        ud.clear(); return ConversationHandler.END
    if not all(k in ud for k in ("job", "grade", "plate", "vol")):
        await show(update, error("Trip was interrupted", "Tap 🚛 Log Trip to start again."), nav_buttons())
        return ConversationHandler.END
    job=ud["job"]; grade=ud["grade"]; plate=ud["plate"]; vol=ud["vol"]
    log.warning(f"Trip submit: user={update.effective_user.id} job={job} grade={grade} plate={plate} vol={vol}")
    await typing(update, context)
    try:
        # The confirm message ID makes a double tap save only one trip.
        trip_id = await asyncio.to_thread(
            save_trip, update.effective_user.id, ud.get("job_name", job), grade, plate, vol,
            q.message.message_id, ud.get("job_id"), job)
        log.warning(f"Trip saved: id={trip_id}")
    except ValueError as exc:
        # Expected business refusals (not enough stock, missing mix design): one line, no trace.
        log.warning(f"Trip not saved: {exc}")
        await show(update, _save_error_html(exc) + "\n" + DIVIDER, kb_save_trip())
        return CONFIRM_SAVE
    except Exception as exc:
        log.exception("Trip save / material deduction failed")
        await show(update, _save_error_html(exc) + "\n" + DIVIDER, kb_save_trip())
        return CONFIRM_SAVE
    ud.clear()
    body=table([row("🏗️", f"{'Grade':<8}{cut(grade,10):>10}"),
                row("🚛", f"{'Truck':<8}{cut(plate,10):>10}"),
                row(None, f"{'Volume':<8}{m3(vol):>10}")])
    await show(update, success(f"Trip <code>#{trip_id}</code> saved.\n"
                               f"📍 {safe(cut(job, 26))}") + "\n" + body,
               kb_trip_done())
    return ConversationHandler.END

async def conv_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    u=update.effective_user
    await update.message.reply_text(
        main_menu_text(u, get_role(u.id), "❌ <b>Cancelled</b>\n<i>Nothing was saved.</i>"),
        parse_mode=PARSE, reply_markup=kb_main(u.id))
    return ConversationHandler.END


# ─────────────────────────────────────────────
# REPORT TEXT
# ─────────────────────────────────────────────
def report_html(period):
    trips = fetch_trips(period)
    a, b = period_dates(period)
    name = {"daily":"Daily Report","weekly":"Weekly Report","monthly":"Monthly Report"}.get(period, "Custom Report")
    sub = fmt_day(a) if a == b else f"{fmt_day(a)} – {fmt_day(b)}"
    if not trips:
        return screen(title("📊", name), sub, "No trips recorded.")
    def group(key):
        d = {}
        for t in trips:
            k = key(t)
            d.setdefault(k, [0.0, 0])
            d[k][0] += float(t["volume"]); d[k][1] += 1
        return d
    jobs = group(lambda t: short_job(t))
    grades = group(lambda t: t.get("concrete_grade") or "N/A")
    trucks = group(lambda t: t["truck_plate"])
    days = group(lambda t: fmt_day(t["logged_at"]))
    tv = sum(x[0] for x in jobs.values()); tt = sum(x[1] for x in jobs.values())

    def tab(head, d, dots=False):
        items = sorted(d.items(), key=lambda x: -x[1][0])
        rows = [row(None, f"{head:<13}{'m³':>8}{'Trips':>6}")]
        for i, (k, (v, n)) in enumerate(items):
            icon = None
            if dots and len(items) >= 3:
                icon = "🟢" if i == 0 else ("🔴" if i == len(items) - 1 else None)
            rows.append(row(icon, f"{cut(k, 13):<13}{v:>8.1f}{n:>6}"))
        return table(rows)

    summary = table([row("🏗️", f"{'Volume':<10}{m3(tv):>14}"),
                     row("🚛", f"{'Trips':<10}{tt:>14}"),
                     row("📍", f"{'Sites':<10}{len(jobs):>14}")])
    parts = [f"<b>Summary</b>\n{summary}",
             f"<b>📍 By site</b>\n{tab('Site', jobs)}",
             f"<b>🏗️ By grade</b>\n{tab('Grade', grades)}"]
    if a != b:
        dsort = dict(sorted(days.items(), key=lambda x: datetime.strptime(x[0], "%b %d/%Y")))
        rows = [row(None, f"{'Date':<13}{'m³':>8}{'Trips':>6}")] + \
               [row(None, f"{k:<13}{v:>8.1f}{n:>6}") for k, (v, n) in dsort.items()]
        parts.append(f"<b>🕐 By date</b>\n{table(rows)}")
    parts.append(f"<b>🚛 By truck</b>\n{tab('Truck', trucks, dots=True)}")
    # Grades per site — long detail, collapsed
    per = {}
    for t in trips:
        per.setdefault(short_job(t, 26), {}).setdefault(t.get("concrete_grade") or "N/A", [0.0, 0])
        g = per[short_job(t, 26)][t.get("concrete_grade") or "N/A"]
        g[0] += float(t["volume"]); g[1] += 1
    detail = "\n".join(f"<b>{safe(site)}</b>\n" + "\n".join(
        f"  {safe(g)} · {m3(v)} · {n} trips" for g, (v, n) in sorted(gd.items(), key=lambda x: -x[1][0]))
        for site, gd in per.items())
    parts.append(f"<b>Grades per site</b>\n<blockquote expandable>{detail}</blockquote>")
    return screen(title("📊", name), sub, "\n\n".join(parts))



# ─────────────────────────────────────────────
# USER MANAGEMENT (admin)
# ─────────────────────────────────────────────
async def cb_manage_users(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; await q.answer()
    if not is_admin(q.from_user.id):
        await q.edit_message_text("🚫 Admins only.",reply_markup=kb_back()); return
    users=get_all_users()
    if not users:
        await q.edit_message_text("👥 *Users*\n\n_No users registered._",
            parse_mode="Markdown",reply_markup=kb_back()); return
    kb=[]
    for u in users:
        role_icon="👑" if u["role"]=="admin" else "👷"
        uname=u["username"] or f"id:{u['user_id']}"
        kb.append([InlineKeyboardButton(
            f"{role_icon} {uname} — {u['role']}",
            callback_data=f"userinfo_{u['user_id']}")])
    kb.append([InlineKeyboardButton("⬅️ Back",callback_data="back_main")])
    await q.edit_message_text("👥 *User Management*\n━━━━━━━━━━━━━━━━━━━━\n\nSelect a user to manage:",
        parse_mode="Markdown",reply_markup=InlineKeyboardMarkup(kb))

async def cb_user_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; await q.answer()
    if not is_admin(q.from_user.id): return
    uid=int(q.data.replace("userinfo_",""))
    users=get_all_users()
    u=next((x for x in users if x["user_id"]==uid),None)
    if not u:
        await q.edit_message_text("User not found.",reply_markup=kb_back()); return
    role_icon="👑" if u["role"]=="admin" else "👷"
    uname=u["username"] or f"id:{u['user_id']}"
    # Toggle button
    new_role="worker" if u["role"]=="admin" else "admin"
    new_icon="👷" if new_role=="worker" else "👑"
    await q.edit_message_text(
        f"👤 *User Details*\n━━━━━━━━━━━━━━━━━━━━\n\n"
        f"Name: {uname}\n"
        f"Role: {role_icon} *{u['role']}*\n"
        f"ID: `{u['user_id']}`\n"
        f"Joined: {str(u['joined_at'])[:10]}",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(f"Change to {new_icon} {new_role}",
                callback_data=f"setrole_{uid}_{new_role}")],
            [InlineKeyboardButton("🗑️ Remove User",
                callback_data=f"removeuser_{uid}")],
            [InlineKeyboardButton("⬅️ Back",callback_data="manage_users")],
        ]))

async def cb_set_role(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; await q.answer()
    if not is_admin(q.from_user.id): return
    parts=q.data.replace("setrole_","").split("_")
    uid=int(parts[0]); new_role=parts[1]
    set_user_role(uid,new_role)
    icon="👑" if new_role=="admin" else "👷"
    await q.edit_message_text(
        f"✅ User role updated to {icon} *{new_role}*",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("👥 Back to Users",callback_data="manage_users")],
            [InlineKeyboardButton("🏠 Main Menu",callback_data="back_main")],
        ]))

async def cb_remove_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; await q.answer()
    if not is_admin(q.from_user.id): return
    uid=int(q.data.replace("removeuser_",""))
    users=get_all_users()
    u=next((x for x in users if x["user_id"]==uid),None)
    uname=u["username"] if u else str(uid)
    await q.edit_message_text(
        f"⚠️ Remove user *{uname}*?\n\nThey will lose access.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Yes, remove",callback_data=f"confirmremove_{uid}")],
            [InlineKeyboardButton("❌ Cancel",callback_data=f"userinfo_{uid}")],
        ]))

async def cb_confirm_remove(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; await q.answer()
    if not is_admin(q.from_user.id): return
    uid=int(q.data.replace("confirmremove_",""))
    db("DELETE FROM users WHERE user_id=%s",(uid,))
    cdel(f"role_{uid}")
    await q.edit_message_text("🗑️ User removed.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("👥 Back to Users",callback_data="manage_users")],
            [InlineKeyboardButton("🏠 Main Menu",callback_data="back_main")],
        ]))

# ─────────────────────────────────────────────
# CONFLICT KILLER
# ─────────────────────────────────────────────
def kill_webhook():
    """Delete webhook and wait for Telegram to release the session."""
    for attempt in range(5):
        try:
            r=requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/deleteWebhook",
                            json={"drop_pending_updates":False},timeout=10)
            log.warning(f"deleteWebhook attempt {attempt+1} → {r.json()}")
            if r.json().get("ok"): break
        except Exception as e:
            log.warning(f"deleteWebhook error: {e}")
        time.sleep(3)
    time.sleep(5)  # extra wait to let old session die


# ─────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────
def main():
    init_db()
    WEBHOOK_URL = os.environ.get("RENDER_EXTERNAL_URL","")
    if WEBHOOK_URL:
        # Delete any existing webhook/polling before setting new one
        kill_webhook()
    else:
        # Local development only. A supervised Render worker does not need an HTTP port.
        if os.environ.get("COBUILT_SUPERVISED_WORKER", "false").lower() != "true":
            threading.Thread(target=_start_health,daemon=True).start()
        kill_webhook()

    async def _post_init(application):
        try:
            await application.bot.set_my_commands([
                BotCommand("start", "Open the main menu"),
                BotCommand("cancel", "Stop the current step"),
            ])
        except Exception as e:
            log.warning(f"set_my_commands failed: {e}")

    app=(Application.builder()
         .token(BOT_TOKEN)
         .post_init(_post_init)
         .concurrent_updates(False)
         .connection_pool_size(8)
         .build())

    add_job_conv=ConversationHandler(
        entry_points=[CallbackQueryHandler(conv_job_start,pattern="^add_job$")],
        states={ASK_NEW_JOB_NAME:[MessageHandler(filters.TEXT&~filters.COMMAND,conv_job_save)],
                CONFIRM_NEW_JOB:[CallbackQueryHandler(conv_job_confirm,pattern="^jobadd_(yes|edit|no|home)$")]},
        fallbacks=[CallbackQueryHandler(conv_job_confirm,pattern="^jobadd_(no|home)$"),CommandHandler("cancel",conv_cancel)],
        allow_reentry=True,
    )
    add_truck_conv=ConversationHandler(
        entry_points=[CallbackQueryHandler(conv_truck_start,pattern="^add_truck$")],
        states={ASK_NEW_TRUCK:[MessageHandler(filters.TEXT&~filters.COMMAND,conv_truck_save)],
                CONFIRM_NEW_TRUCK:[CallbackQueryHandler(conv_truck_confirm,pattern="^truckadd_(yes|edit|no|home)$")]},
        fallbacks=[CallbackQueryHandler(conv_truck_confirm,pattern="^truckadd_(no|home)$"),CommandHandler("cancel",conv_cancel)],
        allow_reentry=True,
    )
    log_trip_conv=ConversationHandler(
        entry_points=[CallbackQueryHandler(conv_trip_start,pattern="^log_trip$")],
        states={
            ASK_JOB:          [CallbackQueryHandler(conv_trip_job,         pattern="^tj_\\d+$")],
            ASK_GRADE:        [CallbackQueryHandler(conv_trip_grade,       pattern="^grade_")],
            ASK_PLATE:        [CallbackQueryHandler(conv_trip_plate_list,  pattern="^tp_")],
            ASK_PLATE_MANUAL: [MessageHandler(filters.TEXT&~filters.COMMAND,conv_trip_plate_manual)],
            CONFIRM_TRIP:     [CallbackQueryHandler(conv_trip_confirm,     pattern="^plate_(yes|no)$")],
            ASK_VOLUME:       [MessageHandler(filters.TEXT&~filters.COMMAND,conv_trip_volume),
                               CallbackQueryHandler(conv_trip_volume, pattern="^vol_")],
            CONFIRM_SAVE:     [CallbackQueryHandler(conv_trip_save,        pattern="^tc_save$")],
        },
        fallbacks=[CallbackQueryHandler(conv_trip_nav, pattern="^(tb_(job|grade|plate|volume)|tc_cancel)$"),
                   CommandHandler("cancel",conv_cancel)],
        allow_reentry=True,
    )

    # Register conversation handlers first (group 0)
    app.add_handler(add_job_conv,   group=0)
    app.add_handler(add_truck_conv, group=0)
    app.add_handler(log_trip_conv,  group=0)
    custom_dates_conv=ConversationHandler(
        entry_points=[CallbackQueryHandler(conv_dates_start,pattern="^(rep|exp)_dates$")],
        states={
            ASK_DATE_FROM:[MessageHandler(filters.TEXT&~filters.COMMAND,conv_dates_typed),
                           CallbackQueryHandler(conv_dates_open,pattern="^dt_set_[se]$"),
                           CallbackQueryHandler(conv_dates_nav, pattern="^dt_nav_[se]_\\d{6}$"),
                           CallbackQueryHandler(conv_dates_day, pattern="^dt_day_[se]_\\d{8}$"),
                           CallbackQueryHandler(conv_dates_back,pattern="^dt_back$"),
                           CallbackQueryHandler(conv_dates_noop,pattern="^dt_noop$"),
                           CallbackQueryHandler(conv_dates_go,  pattern="^dt_go$")],
        },
        fallbacks=[CallbackQueryHandler(conv_dates_leave,pattern="^dt_(home|back_rep|back_exp)$"),
                   CommandHandler("cancel",conv_cancel)],
        allow_reentry=True,
    )
    app.add_handler(custom_dates_conv, group=0)

    # Then all other handlers (group 1)
    app.add_handler(TypeHandler(Update, authorization_gate), group=-1)
    app.add_handler(CommandHandler("start",cmd_start),                                              group=1)
    app.add_handler(CommandHandler("cancel",cmd_cancel_global),                                     group=1)
    app.add_handler(CallbackQueryHandler(cb_back_main,       pattern="^back_main$"),                group=0)
    app.add_handler(CallbackQueryHandler(cb_job_status,      pattern="^job_status$"),               group=1)
    app.add_handler(CallbackQueryHandler(cb_manage_trucks,   pattern="^manage_trucks$"),            group=1)
    app.add_handler(CallbackQueryHandler(cb_clear_trucks_ask,pattern="^clear_trucks$"),             group=1)
    app.add_handler(CallbackQueryHandler(cb_clear_trucks_do, pattern="^clear_trucks_yes$"),         group=1)
    app.add_handler(CallbackQueryHandler(cb_complete_menu,   pattern="^complete_job$"),             group=1)
    app.add_handler(CallbackQueryHandler(cb_cancel_menu,     pattern="^cancel_job$"),               group=1)
    app.add_handler(CallbackQueryHandler(cb_do_complete,     pattern="^do_complete_\\d+$"),         group=1)
    app.add_handler(CallbackQueryHandler(cb_do_cancel,       pattern="^do_cancel_\\d+$"),           group=1)
    app.add_handler(CallbackQueryHandler(cb_cfm_complete,    pattern="^cfm_complete_\\d+$"),        group=1)
    app.add_handler(CallbackQueryHandler(cb_cfm_cancel,      pattern="^cfm_cancel_\\d+$"),          group=1)
    app.add_handler(CallbackQueryHandler(cb_del_menu,        pattern="^delete_reports_menu$"),      group=1)
    app.add_handler(CallbackQueryHandler(cb_del_ask,         pattern="^delask_(daily|weekly|monthly|all)$"), group=1)
    app.add_handler(CallbackQueryHandler(cb_del_do,          pattern="^deldo_(daily|weekly|monthly|all)$"),  group=1)
    app.add_handler(CallbackQueryHandler(cb_menu_reports,    pattern="^menu_reports$"),             group=1)
    app.add_handler(CallbackQueryHandler(cb_menu_export,     pattern="^menu_export$"),              group=1)
    app.add_handler(CallbackQueryHandler(cb_text_report,     pattern="^rep_(daily|weekly|monthly|r_\\d{8}_\\d{8})$"),group=1)
    app.add_handler(CallbackQueryHandler(cb_excel_report,    pattern="^exp_(daily|weekly|monthly|r_\\d{8}_\\d{8})$"),group=1)
    app.add_handler(CallbackQueryHandler(cb_custom_menu,     pattern="^(rep|exp)_custom$"),           group=1)
    app.add_handler(CallbackQueryHandler(cb_noop,            pattern="^noop$"),                        group=1)

    async def error_handler(update, context):
        log.warning(f"Error: {context.error}")
        # Users see a short friendly message, never the raw error.
        try:
            if isinstance(update, Update) and update.callback_query:
                await update.callback_query.answer("Something went wrong. Please try again.", show_alert=True)
            elif isinstance(update, Update) and update.effective_message:
                await update.effective_message.reply_text(
                    error("Something went wrong", "Please try again. If it repeats, tell an admin."), parse_mode=PARSE)
        except Exception:
            pass
    app.add_error_handler(error_handler)

    WEBHOOK_URL = os.environ.get("RENDER_EXTERNAL_URL", "")
    if WEBHOOK_URL:
        # Webhook mode — no conflicts, production ready
        webhook_url = f"{WEBHOOK_URL}/webhook"
        log.warning(f"Starting webhook on {webhook_url}")
        app.run_webhook(
            listen="0.0.0.0",
            port=PORT,
            url_path="/webhook",
            webhook_url=webhook_url,
            drop_pending_updates=True,
            secret_token=None,
        )
    else:
        # Fallback to polling for local dev
        log.warning("Starting polling (local mode)…")
        app.run_polling(poll_interval=0.0, timeout=30, drop_pending_updates=False, stop_signals=None)

if __name__=="__main__":
    main()
