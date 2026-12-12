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
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputFile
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
def get_role(uid) -> Optional[str]:
    """Read live Cement access; never trust a separate Concrete user table/cache."""
    if not CEMENT_INTEGRATION_ENABLED:
        return None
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

def period_dates(period):
    t = date.today()
    if period == "daily":  return t, t
    if period == "weekly": return t - timedelta(days=t.weekday()), t
    return t.replace(day=1), t

def _range(period):
    t = date.today()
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
    if p=="daily":  return f"Daily Report — {fmt_day(a)}"
    if p=="weekly": return f"Weekly Report — {fmt_day(a)} to {fmt_day(b)}"
    return f"Monthly Report — {fmt_day(a)} to {fmt_day(b)}"

def text_report(period):
    trips = fetch_trips(period)
    if not trips: return f"📋 *{plabel(period)}*\n\n_No trips recorded._"
    jobs:dict={}; trucks:dict={}; grades:dict={}
    for t in trips:
        j=trip_job_label(t); p=t["truck_plate"]
        g=t.get("concrete_grade") or "N/A"; v=float(t["volume"])
        for d,key in [(jobs,j),(trucks,p),(grades,g)]:
            if key not in d: d[key]=[0.0,0]
            d[key][0]+=v; d[key][1]+=1
    tv=sum(x[0] for x in jobs.values())
    tt=sum(x[1] for x in jobs.values())
    medals=["🥇","🥈","🥉"]
    job_grades={}
    for t in trips:
        j2=trip_job_label(t); g2=t.get("concrete_grade") or "N/A"; v2=float(t["volume"])
        if j2 not in job_grades: job_grades[j2]={}
        if g2 not in job_grades[j2]: job_grades[j2][g2]=[0.0,0]
        job_grades[j2][g2][0]+=v2; job_grades[j2][g2][1]+=1
    job_lines=[]
    for i,(n,d) in enumerate(sorted(jobs.items(),key=lambda x:-x[1][0])[:5]):
        line=f"  {i+1}. *{n}*: *{d[0]:.1f} m³* ({d[1]} trips)"
        gbd=job_grades.get(n,{})
        if gbd:
            gp=" | ".join(f"{g}: {gd[0]:.1f} m³" for g,gd in sorted(gbd.items(),key=lambda x:-x[1][0]))
            line+=f"\n      🧱 {gp}"
        job_lines.append(line)
    jl="\n".join(job_lines)
    gl="\n".join(f"  🧱 {g}: *{d[0]:.1f} m³* ({d[1]} trips)"
                 for g,d in sorted(grades.items(),key=lambda x:-x[1][0]))
    tl="\n".join(f"  {medals[i] if i<3 else '▪️'} {pl}: *{d[0]:.1f} m³* ({d[1]} trips)"
                 for i,(pl,d) in enumerate(sorted(trucks.items(),key=lambda x:-x[1][0])))
    days:dict={}
    for t in trips:
        d=fmt_day(t["logged_at"])
        if d not in days: days[d]=[0.0,0]
        days[d][0]+=float(t["volume"]); days[d][1]+=1
    dl="\n".join(f"  📅 {d}: *{x[0]:.1f} m³* ({x[1]} trips)" for d,x in days.items())
    return (f"📋 *{plabel(period)}*\n━━━━━━━━━━━━━━━━━━━━\n\n"
            f"🏗️ *Jobs*\n{jl}\n  ───────\n  *{tv:.1f} m³ | {tt} trips*\n\n"
            f"📅 *By Date*\n{dl}\n\n"
            f"🧱 *Concrete Grades*\n{gl}\n\n"
            f"🚛 *Trucks*\n{tl}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n_Generated {datetime.now().strftime('%H:%M %d %b %Y')}_")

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
# KEYBOARDS
# ─────────────────────────────────────────────
def kb_back():
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back",callback_data="back_main")]])

def kb_main(uid):
    role=get_role(uid)
    admin=role == "admin"; kb=[]
    if admin:
        kb+=[[InlineKeyboardButton("🆕 Add Job",callback_data="add_job")],
             [InlineKeyboardButton("🚛 Manage Trucks",callback_data="manage_trucks")]]
    if role in ("admin", "operator"):
        kb+=[[InlineKeyboardButton("➕ Log New Trip",callback_data="log_trip")]]
    kb+=[[InlineKeyboardButton("🏗️ Job Status",callback_data="job_status")],
         [InlineKeyboardButton("📊 View Reports",callback_data="menu_reports")],
         [InlineKeyboardButton("📥 Export Excel",callback_data="menu_export")]]
    if admin:
        if not CEMENT_INTEGRATION_ENABLED:
            kb+=[[InlineKeyboardButton("🗑️ Delete Reports",callback_data="delete_reports_menu")]]
        kb+=[[InlineKeyboardButton("✅ Complete Job",callback_data="complete_job")],
             [InlineKeyboardButton("❌ Cancel Job",callback_data="cancel_job")]]
    return InlineKeyboardMarkup(kb)

def kb_trucks():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Add Truck",callback_data="add_truck")],
        [InlineKeyboardButton("🗑️ Clear All Trucks",callback_data="clear_trucks")],
        [InlineKeyboardButton("⬅️ Back",callback_data="back_main")]])

NAV_CANCEL = InlineKeyboardButton("❌ Cancel", callback_data="tc_cancel")

def nav_row(back_to):
    return [InlineKeyboardButton("🔙 Back", callback_data=f"tb_{back_to}"), NAV_CANCEL]

def kb_save_trip():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Confirm & Save", callback_data="tc_save")],
        nav_row("volume")])

def kb_grades():
    rows=[]; row=[]
    for i,g in enumerate(get_grades(),1):
        row.append(InlineKeyboardButton(g,callback_data=f"grade_{g}"))
        if i%3==0: rows.append(row); row=[]
    if row: rows.append(row)
    rows.append(nav_row("job"))
    return InlineKeyboardMarkup(rows)

def kb_volumes():
    vols=["3","4","5","6","7","8","9","10","12"]
    rows=[[InlineKeyboardButton(f"{v} m³",callback_data=f"vol_{v}") for v in vols[i:i+3]] for i in range(0,len(vols),3)]
    rows.append(nav_row("plate"))
    return InlineKeyboardMarkup(rows)

def kb_confirm():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Yes, correct",callback_data="plate_yes")],
        [InlineKeyboardButton("🔄 Change truck",callback_data="plate_no")],
        nav_row("plate")])

def kb_trip_done():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Log Another Trip",callback_data="log_trip")],
        [InlineKeyboardButton("📊 View Reports",callback_data="menu_reports")],
        [InlineKeyboardButton("🏠 Main Menu",callback_data="back_main")]])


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
    if user is None:
        raise ApplicationHandlerStop
    role = get_role(user.id)
    msg = update.effective_message
    log.warning(f"Update from {user.id} role={role}: "
                f"{(update.callback_query.data if update.callback_query else (msg.text if msg and msg.text else ''))[:40]!r}")
    if role is None:
        if update.callback_query:
            await update.callback_query.answer("Access denied. Contact a Cement administrator.", show_alert=True)
        elif update.effective_message:
            await update.effective_message.reply_text("🚫 Access denied. Your active Cement Stock account is required.")
        raise ApplicationHandlerStop
    query = update.callback_query
    if role == "storekeeper":
        if query:
            await query.answer("Concrete Logistics access is not assigned to the Storekeeper role.", show_alert=True)
        elif update.effective_message:
            await update.effective_message.reply_text("🚫 Concrete Logistics access is not assigned to the Storekeeper role.")
        raise ApplicationHandlerStop
    if query and query.data and query.data.startswith(ADMIN_CALLBACK_PREFIXES) and role != "admin":
        await query.answer("Admin access required.", show_alert=True)
        raise ApplicationHandlerStop
    if query and query.data and query.data.startswith(TRIP_CALLBACK_PREFIXES) and role not in ("admin", "operator"):
        await query.answer("Only Admins and Operators can submit Concrete trips.", show_alert=True)
        raise ApplicationHandlerStop

# ─────────────────────────────────────────────
# HANDLERS — /start & navigation
# ─────────────────────────────────────────────
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u=update.effective_user
    role=get_role(u.id)
    if not role:
        await update.message.reply_text(
            "🚫 Access denied. Ask a Cement Stock administrator to register or reactivate your account."
        )
        return
    lbl="👑 Admin" if role=="admin" else "👷 Authorized User"
    await update.message.reply_text(
        f"🏗️ *Concrete Logistics*\\n_{lbl}_\\n\\nWelcome, {u.first_name}!",
        parse_mode="Markdown",reply_markup=kb_main(u.id))

async def cb_back_main(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; await q.answer()
    uid=q.from_user.id; role=get_role(uid)
    if not role: await q.edit_message_text("🚫 Access denied."); return
    lbl="👑 Admin" if role=="admin" else "👷 Worker"
    await q.edit_message_text(
        f"🏗️ *Concrete Logistics*\n_{lbl}_\n\nWhat would you like to do?",
        parse_mode="Markdown",reply_markup=kb_main(uid))

async def cb_noop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()


# ─────────────────────────────────────────────
# JOB STATUS
# ─────────────────────────────────────────────
async def cb_job_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; await q.answer()
    if not get_role(q.from_user.id):
        await q.edit_message_text("🚫 Access denied.",reply_markup=kb_back()); return
    jobs=get_jobs(status="active")
    if not jobs:
        await q.edit_message_text("🏗️ *Job Status*\n\n_No active jobs._",
            parse_mode="Markdown",reply_markup=kb_back()); return
    lines=[]
    for j in jobs:
        s=job_summary(j["id"]); bd=grade_breakdown(j["id"])
        block=(f"🟢 *{job_label(j)}*\n"
               f"   📦 *{float(s['vol']):.1f} m³* | *{s['trips']} trips*")
        if s.get("last_trip"):
            block+=f"\n   📅 Trips: {fmt_day(s['first_trip'])} → {fmt_day(s['last_trip'])}"
        if bd:
            block+="\n   🧱 *Grades:*\n"+"\n".join(
                f"      ▪️ {r['concrete_grade']}: *{float(r['vol']):.1f} m³* ({r['trips']} trips)"
                for r in bd)
        lines.append(block)
    await q.edit_message_text(
        f"🏗️ *Active Job Sites* — {fmt_day(date.today())}\n━━━━━━━━━━━━━━━━━━━━\n\n"+"\n\n".join(lines),
        parse_mode="Markdown",reply_markup=kb_back())


# ─────────────────────────────────────────────
# MANAGE TRUCKS
# ─────────────────────────────────────────────
async def cb_manage_trucks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; await q.answer()
    if not is_admin(q.from_user.id):
        await q.edit_message_text("🚫 Admins only.",reply_markup=kb_back()); return
    trucks=get_trucks()
    txt=("🚛 *Registered Trucks*\n━━━━━━━━━━━━━━━━━━━━\n\n"+
         "\n".join(f"🚛 {t['plate']}" for t in trucks)
         if trucks else "🚛 *Trucks*\n\n_No trucks yet._")
    await q.edit_message_text(txt,parse_mode="Markdown",reply_markup=kb_trucks())

async def cb_clear_trucks_ask(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; await q.answer()
    if not is_admin(q.from_user.id): return
    trucks=get_trucks()
    if not trucks:
        await q.edit_message_text("No trucks to clear.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back",callback_data="manage_trucks")]])); return
    await q.edit_message_text(
        f"⚠️ *Clear all {len(trucks)} trucks?*\n\n"+"\n".join(f"🚛 {t['plate']}" for t in trucks),
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Yes, clear all",callback_data="clear_trucks_yes")],
            [InlineKeyboardButton("❌ Cancel",callback_data="manage_trucks")]]))

async def cb_clear_trucks_do(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; await q.answer()
    if not is_admin(q.from_user.id): return
    clear_trucks()
    await q.edit_message_text("🗑️ All trucks cleared.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🚛 Manage Trucks",callback_data="manage_trucks")],
            [InlineKeyboardButton("🏠 Main Menu",callback_data="back_main")]]))

def _kb_add_confirm(prefix):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Confirm", callback_data=f"{prefix}_yes")],
        [InlineKeyboardButton("🔙 Back (edit)", callback_data=f"{prefix}_edit"),
         InlineKeyboardButton("❌ Cancel", callback_data=f"{prefix}_no")]])

def _kb_add_cancel(prefix):
    return InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data=f"{prefix}_no")]])

async def conv_truck_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q=update.callback_query; await q.answer()
    if not is_admin(q.from_user.id):
        await q.edit_message_text("🚫 Admins only.",reply_markup=kb_back())
        return ConversationHandler.END
    await q.message.reply_text("🚛 Enter truck plate number:", reply_markup=_kb_add_cancel("truckadd"))
    return ASK_NEW_TRUCK

async def conv_truck_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("🚫 Admin access was removed. This operation was cancelled.")
        return ConversationHandler.END
    plate=update.message.text.strip().upper()
    context.user_data["new_truck"]=plate
    await update.message.reply_text(f"🚛 *Add this truck?*\n\n`{plate}`", parse_mode="Markdown",
        reply_markup=_kb_add_confirm("truckadd"))
    return CONFIRM_NEW_TRUCK

async def conv_truck_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q=update.callback_query; await q.answer()
    choice=q.data.replace("truckadd_","")
    if choice=="edit":
        await q.message.reply_text("🚛 Enter truck plate number:", reply_markup=_kb_add_cancel("truckadd"))
        return ASK_NEW_TRUCK
    plate=context.user_data.pop("new_truck",None)
    if choice!="yes" or not plate:
        await q.message.reply_text("❌ Truck not added.", reply_markup=kb_back())
        return ConversationHandler.END
    if not is_admin(q.from_user.id):
        await q.message.reply_text("🚫 Admin access was removed. This operation was cancelled.")
        return ConversationHandler.END
    ok=add_truck(plate)
    msg=f"✅ Truck `{plate}` added!" if ok else f"⚠️ `{plate}` already exists."
    await q.message.reply_text(msg,parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Add Another",callback_data="add_truck")],
            [InlineKeyboardButton("🚛 Manage Trucks",callback_data="manage_trucks")],
            [InlineKeyboardButton("🏠 Main Menu",callback_data="back_main")]]))
    return ConversationHandler.END


# ─────────────────────────────────────────────
# ADD JOB
# ─────────────────────────────────────────────
async def conv_job_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q=update.callback_query; await q.answer()
    if not is_admin(q.from_user.id):
        await q.edit_message_text("🚫 Admins only.",reply_markup=kb_back())
        return ConversationHandler.END
    await q.message.reply_text("🆕 Enter job site name:", reply_markup=_kb_add_cancel("jobadd"))
    return ASK_NEW_JOB_NAME

async def conv_job_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("🚫 Admin access was removed. This operation was cancelled.")
        return ConversationHandler.END
    name=update.message.text.strip()
    if not name:
        await update.message.reply_text("🆕 Enter job site name:", reply_markup=_kb_add_cancel("jobadd"))
        return ASK_NEW_JOB_NAME
    context.user_data["new_job_name"]=name
    await update.message.reply_text(
        f"🆕 *Add this job?*\n\n🏗️ `{name}`\n📅 Start date: `{fmt_day(date.today())}`",
        parse_mode="Markdown", reply_markup=_kb_add_confirm("jobadd"))
    return CONFIRM_NEW_JOB

async def conv_job_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q=update.callback_query; await q.answer()
    choice=q.data.replace("jobadd_","")
    if choice=="edit":
        await q.message.reply_text("🆕 Enter job site name:", reply_markup=_kb_add_cancel("jobadd"))
        return ASK_NEW_JOB_NAME
    name=context.user_data.pop("new_job_name",None)
    if choice!="yes" or not name:
        await q.message.reply_text("❌ Job not added.", reply_markup=kb_back())
        return ConversationHandler.END
    if not is_admin(q.from_user.id):
        await q.message.reply_text("🚫 Admin access was removed. This operation was cancelled.")
        return ConversationHandler.END
    j=add_job(name)
    await q.message.reply_text(f"✅ *Job added!*\n🏗️ `{job_label(j)}`",parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🆕 Add Another",callback_data="add_job")],
            [InlineKeyboardButton("🏠 Main Menu",callback_data="back_main")]]))
    return ConversationHandler.END


# ─────────────────────────────────────────────
# COMPLETE / CANCEL JOB
# ─────────────────────────────────────────────
def _job_pick_kb(jobs, prefix):
    kb=[[InlineKeyboardButton(f"🏗️ {job_label(j)}",callback_data=f"{prefix}_{j['id']}")] for j in jobs]
    kb.append([InlineKeyboardButton("🔙 Back",callback_data="back_main")])
    return InlineKeyboardMarkup(kb)

def _job_info(j):
    s=job_summary(j["id"])
    txt=f"🏗️ `{job_label(j)}`\n📦 {float(s['vol']):.1f} m³ | {s['trips']} trips"
    if s.get("last_trip"):
        txt+=f"\n📅 Trips: {fmt_day(s['first_trip'])} → {fmt_day(s['last_trip'])}"
    return txt

async def _job_menu(update, action):
    q=update.callback_query; await q.answer()
    if not is_admin(q.from_user.id):
        await q.edit_message_text("🚫 Admins only.",reply_markup=kb_back()); return
    jobs=get_jobs(status="active")
    if not jobs:
        await q.edit_message_text("_No active jobs._",parse_mode="Markdown",reply_markup=kb_back()); return
    title="✅ *Select job to complete:*" if action=="complete" else "❌ *Select job to cancel:*"
    await q.edit_message_text(title,parse_mode="Markdown",
        reply_markup=_job_pick_kb(jobs, "do_complete" if action=="complete" else "do_cancel"))

async def _job_ask(update, action):
    """Step 2: show the job and ask for confirmation before changing it."""
    q=update.callback_query; await q.answer()
    if not is_admin(q.from_user.id):
        await q.edit_message_text("🚫 Admins only.",reply_markup=kb_back()); return
    jid=int(q.data.rsplit("_",1)[1])
    j=get_job(jid)
    if not j or j.get("status")!="active":
        await q.edit_message_text("⚠️ That job is no longer active.",reply_markup=kb_back()); return
    menu="complete_job" if action=="complete" else "cancel_job"
    if action=="complete":
        head="✅ *Complete this job?*"; note="It will be closed and removed from the trip list."
        yes=InlineKeyboardButton("✅ Confirm Complete",callback_data=f"cfm_complete_{jid}")
    else:
        head="❌ *Cancel this job?*"; note="It will be marked cancelled and removed from the trip list. Trips already logged are kept."
        yes=InlineKeyboardButton("❌ Confirm Cancel Job",callback_data=f"cfm_cancel_{jid}")
    await q.edit_message_text(f"{head}\n\n{_job_info(j)}\n\n{note}",parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[yes],[InlineKeyboardButton("🔙 Back",callback_data=menu)]]))

async def _job_do(update, action):
    q=update.callback_query; await q.answer()
    if not is_admin(q.from_user.id):
        await q.edit_message_text("🚫 Admins only.",reply_markup=kb_back()); return
    jid=int(q.data.rsplit("_",1)[1])
    j=get_job(jid)
    if not j or j.get("status")!="active":
        await q.edit_message_text("⚠️ That job is no longer active.",reply_markup=kb_back()); return
    set_job_status(jid,"completed" if action=="complete" else "cancelled")
    cdel_prefix("summary_","breakdown_")
    head=(f"✅ *Job completed on {fmt_day(date.today())}*" if action=="complete"
          else f"❌ *Job cancelled on {fmt_day(date.today())}*")
    await q.edit_message_text(f"{head}\n\n{_job_info(j)}",parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Main Menu",callback_data="back_main")]]))

async def cb_complete_menu(update: Update, context: ContextTypes.DEFAULT_TYPE): await _job_menu(update, "complete")
async def cb_cancel_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):   await _job_menu(update, "cancel")
async def cb_do_complete(update: Update, context: ContextTypes.DEFAULT_TYPE):   await _job_ask(update, "complete")
async def cb_do_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):     await _job_ask(update, "cancel")
async def cb_cfm_complete(update: Update, context: ContextTypes.DEFAULT_TYPE):  await _job_do(update, "complete")
async def cb_cfm_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):    await _job_do(update, "cancel")


# ─────────────────────────────────────────────
# DELETE REPORTS
# ─────────────────────────────────────────────
_PL={"daily":"Today","weekly":"This week","monthly":"This month","all":"ALL trips ever"}

async def cb_del_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; await q.answer()
    if not is_admin(q.from_user.id):
        await q.edit_message_text("🚫 Admins only.",reply_markup=kb_back()); return
    await q.edit_message_text("🗑️ *Delete Records*\n\n⚠️ This is permanent.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🗑️ Today",callback_data="delask_daily")],
            [InlineKeyboardButton("🗑️ This Week",callback_data="delask_weekly")],
            [InlineKeyboardButton("🗑️ This Month",callback_data="delask_monthly")],
            [InlineKeyboardButton("⚠️ Delete ALL",callback_data="delask_all")],
            [InlineKeyboardButton("⬅️ Back",callback_data="back_main")]]))

async def cb_del_ask(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; period=q.data.replace("delask_",""); await q.answer()
    if CEMENT_INTEGRATION_ENABLED:
        await q.edit_message_text("🚫 Trip deletion is disabled while automatic cement deductions are active. This protects stock and trip history.", reply_markup=kb_back())
        return
    await q.edit_message_text(
        f"⚠️ Delete *{_PL[period]}*?\n\nThis cannot be undone.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Yes, delete",callback_data=f"deldo_{period}")],
            [InlineKeyboardButton("❌ Cancel",callback_data="delete_reports_menu")]]))

async def cb_del_do(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; period=q.data.replace("deldo_",""); await q.answer()
    if CEMENT_INTEGRATION_ENABLED:
        await q.edit_message_text("🚫 Trip deletion is disabled while automatic cement deductions are active. This protects stock and trip history.", reply_markup=kb_back())
        return
    n=delete_trips(period)
    await q.edit_message_text(f"🗑️ Deleted *{n}* records.",parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🗑️ Delete More",callback_data="delete_reports_menu")],
            [InlineKeyboardButton("🏠 Main Menu",callback_data="back_main")]]))



def get_all_users():
    return db("SELECT * FROM users ORDER BY joined_at DESC", many=True) or []

def set_user_role(uid, role):
    db("UPDATE users SET role=%s WHERE user_id=%s", (role, uid))
    cdel(f"role_{uid}")

# ─────────────────────────────────────────────
# REPORTS / EXPORT
# ─────────────────────────────────────────────
async def cb_menu_reports(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; await q.answer()
    await q.edit_message_text("📊 *Select period:*",parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📅 Today",callback_data="rep_daily")],
            [InlineKeyboardButton("🗓️ This Week",callback_data="rep_weekly")],
            [InlineKeyboardButton("📆 This Month",callback_data="rep_monthly")],
            [InlineKeyboardButton("⬅️ Back",callback_data="back_main")]]))

async def cb_menu_export(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; await q.answer()
    await q.edit_message_text("📥 *Export to Excel:*",parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📅 Today",callback_data="exp_daily")],
            [InlineKeyboardButton("🗓️ This Week",callback_data="exp_weekly")],
            [InlineKeyboardButton("📆 This Month",callback_data="exp_monthly")],
            [InlineKeyboardButton("⬅️ Back",callback_data="back_main")]]))

async def cb_text_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; period=q.data.replace("rep_",""); await q.answer()
    await q.edit_message_text(text_report(period),parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back",callback_data="menu_reports")]]))

async def cb_excel_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; period=q.data.replace("exp_","")
    await q.answer("Generating…")
    buf=excel_report(period)
    await context.bot.send_document(
        chat_id=q.message.chat_id,
        document=InputFile(buf,filename=f"trips_{period}_{date.today()}.xlsx"),
        caption=f"📥 *{plabel(period)}*",parse_mode="Markdown")


# ─────────────────────────────────────────────
# LOG TRIP  Job→Grade→Truck→Confirm→Volume
# ─────────────────────────────────────────────
async def _ask_job(reply, context) -> int:
    jobs=get_jobs(status="active")
    if not jobs:
        await reply("⚠️ No active jobs. Ask admin to add one.", reply_markup=kb_back())
        return ConversationHandler.END
    kb=[[InlineKeyboardButton(f"🏗️ {job_label(j)}",callback_data=f"tj_{j['id']}")] for j in jobs]
    kb.append([NAV_CANCEL])
    await reply("📍 *Step 1/4 — Select Job Site:*", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))
    return ASK_JOB

async def _ask_grade(reply, context) -> int:
    await reply(f"🧱 *Step 2/4 — Select Concrete Grade:*\nJob: `{context.user_data['job']}`",
                parse_mode="Markdown", reply_markup=kb_grades())
    return ASK_GRADE

async def _ask_truck(reply, context) -> int:
    trucks=get_trucks()
    kb=[[InlineKeyboardButton(f"🚛 {t['plate']}",callback_data=f"tp_{t['plate']}")] for t in trucks]
    kb.append([InlineKeyboardButton("✏️ Type manually",callback_data="tp_manual")])
    kb.append(nav_row("grade"))
    await reply(f"🚛 *Step 3/4 — Select Truck:*\n"
                f"Job: `{context.user_data['job']}` | Grade: `{context.user_data['grade']}`",
                parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))
    return ASK_PLATE

async def _ask_plate_ok(reply, context) -> int:
    await reply(f"⚠️ *Confirm:*\n🏗️ `{context.user_data['job']}`\n"
                f"🧱 `{context.user_data['grade']}`\n🚛 `{context.user_data['plate']}`\n\nCorrect?",
                parse_mode="Markdown", reply_markup=kb_confirm())
    return CONFIRM_TRIP

async def _ask_volume(reply, context) -> int:
    await reply(f"📦 *Step 4/4 — Volume (m³):*\n"
                f"🏗️ `{context.user_data['job']}` | 🧱 `{context.user_data['grade']}` | 🚛 `{context.user_data['plate']}`\n\n"
                "Tap a volume below, or *type the number and press send* (e.g. 7.5).",
                parse_mode="Markdown", reply_markup=kb_volumes())
    return ASK_VOLUME

async def conv_trip_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q=update.callback_query; uid=q.from_user.id; await q.answer()
    if not get_role(uid):
        await q.edit_message_text("🚫 Access denied."); return ConversationHandler.END
    context.user_data.clear()
    return await _ask_job(q.message.reply_text, context)

async def conv_trip_job(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q=update.callback_query; await q.answer()
    jid=int(q.data.replace("tj_",""))
    j=get_job(jid)
    if not j or j.get("status") != "active":
        await q.message.reply_text("⚠️ That job is no longer active."); return await _ask_job(q.message.reply_text, context)
    context.user_data["job"]=job_label(j); context.user_data["job_name"]=j["name"]; context.user_data["job_id"]=j["id"]
    return await _ask_grade(q.message.reply_text, context)

async def conv_trip_grade(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q=update.callback_query; await q.answer()
    context.user_data["grade"]=q.data.replace("grade_","")
    return await _ask_truck(q.message.reply_text, context)

async def conv_trip_plate_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q=update.callback_query; plate=q.data.replace("tp_",""); await q.answer()
    if plate=="manual":
        await q.message.reply_text("✏️ Type the truck plate:",
            reply_markup=InlineKeyboardMarkup([nav_row("plate")]))
        return ASK_PLATE_MANUAL
    context.user_data["plate"]=plate
    return await _ask_plate_ok(q.message.reply_text, context)

async def conv_trip_plate_manual(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if get_role(update.effective_user.id) not in ("admin", "operator"):
        await update.message.reply_text("🚫 Trip entry permission was removed. This operation was cancelled.")
        return ConversationHandler.END
    context.user_data["plate"]=update.message.text.strip().upper()
    return await _ask_plate_ok(update.message.reply_text, context)

async def conv_trip_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q=update.callback_query; await q.answer()
    if q.data=="plate_no":
        return await _ask_truck(q.message.reply_text, context)
    return await _ask_volume(q.message.reply_text, context)

async def conv_trip_nav(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """🔙 Back and ❌ Cancel buttons anywhere in the trip flow."""
    q=update.callback_query; await q.answer()
    reply=q.message.reply_text
    target=q.data
    needed={"tb_grade":["job"],"tb_plate":["job","grade"],"tb_volume":["job","grade","plate"]}
    if target=="tc_cancel" or any(k not in context.user_data for k in needed.get(target,[])):
        context.user_data.clear()
        await reply("❌ Trip cancelled. Nothing was saved.", reply_markup=kb_back())
        return ConversationHandler.END
    if target=="tb_job":    return await _ask_job(reply, context)
    if target=="tb_grade":  return await _ask_grade(reply, context)
    if target=="tb_plate":  return await _ask_truck(reply, context)
    if target=="tb_volume": return await _ask_volume(reply, context)
    return ConversationHandler.END

async def conv_trip_volume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    if q:
        await q.answer()
        reply = q.message.reply_text
        raw = q.data.replace("vol_", "")
    else:
        reply = update.message.reply_text
        raw = update.message.text.strip().replace(",", ".")
    if get_role(update.effective_user.id) not in ("admin", "operator"):
        await reply("🚫 Trip entry permission was removed. This operation was cancelled.")
        context.user_data.clear()
        return ConversationHandler.END
    if "job" not in context.user_data:
        await reply("⚠️ This trip was interrupted. Please tap Log Trip and start again.", reply_markup=kb_back())
        return ConversationHandler.END
    try:
        vol=float(raw.lower().replace("m3","").replace("m³","").strip())
        if vol<=0: raise ValueError
    except ValueError:
        await reply("❌ Enter a valid positive number (e.g. 7.5)", reply_markup=kb_volumes())
        return ASK_VOLUME
    context.user_data["vol"]=vol
    ud=context.user_data
    await reply(
        f"📋 *Confirm Trip*\n━━━━━━━━━━━━━━━━━━━━\n"
        f"🏗️ Job: `{ud['job']}`\n🧱 Grade: `{ud['grade']}`\n🚛 Truck: `{ud['plate']}`\n"
        f"📦 Volume: `{vol:g} m³`\n📅 Date: `{fmt_day(date.today())}`\n━━━━━━━━━━━━━━━━━━━━\n"
        "Save this trip? Materials will be deducted from stock.",
        parse_mode="Markdown", reply_markup=kb_save_trip())
    return CONFIRM_SAVE

async def conv_trip_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query; await q.answer()
    reply = q.message.reply_text
    ud = context.user_data
    if get_role(update.effective_user.id) not in ("admin", "operator"):
        await reply("🚫 Trip entry permission was removed. This operation was cancelled.")
        ud.clear(); return ConversationHandler.END
    if not all(k in ud for k in ("job", "grade", "plate", "vol")):
        await reply("⚠️ This trip was interrupted. Please tap Log Trip and start again.", reply_markup=kb_back())
        return ConversationHandler.END
    job=ud["job"]; grade=ud["grade"]; plate=ud["plate"]; vol=ud["vol"]
    log.warning(f"Trip submit: user={update.effective_user.id} job={job} grade={grade} plate={plate} vol={vol}")
    try:
        # The confirm message ID makes a double tap save only one trip.
        trip_id = await asyncio.to_thread(
            save_trip, update.effective_user.id, ud.get("job_name", job), grade, plate, vol,
            q.message.message_id, ud.get("job_id"), job)
        log.warning(f"Trip saved: id={trip_id}")
    except Exception as exc:
        log.exception("Trip save / material deduction failed")
        await reply(
            f"❌ Trip was not saved. No materials were deducted.\n\n{exc}",
            reply_markup=kb_save_trip())
        return CONFIRM_SAVE
    ud.clear()
    await reply(
        f"✅ *Trip Saved!*\n"
        f"📍 `{job}`\n"
        f"🧱 `{grade}`  🚛 `{plate}`  📦 `{vol:g} m³`\n"
        f"🕐 `{datetime.now().strftime('%H:%M')}, {fmt_day(date.today())}`",
        parse_mode="Markdown",reply_markup=kb_trip_done())
    return ConversationHandler.END

async def conv_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.message.reply_text("❌ Cancelled.")
    return ConversationHandler.END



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

    app=(Application.builder()
         .token(BOT_TOKEN)
         .concurrent_updates(False)
         .connection_pool_size(8)
         .build())

    add_job_conv=ConversationHandler(
        entry_points=[CallbackQueryHandler(conv_job_start,pattern="^add_job$")],
        states={ASK_NEW_JOB_NAME:[MessageHandler(filters.TEXT&~filters.COMMAND,conv_job_save)],
                CONFIRM_NEW_JOB:[CallbackQueryHandler(conv_job_confirm,pattern="^jobadd_(yes|edit|no)$")]},
        fallbacks=[CallbackQueryHandler(conv_job_confirm,pattern="^jobadd_no$"),CommandHandler("cancel",conv_cancel)],
        allow_reentry=True,
    )
    add_truck_conv=ConversationHandler(
        entry_points=[CallbackQueryHandler(conv_truck_start,pattern="^add_truck$")],
        states={ASK_NEW_TRUCK:[MessageHandler(filters.TEXT&~filters.COMMAND,conv_truck_save)],
                CONFIRM_NEW_TRUCK:[CallbackQueryHandler(conv_truck_confirm,pattern="^truckadd_(yes|edit|no)$")]},
        fallbacks=[CallbackQueryHandler(conv_truck_confirm,pattern="^truckadd_no$"),CommandHandler("cancel",conv_cancel)],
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

    # Then all other handlers (group 1)
    app.add_handler(TypeHandler(Update, authorization_gate), group=-1)
    app.add_handler(CommandHandler("start",cmd_start),                                              group=1)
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
    app.add_handler(CallbackQueryHandler(cb_text_report,     pattern="^rep_(daily|weekly|monthly)$"),group=1)
    app.add_handler(CallbackQueryHandler(cb_excel_report,    pattern="^exp_(daily|weekly|monthly)$"),group=1)
    app.add_handler(CallbackQueryHandler(cb_noop,            pattern="^noop$"),                        group=1)

    async def error_handler(update, context):
        log.warning(f"Error: {context.error}")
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
        app.run_polling(poll_interval=1.0, timeout=30, drop_pending_updates=True, stop_signals=None)

if __name__=="__main__":
    main()
