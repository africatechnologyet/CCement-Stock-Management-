"""Development tests for atomic stock changes. Run against a throwaway database only."""
import asyncio
import os
import sys
from pathlib import Path
from sqlalchemy import select, func

# Run against a throwaway database only. CI supplies DATABASE_URL.
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://cementtest:cementtest@127.0.0.1:5432/cement_dev")

from database import queries as q
from database.models import CementConsumption, StockAdjustment, StockSettings, UserRole, CementReceipt
from database.queries import AsyncSessionLocal, engine

results = []

def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""))

async def stock():
    async with AsyncSessionLocal() as s:
        return await q.get_current_stock(s)

async def count(model):
    async with AsyncSessionLocal() as s:
        return await s.scalar(select(func.count(model.id))) or 0

async def main():
    async with engine.begin() as conn:
        await conn.exec_driver_sql("DROP SCHEMA public CASCADE")
        await conn.exec_driver_sql("CREATE SCHEMA public")
    await q.init_db()
    async with AsyncSessionLocal() as s:
        op = await q.create_user(s, 1001, "Operator", UserRole.OPERATOR)
        sk = await q.create_user(s, 1002, "Storekeeper", UserRole.STOREKEEPER)
        op_id, sk_id = op.id, sk.id

    async with AsyncSessionLocal() as s:
        await q.add_receipt(s, sk_id, "Supplier", "T-1", 1000)
    check("receipt adds stock", await stock() == 1000, f"stock={await stock()}")

    async with AsyncSessionLocal() as s:
        await q.add_consumption(s, op_id, 300)
    check("manual consumption deducts", await stock() == 700, f"stock={await stock()}")
    check("manual consumption writes ledger row", await count(CementConsumption) == 1)

    before = await count(CementConsumption)
    try:
        async with AsyncSessionLocal() as s:
            await q.add_consumption(s, op_id, 800)
        check("overdraw is rejected", False, "no error raised")
    except ValueError as e:
        check("overdraw is rejected", True, str(e))
    check("rejected overdraw leaves stock unchanged", await stock() == 700, f"stock={await stock()}")
    check("rejected overdraw writes no ledger row", await count(CementConsumption) == before)

    # Failure after the stock change: the DB rejects the ledger row (too-long project name).
    # Stock must roll back with it.
    before_stock = await stock()
    try:
        async with AsyncSessionLocal() as s:
            await q.add_consumption(s, op_id, 50, project_name="x" * 500)
        check("forced ledger failure raises", False)
    except Exception:
        check("forced ledger failure raises", True)
    check("ledger failure rolls back stock change", await stock() == before_stock,
          f"before={before_stock} after={await stock()}")
    check("ledger failure writes no ledger row", await count(CementConsumption) == before)

    # Concurrency: 10 simultaneous deductions of 100 kg against 700 kg.
    # Exactly 7 may succeed; stock must never go negative.
    async def one():
        try:
            async with AsyncSessionLocal() as s:
                await q.add_consumption(s, op_id, 100)
            return True
        except ValueError:
            return False
    before_rows = await count(CementConsumption)
    outcomes = await asyncio.gather(*[one() for _ in range(10)])
    ok = sum(outcomes)
    final = await stock()
    check("concurrent deductions never overdraw", final >= 0, f"final={final}")
    check("concurrent deductions match stock arithmetic", abs(final - (700 - 100 * ok)) < 1e-6,
          f"successes={ok} final={final}")
    check("one ledger row per successful deduction", await count(CementConsumption) - before_rows == ok)
    check("exactly 7 of 10 concurrent deductions fit in 700 kg", ok == 7, f"successes={ok}")

    # Adjustment deduct cannot exceed remaining stock
    try:
        async with AsyncSessionLocal() as s:
            await q.add_adjustment(s, sk_id, __import__("database.models", fromlist=["AdjustmentType"]).AdjustmentType.DEDUCT, 5, "test")
        check("adjustment over stock is rejected", False)
    except ValueError:
        check("adjustment over stock is rejected", True)

    failed = [n for n, ok_ in results if not ok_]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    await engine.dispose()
    return 1 if failed else 0

if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
