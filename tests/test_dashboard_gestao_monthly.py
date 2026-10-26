"""Tests for the monthly sales/gross-profit series used by the Gestão dashboard.

Business rules covered:
- The chart always contains all 12 months of the selected local year.
- Month boundaries follow America/Sao_Paulo and cover the full calendar month.
- Each month reuses the canonical ``compute_period_profit`` calculation.
"""

from datetime import datetime, timezone
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from app.routers.dashboards import (
    _month_utc_bounds,
    _monthly_sales_profit_series,
    _months_for_year,
)


class YearMonthsTests(TestCase):
    def test_returns_all_months_of_the_year_oldest_first(self) -> None:
        months = _months_for_year(2026)

        self.assertEqual(len(months), 12)
        self.assertEqual(months[0], (2026, 1))
        self.assertEqual(months[-1], (2026, 12))
        self.assertEqual(
            months,
            [(2026, month) for month in range(1, 13)],
        )


class MonthUtcBoundsTests(TestCase):
    def test_january_uses_full_local_month(self) -> None:
        start, end = _month_utc_bounds(2026, 1)

        self.assertEqual(start, datetime(2026, 1, 1, 3, 0, tzinfo=timezone.utc))
        self.assertEqual(
            end,
            datetime(2026, 2, 1, 2, 59, 59, 999999, tzinfo=timezone.utc),
        )

    def test_february_leap_year_ends_on_day_29(self) -> None:
        start, end = _month_utc_bounds(2024, 2)

        self.assertEqual(start, datetime(2024, 2, 1, 3, 0, tzinfo=timezone.utc))
        self.assertEqual(
            end,
            datetime(2024, 3, 1, 2, 59, 59, 999999, tzinfo=timezone.utc),
        )


class MonthlySalesProfitSeriesTests(IsolatedAsyncioTestCase):
    async def test_uses_canonical_profit_and_formats_labels(self) -> None:
        calls: list[tuple[datetime, datetime]] = []

        async def fake_period_profit(start, end, db):
            calls.append((start, end))
            return {
                "total_sales": 100.0,
                "total_cogs": 40.0,
                "gross_profit": 60.0,
            }

        with patch(
            "app.routers.dashboards.compute_period_profit",
            new=fake_period_profit,
        ):
            series = await _monthly_sales_profit_series(2026, object())

        self.assertEqual(len(series), 12)
        self.assertEqual(
            [item["label"] for item in series],
            [
                "Jan", "Fev", "Mar", "Abr", "Mai", "Jun",
                "Jul", "Ago", "Set", "Out", "Nov", "Dez",
            ],
        )
        self.assertEqual(series[0]["month"], "2026-01")
        self.assertEqual(series[-1]["month"], "2026-12")
        self.assertEqual(series[0]["total_sales"], 100.0)
        self.assertEqual(series[0]["total_cogs"], 40.0)
        self.assertEqual(series[0]["gross_profit"], 60.0)
        self.assertEqual(calls[0], _month_utc_bounds(2026, 1))
        self.assertEqual(calls[-1], _month_utc_bounds(2026, 12))


if __name__ == "__main__":
    import unittest

    unittest.main()
