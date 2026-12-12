import asyncio
import logging
import socket
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image, ImageOps

from app.core.database import async_session
from app.models.setting import Setting
from app.services.notification_service import (
    create_printer_failure_notification,
    notification_to_dict,
)
from app.services.settings_service import get_setting, get_setting_as_int
from app.services.money_service import money, rate
from sqlalchemy import select

logger = logging.getLogger(__name__)

# The on-premise deployment runs a single Uvicorn worker. The queue below is
# process-local and keyed by the physical printer address (IP:port), so two
# printer IDs that point to the same device share the same FIFO queue.
PRINTER_QUEUE_MAX_SIZE = 100
PRINTER_RETRY_DELAY_SECONDS = 2.0
_BACKGROUND_TASKS: set[asyncio.Task] = set()


def _create_background_task(coro) -> asyncio.Task:
    """Keep a strong reference so fire-and-forget tasks are not collected."""
    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)

    def _on_done(finished: asyncio.Task) -> None:
        _BACKGROUND_TASKS.discard(finished)
        try:
            finished.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Background printer task failed")

    task.add_done_callback(_on_done)
    return task


ESC = b"\x1b"
GS = b"\x1d"


def _cmd(*parts: bytes) -> bytes:
    return b"".join(parts)


def _text(text: str) -> bytes:
    try:
        return text.encode("cp850")
    except UnicodeEncodeError:
        return text.encode("ascii", errors="ignore")


def _center(text: str, width: int) -> str:
    if len(text) >= width:
        return text
    padding = (width - len(text)) // 2
    return " " * padding + text


def _right(text: str, width: int) -> str:
    if len(text) >= width:
        return text
    return " " * (width - len(text)) + text


def _line(char: str = "-", width: int = 32) -> str:
    return char * width


def _format_money(value: object) -> str:
    amount = money(value)
    return f"R$ {amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _format_rate(value: object) -> str:
    amount = rate(value)
    text = format(amount, "f").rstrip("0").rstrip(".")
    return text or "0"


def _receipt_total_line(label: str, value: object, width: int) -> str:
    value_text = _format_money(value)
    available = width - len(value_text)
    label_text = label[: max(available - 2, 0)]
    return f"{label_text}{' ' * (available - len(label_text))}{value_text}"


def _receipt_item_lines(
    name: str,
    quantity: object,
    unit_price: object,
    subtotal: object,
    width: int,
) -> list[str]:
    max_name_len = max(1, width - 10)
    display_name = str(name)[:max_name_len]
    quantity_text = f"{quantity}x"
    first_line = f"{display_name:<{max_name_len}} {quantity_text:>8}"
    values = f"{_format_money(unit_price)}  {_format_money(subtotal)}"
    return [first_line, _right(values, width)]


def _wrap_text(text: str, width: int) -> list[str]:
    """Wrap a text into lines of at most `width` characters, breaking on spaces."""
    text = text.strip()
    if not text:
        return []
    words = text.split()
    lines: list[str] = []
    current = ""
    for word in words:
        if len(word) > width:
            if current:
                lines.append(current)
                current = ""
            for i in range(0, len(word), width):
                lines.append(word[i : i + width])
            continue
        if not current:
            current = word
        elif len(current) + 1 + len(word) <= width:
            current += " " + word
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def _print_terminal_preview(
    title: str, lines: list[str], *, exact_receipt: bool = False
) -> None:
    if exact_receipt:
        print("\n".join(lines))
        return
    print()
    print("=" * 40)
    print(f"IMPRESSORA TERMINAL - {title}")
    print("=" * 40)
    for line in lines:
        print(line)
    print("=" * 40)
    print()


LOGO_WIDTH_PERCENT = 60
DOTS_PER_COLUMN = 12
LOGO_CANDIDATES = (
    Path(__file__).resolve().parents[2] / "static" / "logo.png",
    Path(__file__).resolve().parents[2] / "static" / "logo.jpeg",
)


def _logo_width_dots(printer_width: int) -> int:
    """Return the logo width in dots (byte-aligned) for the configured column width."""
    full_width = max(1, int(printer_width)) * DOTS_PER_COLUMN
    width = full_width * LOGO_WIDTH_PERCENT // 100
    return max(8, width - (width % 8))


@lru_cache(maxsize=8)
def _render_logo_raster(path: str, _mtime_ns: int, target_width: int) -> bytes:
    """Render an image file as an ESC/POS ``GS v 0`` raster bitmap command."""
    with Image.open(path) as source:
        image = ImageOps.exif_transpose(source)
        if image.mode in ("RGBA", "LA", "P"):
            rgba = image.convert("RGBA")
            background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            image = Image.alpha_composite(background, rgba)
        image = image.convert("L")
        target_height = max(1, round(image.height * target_width / image.width))
        image = image.resize((target_width, target_height), Image.Resampling.LANCZOS)
        # ESC/POS uses 1 for black dots; inverting PIL's "1" mode matches that.
        image = ImageOps.invert(image.convert("1", dither=Image.Dither.NONE))
        bitmap = image.tobytes()

    width_bytes = target_width // 8
    header = bytes(
        [
            0x1D,
            0x76,
            0x30,
            0x00,
            width_bytes & 0xFF,
            (width_bytes >> 8) & 0xFF,
            target_height & 0xFF,
            (target_height >> 8) & 0xFF,
        ]
    )
    return header + bitmap


def load_logo_raster(printer_width: int = 32) -> bytes | None:
    """Build the logo raster for a printer width, or None when no usable logo exists."""
    target_width = _logo_width_dots(printer_width)
    for path in LOGO_CANDIDATES:
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError:
            continue
        try:
            return _render_logo_raster(str(path), mtime_ns, target_width)
        except Exception:
            logger.warning("Failed to render logo %s", path, exc_info=True)
    return None


class EscPosBuilder:
    def __init__(self, width: int = 32):
        self.width = width
        self.data = bytearray()
        self.data.extend(_cmd(ESC, b"@"))  # Initialize

    def align_center(self):
        self.data.extend(_cmd(ESC, b"a", b"\x01"))

    def align_left(self):
        self.data.extend(_cmd(ESC, b"a", b"\x00"))

    def align_right(self):
        self.data.extend(_cmd(ESC, b"a", b"\x02"))

    def bold_on(self):
        self.data.extend(_cmd(ESC, b"E", b"\x01"))

    def bold_off(self):
        self.data.extend(_cmd(ESC, b"E", b"\x00"))

    def text(self, text: str):
        self.data.extend(_text(text))

    def line(self, text: str = ""):
        self.text(text + "\n")

    def image(self, raster: bytes):
        """Print a pre-built ESC/POS raster bitmap, centered, with a trailing gap."""
        self.align_center()
        self.data.extend(raster)
        self.line("")

    def separator(self):
        self.line(_line("-", self.width))

    def double_separator(self):
        self.line(_line("=", self.width))

    def item_line(self, name: str, qty: int, unit_price: float, total: float):
        max_name_len = self.width - 10
        display_name = name[:max_name_len]
        qty_str = f"{qty}x"
        self.line(f"{display_name:<{max_name_len}} {qty_str:>8}")
        unit_str = _format_money(unit_price)
        total_str = _format_money(total)
        right_text = f"{unit_str}  {total_str}"
        self.line(_right(right_text, self.width))

    def total_line(self, label: str, value: float):
        value_str = _format_money(value)
        available = self.width - len(value_str)
        label_truncated = label[: max(available - 2, 0)]
        self.line(f"{label_truncated}{' ' * (available - len(label_truncated))}{value_str}")

    def cut(self):
        self.data.extend(b"\n\n\n")
        self.data.extend(_cmd(GS, b"V", b"\x00"))

    def size(self, width: int, height: int):
        """Altera o tamanho da fonte. width e height devem ser de 1 a 8."""
        # O protocolo ESC/POS aceita valores de 0 a 7 (que representam 1x a 8x)
        w = max(0, min(7, width - 1))
        h = max(0, min(7, height - 1))
        # O byte é calculado juntando a largura e a altura
        n = (w << 4) | h
        self.data.extend(_cmd(GS, b"!", bytes([n])))

    def build(self) -> bytes:
        return bytes(self.data)


async def _load_printer_config(printer_id: str) -> dict | None:
    async with async_session() as db:
        ip = await get_setting(db, f"printer_{printer_id}_ip", "")
        if not ip:
            return None
        return {
            "ip": ip,
            "port": await get_setting_as_int(db, f"printer_{printer_id}_port", 9100),
            "width": await get_setting_as_int(db, f"printer_{printer_id}_width", 48),
        }


async def _load_printer_config_full(printer_id: str | None) -> dict | None:
    if not printer_id:
        return None
    async with async_session() as db:
        ip = await get_setting(db, f"printer_{printer_id}_ip", "")
        if not ip:
            return None
        return {
            "id": printer_id,
            "name": await get_setting(db, f"printer_{printer_id}_name", f"Impressora {printer_id}"),
            "ip": ip,
            "port": await get_setting_as_int(db, f"printer_{printer_id}_port", 9100),
            "width": await get_setting_as_int(db, f"printer_{printer_id}_width", 48),
        }


async def get_printer_for_function(function: str) -> dict | None:
    async with async_session() as db:
        printer_id = await get_setting(db, f"printer_{function}", "")
    return await _load_printer_config_full(printer_id)


async def get_printer_for_balcao(table) -> dict | None:
    """Resolve the printer configured for a specific balcony.

    There is intentionally no fallback to the global ``printer_nota`` setting:
    a missing or invalid balcony printer must surface as a printer failure
    notification instead of silently printing somewhere else.
    """
    if not table or not getattr(table, "is_balcao", False):
        return None
    balcao_number = getattr(table, "balcao_number", None) or 1
    async with async_session() as db:
        printer_id = await get_setting(
            db, f"printer_nota_balcao_{balcao_number}", ""
        )
    return await _load_printer_config_full(printer_id)


async def list_configured_printers() -> list[dict]:
    """Return configured network printers as ``[{id, name}]`` (no IP exposed)."""
    async with async_session() as db:
        result = await db.execute(
            select(Setting.key).where(Setting.key.like("printer%ip"))
        )
        printer_ids = set()
        for key in result.scalars().all():
            printer_id = key[len("printer_"): -len("_ip")]
            if printer_id:
                printer_ids.add(printer_id)

        def _sort_key(value: str):
            return (0, int(value), "") if value.isdigit() else (1, 0, value)

        printers = []
        for printer_id in sorted(printer_ids, key=_sort_key):
            ip = await get_setting(db, f"printer_{printer_id}_ip", "")
            if not ip:
                continue
            name = await get_setting(
                db, f"printer_{printer_id}_name", f"Impressora {printer_id}"
            )
            printers.append({"id": printer_id, "name": name})
        return printers


def _send_data_to_socket(ip: str, port: int, data: bytes) -> None:
    """Synchronous helper to send data to a network printer."""
    with socket.create_connection((ip, port), timeout=5) as sock:
        sock.sendall(data)


async def _send_to_printer_backend(data: bytes, printer: dict) -> None:
    """Send raw ESC/POS data to a network printer over TCP."""
    await asyncio.to_thread(_send_data_to_socket, printer["ip"], printer["port"], data)


async def _send_to_printer_config(data: bytes, printer: dict) -> dict:
    try:
        await _send_to_printer_backend(data, printer)
        return {"success": True, "printer_name": printer.get("name", "impressora")}
    except socket.timeout:
        return {
            "success": False,
            "error": f"Tempo esgotado ao conectar em {printer.get('name', 'impressora')}",
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


async def _create_printer_failure_notification(
    function: str,
    result: dict,
    context: dict | None = None,
) -> None:
    from app.routers.ws import broadcast_notification

    context = context or {}
    failed_printer_id = context.get("failed_printer_id") or ""
    failed_printer_name = context.get("failed_printer_name") or (
        "não configurada" if not failed_printer_id else f"Impressora {failed_printer_id}"
    )
    async with async_session() as db:
        notification = await create_printer_failure_notification(
            db,
            function=function,
            failed_printer_id=failed_printer_id,
            failed_printer_name=failed_printer_name,
            error=result.get("error", "Erro desconhecido"),
            order_id=context.get("order_id"),
            table_id=context.get("table_id"),
            table_number=context.get("table_number"),
            table_label=context.get("table_label"),
            round_number=context.get("round_number"),
            items=context.get("items"),
            customer_name=context.get("customer_name"),
            waiter_name=context.get("waiter_name"),
            observation=context.get("observation"),
            ficha_mode=bool(context.get("ficha_mode")),
            receipt_data=context.get("receipt_data"),
            receipt_store_info=context.get("receipt_store_info"),
        )
        await broadcast_notification(notification_to_dict(notification))


@dataclass
class _PrintJob:
    data: bytes
    function: str
    printer: dict
    context: dict | None = None
    notify_on_failure: bool = True
    future: asyncio.Future | None = None


async def _process_print_job(job: _PrintJob) -> dict:
    """Send one job to one printer, retrying once inside the printer queue.

    Retrying inside the queue keeps the retry ordered with the other jobs for
    the same physical printer. Another job cannot overtake the retry.
    """
    result = await _send_to_printer_config(job.data, job.printer)
    if result.get("success"):
        return result

    logger.warning(
        "Printer %s failed (1st attempt): %s",
        job.printer.get("name", job.printer.get("id", "impressora")),
        result.get("error"),
    )
    await asyncio.sleep(PRINTER_RETRY_DELAY_SECONDS)

    result = await _send_to_printer_config(job.data, job.printer)
    if result.get("success"):
        return result

    logger.warning(
        "Printer %s failed (2nd attempt): %s",
        job.printer.get("name", job.printer.get("id", "impressora")),
        result.get("error"),
    )
    return result


class _PrinterQueueState:
    def __init__(self, key: str) -> None:
        self.key = key
        self.queue: asyncio.Queue[_PrintJob] = asyncio.Queue(
            maxsize=PRINTER_QUEUE_MAX_SIZE
        )
        self.worker = asyncio.create_task(
            self._run(),
            name=f"printer-queue:{key}",
        )

    async def _run(self) -> None:
        while True:
            job = await self.queue.get()
            result: dict = {
                "success": False,
                "error": "Falha inesperada na fila de impressão",
            }
            try:
                result = await _process_print_job(job)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unexpected error in printer queue %s", self.key)
            finally:
                self.queue.task_done()

            if job.future is not None and not job.future.done():
                job.future.set_result(result)
            elif not result.get("success") and job.notify_on_failure:
                try:
                    await _create_printer_failure_notification(
                        job.function, result, job.context
                    )
                except Exception:
                    logger.exception(
                        "Could not create printer failure notification for %s",
                        self.key,
                    )


_PRINTER_QUEUES: dict[str, _PrinterQueueState] = {}


def _printer_queue_key(printer: dict) -> str:
    return f"{printer['ip']}:{int(printer['port'])}"


def _get_printer_queue(printer: dict) -> _PrinterQueueState:
    key = _printer_queue_key(printer)
    state = _PRINTER_QUEUES.get(key)
    if state is None or state.worker.done():
        if state is not None:
            logger.warning("Restarting printer queue %s after worker exit", key)
        state = _PrinterQueueState(key)
        _PRINTER_QUEUES[key] = state
    return state


def _schedule_failure_notification(
    function: str,
    error: str,
    context: dict | None = None,
) -> None:
    _create_background_task(
        _create_printer_failure_notification(
            function,
            {"success": False, "error": error},
            context,
        )
    )


def _enqueue_print_job(
    printer: dict,
    data: bytes,
    function: str,
    context: dict | None,
    *,
    wait: bool,
    notify_on_failure: bool,
) -> tuple[asyncio.Future | None, bool]:
    state = _get_printer_queue(printer)
    future = asyncio.get_running_loop().create_future() if wait else None
    job = _PrintJob(
        data=data,
        function=function,
        printer=printer,
        context=context,
        notify_on_failure=notify_on_failure,
        future=future,
    )

    try:
        state.queue.put_nowait(job)
    except asyncio.QueueFull:
        error = "Fila de impressão cheia"
        logger.warning("Printer queue %s is full; dropping job", state.key)
        if future is not None:
            future.set_result({"success": False, "error": error})
        elif notify_on_failure:
            _schedule_failure_notification(function, error, context)
        return future, False

    return future, True


async def send_to_printer_config(
    data: bytes,
    printer: dict,
    function: str = "impressao",
) -> dict:
    """Queue data for a printer and wait for the queued job to finish."""
    if not printer:
        return {"success": False, "error": "Impressora não configurada"}
    future, queued = _enqueue_print_job(
        printer,
        data,
        function,
        None,
        wait=True,
        notify_on_failure=False,
    )
    if not queued:
        return {"success": False, "error": "Fila de impressão cheia"}
    result = await future
    if result.get("success"):
        return {
            "success": True,
            "printer_name": printer.get("name", "impressora"),
        }
    return result


async def send_to_printer(data: bytes, printer_id: str | None = None) -> dict:
    config = await _load_printer_config(printer_id) if printer_id else None
    if not config:
        return {"success": False, "error": "Impressora não configurada"}
    return await send_to_printer_config(data, config)


def schedule_printer_send(
    data: bytes,
    function: str,
    printer: dict | None,
    context: dict | None = None,
) -> bool:
    """Queue a fire-and-forget print job.

    Jobs are serialized per physical printer address (IP:port), including
    different printer IDs that resolve to the same device. Returns whether the
    job was actually accepted by the queue.
    """
    if printer is None:
        _schedule_failure_notification(
            function,
            "Impressora não configurada",
            context,
        )
        return False
    _future, queued = _enqueue_print_job(
        printer,
        data,
        function,
        context,
        wait=False,
        notify_on_failure=True,
    )
    return queued


async def shutdown_printer_queues() -> None:
    """Cancel queue workers during application shutdown.

    The queue is intentionally process-local. Pending jobs are reported in the
    log because they cannot be recovered after the process exits.
    """
    states = list(_PRINTER_QUEUES.values())
    _PRINTER_QUEUES.clear()
    queue_workers = []
    for state in states:
        pending = state.queue.qsize()
        if pending:
            logger.warning(
                "Printer queue %s shutting down with %s pending job(s)",
                state.key,
                pending,
            )
        state.worker.cancel()
        queue_workers.append(state.worker)

    background_tasks = list(_BACKGROUND_TASKS)
    for task in background_tasks:
        task.cancel()

    tasks = queue_workers + background_tasks
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _BACKGROUND_TASKS.clear()


def build_order_receipt(
    order_data: dict,
    store_info: dict,
    printer_width: int = 32,
) -> bytes:
    b = EscPosBuilder(width=printer_width)

    preview_lines: list[str] = []

    def write_line(text: str, *, align: str = "left", bold: bool = False) -> None:
        if align == "center":
            b.align_center()
            preview_lines.append(_center(text, printer_width))
        else:
            b.align_left()
            preview_lines.append(text)
        if bold:
            b.bold_on()
        else:
            b.bold_off()
        b.line(text)

    def write_total(label: str, value: object, *, bold: bool = False) -> None:
        write_line(_receipt_total_line(label, value, printer_width), bold=bold)

    def separator(char: str = "-") -> None:
        write_line(_line(char, printer_width))

    printed_at = order_data.get("printed_at")
    if isinstance(printed_at, str):
        try:
            printed_at = datetime.fromisoformat(printed_at)
        except ValueError:
            printed_at = None
    if not isinstance(printed_at, datetime):
        printed_at = datetime.now(ZoneInfo("America/Sao_Paulo"))
    elif printed_at.tzinfo is None:
        printed_at = printed_at.replace(tzinfo=ZoneInfo("America/Sao_Paulo"))
    else:
        printed_at = printed_at.astimezone(ZoneInfo("America/Sao_Paulo"))

    receipt_type = order_data.get("receipt_type", "counter_receipt")
    status_text = (order_data.get("status_text") or "").strip()
    product_total = money(order_data.get("total", 0))
    paid_product = money(order_data.get("partial_payment", 0))
    paid_service = money(order_data.get("partial_service_charge", 0))
    service_total = money(order_data.get("service_charge_amount", 0))
    service_pct = rate(order_data.get("service_charge_pct", 0))
    payment_method = order_data.get("payment_method")
    payment_labels = {
        "dinheiro": "Dinheiro",
        "pix": "PIX",
        "cartao_credito": "Cartão de crédito",
        "cartao_debito": "Cartão de débito",
        "nao_informado": "Não informado",
    }

    logo = load_logo_raster(printer_width)
    if logo:
        b.image(logo)
        preview_lines.append("[LOGO]")

    separator()
    write_line("NOTA NAO FISCAL", bold=True)
    if receipt_type == "table_quote" and not status_text:
        write_line("OPCOES DE PAGAMENTO", bold=True)
    if status_text:
        separator("=")
        write_line(status_text, align="center", bold=True)
        write_line("NAO COBRAR", align="center", bold=True)
        separator("=")
    write_line(f"Comanda: #{order_data.get('order_id', '')}")
    write_line(f"Mesa: {order_data.get('table_label', '')}")
    if order_data.get("customer_name"):
        write_line(f"Cliente: {order_data['customer_name']}")
    write_line(f"Data: {printed_at.strftime('%d/%m/%Y %H:%M')}")
    separator()
    write_line("ITENS CONSUMIDOS", bold=True)
    separator()

    for item in order_data.get("items", []):
        for item_line in _receipt_item_lines(
            item.get("product_name", ""),
            item.get("quantity", 1),
            item.get("unit_price", 0),
            item.get("subtotal", 0),
            printer_width,
        ):
            write_line(item_line)

    separator()

    if status_text:
        write_total("VALOR ORIGINAL", money(product_total + service_total), bold=True)
    elif receipt_type == "table_quote":
        remaining_product = money(
            order_data.get("amount_without_service", max(Decimal("0.00"), product_total - paid_product))
        )
        optional_service = money(order_data.get("optional_service_amount", 0))
        amount_with_service = money(
            order_data.get("amount_with_service", remaining_product + optional_service)
        )
        write_total("TOTAL PRODUTOS", product_total)
        if paid_product > 0:
            write_total("PAGO ANTES (PRODUTOS)", paid_product)
        if paid_service > 0:
            write_total("GORJETA JA PAGA", paid_service)
        #write_total("RESTANTE PRODUTOS", remaining_product)
        write_total("SUBTOTAL", remaining_product, bold=True) # É o novo "Restante produtos", e significa o valor que o cliente vai pagar sem a taxa
        write_total(f"TAXA OPCIONAL ({_format_rate(service_pct)}%)", optional_service)
        separator("=")
        #write_total("A PAGAR SEM TAXA", remaining_product, bold=True)
        #write_total("A PAGAR COM TAXA", amount_with_service, bold=True)
        write_total("TOTAL", amount_with_service, bold=True) # É o novo "A pagar com taxa"

    else:
        remaining_service = money(max(Decimal("0.00"), service_total - paid_service))
        paid_now = money(
            order_data.get(
                "final_total",
                max(Decimal("0.00"), product_total - paid_product) + remaining_service,
            )
        )
        gross_total = money(product_total + service_total)
        write_total("TOTAL PRODUTOS", product_total)
        if paid_service > 0:
            write_total("GORJETA JA PAGA", paid_service)
        if remaining_service > 0:
            service_label = (
                f"TAXA ATUAL ({_format_rate(service_pct)}%)"
                if service_pct > 0
                else "GORJETA ATUAL"
            )
            write_total(service_label, remaining_service)
        if paid_product > 0 or paid_service > 0:
            write_total("TOTAL DA COMANDA", gross_total)
            write_total("PAGO ANTES", money(paid_product + paid_service))
            partial_payments = order_data.get("partial_payments") or []
            if partial_payments:
                write_line("PAGAMENTOS PARCIAIS", bold=True)
                for partial in partial_payments:
                    partial_method = partial.get("payment_method") or "nao_informado"
                    write_total(
                        f"  {payment_labels.get(partial_method, partial_method)}",
                        partial.get("amount", 0),
                    )
            separator("=")
            write_total("PAGO NO FECHAMENTO", paid_now, bold=True)
        else:
            write_total("TOTAL PAGO", paid_now, bold=True)
        if payment_method and paid_now > 0:
            write_line(
                f"Pagamento: {payment_labels.get(payment_method, payment_method)}"
            )
        if order_data.get("amount_received") is not None:
            write_total("VALOR RECEBIDO", order_data["amount_received"])
        if order_data.get("change_amount") is not None:
            write_total("TROCO", order_data["change_amount"])

    separator()
    footer = store_info.get("ticket_footer")
    if footer:
        write_line(footer, align="center")
    write_line("Obrigado pela preferencia!", align="center")
    b.cut()

    _print_terminal_preview("NOTA", preview_lines, exact_receipt=True)

    return b.build()

def build_ficha_ticket(
    store_name: str,
    product_name: str,
    printer_width: int = 32, # 48 colunas para impressora 80mm
) -> bytes:
    """Build a minimal "ficha" ticket: store name, date/time and product."""
    b = EscPosBuilder(width=printer_width)

    logo = load_logo_raster(printer_width)
    if logo:
        b.image(logo)

    b.align_center()

    now = datetime.now(ZoneInfo("America/Sao_Paulo"))
    b.line(now.strftime("%d/%m/%Y %H:%M"))
    
    b.bold_on()
    
    b.size(2, 2) 

    b.line(product_name)

    # Retorna para o tamanho normal
    b.size(1, 1)

    b.bold_off()
    b.separator()

    b.cut()

    preview_lines = ["[LOGO]"] if logo else []
    preview_lines.extend(
        [
            store_name,
            now.strftime("%d/%m/%Y %H:%M"),
            f"** {product_name} **",
        ]
    )
    _print_terminal_preview("FICHA", preview_lines)

    return b.build()

def build_kitchen_ticket(
    table_number: int,
    round_number: int,
    prep_items: list[dict],
    waiter_name: str,
    customer_name: str | None,
    order_id: int | None,
    printer_width: int = 32,
    observation: str | None = None,
    table_label: str | None = None,
) -> bytes:
    b = EscPosBuilder(width=printer_width)

    b.align_center()
    b.bold_on()
    b.line("COZINHA")
    b.bold_off()
    b.separator()

    b.align_left()
    display_table = table_label if table_label else f"Mesa {table_number}"
    b.line(f"MESA: {display_table}")
    if order_id:
        b.line(f"COMANDA: {order_id}")
    b.line(f"PEDIDO: {round_number}")
    if customer_name:
        b.line(f"CLIENTE: {customer_name}")
    b.line(f"GARCOM: {waiter_name}")
    now = datetime.now(ZoneInfo("America/Sao_Paulo"))
    b.line(f"HORA: {now.strftime('%H:%M')}")
    b.separator()

    b.line("ITENS:")
    for p in prep_items:
        b.line(f"  {p['quantity']}x {p['name']}")

    if observation:
        b.separator()
        b.bold_on()
        b.line("OBSERVACAO:")
        b.bold_off()
        for obs_line in _wrap_text(observation, printer_width):
            b.line(obs_line)

    b.separator()

    b.cut()

    preview_lines = [
        "COZINHA",
        f"MESA: {display_table}",
    ]
    if order_id:
        preview_lines.append(f"COMANDA: {order_id}")
    preview_lines.append(f"PEDIDO: {round_number}")
    if customer_name:
        preview_lines.append(f"CLIENTE: {customer_name}")
    preview_lines.append(f"GARCOM: {waiter_name}")
    preview_lines.append(f"HORA: {now.strftime('%H:%M')}")
    preview_lines.append("-" * 32)
    for p in prep_items:
        preview_lines.append(f"  {p['quantity']}x {p['name']}")
    if observation:
        preview_lines.append("-" * 32)
        preview_lines.append("OBSERVACAO:")
        preview_lines.extend(_wrap_text(observation, 32))
    _print_terminal_preview("COZINHA", preview_lines)

    return b.build()


def build_bar_ticket(
    table_number: int,
    round_number: int,
    bar_items: list[dict],
    waiter_name: str,
    customer_name: str | None,
    order_id: int | None,
    printer_width: int = 32,
    observation: str | None = None,
    table_label: str | None = None,
) -> bytes:
    b = EscPosBuilder(width=printer_width)

    b.align_center()
    b.bold_on()
    b.line("BAR")
    b.bold_off()
    b.separator()

    b.align_left()
    display_table = table_label if table_label else f"Mesa {table_number}"
    b.line(f"MESA: {display_table}")
    if order_id:
        b.line(f"COMANDA: {order_id}")
    b.line(f"PEDIDO: {round_number}")
    if customer_name:
        b.line(f"CLIENTE: {customer_name}")
    b.line(f"GARCOM: {waiter_name}")
    now = datetime.now(ZoneInfo("America/Sao_Paulo"))
    b.line(f"HORA: {now.strftime('%H:%M')}")
    b.separator()

    b.line("BEBIDAS:")
    for b_item in bar_items:
        b.line(f"  {b_item['quantity']}x {b_item['name']}")

    if observation:
        b.separator()
        b.bold_on()
        b.line("OBSERVACAO:")
        b.bold_off()
        for obs_line in _wrap_text(observation, printer_width):
            b.line(obs_line)

    b.separator()

    b.cut()

    preview_lines = [
        "BAR",
        f"MESA: {display_table}",
    ]
    if order_id:
        preview_lines.append(f"COMANDA: {order_id}")
    preview_lines.append(f"PEDIDO: {round_number}")
    if customer_name:
        preview_lines.append(f"CLIENTE: {customer_name}")
    preview_lines.append(f"GARCOM: {waiter_name}")
    preview_lines.append(f"HORA: {now.strftime('%H:%M')}")
    preview_lines.append("-" * 32)
    for b_item in bar_items:
        preview_lines.append(f"  {b_item['quantity']}x {b_item['name']}")
    if observation:
        preview_lines.append("-" * 32)
        preview_lines.append("OBSERVACAO:")
        preview_lines.extend(_wrap_text(observation, 32))
    _print_terminal_preview("BAR", preview_lines)

    return b.build()
