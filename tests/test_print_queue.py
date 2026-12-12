import asyncio
import unittest
from unittest.mock import patch

import app.core.seed  # noqa: F401 - register the complete ORM model graph
from app.services import printer_service


def _printer(printer_id: str, ip: str, port: int = 9100) -> dict:
    return {
        "id": printer_id,
        "name": f"Impressora {printer_id}",
        "ip": ip,
        "port": port,
        "width": 48,
    }


class PrinterQueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self) -> None:
        await printer_service.shutdown_printer_queues()

    async def test_different_ids_for_same_device_share_one_fifo_queue(self) -> None:
        events: list[tuple[str, str]] = []
        active = 0
        max_active = 0

        async def fake_send(data: bytes, printer: dict) -> dict:
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            events.append((printer["id"], "start"))
            await asyncio.sleep(0.03)
            events.append((printer["id"], "end"))
            active -= 1
            return {"success": True, "printer_name": printer["name"]}

        with patch.object(printer_service, "_send_to_printer_config", new=fake_send):
            results = await asyncio.gather(
                printer_service.send_to_printer_config(
                    b"first", _printer("1", "10.0.0.10"), function="nota"
                ),
                printer_service.send_to_printer_config(
                    b"second", _printer("2", "10.0.0.10"), function="nota"
                ),
            )

        self.assertTrue(all(result["success"] for result in results))
        self.assertEqual(max_active, 1)
        self.assertEqual(
            events,
            [
                ("1", "start"),
                ("1", "end"),
                ("2", "start"),
                ("2", "end"),
            ],
        )

    async def test_jobs_for_different_printers_can_overlap(self) -> None:
        active = 0
        max_active = 0

        async def fake_send(data: bytes, printer: dict) -> dict:
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.03)
            active -= 1
            return {"success": True, "printer_name": printer["name"]}

        with patch.object(printer_service, "_send_to_printer_config", new=fake_send):
            results = await asyncio.gather(
                printer_service.send_to_printer_config(
                    b"first", _printer("1", "10.0.0.10"), function="nota"
                ),
                printer_service.send_to_printer_config(
                    b"second", _printer("2", "10.0.0.11"), function="nota"
                ),
            )

        self.assertTrue(all(result["success"] for result in results))
        self.assertEqual(max_active, 2)

    async def test_failure_retries_inside_queue_and_notifies_once(self) -> None:
        attempts = 0
        notifications: list[tuple[str, dict, dict | None]] = []
        notified = asyncio.Event()

        async def fake_send(data: bytes, printer: dict) -> dict:
            nonlocal attempts
            attempts += 1
            return {"success": False, "error": "offline"}

        async def fake_notification(
            function: str,
            result: dict,
            context: dict | None,
        ) -> None:
            notifications.append((function, result, context))
            notified.set()

        context = {"table_label": "Balcão 2", "order_id": 123}
        with (
            patch.object(printer_service, "_send_to_printer_config", new=fake_send),
            patch.object(
                printer_service,
                "_create_printer_failure_notification",
                new=fake_notification,
            ),
            patch.object(printer_service, "PRINTER_RETRY_DELAY_SECONDS", 0),
        ):
            printer_service.schedule_printer_send(
                b"ticket",
                "nota",
                _printer("2", "10.0.0.10"),
                context,
            )
            await asyncio.wait_for(notified.wait(), timeout=2)

        self.assertEqual(attempts, 2)
        self.assertEqual(len(notifications), 1)
        self.assertEqual(notifications[0][0], "nota")
        self.assertEqual(notifications[0][2], context)

    async def test_missing_printer_notifies_without_using_another_printer(self) -> None:
        notifications: list[tuple[str, dict, dict | None]] = []
        notified = asyncio.Event()

        async def fake_notification(
            function: str,
            result: dict,
            context: dict | None,
        ) -> None:
            notifications.append((function, result, context))
            notified.set()

        with patch.object(
            printer_service,
            "_create_printer_failure_notification",
            new=fake_notification,
        ):
            printer_service.schedule_printer_send(
                b"ticket",
                "nota",
                None,
                {"table_label": "Balcão"},
            )
            await asyncio.wait_for(notified.wait(), timeout=2)

        self.assertEqual(len(notifications), 1)
        self.assertEqual(notifications[0][1]["error"], "Impressora não configurada")


if __name__ == "__main__":
    unittest.main()
