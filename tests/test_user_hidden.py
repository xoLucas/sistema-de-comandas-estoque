"""Tests for soft-hiding login users while preserving linked data."""

import os
import unittest
from uuid import uuid4

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import delete, select
from sqlalchemy.engine import make_url

from app.core.database import async_session, engine
from app.core.security import create_access_token, hash_password
from app.core.seed import run_seed
from app.models.employee import Employee
from app.models.user import User
from app.routers.auth import LoginRequest, delete_user, list_users, login
from app.routers.auth_deps import get_current_user


RUN_INTEGRATION = os.getenv("RUN_DATABASE_INTEGRATION_TESTS") == "1"
DATABASE_NAME = make_url(os.getenv("DATABASE_URL", "sqlite:///unsafe")).database
SAFE_DATABASE = DATABASE_NAME == "ladsbeer_codex_test"


@unittest.skipUnless(
    RUN_INTEGRATION and SAFE_DATABASE,
    "requires RUN_DATABASE_INTEGRATION_TESTS=1 and database ladsbeer_codex_test",
)
class UserHiddenIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await run_seed()

        async with async_session() as db:
            self.manager = await db.scalar(
                select(User)
                .where(User.role == "gerente", User.is_hidden == False)
                .order_by(User.id)
            )
            unique = uuid4().hex[:8]
            self.username = f"hidden_{unique}"
            self.user = User(
                username=self.username,
                password_hash=hash_password("secret123"),
                name="Hidden Test",
                role="garcom",
                is_registered=True,
                is_active=True,
            )
            db.add(self.user)
            await db.flush()

            self.employee = Employee(
                name="Hidden Test Employee",
                role="Garçom",
                user_id=self.user.id,
                active=True,
            )
            db.add(self.employee)
            await db.commit()
            await db.refresh(self.user)
            await db.refresh(self.employee)

            self.user_id = self.user.id
            self.employee_id = self.employee.id
            self.token = create_access_token(
                {"sub": str(self.user.id), "role": self.user.role}
            )

    async def asyncTearDown(self) -> None:
        async with async_session() as db:
            await db.execute(
                delete(Employee).where(Employee.id == self.employee_id)
            )
            await db.execute(delete(User).where(User.id == self.user_id))
            await db.commit()
        await engine.dispose()

    async def test_hide_preserves_user_row_and_linked_employee(self) -> None:
        async with async_session() as db:
            response = await delete_user(
                self.user_id,
                current_user=self.manager,
                db=db,
            )
            self.assertIn("removido da lista", response["message"])

        async with async_session() as db:
            user = await db.get(User, self.user_id)
            employee = await db.get(Employee, self.employee_id)

        self.assertIsNotNone(user)
        self.assertTrue(user.is_hidden)
        self.assertFalse(user.is_active)
        self.assertIsNotNone(user.hidden_at)
        self.assertIsNotNone(employee)
        self.assertEqual(employee.user_id, self.user_id)

    async def test_hidden_user_is_not_listed_and_cannot_login(self) -> None:
        async with async_session() as db:
            await delete_user(
                self.user_id,
                current_user=self.manager,
                db=db,
            )

        async with async_session() as db:
            users = await list_users(user=self.manager, db=db)
        self.assertNotIn(self.user_id, [item["id"] for item in users])

        async with async_session() as db:
            with self.assertRaises(HTTPException) as login_error:
                await login(
                    LoginRequest(username=self.username, password="secret123"),
                    db=db,
                )
        self.assertEqual(login_error.exception.status_code, 401)

    async def test_hidden_user_session_token_is_rejected(self) -> None:
        async with async_session() as db:
            await delete_user(
                self.user_id,
                current_user=self.manager,
                db=db,
            )

        async with async_session() as db:
            credentials = HTTPAuthorizationCredentials(
                scheme="Bearer",
                credentials=self.token,
            )
            with self.assertRaises(HTTPException) as auth_error:
                await get_current_user(
                    request=None,
                    credentials=credentials,
                    db=db,
                )
        self.assertEqual(auth_error.exception.status_code, 401)


if __name__ == "__main__":
    unittest.main()
