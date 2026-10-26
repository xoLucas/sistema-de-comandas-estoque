from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
import os
import unittest
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.engine import make_url

from app.core.database import async_session, engine
from app.core.seed import run_seed
from app.core.timezone import local_day_to_utc_range
from app.models.cash_register_session import CashRegisterSession
from app.models.cash_position_movement import CashPositionMovement
from app.models.consignment import (
    ConsignmentOrder,
    ConsignmentOrderItem,
    ConsignmentPayment,
)
from app.models.customer import Customer
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import PaymentRefund
from app.models.product import Product
from app.models.table import Table
from app.models.user import User
from app.routers.consignments import ConvertToFiadoRequest, convert_order_to_consignment
from app.routers.customers import customer_dashboard, customer_item_ranking, customer_summary
from app.routers.dashboards import dashboard_clientes, dashboard_geral, dashboard_vendas
from app.routers.financial import _build_daily_report, compute_period_profit
from app.services.money_service import ZERO, money
from app.services.payment_service import create_order_payment
from app.services.refund_reporting_service import (
    refund_from_cancelled_consignment,
    refund_reverses_product_metrics,
)
from app.services.refund_service import refund_full_consignment, refund_full_order


RUN_INTEGRATION = os.getenv("RUN_DATABASE_INTEGRATION_TESTS") == "1"
DATABASE_NAME = make_url(os.getenv("DATABASE_URL", "sqlite:///unsafe")).database
SAFE_DATABASE = DATABASE_NAME == "ladsbeer_codex_test"


class RefundReportingPredicateTests(unittest.TestCase):
    def _refund(self, **overrides):
        values = {
            "sale_was_recognized": True,
            "consignment_order_id": None,
            "consignment_order": None,
            "order_id": None,
            "order": None,
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_cancelled_consignment_does_not_reverse_metrics(self) -> None:
        refund = self._refund(
            consignment_order_id=1,
            consignment_order=SimpleNamespace(status="cancelado"),
        )
        self.assertFalse(refund_reverses_product_metrics(refund))
        self.assertTrue(refund_from_cancelled_consignment(refund))

    def test_active_consignment_reverses_metrics(self) -> None:
        refund = self._refund(
            consignment_order_id=1,
            consignment_order=SimpleNamespace(status="pendente"),
        )
        self.assertTrue(refund_reverses_product_metrics(refund))
        self.assertFalse(refund_from_cancelled_consignment(refund))

    def test_estornada_direct_order_does_not_reverse_metrics(self) -> None:
        refund = self._refund(
            order_id=1,
            order=SimpleNamespace(is_estorno=True),
        )
        self.assertFalse(refund_reverses_product_metrics(refund))

    def test_active_direct_order_reverses_metrics(self) -> None:
        refund = self._refund(
            order_id=1,
            order=SimpleNamespace(is_estorno=False),
        )
        self.assertTrue(refund_reverses_product_metrics(refund))

    def test_unrecognized_sale_never_reverses_metrics(self) -> None:
        refund = self._refund(
            sale_was_recognized=False,
            order_id=1,
            order=SimpleNamespace(is_estorno=False),
        )
        self.assertFalse(refund_reverses_product_metrics(refund))


@unittest.skipUnless(
    RUN_INTEGRATION and SAFE_DATABASE,
    "requires RUN_DATABASE_INTEGRATION_TESTS=1 and database ladsbeer_codex_test",
)
class CancelledConsignmentRankingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await run_seed()

        async with async_session() as db:
            self.manager_id = await db.scalar(
                select(User.id).where(User.role == "gerente").order_by(User.id)
            )
            suffix = uuid4().hex[:8]
            self.suffix = suffix
            self.category = f"E2E Cancel {suffix}"
            # Keep test data far from the current period so shared test runs do
            # not change today's reports used by other integration tests.
            seed_value = int(uuid4().hex[:6], 16)
            self.creation_day = date(2000, 1, 1) + timedelta(days=seed_value % 3000)
            self.cancel_day = self.creation_day + timedelta(days=1)
            product = Product(
                code=f"CANCEL{suffix}",
                name=f"E2E CANCEL {suffix}",
                category=self.category,
                cost=Decimal("40.0000"),
                margin_pct=ZERO,
                price=Decimal("50.00"),
                stock=100,
                min_stock=1,
                pack_size=1,
            )
            customer = Customer(name=f"E2E Cancel Customer {suffix}", active=True)
            highest_number = await db.scalar(select(func.coalesce(func.max(Table.number), 0)))
            table = Table(
                number=int(highest_number) + 8001,
                status="ocupada",
                is_balcao=False,
                active=True,
            )
            db.add_all([product, customer, table])
            await db.commit()

            self.product_id = product.id
            self.customer_id = customer.id
            self.table_id = table.id

            existing = await db.scalar(
                select(CashRegisterSession).where(CashRegisterSession.status == "open")
            )
            if not existing:
                session = CashRegisterSession(
                    opened_by_id=self.manager_id,
                    initial_cash=Decimal("0.00"),
                    status="open",
                )
                db.add(session)
                await db.commit()
                self.session_id = session.id
                self.created_session = True
            else:
                self.session_id = existing.id
                self.created_session = False

    async def asyncTearDown(self) -> None:
        if self.created_session:
            async with async_session() as db:
                session = await db.get(CashRegisterSession, self.session_id)
                if session and session.status == "open":
                    session.status = "closed"
                    session.closed_at = datetime.now(timezone.utc)
                    session.closed_by_id = self.manager_id
                    session.final_cash = session.initial_cash
                    await db.commit()
        await engine.dispose()

    async def _cash_session(self, db) -> CashRegisterSession:
        return await db.get(CashRegisterSession, self.session_id)

    def _day_point(self, day: date) -> datetime:
        start, _ = local_day_to_utc_range(day)
        return start + timedelta(hours=12)

    async def _create_open_order(self, db, quantity: int = 2) -> int:
        order = Order(
            table_id=self.table_id,
            waiter_id=self.manager_id,
            status="aberta",
            total=Decimal("100.00"),
            payment_method=None,
        )
        db.add(order)
        await db.flush()
        db.add(
            OrderItem(
                order_id=order.id,
                product_id=self.product_id,
                quantity=quantity,
                unit_price=Decimal("50.00"),
                unit_cost=Decimal("40.0000"),
            )
        )
        await db.commit()
        return order.id

    async def _convert_to_fiado(self, order_id: int, created_day: date) -> int:
        async with async_session() as db:
            manager = await db.get(User, self.manager_id)
            result = await convert_order_to_consignment(
                order_id,
                ConvertToFiadoRequest(customer_id=self.customer_id),
                db,
                manager,
            )
            self.assertNotIn("error", result, result)
            consignment_id = int(result["consignment_id"])

            point = self._day_point(created_day)
            order = await db.get(Order, order_id)
            order.closed_at = point
            consignment = await db.get(ConsignmentOrder, consignment_id)
            consignment.created_at = point
            payments = (
                await db.execute(
                    select(ConsignmentPayment).where(
                        ConsignmentPayment.consignment_order_id == consignment_id
                    )
                )
            ).scalars().all()
            for payment in payments:
                payment.created_at = point
            await db.commit()
            return consignment_id

    async def _cancel_order(self, order_id: int, refund_day: date) -> None:
        async with async_session() as db:
            manager = await db.get(User, self.manager_id)
            session = await self._cash_session(db)
            await refund_full_order(
                db,
                order_id=order_id,
                user=manager,
                cash_session=session,
                reason="Cancelamento de teste",
                idempotency_key=f"cancel-order-{uuid4().hex}",
            )
            await db.commit()

        async with async_session() as db:
            point = self._day_point(refund_day)
            refunds = (
                await db.execute(
                    select(PaymentRefund).where(PaymentRefund.order_id == order_id)
                )
            ).scalars().all()
            for refund in refunds:
                refund.created_at = point
            movements = (
                await db.execute(
                    select(CashPositionMovement).where(
                        CashPositionMovement.refund_id.in_(
                            [refund.id for refund in refunds]
                        )
                    )
                )
            ).scalars().all()
            for movement in movements:
                movement.created_at = point
            await db.commit()

    async def _cancel_consignment(self, consignment_id: int, refund_day: date) -> None:
        async with async_session() as db:
            manager = await db.get(User, self.manager_id)
            session = await self._cash_session(db)
            await refund_full_consignment(
                db,
                consignment_id=consignment_id,
                user=manager,
                cash_session=session,
                reason="Cancelamento de teste",
                idempotency_key=f"cancel-direct-{uuid4().hex}",
            )
            await db.commit()

        async with async_session() as db:
            point = self._day_point(refund_day)
            refunds = (
                await db.execute(
                    select(PaymentRefund).where(
                        PaymentRefund.consignment_order_id == consignment_id
                    )
                )
            ).scalars().all()
            for refund in refunds:
                refund.created_at = point
            await db.commit()

    def _assert_product_absent(self, entries, key: str) -> None:
        for entry in entries:
            self.assertNotEqual(entry[key], f"E2E CANCEL {self.suffix}")
            self.assertGreaterEqual(int(entry.get("quantity", 0)), 0, entry)

    async def test_fiado_cancelled_without_partial_payment_is_fully_removed(self) -> None:
        report_day = self.creation_day
        day_start, day_end = local_day_to_utc_range(report_day)

        async with async_session() as db:
            manager = await db.get(User, self.manager_id)
            product = await db.get(Product, self.product_id)
            product.stock -= 2  # simulate the confirmed items already consumed

            baseline_report = await _build_daily_report(report_day, db, manager.name)
            baseline_cogs = money(baseline_report["summary"]["total_cogs"])
            baseline_profit = await compute_period_profit(day_start, day_end, db)
            baseline_profit_cogs = money(baseline_profit["total_cogs"])
            baseline_customer = await customer_summary(self.customer_id, db, manager)
            baseline_customer_total = money(baseline_customer["total_spent"])

            order_id = await self._create_open_order(db)

        consignment_id = await self._convert_to_fiado(order_id, report_day)
        await self._cancel_order(order_id, report_day)

        async with async_session() as db:
            manager = await db.get(User, self.manager_id)
            product = await db.get(Product, self.product_id)
            self.assertEqual(product.stock, 100)

            consignment = await db.get(ConsignmentOrder, consignment_id)
            self.assertEqual(consignment.status, "cancelado")
            self.assertEqual(money(consignment.balance), ZERO)

            refunds = (
                await db.execute(
                    select(PaymentRefund).where(PaymentRefund.order_id == order_id)
                )
            ).scalars().all()
            self.assertTrue(refunds)
            self.assertTrue(all(refund.sale_was_recognized for refund in refunds))
            self.assertTrue(all(money(refund.gross_amount) == ZERO for refund in refunds))

            general = await dashboard_geral(
                report_day.isoformat(), report_day.isoformat(), "json", db, manager
            )
            self._assert_product_absent(general["top_products"], "name")

            sales_dashboard = await dashboard_vendas(
                report_day.isoformat(), report_day.isoformat(), "json", 1, 10, db, manager
            )
            self._assert_product_absent(sales_dashboard["by_product"], "name")
            for entry in sales_dashboard["by_category"]:
                self.assertNotEqual(entry["category"], self.category)
                self.assertGreaterEqual(int(entry.get("quantity", 0)), 0, entry)
            for entry in sales_dashboard["by_waiter"]:
                self.assertGreaterEqual(float(entry.get("total", 0)), 0, entry)

            report = await _build_daily_report(report_day, db, manager.name)
            self._assert_product_absent(report["items_ranking"], "name")
            self.assertEqual(money(report["summary"]["total_cogs"]), baseline_cogs)

            profit = await compute_period_profit(day_start, day_end, db)
            self.assertEqual(money(profit["total_cogs"]), baseline_profit_cogs)

            customer = await customer_summary(self.customer_id, db, manager)
            self.assertEqual(
                money(customer["total_spent"]), baseline_customer_total
            )
            items = await customer_item_ranking(self.customer_id, db, manager)
            self._assert_product_absent(items["items"], "product_name")

            clients_dashboard = await dashboard_clientes("json", db, manager)
            for customer_entry in clients_dashboard["top_customers"]:
                self.assertGreaterEqual(float(customer_entry["total"]), 0, customer_entry)

    async def test_fiado_cancelled_with_partial_payment_has_no_negative_periods(self) -> None:
        creation_day = self.creation_day
        cancel_day = self.cancel_day
        creation_start, creation_end = local_day_to_utc_range(creation_day)
        cancel_start, cancel_end = local_day_to_utc_range(cancel_day)

        async with async_session() as db:
            manager = await db.get(User, self.manager_id)
            session = await self._cash_session(db)
            product = await db.get(Product, self.product_id)
            product.stock -= 2

            baseline_creation_report = await _build_daily_report(
                creation_day, db, manager.name
            )
            baseline_creation_cogs = money(
                baseline_creation_report["summary"]["total_cogs"]
            )
            baseline_cancel_report = await _build_daily_report(cancel_day, db, manager.name)
            baseline_cancel_cogs = money(baseline_cancel_report["summary"]["total_cogs"])
            baseline_cancel_sales = money(
                baseline_cancel_report["summary"]["total_sales"]
            )
            baseline_customer = await customer_summary(self.customer_id, db, manager)
            baseline_customer_total = money(baseline_customer["total_spent"])

            order_id = await self._create_open_order(db)
            order = await db.get(Order, order_id)
            await create_order_payment(
                db,
                order=order,
                user=manager,
                cash_session=session,
                payment_type="partial",
                product_amount=Decimal("50.00"),
                service_amount=ZERO,
                payment_method="pix",
                card_machine=None,
                idempotency_key=f"cancel-partial-{uuid4().hex}",
            )
            await db.commit()

        consignment_id = await self._convert_to_fiado(order_id, creation_day)
        await self._cancel_order(order_id, cancel_day)

        async with async_session() as db:
            manager = await db.get(User, self.manager_id)
            product = await db.get(Product, self.product_id)
            self.assertEqual(product.stock, 100)

            refunds = (
                await db.execute(
                    select(PaymentRefund).where(PaymentRefund.order_id == order_id)
                )
            ).scalars().all()
            self.assertTrue(refunds)
            self.assertEqual(
                money(sum((refund.gross_amount for refund in refunds), ZERO)),
                Decimal("50.00"),
            )
            movement = await db.scalar(
                select(CashPositionMovement).where(
                    CashPositionMovement.refund_id.in_(
                        [refund.id for refund in refunds]
                    )
                )
            )
            self.assertIsNotNone(movement)
            self.assertEqual(movement.type, "saida")
            self.assertEqual(money(movement.amount), Decimal("50.00"))

            creation_report = await _build_daily_report(creation_day, db, manager.name)
            self._assert_product_absent(creation_report["items_ranking"], "name")
            self.assertEqual(
                money(creation_report["summary"]["total_cogs"]),
                baseline_creation_cogs,
            )

            cancel_report = await _build_daily_report(cancel_day, db, manager.name)
            self._assert_product_absent(cancel_report["items_ranking"], "name")
            self.assertEqual(
                money(cancel_report["summary"]["total_cogs"]), baseline_cancel_cogs
            )
            self.assertEqual(
                money(cancel_report["summary"]["total_sales"]),
                money(baseline_cancel_sales - Decimal("50.00")),
            )

            creation_profit = await compute_period_profit(
                creation_start, creation_end, db
            )
            self.assertEqual(
                money(creation_profit["total_cogs"]), baseline_creation_cogs
            )
            cancel_profit = await compute_period_profit(cancel_start, cancel_end, db)
            self.assertEqual(money(cancel_profit["total_cogs"]), baseline_cancel_cogs)

            customer = await customer_summary(self.customer_id, db, manager)
            self.assertEqual(money(customer["total_spent"]), baseline_customer_total)
            items = await customer_item_ranking(self.customer_id, db, manager)
            self._assert_product_absent(items["items"], "product_name")
            dashboard = await customer_dashboard(self.customer_id, None, db, manager)
            self.assertEqual(money(dashboard["yearly_total"]), ZERO)

            general = await dashboard_geral(
                creation_day.isoformat(), creation_day.isoformat(), "json", db, manager
            )
            self._assert_product_absent(general["top_products"], "name")
            sales_dashboard = await dashboard_vendas(
                creation_day.isoformat(), creation_day.isoformat(), "json", 1, 10, db, manager
            )
            self._assert_product_absent(sales_dashboard["by_product"], "name")

    async def test_direct_consignment_cancelled_later_has_no_negative_periods(self) -> None:
        creation_day = self.creation_day
        cancel_day = self.cancel_day
        creation_start, creation_end = local_day_to_utc_range(creation_day)
        cancel_start, cancel_end = local_day_to_utc_range(cancel_day)

        async with async_session() as db:
            manager = await db.get(User, self.manager_id)

            baseline_creation_report = await _build_daily_report(
                creation_day, db, manager.name
            )
            baseline_creation_cogs = money(
                baseline_creation_report["summary"]["total_cogs"]
            )
            baseline_cancel_report = await _build_daily_report(cancel_day, db, manager.name)
            baseline_cancel_cogs = money(baseline_cancel_report["summary"]["total_cogs"])
            baseline_customer = await customer_summary(self.customer_id, db, manager)
            baseline_customer_total = money(baseline_customer["total_spent"])

            product = await db.get(Product, self.product_id)
            product.stock -= 2
            past = self._day_point(creation_day)
            consignment = ConsignmentOrder(
                customer_id=self.customer_id,
                waiter_id=self.manager_id,
                status="pendente",
                product_total=Decimal("100.00"),
                service_total=ZERO,
                total=Decimal("100.00"),
                amount_paid=ZERO,
                balance=Decimal("100.00"),
                created_at=past,
            )
            db.add(consignment)
            await db.flush()
            db.add(
                ConsignmentOrderItem(
                    consignment_order_id=consignment.id,
                    product_id=self.product_id,
                    quantity=2,
                    unit_price=Decimal("50.00"),
                    unit_cost=Decimal("40.0000"),
                )
            )
            await db.commit()
            consignment_id = consignment.id

        await self._cancel_consignment(consignment_id, cancel_day)

        async with async_session() as db:
            manager = await db.get(User, self.manager_id)
            product = await db.get(Product, self.product_id)
            self.assertEqual(product.stock, 100)

            consignment = await db.get(ConsignmentOrder, consignment_id)
            self.assertEqual(consignment.status, "cancelado")
            refunds = (
                await db.execute(
                    select(PaymentRefund).where(
                        PaymentRefund.consignment_order_id == consignment_id
                    )
                )
            ).scalars().all()
            self.assertTrue(refunds)
            self.assertTrue(all(refund.sale_was_recognized for refund in refunds))
            self.assertTrue(all(money(refund.gross_amount) == ZERO for refund in refunds))

            creation_report = await _build_daily_report(creation_day, db, manager.name)
            self._assert_product_absent(creation_report["items_ranking"], "name")
            self.assertEqual(
                money(creation_report["summary"]["total_cogs"]),
                baseline_creation_cogs,
            )

            cancel_report = await _build_daily_report(cancel_day, db, manager.name)
            self._assert_product_absent(cancel_report["items_ranking"], "name")
            self.assertEqual(
                money(cancel_report["summary"]["total_cogs"]), baseline_cancel_cogs
            )

            creation_profit = await compute_period_profit(
                creation_start, creation_end, db
            )
            self.assertEqual(
                money(creation_profit["total_cogs"]), baseline_creation_cogs
            )
            cancel_profit = await compute_period_profit(cancel_start, cancel_end, db)
            self.assertEqual(money(cancel_profit["total_cogs"]), baseline_cancel_cogs)

            customer = await customer_summary(self.customer_id, db, manager)
            self.assertEqual(money(customer["total_spent"]), baseline_customer_total)
            items = await customer_item_ranking(self.customer_id, db, manager)
            self._assert_product_absent(items["items"], "product_name")

            general = await dashboard_geral(
                creation_day.isoformat(), creation_day.isoformat(), "json", db, manager
            )
            self._assert_product_absent(general["top_products"], "name")
            sales_dashboard = await dashboard_vendas(
                creation_day.isoformat(), creation_day.isoformat(), "json", 1, 10, db, manager
            )
            self._assert_product_absent(sales_dashboard["by_product"], "name")
