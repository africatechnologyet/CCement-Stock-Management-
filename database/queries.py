from datetime import datetime, timedelta
import hashlib
import asyncio
from typing import Optional
from sqlalchemy import select, func, and_, text, Float, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from config import config
from database.models import Base, User, UserRole, CementReceipt, CementConsumption, StockAdjustment, StockSettings, ManagementRecipient, AuditLog, AdjustmentType, CementGradeFactor, InviteToken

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
            async with AsyncSessionLocal() as session:
                await _seed_defaults(session)
            return
        except Exception as e:
            if attempt == retries - 1:
                raise
            print(f"DB init failed: {e}, retry in {delay}s")
            await asyncio.sleep(delay)

async def _seed_defaults(session):
    for k, v in [("low_stock_threshold", str(config.DEFAULT_LOW_STOCK_KG)), ("current_stock", "0")]:
        if not await session.scalar(select(StockSettings).where(StockSettings.key == k)):
            session.add(StockSettings(key=k, value=v))
    await session.commit()

async def _apply_stock_change(session, delta):
    """Lock the stock row, check it cannot go negative, and apply delta.

    Does not commit: the caller inserts its ledger row and commits both together,
    so a failure can never leave stock changed without a matching record.
    """
    row = await session.scalar(
        select(StockSettings).where(StockSettings.key == "current_stock").with_for_update()
    )
    if row is None:
        raise ValueError("Cement stock setting is not initialized.")
    current = float(row.value)
    new_stock = current + delta
    if new_stock < 0:
        raise ValueError(f"Insufficient stock. Available: {current:,.0f} kg")
    row.value = str(new_stock)
    row.updated_at = datetime.utcnow()
    return new_stock

async def get_setting(session, key):
    row = await session.scalar(select(StockSettings).where(StockSettings.key == key))
    return row.value if row else None

async def set_setting(session, key, value, updated_by=None):
    if key in ("current_stock","low_stock_threshold"):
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

async def add_receipt(session, storekeeper_id, supplier_name, truck_number, quantity_kg):
    if quantity_kg <= 0: raise ValueError("Quantity must be positive")
    try:
        new_stock = await _apply_stock_change(session, quantity_kg)
        r = CementReceipt(storekeeper_id=storekeeper_id, supplier_name=supplier_name, truck_number=truck_number, quantity_kg=quantity_kg, stock_after=new_stock)
        session.add(r); await session.commit()
    except Exception:
        await session.rollback(); raise
    await session.refresh(r); return r, new_stock

async def get_receipts(session, user_id=None, offset=0, limit=10):
    q = select(CementReceipt).order_by(CementReceipt.timestamp.desc()).offset(offset).limit(limit)
    if user_id: q = q.where(CementReceipt.storekeeper_id == user_id)
    return (await session.execute(q)).scalars().all()

async def get_receipts_count(session, user_id=None):
    q = select(func.count(CementReceipt.id))
    if user_id: q = q.where(CementReceipt.storekeeper_id == user_id)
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
    """Atomically deduct stock and create one idempotent source-linked ledger row."""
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
            factor = await get_active_cement_factor(session, grade)
            if factor is None:
                raise ValueError(f"No active cement factor is configured for {grade}.")
            operator = await get_user_by_telegram_id(session, telegram_user_id)
            if operator is None or not operator.is_active:
                raise ValueError("The Concrete Bot user is not registered as an active Cement Stock user.")
            quantity = float(cubic_meters) * float(factor.kg_per_m3)
            stock_row = await session.scalar(
                select(StockSettings).where(StockSettings.key == "current_stock").with_for_update()
            )
            # Recheck after taking the stock-row lock: concurrent retries for the
            # same trip serialize here, so the second request becomes a no-op.
            existing = await session.scalar(
                select(CementConsumption).where(
                    CementConsumption.source_system == source_system,
                    CementConsumption.source_trip_id == source_trip_id
                )
            )
            if existing:
                return existing, None, True
            if stock_row is None:
                raise ValueError("Cement stock setting is not initialized.")
            current_stock = float(stock_row.value)
            if quantity > current_stock:
                raise ValueError(f"Insufficient cement stock. Available: {current_stock:,.2f} kg; required: {quantity:,.2f} kg.")
            new_stock = current_stock - quantity
            stock_row.value = str(new_stock)
            stock_row.updated_at = datetime.utcnow()
            record = CementConsumption(
                operator_id=operator.id,
                quantity_kg=quantity,
                cubic_meters=float(cubic_meters),
                kg_per_m3=float(factor.kg_per_m3),
                project_name=project_name,
                concrete_grade=grade,
                stock_after=new_stock,
                note=f"Automatic deduction from {source_system} trip #{source_trip_id}",
                source_system=source_system,
                source_trip_id=source_trip_id,
                factor_version_id=factor.id
            )
            session.add(record)
            await session.flush()
        await session.refresh(record)
        return record, new_stock, False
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

async def add_adjustment(session, admin_id, adjustment_type, quantity_kg, reason):
    if quantity_kg <= 0: raise ValueError("Quantity must be positive")
    delta = quantity_kg if adjustment_type == AdjustmentType.ADD else -quantity_kg
    try:
        new_stock = await _apply_stock_change(session, delta)
        a = StockAdjustment(admin_id=admin_id, adjustment_type=adjustment_type, quantity_kg=quantity_kg, reason=reason, stock_after=new_stock)
        session.add(a); await session.commit()
    except Exception:
        await session.rollback(); raise
    await session.refresh(a); return a, new_stock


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

async def get_daily_summary(session, start_utc, end_utc):
    r = (await session.scalar(select(func.sum(CementReceipt.quantity_kg)).where(and_(CementReceipt.timestamp>=start_utc, CementReceipt.timestamp<end_utc)))) or 0.0
    c = (await session.scalar(select(func.sum(CementConsumption.quantity_kg)).where(and_(CementConsumption.timestamp>=start_utc, CementConsumption.timestamp<end_utc)))) or 0.0
    m3 = (await session.scalar(select(func.sum(CementConsumption.cubic_meters)).where(and_(CementConsumption.timestamp>=start_utc, CementConsumption.timestamp<end_utc)))) or 0.0
    add_adj = (await session.scalar(select(func.sum(StockAdjustment.quantity_kg)).where(and_(StockAdjustment.timestamp>=start_utc, StockAdjustment.timestamp<end_utc, StockAdjustment.adjustment_type==AdjustmentType.ADD)))) or 0.0
    sub_adj = (await session.scalar(select(func.sum(StockAdjustment.quantity_kg)).where(and_(StockAdjustment.timestamp>=start_utc, StockAdjustment.timestamp<end_utc, StockAdjustment.adjustment_type==AdjustmentType.DEDUCT)))) or 0.0
    cur = await get_current_stock(session)
    return {"received":r, "consumed":c, "cubic_meters":m3, "adjusted_add":add_adj, "adjusted_deduct":sub_adj, "closing_stock":cur}

async def get_monthly_summary(session, year, month):
    start = datetime(year, month, 1)
    end = datetime(year+1,1,1) if month==12 else datetime(year, month+1, 1)
    r = (await session.scalar(select(func.sum(CementReceipt.quantity_kg)).where(and_(CementReceipt.timestamp>=start, CementReceipt.timestamp<end)))) or 0.0
    c = (await session.scalar(select(func.sum(CementConsumption.quantity_kg)).where(and_(CementConsumption.timestamp>=start, CementConsumption.timestamp<end)))) or 0.0
    m3 = (await session.scalar(select(func.sum(CementConsumption.cubic_meters)).where(and_(CementConsumption.timestamp>=start, CementConsumption.timestamp<end)))) or 0.0
    add_adj = (await session.scalar(select(func.sum(StockAdjustment.quantity_kg)).where(and_(StockAdjustment.timestamp>=start, StockAdjustment.timestamp<end, StockAdjustment.adjustment_type==AdjustmentType.ADD)))) or 0.0
    sub_adj = (await session.scalar(select(func.sum(StockAdjustment.quantity_kg)).where(and_(StockAdjustment.timestamp>=start, StockAdjustment.timestamp<end, StockAdjustment.adjustment_type==AdjustmentType.DEDUCT)))) or 0.0
    cur = await get_current_stock(session)
    return {"year":year,"month":month,"received":r,"consumed":c,"cubic_meters":m3,"adjusted_add":add_adj,"adjusted_deduct":sub_adj,"closing_stock":cur}

async def get_monthly_details(session, year, month):
    start = datetime(year, month, 1)
    end = datetime(year+1,1,1) if month==12 else datetime(year, month+1, 1)
    receipts = (await session.execute(select(CementReceipt).where(and_(CementReceipt.timestamp>=start, CementReceipt.timestamp<end)).order_by(CementReceipt.timestamp))).scalars().all()
    consumptions = (await session.execute(select(CementConsumption).where(and_(CementConsumption.timestamp>=start, CementConsumption.timestamp<end)).order_by(CementConsumption.timestamp))).scalars().all()
    return {"receipts":receipts, "consumptions":consumptions, "year":year, "month":month}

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

async def get_last_low_stock_alert(session):
    v = await get_setting(session, "last_low_stock_alert")
    return datetime.fromisoformat(v) if v else None

async def set_last_low_stock_alert(session, dt):
    if dt is None:
        row = await session.scalar(select(StockSettings).where(StockSettings.key == "last_low_stock_alert"))
        if row: await session.delete(row); await session.commit()
    else:
        await set_setting(session, "last_low_stock_alert", dt.isoformat())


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
