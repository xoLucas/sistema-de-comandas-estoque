from decimal import Decimal
import os
import unittest
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.engine import make_url

from app.core.database import async_session, engine
from app.core.migrations import _product_pack_active_cascade
from app.core.seed import run_seed
from app.models.category import Category
from app.models.product import Product
from app.models.user import User
from app.routers.stock import (
    PACK_UNIT_INACTIVE_ERROR,
    ProductCreate,
    ProductUpdate,
    create_product,
    get_product,
    update_product,
)


RUN_INTEGRATION = os.getenv("RUN_DATABASE_INTEGRATION_TESTS") == "1"
DATABASE_NAME = make_url(os.getenv("DATABASE_URL", "sqlite:///unsafe")).database
SAFE_DATABASE = DATABASE_NAME == "ladsbeer_codex_test"


@unittest.skipUnless(
    RUN_INTEGRATION and SAFE_DATABASE,
    "requires RUN_DATABASE_INTEGRATION_TESTS=1 and database ladsbeer_codex_test",
)
class ProductActiveCascadeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await run_seed()

        async with async_session() as db:
            self.manager_id = await db.scalar(
                select(User.id).where(User.role == "gerente").order_by(User.id)
            )

            suffix = uuid4().hex[:8]
            self.category = f"E2E Active {suffix}"
            db.add(Category(name=self.category, printer=None))

            unit = Product(
                code=f"UNI{suffix}",
                name=f"E2E UNIT {suffix}",
                category=self.category,
                cost=Decimal("5.0000"),
                margin_pct=Decimal("0"),
                price=Decimal("10.00"),
                stock=200,
                min_stock=1,
                active=True,
                pack_size=1,
            )
            other_unit = Product(
                code=f"OUT{suffix}",
                name=f"E2E OTHER UNIT {suffix}",
                category=self.category,
                cost=Decimal("5.0000"),
                margin_pct=Decimal("0"),
                price=Decimal("10.00"),
                stock=200,
                min_stock=1,
                active=True,
                pack_size=1,
            )
            db.add_all([unit, other_unit])
            await db.flush()

            pack_a = Product(
                code=f"PAK{suffix}",
                name=f"E2E PACK A {suffix}",
                category=self.category,
                cost=Decimal("60.0000"),
                margin_pct=Decimal("0"),
                price=Decimal("60.00"),
                stock=15,
                min_stock=1,
                active=True,
                pack_unit_product_id=unit.id,
                pack_size=12,
            )
            pack_b = Product(
                code=f"PBK{suffix}",
                name=f"E2E PACK B {suffix}",
                category=self.category,
                cost=Decimal("30.0000"),
                margin_pct=Decimal("0"),
                price=Decimal("30.00"),
                stock=10,
                min_stock=1,
                active=True,
                pack_unit_product_id=unit.id,
                pack_size=6,
            )
            other_pack = Product(
                code=f"OPK{suffix}",
                name=f"E2E OTHER PACK {suffix}",
                category=self.category,
                cost=Decimal("60.0000"),
                margin_pct=Decimal("0"),
                price=Decimal("60.00"),
                stock=15,
                min_stock=1,
                active=True,
                pack_unit_product_id=other_unit.id,
                pack_size=12,
            )
            db.add_all([pack_a, pack_b, other_pack])
            await db.commit()

            self.unit_id = unit.id
            self.other_unit_id = other_unit.id
            self.pack_a_id = pack_a.id
            self.pack_b_id = pack_b.id
            self.other_pack_id = other_pack.id

    async def asyncTearDown(self) -> None:
        await engine.dispose()

    async def test_deactivating_unit_cascades_to_all_linked_packs(self) -> None:
        async with async_session() as db:
            manager = await db.get(User, self.manager_id)
            response = await update_product(
                self.unit_id,
                ProductUpdate(active=False),
                db,
                manager,
            )
            self.assertNotIn("error", response)
            self.assertEqual(
                {pack["id"] for pack in response.get("deactivated_packs", [])},
                {self.pack_a_id, self.pack_b_id},
            )

            detail = await get_product(self.unit_id, db, manager)
            self.assertEqual(
                {pack["id"] for pack in detail["linked_packs"]},
                {self.pack_a_id, self.pack_b_id},
            )

        async with async_session() as db:
            self.assertFalse((await db.get(Product, self.unit_id)).active)
            self.assertFalse((await db.get(Product, self.pack_a_id)).active)
            self.assertFalse((await db.get(Product, self.pack_b_id)).active)
            self.assertTrue((await db.get(Product, self.other_unit_id)).active)
            self.assertTrue((await db.get(Product, self.other_pack_id)).active)

    async def test_reactivating_unit_does_not_reactivate_packs(self) -> None:
        async with async_session() as db:
            manager = await db.get(User, self.manager_id)
            response = await update_product(
                self.unit_id,
                ProductUpdate(active=False),
                db,
                manager,
            )
            self.assertNotIn("error", response)

            response = await update_product(
                self.unit_id,
                ProductUpdate(active=True),
                db,
                manager,
            )
            self.assertNotIn("error", response)

        async with async_session() as db:
            self.assertTrue((await db.get(Product, self.unit_id)).active)
            self.assertFalse((await db.get(Product, self.pack_a_id)).active)
            self.assertFalse((await db.get(Product, self.pack_b_id)).active)

    async def test_deactivating_pack_does_not_change_unit(self) -> None:
        async with async_session() as db:
            manager = await db.get(User, self.manager_id)
            response = await update_product(
                self.pack_a_id,
                ProductUpdate(active=False),
                db,
                manager,
            )
            self.assertNotIn("error", response)

        async with async_session() as db:
            self.assertTrue((await db.get(Product, self.unit_id)).active)
            self.assertFalse((await db.get(Product, self.pack_a_id)).active)
            self.assertTrue((await db.get(Product, self.pack_b_id)).active)

    async def test_active_pack_requires_active_unit(self) -> None:
        async with async_session() as db:
            manager = await db.get(User, self.manager_id)
            response = await update_product(
                self.unit_id,
                ProductUpdate(active=False),
                db,
                manager,
            )
            self.assertNotIn("error", response)

            response = await update_product(
                self.pack_a_id,
                ProductUpdate(active=True),
                db,
                manager,
            )
            self.assertEqual(response.get("error"), PACK_UNIT_INACTIVE_ERROR)

        async with async_session() as db:
            manager = await db.get(User, self.manager_id)
            create_response = await create_product(
                ProductCreate(
                    name="E2E NEW PACK WITH INACTIVE UNIT",
                    category=self.category,
                    cost=Decimal("60.0000"),
                    price=Decimal("60.00"),
                    active=True,
                    pack_unit_product_id=self.unit_id,
                    pack_size=12,
                ),
                db,
                manager,
            )
            self.assertEqual(create_response.get("error"), PACK_UNIT_INACTIVE_ERROR)

        async with async_session() as db:
            self.assertFalse((await db.get(Product, self.pack_a_id)).active)

    async def test_migration_deactivates_legacy_inconsistent_packs(self) -> None:
        async with async_session() as db:
            unit = await db.get(Product, self.unit_id)
            pack_a = await db.get(Product, self.pack_a_id)
            pack_b = await db.get(Product, self.pack_b_id)
            unit.active = False
            pack_a.active = True
            pack_b.active = False
            await db.commit()

        async with engine.begin() as conn:
            await _product_pack_active_cascade(conn)

        async with async_session() as db:
            self.assertFalse((await db.get(Product, self.unit_id)).active)
            self.assertFalse((await db.get(Product, self.pack_a_id)).active)
            self.assertFalse((await db.get(Product, self.pack_b_id)).active)
            self.assertTrue((await db.get(Product, self.other_pack_id)).active)
