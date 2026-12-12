"""Integration tests for counter (balcão) partial payments and fiado conversion.

These tests require the dedicated test database and the same guard used by the
other database integration suites.
"""

from datetime import datetime, timezone
from decimal import Decimal
import os
import unittest
from uuid import uuid4

from sqlalchemy import delete, or_, select
from sqlalchemy.engine import make_url

from app.core.database import async_session, engine
from app.core.seed import run_seed
from app.models.cash_register_session import CashRegisterSession
from app.models.consignment import (
    ConsignmentOrder,
    ConsignmentOrderItem,
    ConsignmentPayment,
)
from app.models.customer import Customer
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import OrderPayment, OrderPaymentAllocation
from app.models.product import Product
from app.models.stock_history import StockHistory
from app.models.table import Table
from app.models.user import User
from app.routers.consignments import ConvertToFiadoRequest, convert_order_to_consignment
from app.routers.orders import (
    CloseOrderRequest,
    PartialPaymentRequest,
    close_order,
    partial_payment,
)
from app.services.money_service import ZERO, money


RUN_INTEGRATION = os.getenv("RUN_DATABASE_INTEGRATION_TESTS") == "1"
DATABASE_NAME = make_url(os.getenv("DATABASE_URL", "sqlite:///unsafe")).database
SAFE_DATABASE = DATABASE_NAME == "ladsbeer_codex_test"


@unittest.skipUnless(
    RUN_INTEGRATION and SAFE_DATABASE,
    "requires RUN_DATABASE_INTEGRATION_TESTS=1 and database ladsbeer_codex_test",
)
class BalcaoPaymentsIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await run_seed()

    async def asyncTearDown(self) -> None:
        await engine.dispose()

    async def _world(self, db, suffix):
        now = datetime.now(timezone.utc)
        manager = await db.scalar(
            select(User).where(User.role == "gerente").order_by(User.id)
        )
        for existing_session in (
            await db.execute(
                select(CashRegisterSession).where(
                    CashRegisterSession.status == "open"
                )
            )
        ).scalars().all():
            existing_session.status = "closed"
            existing_session.closed_at = now
            existing_session.closed_by_id = manager.id
            existing_session.final_cash = existing_session.initial_cash
        await db.flush()

        caixa = User(
            username=f"caixa_{suffix}",
            name=f"Caixa {suffix}",
            role="caixa",
            password_hash="x",
            is_registered=True,
        )
        customer = Customer(name=f"Balcao Customer {suffix}")
        table = Table(
            number=900000 + int(suffix[:5], 16),
            name=f"Balcao {suffix}",
            status="ocupada",
            is_balcao=True,
        )
        product = Product(
            name=f"Balcao Product {suffix}",
            category="Integration",
            price=Decimal("50.00"),
            cost=Decimal("20.0000"),
            stock=20,
            min_stock=1,
        )
        cash_session = CashRegisterSession(
            opened_by_id=manager.id,
            initial_cash=ZERO,
            status="open",
            opened_at=now,
        )
        db.add_all([caixa, customer, table, product, cash_session])
        await db.flush()
        await db.commit()
        return {
            "manager": manager,
            "caixa": caixa,
            "customer": customer,
            "table": table,
            "product": product,
            "session": cash_session,
        }

    async def _make_order(self, db, world, quantity=2) -> Order:
        unit_price = Decimal("50.00")
        order = Order(
            table_id=world["table"].id,
            waiter_id=world["manager"].id,
            customer_id=world["customer"].id,
            status="aberta",
            total=money(unit_price * quantity),
        )
        db.add(order)
        await db.flush()
        db.add(
            OrderItem(
                order_id=order.id,
                product_id=world["product"].id,
                quantity=quantity,
                unit_price=unit_price,
                unit_cost=Decimal("20.0000"),
                is_pending=False,
            )
        )
        await db.commit()
        return order

    async def _cleanup(self, db, world, order_ids, consignment_ids=None):
        consignment_ids = consignment_ids or []
        payment_ids = [
            row[0]
            for row in (
                await db.execute(
                    select(OrderPayment.id).where(
                        OrderPayment.order_id.in_(order_ids)
                    )
                )
            ).all()
        ]
        if payment_ids:
            await db.execute(
                delete(OrderPaymentAllocation).where(
                    OrderPaymentAllocation.payment_id.in_(payment_ids)
                )
            )
        if consignment_ids:
            await db.execute(
                delete(ConsignmentPayment).where(
                    ConsignmentPayment.consignment_order_id.in_(consignment_ids)
                )
            )
            await db.execute(
                delete(ConsignmentOrderItem).where(
                    ConsignmentOrderItem.consignment_order_id.in_(consignment_ids)
                )
            )
            await db.execute(
                delete(ConsignmentOrder).where(
                    ConsignmentOrder.id.in_(consignment_ids)
                )
            )
        if payment_ids:
            await db.execute(
                delete(OrderPayment).where(OrderPayment.id.in_(payment_ids))
            )
        await db.execute(
            delete(StockHistory).where(
                or_(
                    StockHistory.order_id.in_(order_ids),
                    StockHistory.consignment_order_id.in_(consignment_ids),
                )
            )
        )
        await db.execute(delete(OrderItem).where(OrderItem.order_id.in_(order_ids)))
        await db.execute(delete(Order).where(Order.id.in_(order_ids)))
        await db.execute(
            delete(CashRegisterSession).where(
                CashRegisterSession.id == world["session"].id
            )
        )
        await db.execute(delete(Product).where(Product.id == world["product"].id))
        await db.execute(delete(Table).where(Table.id == world["table"].id))
        await db.execute(delete(Customer).where(Customer.id == world["customer"].id))
        await db.execute(delete(User).where(User.id == world["caixa"].id))
        await db.commit()

    async def test_counter_partial_and_final_payments_credit_the_operator(self) -> None:
        suffix = uuid4().hex[:10]
        async with async_session() as db:
            world = await self._world(db, suffix)
            order = await self._make_order(db, world)

            partial_response = await partial_payment(
                PartialPaymentRequest(
                    table_id=world["table"].id,
                    order_id=order.id,
                    amount=Decimal("33.00"),
                    payment_method="pix",
                    apply_service_charge=True,
                ),
                db,
                world["manager"],
            )
            self.assertNotIn("error", partial_response)
            self.assertEqual(money(partial_response["partial_payment"]), Decimal("30.00"))
            self.assertEqual(
                money(partial_response["partial_service_charge"]), Decimal("3.00")
            )

            close_response = await close_order(
                CloseOrderRequest(
                    table_id=world["table"].id,
                    order_id=order.id,
                    payment_method="pix",
                ),
                db,
                world["caixa"],
            )
            self.assertNotIn("error", close_response)
            self.assertEqual(money(close_response["final_total"]), Decimal("70.00"))

            payments = (
                await db.execute(
                    select(OrderPayment)
                    .where(OrderPayment.order_id == order.id)
                    .order_by(OrderPayment.id)
                )
            ).scalars().all()
            self.assertEqual(len(payments), 2)
            self.assertEqual(payments[0].payment_type, "partial")
            self.assertEqual(payments[0].credited_waiter_name, world["manager"].name)
            self.assertEqual(payments[1].payment_type, "final")
            self.assertEqual(payments[1].credited_waiter_name, world["caixa"].name)

            closed = await db.get(Order, order.id)
            self.assertEqual(closed.status, "finalizada")
            self.assertEqual(money(closed.partial_payment), Decimal("30.00"))
            self.assertEqual(money(closed.partial_service_charge), Decimal("3.00"))

            await self._cleanup(db, world, [order.id])

    async def test_counter_fully_prepaid_close_creates_no_final_payment(self) -> None:
        suffix = uuid4().hex[:10]
        async with async_session() as db:
            world = await self._world(db, suffix)
            order = await self._make_order(db, world)
            item = await db.scalar(
                select(OrderItem).where(OrderItem.order_id == order.id)
            )

            partial_response = await partial_payment(
                PartialPaymentRequest(
                    table_id=world["table"].id,
                    order_id=order.id,
                    amount=Decimal("100.00"),
                    payment_method="pix",
                    items=[{"order_item_id": item.id, "quantity": 2}],
                ),
                db,
                world["caixa"],
            )
            self.assertNotIn("error", partial_response)
            self.assertEqual(
                money(partial_response["partial_payment"]), Decimal("100.00")
            )

            close_response = await close_order(
                CloseOrderRequest(
                    table_id=world["table"].id,
                    order_id=order.id,
                    payment_method=None,
                    amount=None,
                ),
                db,
                world["caixa"],
            )
            self.assertNotIn("error", close_response)
            self.assertEqual(money(close_response["final_total"]), ZERO)

            payments = (
                await db.execute(
                    select(OrderPayment).where(OrderPayment.order_id == order.id)
                )
            ).scalars().all()
            self.assertEqual(len(payments), 1)
            self.assertEqual(payments[0].payment_type, "partial")
            self.assertEqual(payments[0].credited_waiter_name, world["caixa"].name)

            closed = await db.get(Order, order.id)
            self.assertEqual(closed.status, "finalizada")
            self.assertEqual(closed.payment_method, "nao_informado")
            self.assertEqual(money(closed.partial_payment), Decimal("100.00"))

            allocation = await db.scalar(
                select(OrderPaymentAllocation).where(
                    OrderPaymentAllocation.payment_id == payments[0].id
                )
            )
            self.assertEqual(allocation.quantity, 2)

            await self._cleanup(db, world, [order.id])

    async def test_counter_custom_tip_can_exceed_selected_items(self) -> None:
        suffix = uuid4().hex[:10]
        async with async_session() as db:
            world = await self._world(db, suffix)
            order = await self._make_order(db, world)
            item = await db.scalar(
                select(OrderItem).where(OrderItem.order_id == order.id)
            )

            response = await partial_payment(
                PartialPaymentRequest(
                    table_id=world["table"].id,
                    order_id=order.id,
                    amount=Decimal("250.00"),
                    payment_method="pix",
                    apply_service_charge=True,
                    service_charge_custom=Decimal("150.00"),
                    items=[{"order_item_id": item.id, "quantity": 2}],
                ),
                db,
                world["caixa"],
            )
            self.assertNotIn("error", response)
            self.assertEqual(
                money(response["partial_payment"]), Decimal("100.00")
            )
            self.assertEqual(
                money(response["partial_service_charge"]), Decimal("150.00")
            )

            payment = await db.scalar(
                select(OrderPayment).where(OrderPayment.order_id == order.id)
            )
            self.assertEqual(payment.product_amount, Decimal("100.00"))
            self.assertEqual(payment.service_amount, Decimal("150.00"))
            self.assertEqual(payment.gross_amount, Decimal("250.00"))

            await self._cleanup(db, world, [order.id])

    async def test_counter_fiado_credits_converter_and_preserves_totals(self) -> None:
        suffix = uuid4().hex[:10]
        async with async_session() as db:
            world = await self._world(db, suffix)
            order = await self._make_order(db, world)

            partial_response = await partial_payment(
                PartialPaymentRequest(
                    table_id=world["table"].id,
                    order_id=order.id,
                    amount=Decimal("33.00"),
                    payment_method="pix",
                    apply_service_charge=True,
                ),
                db,
                world["caixa"],
            )
            self.assertNotIn("error", partial_response)

            conversion = await convert_order_to_consignment(
                order.id,
                ConvertToFiadoRequest(
                    customer_id=world["customer"].id,
                    apply_service_charge=True,
                ),
                db,
                world["manager"],
            )
            self.assertNotIn("error", conversion)

            consignment = await db.get(
                ConsignmentOrder, conversion["consignment_id"]
            )
            self.assertEqual(consignment.product_total, Decimal("100.00"))
            self.assertEqual(consignment.service_total, Decimal("10.00"))
            self.assertEqual(consignment.total, Decimal("110.00"))
            self.assertEqual(consignment.amount_paid, Decimal("33.00"))
            self.assertEqual(consignment.balance, Decimal("77.00"))
            self.assertEqual(consignment.total, money(
                consignment.amount_paid + consignment.balance
            ))
            self.assertEqual(consignment.waiter_id, world["manager"].id)
            self.assertEqual(
                consignment.credited_waiter_name, world["manager"].name
            )
            self.assertEqual(
                consignment.notes,
                f"Gerado da comanda do {world['table'].label}",
            )

            source_order = await db.get(Order, order.id)
            self.assertEqual(source_order.status, "finalizada")
            self.assertEqual(source_order.payment_method, "fiado")

            source_payment = await db.scalar(
                select(OrderPayment).where(OrderPayment.order_id == order.id)
            )
            self.assertEqual(
                source_payment.credited_waiter_name, world["caixa"].name
            )

            await self._cleanup(
                db,
                world,
                [order.id],
                [consignment.id],
            )


if __name__ == "__main__":
    unittest.main()
