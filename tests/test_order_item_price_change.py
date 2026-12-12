"""Integration tests for order-item price snapshots and the "+" adjustment.

These tests require the dedicated test database and the same guard used by the
other database integration suites.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import unittest
from uuid import uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.engine import make_url

from app.core.database import async_session, engine
from app.core.seed import run_seed
from app.models.cash_register_session import CashRegisterSession
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.order_round import OrderRound
from app.models.product import Product
from app.models.promotion import Promotion, promotion_product
from app.models.stock_history import StockHistory
from app.models.table import Table
from app.models.user import User
from app.routers.orders import (
    CreatePedidoRequest,
    OrderItemRequest,
    PedidoItem,
    add_order_item,
    create_pedido,
)
from app.routers.tables import get_table_detail
from app.services.money_service import ZERO, money


RUN_INTEGRATION = os.getenv("RUN_DATABASE_INTEGRATION_TESTS") == "1"
DATABASE_NAME = make_url(os.getenv("DATABASE_URL", "sqlite:///unsafe")).database
SAFE_DATABASE = DATABASE_NAME == "ladsbeer_codex_test"


@unittest.skipUnless(
    RUN_INTEGRATION and SAFE_DATABASE,
    "requires RUN_DATABASE_INTEGRATION_TESTS=1 and database ladsbeer_codex_test",
)
class OrderItemPriceChangeIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await run_seed()

    async def asyncTearDown(self) -> None:
        await engine.dispose()

    async def _close_open_sessions(self, db, manager: User) -> None:
        now = datetime.now(timezone.utc)
        sessions = (
            await db.execute(
                select(CashRegisterSession).where(
                    CashRegisterSession.status == "open"
                )
            )
        ).scalars().all()
        for session in sessions:
            session.status = "closed"
            session.closed_at = now
            session.closed_by_id = manager.id
            session.final_cash = session.initial_cash
        await db.flush()

    async def _world(self, db, suffix: str) -> dict:
        now = datetime.now(timezone.utc)
        manager = await db.scalar(
            select(User).where(User.role == "gerente").order_by(User.id)
        )
        self.assertIsNotNone(manager)
        await self._close_open_sessions(db, manager)

        highest_number = await db.scalar(
            select(func.coalesce(func.max(Table.number), 0))
        )
        product = Product(
            name=f"Price Change {suffix}",
            category=f"Price Change Test {suffix}",
            price=Decimal("10.00"),
            cost=Decimal("4.0000"),
            stock=50,
            min_stock=1,
            active=True,
        )
        table = Table(
            number=int(highest_number) + 1,
            name=f"Price Table {suffix}",
            status="ocupada",
            is_balcao=False,
            active=True,
        )
        counter = Table(
            number=int(highest_number) + 2,
            name=f"Price Counter {suffix}",
            status="ocupada",
            is_balcao=True,
            active=True,
        )
        session = CashRegisterSession(
            opened_by_id=manager.id,
            initial_cash=ZERO,
            status="open",
            opened_at=now,
        )
        db.add_all([product, table, counter, session])
        await db.flush()

        promotion = Promotion(
            name=f"Price Promo {suffix}",
            discount_pct=Decimal("50.0000"),
            is_active=True,
            start_at=now - timedelta(hours=1),
            end_at=now + timedelta(hours=1),
        )
        promotion.products = [product]
        db.add(promotion)
        await db.flush()

        table_order = Order(
            table_id=table.id,
            waiter_id=manager.id,
            status="aberta",
            total=ZERO,
        )
        counter_order = Order(
            table_id=counter.id,
            waiter_id=manager.id,
            status="aberta",
            total=ZERO,
        )
        db.add_all([table_order, counter_order])
        await db.commit()

        return {
            "manager": manager,
            "product": product,
            "table": table,
            "counter": counter,
            "session": session,
            "promotion": promotion,
            "table_order": table_order,
            "counter_order": counter_order,
        }

    async def _cleanup(self, db, world: dict, order_ids: list[int]) -> None:
        await db.execute(
            delete(StockHistory).where(StockHistory.order_id.in_(order_ids))
        )
        await db.execute(
            delete(OrderItem).where(OrderItem.order_id.in_(order_ids))
        )
        await db.execute(
            delete(OrderRound).where(OrderRound.order_id.in_(order_ids))
        )
        await db.execute(delete(Order).where(Order.id.in_(order_ids)))
        await db.execute(
            delete(promotion_product).where(
                promotion_product.c.promotion_id == world["promotion"].id
            )
        )
        await db.execute(
            delete(Promotion).where(Promotion.id == world["promotion"].id)
        )
        await db.execute(
            delete(CashRegisterSession).where(
                CashRegisterSession.id == world["session"].id
            )
        )
        await db.execute(
            delete(Product).where(Product.id == world["product"].id)
        )
        await db.execute(
            delete(Table).where(
                Table.id.in_([world["table"].id, world["counter"].id])
            )
        )
        await db.commit()

    async def _create_round(
        self, db, table: Table, order: Order, product: Product, manager: User
    ) -> dict:
        return await create_pedido(
            CreatePedidoRequest(
                table_id=table.id,
                order_id=order.id,
                items=[PedidoItem(product_id=product.id, quantity=1)],
            ),
            db,
            manager,
        )

    async def test_table_blocks_add_after_promotion_expires(self) -> None:
        suffix = uuid4().hex[:10]
        async with async_session() as db:
            world = await self._world(db, suffix)
            table = world["table"]
            order = world["table_order"]
            product = world["product"]
            manager = world["manager"]

            first = await self._create_round(db, table, order, product, manager)
            self.assertNotIn("error", first)

            old_item = await db.scalar(
                select(OrderItem).where(OrderItem.order_id == order.id)
            )
            self.assertIsNotNone(old_item)
            old_item_id = old_item.id
            old_round_id = old_item.order_round_id
            self.assertEqual(money(old_item.unit_price), Decimal("5.00"))

            promotion = await db.get(Promotion, world["promotion"].id)
            promotion.end_at = datetime.now(timezone.utc) - timedelta(minutes=1)
            await db.commit()

            blocked = await add_order_item(
                OrderItemRequest(
                    table_id=table.id,
                    order_id=order.id,
                    product_id=product.id,
                    quantity=1,
                    order_round_id=old_round_id,
                    order_item_id=old_item_id,
                ),
                db,
                manager,
            )
            self.assertEqual(blocked.get("code"), "price_changed")
            self.assertEqual(blocked.get("current_unit_price"), 10.0)

            legacy_blocked = await add_order_item(
                OrderItemRequest(
                    table_id=table.id,
                    order_id=order.id,
                    product_id=product.id,
                    quantity=1,
                    order_round_id=old_round_id,
                ),
                db,
                manager,
            )
            self.assertEqual(legacy_blocked.get("code"), "price_changed")

            await db.refresh(order)
            await db.refresh(old_item)
            stock = await db.get(Product, product.id)
            self.assertEqual(money(order.total), Decimal("5.00"))
            self.assertEqual(old_item.quantity, 1)
            self.assertEqual(stock.stock, 49)
            items = (
                await db.execute(
                    select(OrderItem).where(OrderItem.order_id == order.id)
                )
            ).scalars().all()
            self.assertEqual(len(items), 1)

            detail = await get_table_detail(table.id, db, manager)
            payload_items = [
                item for pedido in detail["pedidos"] for item in pedido["items"]
            ]
            old_payload = next(
                item for item in payload_items if item["id"] == old_item_id
            )
            self.assertTrue(old_payload["price_changed"])
            self.assertEqual(old_payload["current_unit_price"], 10.0)

            second = await self._create_round(db, table, order, product, manager)
            self.assertNotIn("error", second)
            await db.refresh(order)
            self.assertEqual(money(order.total), Decimal("15.00"))
            items = (
                await db.execute(
                    select(OrderItem).where(OrderItem.order_id == order.id)
                )
            ).scalars().all()
            self.assertEqual(len(items), 2)
            new_item = next(item for item in items if item.id != old_item_id)
            self.assertEqual(money(new_item.unit_price), Decimal("10.00"))

            detail = await get_table_detail(table.id, db, manager)
            payload_items = [
                item for pedido in detail["pedidos"] for item in pedido["items"]
            ]
            new_payload = next(
                item for item in payload_items if item["id"] == new_item.id
            )
            self.assertFalse(new_payload["price_changed"])

            removed = await add_order_item(
                OrderItemRequest(
                    table_id=table.id,
                    order_id=order.id,
                    product_id=product.id,
                    quantity=-1,
                    order_round_id=old_round_id,
                    order_item_id=old_item_id,
                ),
                db,
                manager,
            )
            self.assertNotIn("error", removed)
            await db.refresh(order)
            self.assertEqual(money(order.total), Decimal("10.00"))
            self.assertIsNone(await db.get(OrderItem, old_item_id))

            await self._cleanup(
                db, world, [world["table_order"].id, world["counter_order"].id]
            )

    async def test_counter_creates_new_line_after_price_change(self) -> None:
        suffix = uuid4().hex[:10]
        async with async_session() as db:
            world = await self._world(db, suffix)
            counter = world["counter"]
            order = world["counter_order"]
            product = world["product"]
            manager = world["manager"]

            first = await add_order_item(
                OrderItemRequest(
                    table_id=counter.id,
                    order_id=order.id,
                    product_id=product.id,
                    quantity=1,
                ),
                db,
                manager,
            )
            self.assertNotIn("error", first)
            old_item = await db.scalar(
                select(OrderItem).where(OrderItem.order_id == order.id)
            )
            self.assertIsNotNone(old_item)
            old_item_id = old_item.id
            self.assertEqual(money(old_item.unit_price), Decimal("5.00"))

            promotion = await db.get(Promotion, world["promotion"].id)
            promotion.end_at = datetime.now(timezone.utc) - timedelta(minutes=1)
            await db.commit()
            await db.refresh(order, attribute_names=["items", "rounds"])

            added = await add_order_item(
                OrderItemRequest(
                    table_id=counter.id,
                    order_id=order.id,
                    product_id=product.id,
                    quantity=1,
                ),
                db,
                manager,
            )
            self.assertNotIn("error", added)
            self.assertTrue(added["price_changed"])
            self.assertEqual(money(added["unit_price"]), Decimal("10.00"))

            items = (
                await db.execute(
                    select(OrderItem).where(OrderItem.order_id == order.id)
                )
            ).scalars().all()
            self.assertEqual(len(items), 2)
            new_item = next(item for item in items if item.id != old_item_id)
            self.assertEqual(new_item.quantity, 1)
            self.assertEqual(money(new_item.unit_price), Decimal("10.00"))
            await db.refresh(order, attribute_names=["items", "rounds"])

            added_again = await add_order_item(
                OrderItemRequest(
                    table_id=counter.id,
                    order_id=order.id,
                    product_id=product.id,
                    quantity=1,
                ),
                db,
                manager,
            )
            self.assertNotIn("error", added_again)
            self.assertFalse(added_again["price_changed"])
            items = (
                await db.execute(
                    select(OrderItem).where(OrderItem.order_id == order.id)
                )
            ).scalars().all()
            self.assertEqual(len(items), 2)
            await db.refresh(new_item)
            self.assertEqual(new_item.quantity, 2)

            await db.refresh(order)
            self.assertEqual(money(order.total), Decimal("25.00"))
            await db.refresh(order, attribute_names=["items", "rounds"])

            removed = await add_order_item(
                OrderItemRequest(
                    table_id=counter.id,
                    order_id=order.id,
                    product_id=product.id,
                    quantity=-1,
                ),
                db,
                manager,
            )
            self.assertNotIn("error", removed)
            await db.refresh(new_item)
            await db.refresh(old_item)
            self.assertEqual(new_item.quantity, 1)
            self.assertEqual(old_item.quantity, 1)

            await self._cleanup(
                db, world, [world["table_order"].id, world["counter_order"].id]
            )

    async def test_table_blocks_add_when_new_promotion_lowers_price(self) -> None:
        suffix = uuid4().hex[:10]
        async with async_session() as db:
            world = await self._world(db, suffix)
            table = world["table"]
            order = world["table_order"]
            product = world["product"]
            manager = world["manager"]

            promotion = await db.get(Promotion, world["promotion"].id)
            promotion.is_active = False
            await db.commit()

            first = await self._create_round(db, table, order, product, manager)
            self.assertNotIn("error", first)
            old_item = await db.scalar(
                select(OrderItem).where(OrderItem.order_id == order.id)
            )
            self.assertIsNotNone(old_item)
            old_item_id = old_item.id
            self.assertEqual(money(old_item.unit_price), Decimal("10.00"))

            promotion = await db.get(Promotion, world["promotion"].id)
            promotion.is_active = True
            await db.commit()

            blocked = await add_order_item(
                OrderItemRequest(
                    table_id=table.id,
                    order_id=order.id,
                    product_id=product.id,
                    quantity=1,
                    order_round_id=old_item.order_round_id,
                    order_item_id=old_item_id,
                ),
                db,
                manager,
            )
            self.assertEqual(blocked.get("code"), "price_changed")
            self.assertEqual(blocked.get("current_unit_price"), 5.0)

            await db.refresh(order)
            await db.refresh(old_item)
            self.assertEqual(money(order.total), Decimal("10.00"))
            self.assertEqual(old_item.quantity, 1)

            await self._cleanup(
                db, world, [world["table_order"].id, world["counter_order"].id]
            )

