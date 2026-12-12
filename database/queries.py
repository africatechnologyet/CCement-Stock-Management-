from datetime import datetime, timedelta
import hashlib
import asyncio
from typing import Optional
from sqlalchemy import select, func, and_, text, Float, update, inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from config import config
from database.models import Base, User, UserRole, CementReceipt, CementConsumption, StockAdjustment, StockSettings, ManagementRecipient, AuditLog, AdjustmentType, CementGradeFactor, InviteToken, MixDesignFactor, MaterialConsumption
from utils import materials as M

_db_url = config.DATABASE_URL
if _db_url.startswith("postgresql://") and "+asyncpg" not in _db_url:
    _db_url = _db_url.replace("postgresql://", "postgresql+asyncpg://", 1)

if _db_url.startswith("postgresql+asyncpg://"):
    engine = create_async_engine(_db_url, echo=False, pool_size=config.DB_POOL_SIZE, max_overflow=config.DB_MAX_OVERFLOW, pool_pre_ping=True)
else:
    engine = create_async_engine(_db_url, echo=False)

AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

async def init_db(retries=5, delay=2):
    for attempt in range(retries):
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                await conn.run_sync(_add_missing_columns)
            async with AsyncSessionLocal() as session:
                await _seed_defaults(session)
            return
        except Exception as e:
            if attempt == retries - 1:
                raise
            print(f"DB init failed: {e}, retry in {delay}s")
            await asyncio.sleep(delay)

# Columns added after the first release. Existing rows are cement history.
_NEW_COLUMNS = [
    ("receipts", "material", "VARCHAR(20) NOT NULL DEFAULT 'cement'"),
    ("stock_adjustments", "material", "VARCHAR(20) NOT NULL DEFAULT 'cement'"),
]

def _add_missing_columns(sync_conn):
    insp = sa_inspect(sync_conn)
    for table, column, ddl in _NEW_COLUMNS:
        existing = {c["name"] for c in insp.get_columns(table)}
        if column not in existing:
            sync_conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))

async def _seed_defaults(session):
    defaults = [("low_stock_threshold", str(config.DEFAULT_LOW_STOCK_KG)), ("current_stock", "0"),
                (M.ADMIXTURE_SG_KEY, str(M.DEFAULT_ADMIXTURE_SG))]
    for key in M.NON_CEMENT_KEYS:
        defaults.append((M.MATERIALS[key]["stock_key"], "0"))
        defaults.append((M.MATERIALS[key]["threshold_key"], str(M.DEFAULT_THRESHOLDS[key])))
    for k, v in defaults:
        if not await session.scalar(select(StockSettings).where(StockSettings.key == k)):
            session.add(StockSettings(key=k, value=v))
    await session.commit()
    await _seed_mix_design(session)

async def _seed_mix_design(session):
    """Load the approved mix design for any grade/material that has no active value.

    Values an administrator has already set are never overwritten.
    """
    for grade, row in M.APPROVED_MIX_DESIGN.items():
        if await get_active_cement_factor(session, grade) is None:
            session.add(CementGradeFactor(concrete_grade=grade, kg_per_m3=row["cement"], is_active=True, created_by=0))
        for mat in M.NON_CEMENT_KEYS:
            exists = await session.scalar(select(MixDesignFactor.id).where(
                MixDesignFactor.concrete_grade == grade, MixDesignFactor.material == mat,
                MixDesignFactor.is_active == True))
            if not exists:
                session.add(MixDesignFactor(concrete_grade=grade, material=mat, qty_per_m3=row[mat], is_active=True, created_by=0))
    await session.commit()

async def _apply_stock_change(session, delta, key="current_stock", material="cement"):
    """Lock one material's stock row, check it cannot go negative, and apply delta.

    Does not commit: the caller inserts its ledger row and commits both together,
    so a failure can never leave stock changed without a matching record.
    """
    row = await session.scalar(
        select(StockSettings).where(StockSettings.key == key).with_for_update()
    )
    if row is None:
        raise ValueError(f"{M.label(material)} stock setting is not initialized.")
    current = float(row.value)
    new_stock = current + delta
    if new_stock < -1e-9:
        raise ValueError(f"Insufficient {M.label(material)} stock. Available: {M.fmt_qty(current, material)}")
    row.value = str(new_stock)
    row.updated_at = datetime.utcnow()
    return new_stock

async def get_setting(session, key):
    row = await session.scalar(select(StockSettings).where(StockSettings.key == key))
    return row.value if row else None

async def set_setting(session, key, value, updated_by=None):
    numeric = {M.ADMIXTURE_SG_KEY} | {M.MATERIALS[k]["stock_key"] for k in M.MATERIAL_KEYS} | {M.MATERIALS[k]["threshold_key"] for k in M.MATERIAL_KEYS}
    if key in numeric:
        try: float(value)
        except: raise ValueError(f"{key} must be numeric")
    row = await session.scalar(select(StockSettings).where(StockSettings.key == key))
    if row:
        row.value = value; row.updated_at = datetime.utcnow(); row.updated_by = updated_by
    else:
        session.add(StockSettings(key=key, value=value, updated_by=updated_by))
    await session.commit()

async def get_current_stock(session):
    v = await get_setting(session, "current_stock")
    return float(v) if v else 0.0

async def get_low_stock_threshold(session):
    v = await get_setting(session, "low_stock_threshold")
    return float(v) if v else config.DEFAULT_LOW_STOCK_KG

async def get_material_stock(session, material):
    v = await get_setting(session, M.MATERIALS[material]["stock_key"])
    return float(v) if v else 0.0

async def get_material_threshold(session, material):
    v = await get_setting(session, M.MATERIALS[material]["threshold_key"])
    if v:
        return float(v)
    return config.DEFAULT_LOW_STOCK_KG if material == "cement" else M.DEFAULT_THRESHOLDS[material]

async def get_settings_map(session, keys):
    """Read many settings in one query."""
    rows = (await session.execute(select(StockSettings.key, StockSettings.value).where(StockSettings.key.in_(list(keys))))).all()
    return {k: v for k, v in rows}

async def get_all_stocks(session):
    """{material: (balance, minimum level)} in display order — one query."""
    keys = [M.MATERIALS[m][k] for m in M.MATERIAL_KEYS for k in ("stock_key", "threshold_key")]
    vals = await get_settings_map(session, keys)
    out = {}
    for m in M.MATERIAL_KEYS:
        stock = vals.get(M.MATERIALS[m]["stock_key"])
        thr = vals.get(M.MATERIALS[m]["threshold_key"])
        default = config.DEFAULT_LOW_STOCK_KG if m == "cement" else M.DEFAULT_THRESHOLDS[m]
        out[m] = (float(stock) if stock else 0.0, float(thr) if thr else default)
    return out

async def get_admixture_sg(session):
    v = await get_setting(session, M.ADMIXTURE_SG_KEY)
    try:
        sg = float(v)
        return sg if sg > 0 else M.DEFAULT_ADMIXTURE_SG
    except (TypeError, ValueError):
        return M.DEFAULT_ADMIXTURE_SG

async def get_user_by_telegram_id(session, tid):
    return await session.scalar(select(User).where(User.telegram_id == tid))

async def create_user(session, telegram_id, full_name, role, username=None, created_by=None):
    u = User(telegram_id=telegram_id, full_name=full_name, role=role, username=username, created_by=created_by)
    session.add(u); await session.commit(); await session.refresh(u); return u

async def get_all_users(session):
    return (await session.execute(select(User).order_by(User.created_at))).scalars().all()

async def deactivate_user(session, tid):
    u = await get_user_by_telegram_id(session, tid)
    if u: u.is_active = False; await session.commit(); return True
    return False

async def update_user_role(session, tid, role):
    u = await get_user_by_telegram_id(session, tid)
    if u: u.role = role; await session.commit(); return True
    return False

async def add_receipt(session, storekeeper_id, supplier_name, truck_number, quantity_kg, material="cement"):
    if material not in M.MATERIALS: raise ValueError("Unknown material")
    if quantity_kg <= 0: raise ValueError("Quantity must be positive")
    try:
        new_stock = await _apply_stock_change(session, quantity_kg, M.MATERIALS[material]["stock_key"], material)
        r = CementReceipt(storekeeper_id=storekeeper_id, supplier_name=supplier_name, truck_number=truck_number, quantity_kg=quantity_kg, stock_after=new_stock, material=material)
        session.add(r); await session.commit()
    except Exception:
        await session.rollback(); raise
    await session.refresh(r); return r, new_stock

async def get_receipts(session, user_id=None, offset=0, limit=10, material=None):
    q = select(CementReceipt).order_by(CementReceipt.timestamp.desc()).offset(offset).limit(limit)
    if user_id: q = q.where(CementReceipt.storekeeper_id == user_id)
    if material: q = q.where(CementReceipt.material == material)
    return (await session.execute(q)).scalars().all()

async def get_receipts_count(session, user_id=None, material=None):
    q = select(func.count(CementReceipt.id))
    if user_id: q = q.where(CementReceipt.storekeeper_id == user_id)
    if material: q = q.where(CementReceipt.material == material)
    return await session.scalar(q) or 0

async def add_consumption(session, operator_id, quantity_kg, cubic_meters=None, kg_per_m3=None, project_name=None, concrete_grade=None):
    if quantity_kg <= 0: raise ValueError("Quantity must be positive")
    try:
        new_stock = await _apply_stock_change(session, -quantity_kg)
        c = CementConsumption(operator_id=operator_id, quantity_kg=quantity_kg, cubic_meters=cubic_meters, kg_per_m3=kg_per_m3, project_name=project_name, concrete_grade=concrete_grade, stock_after=new_stock)
        session.add(c); await session.commit()
    except Exception:
        await session.rollback(); raise
    await session.refresh(c); return c, new_stock


async def add_external_trip_consumption(
    session, source_system, source_trip_id, telegram_user_id,
    project_name, concrete_grade, cubic_meters
):
    """Atomically deduct every material for one trip and write idempotent ledger rows.

    Cement goes to `consumption` (unchanged); the other materials go to
    `material_consumption`. Any shortage rolls back the whole trip deduction.
    """
    if not source_system or len(source_system) > 50:
        raise ValueError("Invalid source system.")
    if not isinstance(source_trip_id, int) or source_trip_id <= 0:
        raise ValueError("Invalid source trip ID.")
    if not isinstance(cubic_meters, (int, float)) or cubic_meters <= 0:
        raise ValueError("Concrete volume must be positive.")
    grade = concrete_grade.strip().upper()
    try:
        async with session.begin():
            existing = await session.scalar(
                select(CementConsumption).where(
                    CementConsumption.source_system == source_system,
                    CementConsumption.source_trip_id == source_trip_id
                )
            )
            if existing:
                return existing, None, True
            operator = await get_user_by_telegram_id(session, telegram_user_id)
            if operator is None or not operator.is_active:
                raise ValueError("The Concrete Bot user is not registered as an active Cement Stock user.")
            design = await get_grade_design(session, grade)
            missing = [M.label(m) for m in M.MATERIAL_KEYS if m not in design]
            if missing:
                raise ValueError(f"Mix design for {grade} is incomplete (missing: {', '.join(missing)}). Ask an administrator.")
            # Lock every stock row in a fixed order before checking any balance.
            rows = {}
            for mat in M.MATERIAL_KEYS:
                row = await session.scalar(
                    select(StockSettings).where(StockSettings.key == M.MATERIALS[mat]["stock_key"]).with_for_update())
                if row is None:
                    raise ValueError(f"{M.label(mat)} stock setting is not initialized.")
                rows[mat] = row
            existing = await session.scalar(
                select(CementConsumption).where(
                    CementConsumption.source_system == source_system,
                    CementConsumption.source_trip_id == source_trip_id
                )
            )
            if existing:
                return existing, None, True
            need = {m: float(cubic_meters) * design[m]["per_m3"] for m in M.MATERIAL_KEYS}
            short = [m for m in M.MATERIAL_KEYS if need[m] > float(rows[m].value) + 1e-9]
            if short:
                raise ValueError("Insufficient stock: " + "; ".join(
                    f"{M.label(m)} needs {M.fmt_qty(need[m], m)}, available {M.fmt_qty(float(rows[m].value), m)}" for m in short))
            balances = {}
            for mat in M.MATERIAL_KEYS:
                balances[mat] = float(rows[mat].value) - need[mat]
                rows[mat].value = str(balances[mat])
                rows[mat].updated_at = datetime.utcnow()
            note = f"Automatic deduction from {source_system} trip #{source_trip_id}"
            record = CementConsumption(
                operator_id=operator.id, quantity_kg=need["cement"], cubic_meters=float(cubic_meters),
                kg_per_m3=design["cement"]["per_m3"], project_name=project_name, concrete_grade=grade,
                stock_after=balances["cement"], note=note, source_system=source_system,
                source_trip_id=source_trip_id, factor_version_id=design["cement"]["id"])
            session.add(record)
            for mat in M.NON_CEMENT_KEYS:
                session.add(MaterialConsumption(
                    operator_id=operator.id, material=mat, quantity=need[mat], qty_per_m3=design[mat]["per_m3"],
                    cubic_meters=float(cubic_meters), project_name=project_name, concrete_grade=grade,
                    stock_after=balances[mat], note=note, source_system=source_system,
                    source_trip_id=source_trip_id, factor_version_id=design[mat]["id"]))
            await session.flush()
        await session.refresh(record)
        return record, balances["cement"], False
    except Exception:
        await session.rollback()
        raise

async def get_consumptions(session, user_id=None, offset=0, limit=10):
    q = select(CementConsumption).order_by(CementConsumption.timestamp.desc()).offset(offset).limit(limit)
    if user_id: q = q.where(CementConsumption.operator_id == user_id)
    return (await session.execute(q)).scalars().all()

async def get_consumptions_count(session, user_id=None):
    q = select(func.count(CementConsumption.id))
    if user_id: q = q.where(CementConsumption.operator_id == user_id)
    return await session.scalar(q) or 0

async def add_adjustment(session, admin_id, adjustment_type, quantity_kg, reason, material="cement"):
    if material not in M.MATERIALS: raise ValueError("Unknown material")
    if quantity_kg <= 0: raise ValueError("Quantity must be positive")
    delta = quantity_kg if adjustment_type == AdjustmentType.ADD else -quantity_kg
    try:
        new_stock = await _apply_stock_change(session, delta, M.MATERIALS[material]["stock_key"], material)
        a = StockAdjustment(admin_id=admin_id, adjustment_type=adjustment_type, quantity_kg=quantity_kg, reason=reason, stock_after=new_stock, material=material)
        session.add(a); await session.commit()
    except Exception:
        await session.rollback(); raise
    await session.refresh(a); return a, new_stock

async def get_adjustments(session, offset=0, limit=10, material=None):
    q = select(StockAdjustment).order_by(StockAdjustment.timestamp.desc()).offset(offset).limit(limit)
    if material: q = q.where(StockAdjustment.material == material)
    return (await session.execute(q)).scalars().all()

async def get_adjustments_count(session, material=None):
    q = select(func.count(StockAdjustment.id))
    if material: q = q.where(StockAdjustment.material == material)
    return await session.scalar(q) or 0

async def get_material_usage(session, material, user_id=None, offset=0, limit=10):
    """Uniform usage rows for any material: (id, timestamp, quantity, m3, grade, project, stock_after)."""
    if material == "cement":
        rows = await get_consumptions(session, user_id=user_id, offset=offset, limit=limit)
        return [dict(id=r.id, timestamp=r.timestamp, quantity=r.quantity_kg, m3=r.cubic_meters, per_m3=r.kg_per_m3,
                     grade=r.concrete_grade, project=r.project_name, stock_after=r.stock_after) for r in rows]
    q = select(MaterialConsumption).where(MaterialConsumption.material == material).order_by(MaterialConsumption.timestamp.desc()).offset(offset).limit(limit)
    if user_id: q = q.where(MaterialConsumption.operator_id == user_id)
    rows = (await session.execute(q)).scalars().all()
    return [dict(id=r.id, timestamp=r.timestamp, quantity=r.quantity, m3=r.cubic_meters, per_m3=r.qty_per_m3,
                 grade=r.concrete_grade, project=r.project_name, stock_after=r.stock_after) for r in rows]

async def get_material_usage_count(session, material, user_id=None):
    if material == "cement":
        return await get_consumptions_count(session, user_id=user_id)
    q = select(func.count(MaterialConsumption.id)).where(MaterialConsumption.material == material)
    if user_id: q = q.where(MaterialConsumption.operator_id == user_id)
    return await session.scalar(q) or 0


async def get_active_cement_factors(session):
    stmt = select(CementGradeFactor).where(CementGradeFactor.is_active == True).order_by(CementGradeFactor.concrete_grade)
    return (await session.execute(stmt)).scalars().all()

async def get_active_cement_factor(session, concrete_grade):
    stmt = select(CementGradeFactor).where(
        CementGradeFactor.concrete_grade == concrete_grade.upper(),
        CementGradeFactor.is_active == True
    ).order_by(CementGradeFactor.created_at.desc(), CementGradeFactor.id.desc())
    return await session.scalar(stmt)


async def calculate_cement_quantity(session, concrete_grade, cubic_meters):
    if not isinstance(cubic_meters, (int, float)) or cubic_meters <= 0:
        raise ValueError("Concrete volume must be positive.")
    factor = await get_active_cement_factor(session, concrete_grade)
    if factor is None:
        raise ValueError(f"No active cement factor is configured for {concrete_grade}. Ask an administrator to configure it.")
    return float(factor.kg_per_m3), float(cubic_meters) * float(factor.kg_per_m3)

async def set_cement_grade_factor(session, concrete_grade, kg_per_m3, admin_telegram_id):
    grade = concrete_grade.strip().upper()
    if not grade or not grade.startswith("C") or not grade[1:].isdigit():
        raise ValueError("Enter a valid grade such as C25.")
    if not isinstance(kg_per_m3, (int, float)) or not 0 < kg_per_m3 <= 2000:
        raise ValueError("Factor must be a positive number no greater than 2,000 kg/m3.")
    # Serialize edits for a grade on PostgreSQL; SQLite development remains functional.
    if session.bind and session.bind.dialect.name == "postgresql":
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:grade))"), {"grade": grade})
    previous = await get_active_cement_factor(session, grade)
    old_value = previous.kg_per_m3 if previous else None
    if previous:
        previous.is_active = False
    current = CementGradeFactor(
        concrete_grade=grade,
        kg_per_m3=float(kg_per_m3),
        is_active=True,
        created_by=admin_telegram_id
    )
    session.add(current)
    await session.flush()
    await session.commit()
    await session.refresh(current)
    return old_value, current


# ========== MIX DESIGN (all materials) ==========
async def get_active_mix_factor(session, grade, material):
    if material == "cement":
        return await get_active_cement_factor(session, grade)
    stmt = select(MixDesignFactor).where(
        MixDesignFactor.concrete_grade == grade.upper(), MixDesignFactor.material == material,
        MixDesignFactor.is_active == True
    ).order_by(MixDesignFactor.created_at.desc(), MixDesignFactor.id.desc())
    return await session.scalar(stmt)

def _grade_sort_key(grade):
    digits = "".join(ch for ch in grade if ch.isdigit())
    return (int(digits) if digits else 0, grade)

async def get_mix_design(session):
    """{grade: {material: {"design": approved value (kg/m³), "per_m3": stock units per m³, "id": version}}}.

    Admixture per_m3 is litres (design kg ÷ specific gravity); everything else is kg.
    """
    sg = await get_admixture_sg(session)
    design = {}
    for f in await get_active_cement_factors(session):
        design.setdefault(f.concrete_grade, {})["cement"] = {"design": float(f.kg_per_m3), "per_m3": float(f.kg_per_m3), "id": f.id}
    rows = (await session.execute(select(MixDesignFactor).where(MixDesignFactor.is_active == True)
                                  .order_by(MixDesignFactor.created_at, MixDesignFactor.id))).scalars().all()
    for f in rows:
        if f.material not in M.MATERIALS:
            continue
        per = float(f.qty_per_m3) / sg if f.material == "admixture" else float(f.qty_per_m3)
        design.setdefault(f.concrete_grade, {})[f.material] = {"design": float(f.qty_per_m3), "per_m3": per, "id": f.id}
    return {g: design[g] for g in sorted(design, key=_grade_sort_key)}

async def get_grade_design(session, grade):
    return (await get_mix_design(session)).get(grade.upper(), {})

async def get_complete_grades(session):
    """Grades that have an active value for every stocked material."""
    return [g for g, d in (await get_mix_design(session)).items() if all(m in d for m in M.MATERIAL_KEYS)]

async def set_mix_factor(session, concrete_grade, material, qty_per_m3, admin_telegram_id):
    """Versioned update of one grade/material value. Returns (old_value, new_row)."""
    if material not in M.MATERIALS:
        raise ValueError("Unknown material.")
    if material == "cement":
        return await set_cement_grade_factor(session, concrete_grade, qty_per_m3, admin_telegram_id)
    grade = concrete_grade.strip().upper()
    if not grade or not grade.startswith("C") or not grade[1:].isdigit():
        raise ValueError("Enter a valid grade such as C25.")
    if not isinstance(qty_per_m3, (int, float)) or not 0 <= qty_per_m3 <= 3000:
        raise ValueError("Value must be between 0 and 3,000 kg/m3.")
    if session.bind and session.bind.dialect.name == "postgresql":
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"{grade}:{material}"})
    previous = await get_active_mix_factor(session, grade, material)
    old_value = previous.qty_per_m3 if previous else None
    if previous:
        previous.is_active = False
    current = MixDesignFactor(concrete_grade=grade, material=material, qty_per_m3=float(qty_per_m3),
                              is_active=True, created_by=admin_telegram_id)
    session.add(current)
    await session.flush()
    await session.commit()
    await session.refresh(current)
    return old_value, current

async def get_producible_volumes(session):
    """Estimated m³ each approved grade can still produce from current stock.

    Returns (rows, stocks) where rows = [(grade, m3, limiting_material)].
    A material with zero dosage for a grade never limits it.
    """
    stocks = {m: v[0] for m, v in (await get_all_stocks(session)).items()}
    rows = []
    for grade, d in (await get_mix_design(session)).items():
        if not all(m in d for m in M.MATERIAL_KEYS):
            continue
        best, limiting = None, None
        for mat in M.MATERIAL_KEYS:
            per = d[mat]["per_m3"]
            if per <= 0:
                continue
            m3 = max(stocks[mat], 0.0) / per
            if best is None or m3 < best:
                best, limiting = m3, mat
        if best is not None:
            rows.append((grade, best, limiting))
    return rows, stocks

async def get_daily_summary(session, start_utc, end_utc):
    r = (await session.scalar(select(func.sum(CementReceipt.quantity_kg)).where(and_(CementReceipt.material=="cement", CementReceipt.timestamp>=start_utc, CementReceipt.timestamp<end_utc)))) or 0.0
    c = (await session.scalar(select(func.sum(CementConsumption.quantity_kg)).where(and_(CementConsumption.timestamp>=start_utc, CementConsumption.timestamp<end_utc)))) or 0.0
    m3 = (await session.scalar(select(func.sum(CementConsumption.cubic_meters)).where(and_(CementConsumption.timestamp>=start_utc, CementConsumption.timestamp<end_utc)))) or 0.0
    add_adj = (await session.scalar(select(func.sum(StockAdjustment.quantity_kg)).where(and_(StockAdjustment.timestamp>=start_utc, StockAdjustment.timestamp<end_utc, StockAdjustment.material=="cement", StockAdjustment.adjustment_type==AdjustmentType.ADD)))) or 0.0
    sub_adj = (await session.scalar(select(func.sum(StockAdjustment.quantity_kg)).where(and_(StockAdjustment.timestamp>=start_utc, StockAdjustment.timestamp<end_utc, StockAdjustment.material=="cement", StockAdjustment.adjustment_type==AdjustmentType.DEDUCT)))) or 0.0
    cur = await get_current_stock(session)
    return {"received":r, "consumed":c, "cubic_meters":m3, "adjusted_add":add_adj, "adjusted_deduct":sub_adj, "closing_stock":cur}

async def get_monthly_summary(session, year, month):
    start = datetime(year, month, 1)
    end = datetime(year+1,1,1) if month==12 else datetime(year, month+1, 1)
    r = (await session.scalar(select(func.sum(CementReceipt.quantity_kg)).where(and_(CementReceipt.material=="cement", CementReceipt.timestamp>=start, CementReceipt.timestamp<end)))) or 0.0
    c = (await session.scalar(select(func.sum(CementConsumption.quantity_kg)).where(and_(CementConsumption.timestamp>=start, CementConsumption.timestamp<end)))) or 0.0
    m3 = (await session.scalar(select(func.sum(CementConsumption.cubic_meters)).where(and_(CementConsumption.timestamp>=start, CementConsumption.timestamp<end)))) or 0.0
    add_adj = (await session.scalar(select(func.sum(StockAdjustment.quantity_kg)).where(and_(StockAdjustment.timestamp>=start, StockAdjustment.timestamp<end, StockAdjustment.material=="cement", StockAdjustment.adjustment_type==AdjustmentType.ADD)))) or 0.0
    sub_adj = (await session.scalar(select(func.sum(StockAdjustment.quantity_kg)).where(and_(StockAdjustment.timestamp>=start, StockAdjustment.timestamp<end, StockAdjustment.material=="cement", StockAdjustment.adjustment_type==AdjustmentType.DEDUCT)))) or 0.0
    cur = await get_current_stock(session)
    return {"year":year,"month":month,"received":r,"consumed":c,"cubic_meters":m3,"adjusted_add":add_adj,"adjusted_deduct":sub_adj,"closing_stock":cur}

async def get_period_cubic_meters(session, start, end):
    return (await session.scalar(select(func.sum(CementConsumption.cubic_meters)).where(and_(
        CementConsumption.timestamp >= start, CementConsumption.timestamp < end)))) or 0.0

async def get_material_period_summary(session, start, end):
    """{material: {received, consumed, adjusted_add, adjusted_deduct, closing}} for [start, end).

    Four grouped queries plus one settings read, whatever the number of materials.
    """
    rec = dict((await session.execute(
        select(CementReceipt.material, func.sum(CementReceipt.quantity_kg))
        .where(and_(CementReceipt.timestamp >= start, CementReceipt.timestamp < end))
        .group_by(CementReceipt.material))).all())
    cem = (await session.scalar(select(func.sum(CementConsumption.quantity_kg)).where(and_(
        CementConsumption.timestamp >= start, CementConsumption.timestamp < end)))) or 0.0
    used = dict((await session.execute(
        select(MaterialConsumption.material, func.sum(MaterialConsumption.quantity))
        .where(and_(MaterialConsumption.timestamp >= start, MaterialConsumption.timestamp < end))
        .group_by(MaterialConsumption.material))).all())
    adj = {}
    for mat, typ, total in (await session.execute(
            select(StockAdjustment.material, StockAdjustment.adjustment_type, func.sum(StockAdjustment.quantity_kg))
            .where(and_(StockAdjustment.timestamp >= start, StockAdjustment.timestamp < end))
            .group_by(StockAdjustment.material, StockAdjustment.adjustment_type))).all():
        adj[(mat, typ)] = total or 0.0
    stocks = await get_all_stocks(session)
    out = {}
    for mat in M.MATERIAL_KEYS:
        out[mat] = {"received": rec.get(mat) or 0.0,
                    "consumed": cem if mat == "cement" else (used.get(mat) or 0.0),
                    "adjusted_add": adj.get((mat, AdjustmentType.ADD), 0.0),
                    "adjusted_deduct": adj.get((mat, AdjustmentType.DEDUCT), 0.0),
                    "closing": stocks[mat][0]}
    return out

async def get_monthly_details(session, year, month):
    start = datetime(year, month, 1)
    end = datetime(year+1,1,1) if month==12 else datetime(year, month+1, 1)
    receipts = (await session.execute(select(CementReceipt).where(and_(CementReceipt.timestamp>=start, CementReceipt.timestamp<end)).order_by(CementReceipt.timestamp))).scalars().all()
    consumptions = (await session.execute(select(CementConsumption).where(and_(CementConsumption.timestamp>=start, CementConsumption.timestamp<end)).order_by(CementConsumption.timestamp))).scalars().all()
    material_usage = (await session.execute(select(MaterialConsumption).where(and_(MaterialConsumption.timestamp>=start, MaterialConsumption.timestamp<end)).order_by(MaterialConsumption.timestamp, MaterialConsumption.id))).scalars().all()
    adjustments = (await session.execute(select(StockAdjustment).where(and_(StockAdjustment.timestamp>=start, StockAdjustment.timestamp<end)).order_by(StockAdjustment.timestamp))).scalars().all()
    return {"receipts":receipts, "consumptions":consumptions, "material_usage":material_usage, "adjustments":adjustments, "year":year, "month":month}

async def add_recipient(session, telegram_id, label, is_group=False, added_by=None):
    existing = await session.scalar(select(ManagementRecipient).where(ManagementRecipient.telegram_id == telegram_id))
    if existing: existing.label=label; existing.is_group=is_group; existing.is_active=True; await session.commit(); return existing
    r = ManagementRecipient(telegram_id=telegram_id, label=label, is_group=is_group, is_active=True, added_by=added_by)
    session.add(r); await session.commit(); await session.refresh(r); return r

async def get_active_recipients(session):
    return (await session.execute(select(ManagementRecipient).where(ManagementRecipient.is_active == True))).scalars().all()

async def remove_recipient(session, telegram_id):
    r = await session.scalar(select(ManagementRecipient).where(ManagementRecipient.telegram_id == telegram_id))
    if r: r.is_active = False; await session.commit(); return True
    return False

async def list_recipients(session):
    return (await session.execute(select(ManagementRecipient))).scalars().all()

async def add_audit_log(session, telegram_id, action, details=None, user_id=None):
    session.add(AuditLog(user_id=user_id, telegram_id=telegram_id, action=action, details=details))
    await session.commit()

async def get_audit_logs(session, offset=0, limit=20):
    return (await session.execute(select(AuditLog).order_by(AuditLog.timestamp.desc()).offset(offset).limit(limit))).scalars().all()

async def get_audit_logs_count(session):
    return await session.scalar(select(func.count(AuditLog.id))) or 0

async def get_last_low_stock_alert(session, material="cement"):
    v = await get_setting(session, M.MATERIALS[material]["alert_key"])
    return datetime.fromisoformat(v) if v else None

async def set_last_low_stock_alert(session, dt, material="cement"):
    key = M.MATERIALS[material]["alert_key"]
    if dt is None:
        row = await session.scalar(select(StockSettings).where(StockSettings.key == key))
        if row: await session.delete(row); await session.commit()
    else:
        await set_setting(session, key, dt.isoformat())


# ========== ROLE INVITATIONS ==========
def _invite_digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()

async def create_invite(session, token, role, created_by, expires_at):
    invite = InviteToken(token_hash=_invite_digest(token), role=role, created_by=created_by, expires_at=expires_at)
    session.add(invite)
    await session.commit()
    return invite

async def redeem_invite(session, token, telegram_id, full_name, username=None):
    """Atomically redeem one valid invitation and register its Telegram user."""
    async with session.begin():
        invite = await session.scalar(
            select(InviteToken).where(InviteToken.token_hash == _invite_digest(token)).with_for_update()
        )
        now = datetime.utcnow()
        if invite is None or invite.revoked_at is not None or invite.used_at is not None or invite.expires_at <= now:
            return None, "invalid"
        existing = await get_user_by_telegram_id(session, telegram_id)
        if existing is not None:
            return None, "registered"
        user = User(telegram_id=telegram_id, full_name=full_name, username=username, role=invite.role, created_by=invite.created_by)
        session.add(user)
        invite.used_by = telegram_id
        invite.used_at = now
        await session.flush()
        return invite.role, "ok"
