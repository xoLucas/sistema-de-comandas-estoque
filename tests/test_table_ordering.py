"""Tests for table display ordering used by the Mesas screen and settings."""

import os
import unittest

from sqlalchemy import delete, func, select
from sqlalchemy.engine import make_url

from app.core.database import async_session, engine
from app.core.seed import run_seed
from app.models.table import Table
from app.models.user import User
from app.routers.tables import (
    TableOrderUpdate,
    list_tables,
    list_tables_admin,
    reorder_tables,
)


RUN_INTEGRATION = os.getenv("RUN_DATABASE_INTEGRATION_TESTS") == "1"
DATABASE_NAME = make_url(os.getenv("DATABASE_URL", "sqlite:///unsafe")).database
SAFE_DATABASE = DATABASE_NAME == "ladsbeer_codex_test"


@unittest.skipUnless(
    RUN_INTEGRATION and SAFE_DATABASE,
    "requires RUN_DATABASE_INTEGRATION_TESTS=1 and database ladsbeer_codex_test",
)
class TableOrderingIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await run_seed()

        self.original_order: list[tuple[int, int]] = []
        self.created_ids: list[int] = []

        async with async_session() as db:
            self.manager = await db.scalar(
                select(User).where(User.role == "gerente").order_by(User.id)
            )
            balcoes = await db.execute(
                select(Table)
                .where(Table.is_balcao == True)
                .order_by(Table.balcao_number, Table.id)
            )
            self.balcoes = list(balcoes.scalars().all())
            self.balcao = self.balcoes[0]
            self.secondary_balcao = (
                self.balcoes[1] if len(self.balcoes) > 1 else None
            )
            original_rows = await db.execute(
                select(Table.id, Table.display_order)
                .where(Table.is_balcao == False)
                .order_by(Table.display_order, Table.number)
            )
            self.original_order = [
                (int(table_id), int(display_order))
                for table_id, display_order in original_rows.all()
            ]

            highest_number = await db.scalar(
                select(func.coalesce(func.max(Table.number), 0))
            )
            highest_order = await db.scalar(
                select(func.coalesce(func.max(Table.display_order), 0)).where(
                    Table.is_balcao == False
                )
            )

            self.active_a = Table(
                number=int(highest_number) + 9001,
                status="vazia",
                is_balcao=False,
                active=True,
                display_order=int(highest_order) + 1,
            )
            self.archived = Table(
                number=int(highest_number) + 9002,
                status="vazia",
                is_balcao=False,
                active=False,
                display_order=int(highest_order) + 2,
            )
            self.active_b = Table(
                number=int(highest_number) + 9003,
                status="vazia",
                is_balcao=False,
                active=True,
                display_order=int(highest_order) + 3,
            )
            db.add_all([self.active_a, self.archived, self.active_b])
            await db.commit()
            await db.refresh(self.active_a)
            await db.refresh(self.archived)
            await db.refresh(self.active_b)
            self.created_ids = [
                self.active_a.id,
                self.archived.id,
                self.active_b.id,
            ]

    async def asyncTearDown(self) -> None:
        async with async_session() as db:
            for table_id, display_order in self.original_order:
                table = await db.get(Table, table_id)
                if table:
                    table.display_order = display_order
            if self.created_ids:
                await db.execute(
                    delete(Table).where(Table.id.in_(self.created_ids))
                )
            await db.commit()
        await engine.dispose()

    async def test_admin_list_includes_archived_in_saved_order(self) -> None:
        async with async_session() as db:
            tables = await list_tables_admin(db=db, user=self.manager)

        ids = [table["id"] for table in tables]
        self.assertLess(
            ids.index(self.active_a.id),
            ids.index(self.archived.id),
        )
        self.assertLess(
            ids.index(self.archived.id),
            ids.index(self.active_b.id),
        )

    async def test_main_list_excludes_archived_and_keeps_relative_order(self) -> None:
        async with async_session() as db:
            tables = await list_tables(db=db, user=self.manager)

        ids = [table["id"] for table in tables]
        self.assertIn(self.active_a.id, ids)
        self.assertIn(self.active_b.id, ids)
        self.assertNotIn(self.archived.id, ids)
        self.assertLess(ids.index(self.active_a.id), ids.index(self.active_b.id))
        self.assertIn(self.balcao.id, ids)
        if self.secondary_balcao:
            self.assertIn(self.secondary_balcao.id, ids)
            self.assertLess(
                ids.index(self.balcao.id),
                ids.index(self.secondary_balcao.id),
            )
            self.assertEqual(ids[-1], self.secondary_balcao.id)
        else:
            self.assertEqual(ids[-1], self.balcao.id)

    async def test_reorder_persists_sequential_display_orders(self) -> None:
        all_ids = [table_id for table_id, _ in self.original_order] + self.created_ids
        desired_order = [self.active_b.id, self.active_a.id, self.archived.id] + [
            table_id for table_id, _ in self.original_order
        ]

        async with async_session() as db:
            response = await reorder_tables(
                TableOrderUpdate(table_ids=desired_order),
                db=db,
                user=self.manager,
            )
            self.assertEqual(response["message"], "Ordem das mesas atualizada")

            admin_tables = await list_tables_admin(db=db, user=self.manager)
            admin_ids = [table["id"] for table in admin_tables]
            self.assertEqual(admin_ids[:3], desired_order[:3])

            rows = await db.execute(
                select(Table.id, Table.display_order)
                .where(Table.is_balcao == False)
                .order_by(Table.display_order, Table.number)
            )
            order_map = {
                int(table_id): int(display_order)
                for table_id, display_order in rows.all()
            }
            self.assertEqual(order_map[self.active_b.id], 0)
            self.assertEqual(order_map[self.active_a.id], 1)
            self.assertEqual(order_map[self.archived.id], 2)
            self.assertEqual(len(set(order_map.values())), len(all_ids))

    async def test_reorder_rejects_duplicate_ids(self) -> None:
        all_ids = [table_id for table_id, _ in self.original_order] + self.created_ids
        async with async_session() as db:
            response = await reorder_tables(
                TableOrderUpdate(table_ids=[all_ids[0], all_ids[0]]),
                db=db,
                user=self.manager,
            )

        self.assertIn("duplicadas", response["error"])

    async def test_reorder_rejects_stale_list(self) -> None:
        all_ids = [table_id for table_id, _ in self.original_order] + self.created_ids
        async with async_session() as db:
            response = await reorder_tables(
                TableOrderUpdate(table_ids=all_ids[:-1]),
                db=db,
                user=self.manager,
            )

        self.assertIn("desatualizada", response["error"])


if __name__ == "__main__":
    unittest.main()
