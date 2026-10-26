"""Tests for the employee monthly payment dashboard.

Business rules covered:
- Monthly totals aggregate DailyPayment.amount by payment_date.
- Months without payments are returned with zero.
- The grouping uses the local (America/Sao_Paulo) month/year, not UTC.
- The year filter and available years are returned by the endpoint.
"""

from datetime import datetime, timezone
from decimal import Decimal
import os
import unittest
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select
from sqlalchemy.engine import make_url

from app.core.database import async_session, engine
from app.core.seed import run_seed
from app.models.daily_payment import DailyPayment
from app.models.employee import Employee
from app.models.user import User
from app.routers.employees import (
    _local_year_utc_bounds,
    _monthly_payment_breakdown,
    employee_payment_dashboard,
)


LOCAL_TIMEZONE = ZoneInfo("America/Sao_Paulo")
RUN_INTEGRATION = os.getenv("RUN_DATABASE_INTEGRATION_TESTS") == "1"
DATABASE_NAME = make_url(os.getenv("DATABASE_URL", "sqlite:///unsafe")).database
SAFE_DATABASE = DATABASE_NAME == "ladsbeer_codex_test"


def _payment(local_datetime: datetime, amount: str) -> DailyPayment:
    return DailyPayment(
        employee_id=1,
        amount=Decimal(amount),
        payment_date=local_datetime.astimezone(timezone.utc),
        registered_by_id=1,
    )


class MonthlyPaymentBreakdownTests(unittest.TestCase):
    def test_returns_all_months_with_zero_when_empty(self) -> None:
        breakdown = _monthly_payment_breakdown([], 2026)

        self.assertEqual(len(breakdown), 12)
        self.assertEqual(
            [month["label"] for month in breakdown],
            [
                "Jan", "Fev", "Mar", "Abr", "Mai", "Jun",
                "Jul", "Ago", "Set", "Out", "Nov", "Dez",
            ],
        )
        self.assertTrue(
            all(month["total"] == 0.0 and month["count"] == 0 for month in breakdown)
        )

    def test_sums_and_counts_by_month(self) -> None:
        payments = [
            _payment(datetime(2026, 1, 10, 12, 0, tzinfo=LOCAL_TIMEZONE), "50.00"),
            _payment(datetime(2026, 1, 20, 12, 0, tzinfo=LOCAL_TIMEZONE), "25.50"),
            _payment(datetime(2026, 3, 5, 12, 0, tzinfo=LOCAL_TIMEZONE), "100.00"),
        ]

        breakdown = _monthly_payment_breakdown(payments, 2026)

        self.assertEqual(breakdown[0]["total"], 75.5)
        self.assertEqual(breakdown[0]["count"], 2)
        self.assertEqual(breakdown[2]["total"], 100.0)
        self.assertEqual(breakdown[2]["count"], 1)
        self.assertEqual(breakdown[1]["total"], 0.0)
        self.assertEqual(breakdown[1]["count"], 0)

    def test_uses_local_month_and_year_across_utc_boundary(self) -> None:
        payment = _payment(
            datetime(2025, 12, 31, 23, 30, tzinfo=LOCAL_TIMEZONE),
            "10.00",
        )

        breakdown_2025 = _monthly_payment_breakdown([payment], 2025)
        breakdown_2026 = _monthly_payment_breakdown([payment], 2026)

        self.assertEqual(breakdown_2025[11]["total"], 10.0)
        self.assertEqual(breakdown_2025[11]["count"], 1)
        self.assertEqual(breakdown_2026[0]["total"], 0.0)
        self.assertEqual(breakdown_2026[0]["count"], 0)

    def test_local_year_utc_bounds(self) -> None:
        start, end = _local_year_utc_bounds(2026)

        self.assertEqual(
            start,
            datetime(2026, 1, 1, 0, 0, tzinfo=LOCAL_TIMEZONE).astimezone(
                timezone.utc
            ),
        )
        self.assertEqual(
            end,
            datetime(2027, 1, 1, 0, 0, tzinfo=LOCAL_TIMEZONE).astimezone(
                timezone.utc
            ),
        )


@unittest.skipUnless(
    RUN_INTEGRATION and SAFE_DATABASE,
    "requires RUN_DATABASE_INTEGRATION_TESTS=1 and database ladsbeer_codex_test",
)
class EmployeePaymentDashboardIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await run_seed()

        async with async_session() as db:
            self.manager = await db.scalar(
                select(User).where(User.role == "gerente").order_by(User.id)
            )
            employee = Employee(
                name="Employee Dashboard Test",
                role="garcom",
                active=True,
            )
            db.add(employee)
            await db.commit()
            await db.refresh(employee)
            self.employee_id = employee.id

            payments = [
                (
                    datetime(2025, 1, 10, 12, 0, tzinfo=LOCAL_TIMEZONE),
                    Decimal("50.00"),
                ),
                (
                    datetime(2025, 1, 20, 12, 0, tzinfo=LOCAL_TIMEZONE),
                    Decimal("25.50"),
                ),
                (
                    datetime(2025, 12, 31, 23, 30, tzinfo=LOCAL_TIMEZONE),
                    Decimal("10.00"),
                ),
                (
                    datetime(2026, 1, 1, 0, 30, tzinfo=LOCAL_TIMEZONE),
                    Decimal("99.00"),
                ),
            ]
            for payment_date, amount in payments:
                db.add(
                    DailyPayment(
                        employee_id=self.employee_id,
                        amount=amount,
                        payment_date=payment_date.astimezone(timezone.utc),
                        registered_by_id=self.manager.id,
                    )
                )
            await db.commit()

    async def asyncTearDown(self) -> None:
        async with async_session() as db:
            await db.execute(
                delete(DailyPayment).where(
                    DailyPayment.employee_id == self.employee_id
                )
            )
            await db.execute(delete(Employee).where(Employee.id == self.employee_id))
            await db.commit()

        await engine.dispose()

    async def test_returns_monthly_totals_for_selected_year(self) -> None:
        async with async_session() as db:
            response = await employee_payment_dashboard(
                self.employee_id,
                2025,
                db,
                self.manager,
            )

        self.assertNotIn("error", response)
        self.assertEqual(response["year"], 2025)
        self.assertEqual(response["yearly_total"], 85.5)
        self.assertEqual(response["yearly_count"], 3)
        self.assertEqual(response["by_month"][0]["total"], 75.5)
        self.assertEqual(response["by_month"][0]["count"], 2)
        self.assertEqual(response["by_month"][11]["total"], 10.0)
        self.assertEqual(response["by_month"][11]["count"], 1)
        self.assertEqual(
            [payment["amount"] for payment in response["payments"]],
            [10.0, 25.5, 50.0],
        )
        self.assertIn(2025, response["years"])
        self.assertIn(2026, response["years"])

    async def test_filters_next_year_independently(self) -> None:
        async with async_session() as db:
            response = await employee_payment_dashboard(
                self.employee_id,
                2026,
                db,
                self.manager,
            )

        self.assertNotIn("error", response)
        self.assertEqual(response["year"], 2026)
        self.assertEqual(response["yearly_total"], 99.0)
        self.assertEqual(response["yearly_count"], 1)
        self.assertEqual(response["by_month"][0]["total"], 99.0)
        self.assertEqual(response["by_month"][11]["total"], 0.0)


if __name__ == "__main__":
    unittest.main()
