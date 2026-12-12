import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.engine import make_url

import app.core.seed  # noqa: F401 - register the complete ORM model graph
from app.core.database import async_session, engine
from app.core.seed import run_seed
from app.models.setting import Setting
from app.models.table import Table
from app.routers.orders import _print_ficha_tickets


RUN_INTEGRATION = os.getenv("RUN_DATABASE_INTEGRATION_TESTS") == "1"
DATABASE_NAME = make_url(os.getenv("DATABASE_URL", "sqlite:///unsafe")).database
SAFE_DATABASE = DATABASE_NAME == "ladsbeer_codex_test"


class SecondaryBalcaoLabelTests(unittest.TestCase):
    def test_primary_balcao_keeps_short_label(self) -> None:
        table = Table(number=0, is_balcao=True, balcao_number=1)
        self.assertEqual(table.label, "Balcão")

    def test_secondary_balcao_uses_its_name(self) -> None:
        table = Table(
            number=-1,
            name="Balcão 2",
            is_balcao=True,
            balcao_number=2,
        )
        self.assertEqual(table.label, "Balcão 2")

    def test_secondary_balcao_falls_back_to_number_when_unnamed(self) -> None:
        table = Table(number=-1, is_balcao=True, balcao_number=2)
        self.assertEqual(table.label, "Balcão 2")

    def test_regular_table_label_is_unchanged(self) -> None:
        named = Table(number=5, name="Varanda", is_balcao=False)
        numbered = Table(number=6, is_balcao=False)
        self.assertEqual(named.label, "Varanda")
        self.assertEqual(numbered.label, "Mesa 6")


@unittest.skipUnless(
    RUN_INTEGRATION and SAFE_DATABASE,
    "requires RUN_DATABASE_INTEGRATION_TESTS=1 and database ladsbeer_codex_test",
)
class SecondaryBalcaoPrinterRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await run_seed()
        async with async_session() as db:
            balcao = await db.scalar(
                select(Table)
                .where(Table.is_balcao == True, Table.balcao_number == 2)
                .order_by(Table.id)
            )
            if not balcao:
                self.skipTest("secondary balcony was not created")
            self.secondary_label = balcao.label
            printer_setting = await db.scalar(
                select(Setting).where(Setting.key == "printer_nota_balcao_2")
            )
            printer_ip = await db.scalar(
                select(Setting).where(Setting.key == "printer_2_ip")
            )
            self.original_printer = printer_setting.value
            self.original_ip = printer_ip.value
            printer_setting.value = "2"
            printer_ip.value = "127.0.0.1"
            await db.commit()
            self.secondary_table = SimpleNamespace(
                id=balcao.id,
                number=balcao.number,
                label=balcao.label,
                is_balcao=True,
                balcao_number=2,
            )

    async def asyncTearDown(self) -> None:
        async with async_session() as db:
            printer_setting = await db.scalar(
                select(Setting).where(Setting.key == "printer_nota_balcao_2")
            )
            printer_ip = await db.scalar(
                select(Setting).where(Setting.key == "printer_2_ip")
            )
            printer_setting.value = self.original_printer
            printer_ip.value = self.original_ip
            await db.commit()
        await engine.dispose()

    async def test_ficha_uses_the_secondary_balcony_printer(self) -> None:
        order = SimpleNamespace(
            id=999,
            table_id=self.secondary_table.id,
            table=self.secondary_table,
            items=[
                SimpleNamespace(
                    quantity=2,
                    product=SimpleNamespace(name="Cerveja Teste"),
                )
            ],
        )
        captured = {}
        user = SimpleNamespace(name="Garçom Teste")

        def capture_send(data, function, printer, context):
            captured["data"] = data
            captured["function"] = function
            captured["printer"] = printer
            captured["context"] = context
            return True

        async with async_session() as db:
            with patch(
                "app.routers.orders.schedule_printer_send",
                side_effect=capture_send,
            ):
                result = await _print_ficha_tickets(db, order, user)

        self.assertNotIn("error", result)
        self.assertEqual(captured["function"], "nota")
        self.assertEqual(captured["printer"]["id"], "2")
        self.assertEqual(captured["context"]["table_label"], self.secondary_label)
        self.assertEqual(captured["context"]["waiter_name"], "Garçom Teste")

    async def test_missing_secondary_printer_does_not_fall_back(self) -> None:
        async with async_session() as db:
            printer_setting = await db.scalar(
                select(Setting).where(Setting.key == "printer_nota_balcao_2")
            )
            printer_setting.value = ""
            await db.commit()

        order = SimpleNamespace(
            id=1000,
            table_id=self.secondary_table.id,
            table=self.secondary_table,
            items=[
                SimpleNamespace(
                    quantity=1,
                    product=SimpleNamespace(name="Cerveja Teste"),
                )
            ],
        )
        captured = {}
        user = SimpleNamespace(name="Garçom Teste")

        def capture_send(data, function, printer, context):
            captured["printer"] = printer
            captured["context"] = context
            return True

        async with async_session() as db:
            with patch(
                "app.routers.orders.schedule_printer_send",
                side_effect=capture_send,
            ):
                result = await _print_ficha_tickets(db, order, user)

        self.assertIsNone(captured["printer"])
        self.assertEqual(captured["context"]["table_label"], self.secondary_label)
        self.assertEqual(captured["context"]["waiter_name"], "Garçom Teste")
        self.assertIn("impressora do balcão não configurada", result["message"])


if __name__ == "__main__":
    unittest.main()
