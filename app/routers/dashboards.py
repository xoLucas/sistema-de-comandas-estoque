from datetime import datetime, date, timezone, timedelta
from collections import defaultdict
from io import StringIO
from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse, JSONResponse
from sqlalchemy import select, func, cast, Date, or_, extract, case, desc
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload, aliased

from app.core.database import get_db
from app.core.timezone import (
    as_local,
    format_local_date,
    local_date,
    local_day_to_utc_range,
    parse_local_date_range,
    today_local,
)
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.order_round import OrderRound
from app.models.product import Product
from app.models.table import Table
from app.models.user import User
from app.models.customer import Customer
from app.models.employee import Employee
from app.models.consignment import ConsignmentOrder, ConsignmentOrderItem, ConsignmentPayment
from app.models.cash_register_session import CashRegisterSession
from app.models.cash_register_movement import CashRegisterMovement
from app.models.expense import Expense
from app.models.stock_history import StockHistory
from app.models.cash_position_movement import CashPositionMovement
from app.models.payment import PaymentRefund, PaymentRefundItem
from app.routers.auth_deps import get_current_user
from app.routers.financial import (
    compute_period_profit,
    _consignment_tips_paid_in_period,
    _direct_payment_waiter_totals,
    _direct_service_in_period,
    _net_service_in_period,
    _refund_from_estornada_order,
    _resolve_waiter_name,
    serialize_order_sale,
)
from app.services.cash_service import compute_payment_breakdown
from app.services.stock_service import (
    stock_status,
    is_pack,
    pack_stock_for_product,
    total_inventory_cost,
)
from app.services.consignment_service import fetch_consignment_payments
from app.services.money_service import ZERO, as_float, money
from app.services.payment_service import display_credit_name
from app.services.refund_reporting_service import (
    refund_from_cancelled_consignment,
    refund_reverses_product_metrics,
    refund_reverses_product_metrics_clause,
)

router = APIRouter(prefix="/api/dashboards", tags=["dashboards"])


def _require_manager(user: User) -> bool:
    return user.role == "gerente"


def _default_ranges() -> tuple[date, date]:
    today = today_local()
    return today, today


def _current_local_month() -> int:
    return today_local().month


def _parse_dates(
    start_date: str | None,
    end_date: str | None,
    default_days: int = 7,
) -> tuple[datetime, datetime, date, date]:
    return parse_local_date_range(start_date, end_date, default_days=default_days)


MONTH_LABELS = {
    1: "Jan",
    2: "Fev",
    3: "Mar",
    4: "Abr",
    5: "Mai",
    6: "Jun",
    7: "Jul",
    8: "Ago",
    9: "Set",
    10: "Out",
    11: "Nov",
    12: "Dez",
}


def _months_for_year(year: int) -> list[tuple[int, int]]:
    """Return all local months of a calendar year, oldest first."""
    return [(year, month) for month in range(1, 13)]


def _month_utc_bounds(year: int, month: int) -> tuple[datetime, datetime]:
    """Return the UTC range covering a full local calendar month."""
    first_day = date(year, month, 1)
    next_first_day = (
        date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    )
    last_day = next_first_day - timedelta(days=1)
    start_utc, _ = local_day_to_utc_range(first_day)
    _, end_utc = local_day_to_utc_range(last_day)
    return start_utc, end_utc


async def _monthly_sales_profit_series(
    year: int,
    db: AsyncSession,
) -> list[dict[str, Any]]:
    """Build the monthly sales and gross profit series for a calendar year.

    Reuses ``compute_period_profit`` so the dashboard series follows exactly the
    same financial rules as the period cards and reports.
    """
    series: list[dict[str, Any]] = []
    for item_year, month in _months_for_year(year):
        start_utc, end_utc = _month_utc_bounds(item_year, month)
        profit = await compute_period_profit(start_utc, end_utc, db)
        series.append(
            {
                "month": f"{item_year:04d}-{month:02d}",
                "label": MONTH_LABELS[month],
                "total_sales": profit["total_sales"],
                "total_cogs": profit["total_cogs"],
                "gross_profit": profit["gross_profit"],
            }
        )
    return series


async def _available_gestao_years(db: AsyncSession) -> set[int]:
    """Return local years with financial activity relevant to the chart."""
    order_year = extract(
        "year", func.timezone("America/Sao_Paulo", Order.closed_at)
    )
    consignment_payment_year = extract(
        "year", func.timezone("America/Sao_Paulo", ConsignmentPayment.created_at)
    )
    consignment_year = extract(
        "year", func.timezone("America/Sao_Paulo", ConsignmentOrder.created_at)
    )
    refund_year = extract(
        "year", func.timezone("America/Sao_Paulo", PaymentRefund.created_at)
    )

    queries = [
        select(order_year)
        .where(
            Order.status == "finalizada",
            Order.is_estorno == False,
            Order.closed_at.is_not(None),
        )
        .group_by(order_year),
        select(consignment_payment_year).group_by(consignment_payment_year),
        select(consignment_year)
        .where(ConsignmentOrder.status != "cancelado")
        .group_by(consignment_year),
        select(refund_year).group_by(refund_year),
    ]

    years: set[int] = set()
    for query in queries:
        result = await db.execute(query)
        years.update(
            int(value) for value in result.scalars().all() if value is not None
        )
    return years


async def _gestao_monthly_payload(year: int, db: AsyncSession) -> dict[str, Any]:
    """Return the year selector data and the monthly chart series."""
    available_years = await _available_gestao_years(db)
    available_years.add(year)
    available_years.add(today_local().year)
    return {
        "year": year,
        "years": sorted(available_years, reverse=True),
        "by_month": await _monthly_sales_profit_series(year, db),
    }


def _csv_response(filename: str, headers: list[str], rows: list[list[Any]]) -> StreamingResponse:
    output = StringIO()
    output.write(";".join(headers) + "\n")
    for row in rows:
        output.write(";".join(str(cell) for cell in row) + "\n")
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _serialize_dashboard_consignment(consignment: ConsignmentOrder) -> dict[str, Any]:
    """Serialize a consignment for the dashboard's read-only sales log."""
    return {
        "entry_type": "consignado",
        "consignment_id": consignment.id,
        "source_order_id": consignment.source_order_id,
        "customer_id": consignment.customer_id,
        "customer_name": consignment.customer.name if consignment.customer else None,
        "waiter_name": consignment.credited_waiter_name or "N/A",
        "order_type": consignment.order_type,
        "status": consignment.status,
        "created_at": (
            consignment.created_at.isoformat() if consignment.created_at else None
        ),
        "closed_at": (
            consignment.closed_at.isoformat() if consignment.closed_at else None
        ),
        "due_date": consignment.due_date.isoformat() if consignment.due_date else None,
        "product_total": as_float(consignment.product_total),
        "service_total": as_float(consignment.service_total),
        "total": as_float(consignment.total),
        "amount_paid": as_float(consignment.amount_paid),
        "balance": as_float(consignment.balance),
        "notes": consignment.notes,
        "items_count": sum(item.quantity for item in consignment.items),
        "items": [
            {
                "product_name": item.product.name if item.product else "N/A",
                "quantity": item.quantity,
                "unit_price": float(item.unit_price),
                "unit_cost": float(item.unit_cost) if item.unit_cost is not None else None,
                "total": round(float(item.unit_price) * item.quantity, 2),
            }
            for item in consignment.items
        ],
        "payments": [
            {
                "payment_id": payment.id,
                "amount": as_float(payment.amount),
                "product_portion": as_float(payment.product_portion),
                "service_portion": as_float(payment.service_portion),
                "payment_method": payment.payment_method or "nao_informado",
                "card_machine": payment.card_machine,
                "created_at": (
                    payment.created_at.isoformat() if payment.created_at else None
                ),
                "notes": payment.notes,
            }
            for payment in consignment.payments
        ],
        "refunds": [
            {
                "refund_id": refund.id,
                "amount": as_float(refund.gross_amount),
                "product_amount": as_float(refund.product_amount),
                "service_amount": as_float(refund.service_amount),
                "payment_method": refund.payment_method,
                "reason": refund.reason,
                "created_at": (
                    refund.created_at.isoformat() if refund.created_at else None
                ),
            }
            for refund in consignment.refunds
        ],
    }


@router.get("/geral")
async def dashboard_geral(
    start_date: str | None = Query(None),
    end_date: str | None = Query(None),
    format: str = Query("json"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not _require_manager(user):
        return {"error": "Acesso restrito ao gerente"}

    start_dt, end_dt, start_local, end_local = _parse_dates(start_date, end_date, default_days=1)

    # Direct product sales recognized when the order is closed.
    sales_result = await db.execute(
        select(
            func.coalesce(func.sum(Order.total), 0.0),
            func.count(Order.id),
        ).where(
            Order.status == "finalizada",
            Order.is_estorno == False,
            Order.closed_at >= start_dt,
            Order.closed_at <= end_dt,
            or_(Order.payment_method != "fiado", Order.payment_method.is_(None)),
        )
    )
    sales_total, sales_count = sales_result.one()
    service_charge = await _direct_service_in_period(start_dt, end_dt, db)

    # Consignment product revenue is recognized as installments are received.
    consignment_payments = await fetch_consignment_payments(start_dt, end_dt, db)
    consignment_paid_total = money(sum((p.amount for p in consignment_payments), ZERO))
    consignment_product_total = as_float(
        money(sum((p.product_portion for p in consignment_payments), ZERO))
    )
    # Service is credited only when the consignment is fully paid.
    tips = await _consignment_tips_paid_in_period(start_dt, end_dt, db)
    consignment_service_total = sum(tips.values())

    refunds_result = await db.execute(
        select(PaymentRefund)
        .where(
            PaymentRefund.created_at >= start_dt,
            PaymentRefund.created_at <= end_dt,
        )
        .options(
            selectinload(PaymentRefund.items).selectinload(PaymentRefundItem.product),
            selectinload(PaymentRefund.order),
            selectinload(PaymentRefund.consignment_order),
        )
    )
    refunds = refunds_result.scalars().all()
    consignment_paid_total = money(
        consignment_paid_total
        - money(
            sum(
                (
                    refund.gross_amount
                    for refund in refunds
                    if refund.consignment_payment_id is not None
                ),
                ZERO,
            )
        )
    )
    refunded_product = as_float(
        money(
            sum(
                (
                    refund.product_amount
                    for refund in refunds
                    if refund.sale_was_recognized
                    and not _refund_from_estornada_order(refund)
                ),
                ZERO,
            )
        )
    )
    refundable_service = as_float(
        money(
            sum(
                (
                    refund.service_amount
                    for refund in refunds
                    if refund.service_was_recognized
                    and not refund.service_already_repassed
                ),
                ZERO,
            )
        )
    )
    net_sales_total = as_float(
        money(sales_total)
        + money(consignment_product_total)
        - money(refunded_product)
    )
    service_charge = as_float(
        money(service_charge)
        + money(consignment_service_total)
        - money(refundable_service)
    )
    billing_total = as_float(money(net_sales_total) + money(service_charge))

    # Orders currently open.
    open_orders_result = await db.execute(
        select(func.coalesce(func.sum(Order.total), 0.0), func.count(Order.id)).where(
            Order.status == "aberta"
        )
    )
    open_total, open_count = open_orders_result.one()

    # All currently pending consignments.
    consignments_result = await db.execute(
        select(
            func.count(ConsignmentOrder.id),
            func.coalesce(func.sum(ConsignmentOrder.balance), 0.0),
        ).where(
            ConsignmentOrder.status != "cancelado",
            ConsignmentOrder.balance > 0,
        )
    )
    consignments_count, consignments_total = consignments_result.one()

    # Consignments created in the selected period.
    consignments_period_result = await db.execute(
        select(
            func.count(ConsignmentOrder.id),
            func.coalesce(func.sum(ConsignmentOrder.total), 0.0),
        ).where(
            ConsignmentOrder.status != "cancelado",
            ConsignmentOrder.created_at >= start_dt,
            ConsignmentOrder.created_at <= end_dt,
        )
    )
    consignments_period_count, consignments_period_total = consignments_period_result.one()

    # Current open cash register.
    cash_result = await db.execute(
        select(CashRegisterSession)
        .where(CashRegisterSession.status == "open")
        .options(selectinload(CashRegisterSession.opened_by))
    )
    cash_session = cash_result.scalar_one_or_none()
    cash_info = None
    if cash_session:
        movements_result = await db.execute(
            select(CashRegisterMovement).where(CashRegisterMovement.session_id == cash_session.id)
        )
        movements = movements_result.scalars().all()
        sangria = sum(float(m.amount) for m in movements if m.type == "sangria")
        suprimento = sum(float(m.amount) for m in movements if m.type == "suprimento")
        cash_info = {
            "id": cash_session.id,
            "opened_by": cash_session.opened_by.name if cash_session.opened_by else "N/A",
            "initial_cash": float(cash_session.initial_cash),
            "sangria": round(sangria, 2),
            "suprimento": round(suprimento, 2),
        }

    # Products at risk or out of stock.
    products_result = await db.execute(
        select(Product).options(selectinload(Product.pack_unit_product))
    )
    products = products_result.scalars().all()
    stock_counts = {"em_conformidade": 0, "em_risco": 0, "em_falta": 0}
    stock_risk_items = []
    stock_out_items = []
    for p in products:
        status = stock_status(p)
        stock_counts[status] = stock_counts.get(status, 0) + 1
        if status == "em_risco":
            stock_risk_items.append({
                "id": p.id,
                "name": p.name,
                "stock": pack_stock_for_product(p) if is_pack(p) else p.stock,
                "min_stock": p.min_stock,
            })
        elif status == "em_falta":
            stock_out_items.append({
                "id": p.id,
                "name": p.name,
                "stock": pack_stock_for_product(p) if is_pack(p) else p.stock,
                "min_stock": p.min_stock,
            })

    # Payment-method and hourly totals use canonical transaction timestamps.
    method_totals, hour_totals = await compute_payment_breakdown(
        start_dt, end_dt, db
    )

    payment_labels = {
        "dinheiro": "Dinheiro",
        "pix": "Pix",
        "cartao_debito": "Cartão Débito",
        "cartao_credito": "Cartão Crédito",
        "nao_informado": "Não Informado",
    }
    sales_by_hour = [
        {"hour": hour, "total": entry["gross"], "orders": entry["count"]}
        for hour, entry in sorted(hour_totals.items())
    ]
    payment_methods = [
        {
            "method": method,
            "label": payment_labels.get(method, method or "Não Informado"),
            "total": entry["gross"],
            "count": entry["count"],
        }
        for method, entry in method_totals.items()
    ]

    # Direct-sale product ranking uses the sale date.
    items_result = await db.execute(
        select(
            Product.name,
            func.sum(OrderItem.quantity),
            func.sum(OrderItem.unit_price * OrderItem.quantity),
        )
        .join(OrderItem, OrderItem.product_id == Product.id)
        .join(Order, Order.id == OrderItem.order_id)
        .where(
            Order.status == "finalizada",
            Order.is_estorno == False,
            Order.closed_at >= start_dt,
            Order.closed_at <= end_dt,
            or_(Order.payment_method != "fiado", Order.payment_method.is_(None)),
        )
        .group_by(Product.name)
        .order_by(func.sum(OrderItem.unit_price * OrderItem.quantity).desc())
    )
    top_products = [
        {"name": name, "quantity": int(quantity or 0), "total": round(float(total or 0), 2)}
        for name, quantity, total in items_result.all()
    ]

    # Consignment ranking uses the credit-sale creation date, not payment dates.
    consignment_sales_result = await db.execute(
        select(ConsignmentOrder)
        .where(
            ConsignmentOrder.created_at >= start_dt,
            ConsignmentOrder.created_at <= end_dt,
            ConsignmentOrder.status != "cancelado",
        )
        .options(
            selectinload(ConsignmentOrder.items).selectinload(
                ConsignmentOrderItem.product
            )
        )
    )
    consignment_product_totals: dict[str, dict] = {}
    for consignment in consignment_sales_result.scalars().all():
        for item in consignment.items:
            product = item.product
            if not product:
                continue
            entry = consignment_product_totals.setdefault(product.name, {"quantity": 0, "total": 0.0})
            entry["quantity"] += item.quantity
            entry["total"] += float(item.unit_price or 0) * item.quantity

    for refund in refunds:
        if not refund_reverses_product_metrics(refund):
            continue
        for item in refund.items:
            product = item.product
            if not product:
                continue
            entry = consignment_product_totals.setdefault(
                product.name, {"quantity": 0, "total": 0.0}
            )
            entry["quantity"] -= item.quantity
            entry["total"] -= as_float(item.product_amount)
    top_product_map = {item["name"]: item for item in top_products}
    for name, entry in consignment_product_totals.items():
        if name in top_product_map:
            top_product_map[name]["quantity"] += entry["quantity"]
            top_product_map[name]["total"] = round(top_product_map[name]["total"] + entry["total"], 2)
        else:
            top_product_map[name] = {
                "name": name,
                "quantity": entry["quantity"],
                "total": round(entry["total"], 2),
            }
    top_products = sorted(top_product_map.values(), key=lambda x: x["total"], reverse=True)[:10]

    if format.lower() == "csv":
        headers = [
            "Indicador", "Valor", "Periodo Inicio", "Periodo Fim"
        ]
        rows = [
            ["Faturamento", billing_total, start_local.isoformat(), end_local.isoformat()],
            ["Pagamentos de Consignados", round(float(consignment_paid_total), 2), start_local.isoformat(), end_local.isoformat()],
            ["Taxa de Servico", round(float(service_charge), 2), start_local.isoformat(), end_local.isoformat()],
            ["Comandas Finalizadas", sales_count, start_local.isoformat(), end_local.isoformat()],
            ["Comandas Abertas", open_count, start_local.isoformat(), end_local.isoformat()],
            ["Total Comandas Abertas", round(float(open_total), 2), start_local.isoformat(), end_local.isoformat()],
            ["Consignados Pendentes", consignments_count, "", ""],
            ["Total Consignados Pendentes", round(float(consignments_total), 2), "", ""],
            ["Consignados no Periodo", consignments_period_count, start_local.isoformat(), end_local.isoformat()],
            ["Total Consignados no Periodo", round(float(consignments_period_total), 2), start_local.isoformat(), end_local.isoformat()],
            ["Produtos em Falta", stock_counts.get("em_falta", 0), "", ""],
            ["Produtos em Risco", stock_counts.get("em_risco", 0), "", ""],
        ]
        return _csv_response("dashboard_geral.csv", headers, rows)

    return {
        "period": {"start": start_local.isoformat(), "end": end_local.isoformat()},
        "sales": {
            "total": net_sales_total,
            "service_charge": round(float(service_charge), 2),
            "billing_total": billing_total,
            "orders_count": sales_count,
            "consignment_paid": round(float(consignment_paid_total), 2),
        },
        "open_orders": {
            "count": open_count,
            "total": round(float(open_total), 2),
        },
        "consignments": {
            "pending_count": consignments_count,
            "pending_total": round(float(consignments_total), 2),
            "period_count": consignments_period_count,
            "period_total": round(float(consignments_period_total), 2),
        },
        "cash": cash_info,
        "stock": {
            "counts": stock_counts,
            "out_items": stock_out_items[:10],
            "risk_items": stock_risk_items[:10],
        },
        "sales_by_hour": sales_by_hour,
        "payment_methods": payment_methods,
        "top_products": top_products,
    }


@router.get("/vendas")
async def dashboard_vendas(
    start_date: str | None = Query(None),
    end_date: str | None = Query(None),
    format: str = Query("json"),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not _require_manager(user):
        return {"error": "Acesso restrito ao gerente"}

    start_dt, end_dt, start_local, end_local = _parse_dates(start_date, end_date, default_days=7)

    # Consignment revenue follows the installment payment date.
    consignment_payments = await fetch_consignment_payments(start_dt, end_dt, db)
    consignment_paid_total = money(sum((payment.amount for payment in consignment_payments), ZERO))
    consignment_product_total = as_float(
        money(
            sum((payment.product_portion for payment in consignment_payments), ZERO)
        )
    )

    refunds_result = await db.execute(
        select(PaymentRefund)
        .where(
            PaymentRefund.created_at >= start_dt,
            PaymentRefund.created_at <= end_dt,
        )
        .options(
            selectinload(PaymentRefund.items).selectinload(PaymentRefundItem.product),
            selectinload(PaymentRefund.order).selectinload(Order.table),
            selectinload(PaymentRefund.order).selectinload(Order.waiter),
            selectinload(PaymentRefund.order).selectinload(Order.closed_by),
            selectinload(PaymentRefund.order).selectinload(Order.closed_waiter),
            selectinload(PaymentRefund.consignment_order).selectinload(
                ConsignmentOrder.waiter
            ),
            selectinload(PaymentRefund.consignment_order).selectinload(
                ConsignmentOrder.credited_waiter
            ),
        )
    )
    refunds = refunds_result.scalars().all()
    consignment_paid_total = money(
        consignment_paid_total
        - money(
            sum(
                (
                    refund.gross_amount
                    for refund in refunds
                    if refund.consignment_payment_id is not None
                ),
                ZERO,
            )
        )
    )
    refunded_product_total = as_float(
        money(
            sum(
                (
                    refund.product_amount
                    for refund in refunds
                    if refund.sale_was_recognized
                    and not _refund_from_estornada_order(refund)
                ),
                ZERO,
            )
        )
    )

    consignment_sales_result = await db.execute(
        select(ConsignmentOrder)
        .where(
            ConsignmentOrder.created_at >= start_dt,
            ConsignmentOrder.created_at <= end_dt,
            ConsignmentOrder.status != "cancelado",
        )
        .options(
            selectinload(ConsignmentOrder.items).selectinload(
                ConsignmentOrderItem.product
            ),
            selectinload(ConsignmentOrder.customer),
            selectinload(ConsignmentOrder.waiter),
            selectinload(ConsignmentOrder.credited_waiter),
            selectinload(ConsignmentOrder.payments),
            selectinload(ConsignmentOrder.refunds),
        )
    )
    consignment_sales = consignment_sales_result.scalars().all()

    # Read-only sales log entries. This projection does not change any existing
    # financial aggregation; it only supplies the complete historical log.
    direct_log_keys_result = await db.execute(
        select(Order.id, Order.closed_at)
        .where(
            Order.status == "finalizada",
            Order.is_estorno == False,
            or_(Order.payment_method != "fiado", Order.payment_method.is_(None)),
        )
    )
    consignment_log_keys_result = await db.execute(
        select(ConsignmentOrder.id, ConsignmentOrder.closed_at, ConsignmentOrder.created_at)
    )
    sales_log_keys = [
        ("comanda", order_id, closed_at)
        for order_id, closed_at in direct_log_keys_result.all()
    ] + [
        ("consignado", consignment_id, closed_at or created_at)
        for consignment_id, closed_at, created_at in consignment_log_keys_result.all()
    ]
    sales_log_keys.sort(
        key=lambda entry: (
            entry[2].timestamp() if entry[2] else float("-inf"),
            entry[1],
        ),
        reverse=True,
    )
    sales_log_total = len(sales_log_keys)
    sales_log_offset = (page - 1) * page_size
    sales_log_page_keys = sales_log_keys[sales_log_offset : sales_log_offset + page_size]

    page_order_ids = [entry_id for kind, entry_id, _ in sales_log_page_keys if kind == "comanda"]
    page_consignment_ids = [entry_id for kind, entry_id, _ in sales_log_page_keys if kind == "consignado"]
    page_orders_by_id = {}
    if page_order_ids:
        page_orders_result = await db.execute(
            select(Order)
            .where(Order.id.in_(page_order_ids))
            .options(
                selectinload(Order.table),
                selectinload(Order.waiter),
                selectinload(Order.closed_by),
                selectinload(Order.closed_waiter),
                selectinload(Order.customer),
                selectinload(Order.items).selectinload(OrderItem.product),
                selectinload(Order.payments),
                selectinload(Order.refunds),
            )
        )
        page_orders_by_id = {
            order.id: {"entry_type": "comanda", **serialize_order_sale(order)}
            for order in page_orders_result.scalars().all()
        }
    page_consignments_by_id = {}
    if page_consignment_ids:
        page_consignments_result = await db.execute(
            select(ConsignmentOrder)
            .where(ConsignmentOrder.id.in_(page_consignment_ids))
            .options(
                selectinload(ConsignmentOrder.items).selectinload(
                    ConsignmentOrderItem.product
                ),
                selectinload(ConsignmentOrder.customer),
                selectinload(ConsignmentOrder.waiter),
                selectinload(ConsignmentOrder.credited_waiter),
                selectinload(ConsignmentOrder.payments),
                selectinload(ConsignmentOrder.refunds),
            )
        )
        page_consignments_by_id = {
            consignment.id: _serialize_dashboard_consignment(consignment)
            for consignment in page_consignments_result.scalars().all()
        }
    sales_log_page = [
        (
            page_orders_by_id.get(entry_id)
            if kind == "comanda"
            else page_consignments_by_id.get(entry_id)
        )
        for kind, entry_id, _ in sales_log_page_keys
    ]
    sales_log_page = [entry for entry in sales_log_page if entry is not None]

    # Revenue by day uses each revenue or refund transaction date.
    daily_expr = cast(func.timezone("America/Sao_Paulo", Order.closed_at), Date)
    daily_result = await db.execute(
        select(
            daily_expr,
            func.coalesce(func.sum(Order.total), 0.0),
            func.count(Order.id),
        ).where(
            Order.status == "finalizada",
            Order.is_estorno == False,
            Order.closed_at >= start_dt,
            Order.closed_at <= end_dt,
            or_(Order.payment_method != "fiado", Order.payment_method.is_(None)),
        ).group_by(daily_expr)
        .order_by(daily_expr)
    )
    sales_by_day = [
        {"date": str(day), "total": round(float(total), 2), "orders": count}
        for day, total, count in daily_result.all()
    ]

    # Add consignment product installments to their payment day.
    consignment_by_day: dict[str, float] = {}
    for p in consignment_payments:
        if p.created_at:
            day_key = as_local(p.created_at).date().isoformat()
            consignment_by_day[day_key] = (
                consignment_by_day.get(day_key, 0.0)
                + as_float(p.product_portion)
            )
    sales_by_day_map = {item["date"]: item for item in sales_by_day}
    for day_key, amount in consignment_by_day.items():
        if day_key in sales_by_day_map:
            sales_by_day_map[day_key]["total"] = round(sales_by_day_map[day_key]["total"] + amount, 2)
        else:
            sales_by_day_map[day_key] = {"date": day_key, "total": round(amount, 2), "orders": 0}
    for refund in refunds:
        if (
            not refund.created_at
            or not refund.sale_was_recognized
            or _refund_from_estornada_order(refund)
        ):
            continue
        day_key = as_local(refund.created_at).date().isoformat()
        entry = sales_by_day_map.setdefault(
            day_key, {"date": day_key, "total": 0.0, "orders": 0}
        )
        entry["total"] = as_float(
            money(entry["total"]) - money(refund.product_amount)
        )
    sales_by_day = [sales_by_day_map[k] for k in sorted(sales_by_day_map.keys())]

    # Por categoria
    category_result = await db.execute(
        select(
            Product.category,
            func.sum(OrderItem.quantity),
            func.sum(OrderItem.unit_price * OrderItem.quantity),
        )
        .join(OrderItem, OrderItem.product_id == Product.id)
        .join(Order, Order.id == OrderItem.order_id)
        .where(
            Order.status == "finalizada",
            Order.is_estorno == False,
            Order.closed_at >= start_dt,
            Order.closed_at <= end_dt,
            or_(Order.payment_method != "fiado", Order.payment_method.is_(None)),
        )
        .group_by(Product.category)
        .order_by(func.sum(OrderItem.unit_price * OrderItem.quantity).desc())
    )
    by_category = [
        {"category": cat, "quantity": int(quantity or 0), "total": round(float(total or 0), 2)}
        for cat, quantity, total in category_result.all()
    ]

    # Por produto
    products_result = await db.execute(
        select(
            Product.name,
            func.sum(OrderItem.quantity),
            func.sum(OrderItem.unit_price * OrderItem.quantity),
        )
        .join(OrderItem, OrderItem.product_id == Product.id)
        .join(Order, Order.id == OrderItem.order_id)
        .where(
            Order.status == "finalizada",
            Order.is_estorno == False,
            Order.closed_at >= start_dt,
            Order.closed_at <= end_dt,
            or_(Order.payment_method != "fiado", Order.payment_method.is_(None)),
        )
        .group_by(Product.name)
        .order_by(func.sum(OrderItem.unit_price * OrderItem.quantity).desc())
    )
    by_product = [
        {"name": name, "quantity": int(quantity or 0), "total": round(float(total or 0), 2)}
        for name, quantity, total in products_result.all()
    ]

    # Por garçom: crédito por pagamento (quem executou a parcial/fechamento),
    # somado aos consignados (crédito na criação) e descontado dos estornos
    # (pelo credited_waiter_name do pagamento original).
    direct_waiter_totals = await _direct_payment_waiter_totals(start_dt, end_dt, db)

    # Por mesa/balcão
    table_result = await db.execute(
        select(
            Table.id,
            Table.number,
            Table.name,
            Table.is_balcao,
            func.coalesce(func.sum(Order.total), 0.0),
            func.count(Order.id),
        )
        .join(Order, Order.table_id == Table.id)
        .where(
            Order.status == "finalizada",
            Order.is_estorno == False,
            Order.closed_at >= start_dt,
            Order.closed_at <= end_dt,
            or_(Order.payment_method != "fiado", Order.payment_method.is_(None)),
        )
        .group_by(Table.id, Table.number, Table.name, Table.is_balcao)
        .order_by(func.coalesce(func.sum(Order.total), 0.0).desc())
    )
    by_table = []
    for tid, number, name, is_balcao_flag, total, count in table_result.all():
        label = "Balcão" if is_balcao_flag else (name or f"Mesa {number}")
        by_table.append({
            "id": tid,
            "label": label,
            "total": round(float(total), 2),
            "orders": count,
        })
    table_map = {entry["id"]: entry for entry in by_table}
    for refund in refunds:
        if (
            not refund.sale_was_recognized
            or _refund_from_estornada_order(refund)
            or refund.payment_id is None
            or not refund.order
            or not refund.order.table
        ):
            continue
        table_entry = table_map.get(refund.order.table.id)
        if table_entry:
            table_entry["total"] = as_float(
                money(table_entry["total"]) - money(refund.product_amount)
            )
    by_table.sort(key=lambda entry: entry["total"], reverse=True)

    # Payment totals use canonical transaction timestamps.
    method_totals, _ = await compute_payment_breakdown(
        start_dt, end_dt, db
    )
    payment_labels = {
        "dinheiro": "Dinheiro",
        "pix": "Pix",
        "cartao_debito": "Cartão Débito",
        "cartao_credito": "Cartão Crédito",
        "nao_informado": "Não Informado",
    }
    by_payment = [
        {
            "method": method,
            "label": payment_labels.get(method, method or "Não Informado"),
            "total": entry["gross"],
            "count": entry["count"],
        }
        for method, entry in method_totals.items()
    ]

    # Product and category rankings recognize consignments at creation.
    consignment_product_totals: dict[str, dict] = {}
    for consignment in consignment_sales:
        for item in consignment.items:
            product = item.product
            if not product:
                continue
            entry = consignment_product_totals.setdefault(product.name, {"quantity": 0, "total": 0.0, "category": product.category})
            entry["quantity"] += item.quantity
            entry["total"] += float(item.unit_price or 0) * item.quantity

    for refund in refunds:
        if not refund_reverses_product_metrics(refund):
            continue
        for item in refund.items:
            product = item.product
            if not product:
                continue
            entry = consignment_product_totals.setdefault(
                product.name,
                {"quantity": 0, "total": 0.0, "category": product.category},
            )
            entry["quantity"] -= item.quantity
            entry["total"] -= as_float(item.product_amount)

    # Merge into the direct-sale product ranking.
    by_product_map = {prod["name"]: prod for prod in by_product}
    for name, entry in consignment_product_totals.items():
        if name in by_product_map:
            by_product_map[name]["quantity"] += entry["quantity"]
            by_product_map[name]["total"] = round(by_product_map[name]["total"] + entry["total"], 2)
        else:
            by_product_map[name] = {
                "name": name,
                "quantity": entry["quantity"],
                "total": round(entry["total"], 2),
            }
    by_product = sorted(by_product_map.values(), key=lambda x: x["total"], reverse=True)

    # Merge into the direct-sale category ranking.
    consignment_category_totals: dict[str, dict] = {}
    for entry in consignment_product_totals.values():
        cat = entry["category"]
        cat_entry = consignment_category_totals.setdefault(cat, {"quantity": 0, "total": 0.0})
        cat_entry["quantity"] += entry["quantity"]
        cat_entry["total"] += entry["total"]
    by_category_map = {c["category"]: c for c in by_category}
    for cat, entry in consignment_category_totals.items():
        if cat in by_category_map:
            by_category_map[cat]["quantity"] += entry["quantity"]
            by_category_map[cat]["total"] = round(by_category_map[cat]["total"] + entry["total"], 2)
        else:
            by_category_map[cat] = {
                "category": cat,
                "quantity": entry["quantity"],
                "total": round(entry["total"], 2),
            }
    by_category = sorted(by_category_map.values(), key=lambda x: x["total"], reverse=True)

    # Waiter ranking recognizes consignments at creation and refunds when issued.
    refund_waiter_totals: dict[str, float] = {}
    for consignment in consignment_sales:
        waiter_name = consignment.credited_waiter_name or "N/A"
        refund_waiter_totals[waiter_name] = (
            refund_waiter_totals.get(waiter_name, 0.0)
            + as_float(consignment.product_total)
        )
    for refund in refunds:
        if not refund.sale_was_recognized or refund_from_cancelled_consignment(refund):
            continue
        waiter_name = display_credit_name(refund.credited_waiter_name)
        reversed_sale_product = as_float(
            money(sum((item.product_amount for item in refund.items), ZERO))
        )
        refund_waiter_totals[waiter_name] = (
            refund_waiter_totals.get(waiter_name, 0.0)
            - reversed_sale_product
        )
    by_waiter_map = {
        name: {
            "name": name,
            "total": round(v["sales"], 2),
            "orders": v["orders"],
            "service_charge": v["service_charge"],
        }
        for name, v in direct_waiter_totals.items()
    }
    for waiter_name, amount in refund_waiter_totals.items():
        if waiter_name in by_waiter_map:
            by_waiter_map[waiter_name]["total"] = round(by_waiter_map[waiter_name]["total"] + amount, 2)
        else:
            by_waiter_map[waiter_name] = {
                "name": waiter_name,
                "total": round(amount, 2),
                "orders": 0,
                "service_charge": 0.0,
            }
    by_waiter = sorted(by_waiter_map.values(), key=lambda x: x["total"], reverse=True)

    # Revenue summary.
    summary_result = await db.execute(
        select(
            func.coalesce(func.sum(Order.total), 0.0),
            func.count(Order.id),
        ).where(
            Order.status == "finalizada",
            Order.is_estorno == False,
            Order.closed_at >= start_dt,
            Order.closed_at <= end_dt,
            or_(Order.payment_method != "fiado", Order.payment_method.is_(None)),
        )
    )
    total_sales, orders_count = summary_result.one()
    ticket_medio = round(float(total_sales) / orders_count, 2) if orders_count else 0.0
    product_net = money(
        money(total_sales)
        + money(consignment_product_total)
        - money(refunded_product_total)
    )
    net_service = await _net_service_in_period(start_dt, end_dt, db)

    if format.lower() == "csv":
        headers = ["Nome", "Quantidade", "Total"]
        rows = [[p["name"], p["quantity"], p["total"]] for p in by_product]
        return _csv_response("dashboard_vendas_produtos.csv", headers, rows)

    return {
        "period": {"start": start_local.isoformat(), "end": end_local.isoformat()},
        "summary": {
            "total_sales": as_float(product_net),
            "service_charge": as_float(net_service),
            "billing_total": as_float(money(product_net + net_service)),
            "orders_count": orders_count,
            "ticket_medio": ticket_medio,
            "consignment_paid": round(float(consignment_paid_total), 2),
        },
        "sales_by_day": sales_by_day,
        "by_category": by_category,
        "by_product": by_product,
        "by_waiter": by_waiter,
        "by_table": by_table,
        "by_payment": by_payment,
        "sales_log": sales_log_page,
        "sales_log_pagination": {
            "page": page,
            "page_size": page_size,
            "total": sales_log_total,
            "total_pages": max(1, (sales_log_total + page_size - 1) // page_size),
        },
    }


@router.get("/estoque")
async def dashboard_estoque(
    format: str = Query("json"),
    table_id: int | None = Query(None),
    product_id: int | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not _require_manager(user):
        return {"error": "Acesso restrito ao gerente"}

    products_result = await db.execute(select(Product).options(selectinload(Product.pack_unit_product)))
    products = products_result.scalars().all()

    status_counts = {"em_conformidade": 0, "em_risco": 0, "em_falta": 0}
    risk_items = []
    out_items = []
    total_stock_cost = total_inventory_cost(products)

    for p in products:
        status = stock_status(p)
        status_counts[status] = status_counts.get(status, 0) + 1
        current_stock = pack_stock_for_product(p) if is_pack(p) else p.stock
        cost = float(p.cost) if p.cost else 0.0
        item = {
            "id": p.id,
            "name": p.name,
            "category": p.category,
            "stock": current_stock,
            "min_stock": p.min_stock,
            "cost": cost,
            "status": status,
        }
        if status == "em_risco":
            risk_items.append(item)
        elif status == "em_falta":
            out_items.append(item)

    # Últimas movimentações
    movements_query = (
        select(StockHistory, Product)
        .join(Product, StockHistory.product_id == Product.id)
        .order_by(StockHistory.created_at.desc())
    )
    if table_id is not None:
        movements_query = movements_query.where(StockHistory.table_id == table_id)
    if product_id is not None:
        movements_query = movements_query.where(StockHistory.product_id == product_id)

    total_movements_result = await db.execute(
        select(func.count(StockHistory.id)).select_from(movements_query.subquery())
    )
    total_movements = total_movements_result.scalar_one()

    offset = (page - 1) * page_size
    movements_result = await db.execute(movements_query.offset(offset).limit(page_size))
    recent_movements = []
    for history, product in movements_result.all():
        recent_movements.append({
            "id": history.id,
            "product_name": product.name if product else "N/A",
            "type": history.type,
            "quantity": history.quantity,
            "note": history.note,
            "created_at": history.created_at.isoformat() if history.created_at else None,
        })

    if format.lower() == "csv":
        headers = ["ID", "Nome", "Categoria", "Estoque", "Minimo", "Custo", "Status"]
        rows = []
        for p in products:
            status = stock_status(p)
            current_stock = pack_stock_for_product(p) if is_pack(p) else p.stock
            rows.append([
                p.id,
                p.name,
                p.category,
                current_stock,
                p.min_stock,
                float(p.cost) if p.cost else 0.0,
                status,
            ])
        return _csv_response("dashboard_estoque.csv", headers, rows)

    return {
        "status_counts": status_counts,
        "total_stock_cost": as_float(total_stock_cost),
        "risk_items": sorted(risk_items, key=lambda x: x["stock"])[:20],
        "out_items": sorted(out_items, key=lambda x: x["stock"])[:20],
        "recent_movements": recent_movements,
        "movements_pagination": {
            "page": page,
            "page_size": page_size,
            "total": total_movements,
            "total_pages": max(1, (total_movements + page_size - 1) // page_size),
        },
    }


@router.get("/clientes")
async def dashboard_clientes(
    format: str = Query("json"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not _require_manager(user):
        return {"error": "Acesso restrito ao gerente"}

    # Consignados pendentes
    pending_result = await db.execute(
        select(ConsignmentOrder, Customer)
        .outerjoin(Customer, ConsignmentOrder.customer_id == Customer.id)
        .where(
            ConsignmentOrder.status != "cancelado",
            ConsignmentOrder.balance > 0,
        )
        .options(selectinload(ConsignmentOrder.items))
        .order_by(ConsignmentOrder.balance.desc())
    )
    pending_consignments = []
    total_pending = 0.0
    for c, customer in pending_result.all():
        total_pending += float(c.balance)
        pending_consignments.append({
            "id": c.id,
            "customer_name": customer.name if customer else (c.customer_name or "N/A"),
            "total": float(c.total),
            "balance": float(c.balance),
            "created_at": c.created_at.isoformat() if c.created_at else None,
        })

    # Customer consumption is recognized at sale/consignment creation.
    top_customers_result = await db.execute(
        select(
            Customer.id,
            Customer.name,
            func.coalesce(func.sum(Order.total), 0.0),
            func.count(Order.id),
        )
        .join(Order, Order.customer_id == Customer.id)
        .where(
            Order.status == "finalizada",
            Order.is_estorno == False,
            or_(Order.payment_method != "fiado", Order.payment_method.is_(None)),
        )
        .group_by(Customer.id, Customer.name)
        .order_by(func.coalesce(func.sum(Order.total), 0.0).desc())
    )
    top_customers = [
        {"id": cid, "name": name, "total": round(float(total), 2), "orders": count}
        for cid, name, total, count in top_customers_result.all()
    ]

    consignment_customer_result = await db.execute(
        select(
            ConsignmentOrder.customer_id,
            func.coalesce(func.sum(ConsignmentOrder.product_total), 0),
            func.count(ConsignmentOrder.id),
        )
        .where(
            ConsignmentOrder.status != "cancelado",
        )
        .group_by(ConsignmentOrder.customer_id)
    )
    consignment_customer_totals = {
        customer_id: {"total": as_float(total), "orders": int(count)}
        for customer_id, total, count in consignment_customer_result.all()
    }
    refund_customer_id = func.coalesce(
        Order.customer_id,
        ConsignmentOrder.customer_id,
    )
    refunded_customer_result = await db.execute(
        select(
            refund_customer_id,
            func.coalesce(func.sum(PaymentRefundItem.product_amount), 0),
        )
        .join(PaymentRefund, PaymentRefund.id == PaymentRefundItem.refund_id)
        .outerjoin(Order, Order.id == PaymentRefund.order_id)
        .outerjoin(
            ConsignmentOrder,
            ConsignmentOrder.id == PaymentRefund.consignment_order_id,
        )
        .where(refund_customer_id.isnot(None))
        .where(refund_reverses_product_metrics_clause())
        .group_by(refund_customer_id)
    )
    refunded_customer_totals = {
        customer_id: as_float(total)
        for customer_id, total in refunded_customer_result.all()
    }
    top_customers_map = {c["id"]: c for c in top_customers}
    customer_ids = set(consignment_customer_totals) | set(refunded_customer_totals)
    for customer_id in customer_ids:
        adjustment = consignment_customer_totals.get(
            customer_id, {"total": 0.0, "orders": 0}
        )
        net_adjustment = adjustment["total"] - refunded_customer_totals.get(
            customer_id, 0.0
        )
        if customer_id in top_customers_map:
            top_customers_map[customer_id]["total"] = as_float(
                money(top_customers_map[customer_id]["total"])
                + money(net_adjustment)
            )
            top_customers_map[customer_id]["orders"] += adjustment["orders"]
        else:
            customer_result = await db.execute(select(Customer).where(Customer.id == customer_id))
            customer = customer_result.scalars().first()
            if customer:
                top_customers_map[customer_id] = {
                    "id": customer.id,
                    "name": customer.name,
                    "total": round(net_adjustment, 2),
                    "orders": adjustment["orders"],
                }
    top_customers = sorted(top_customers_map.values(), key=lambda x: x["total"], reverse=True)[:10]

    # Aniversariantes do mês
    month = _current_local_month()
    birthday_result = await db.execute(
        select(Customer).where(
            Customer.birth_date.isnot(None),
            extract("month", Customer.birth_date) == month,
        )
    )
    birthdays = [
        {
            "id": c.id,
            "name": c.name,
            "birth_date": c.birth_date.isoformat() if c.birth_date else None,
            "phone": c.phone,
        }
        for c in birthday_result.scalars().all()
    ]

    if format.lower() == "csv":
        headers = ["ID Consignado", "Cliente", "Total", "Saldo Devedor", "Data"]
        rows = [
            [c["id"], c["customer_name"], c["total"], c["balance"], c["created_at"]]
            for c in pending_consignments
        ]
        return _csv_response("dashboard_clientes.csv", headers, rows)

    return {
        "pending_total": round(total_pending, 2),
        "pending_count": len(pending_consignments),
        "pending_consignments": pending_consignments[:20],
        "top_customers": top_customers,
        "birthdays": birthdays,
    }


@router.get("/funcionarios")
async def dashboard_funcionarios(
    start_date: str | None = Query(None),
    end_date: str | None = Query(None),
    format: str = Query("json"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not _require_manager(user):
        return {"error": "Acesso restrito ao gerente"}

    start_dt, end_dt, start_local, end_local = _parse_dates(start_date, end_date, default_days=7)

    consignment_sales_result = await db.execute(
        select(ConsignmentOrder)
        .where(
            ConsignmentOrder.created_at >= start_dt,
            ConsignmentOrder.created_at <= end_dt,
            ConsignmentOrder.status != "cancelado",
        )
        .options(
            selectinload(ConsignmentOrder.waiter),
            selectinload(ConsignmentOrder.credited_waiter),
        )
    )
    consignment_sales = consignment_sales_result.scalars().all()

    refunds_result = await db.execute(
        select(PaymentRefund)
        .where(
            PaymentRefund.created_at >= start_dt,
            PaymentRefund.created_at <= end_dt,
        )
        .options(
            selectinload(PaymentRefund.items),
            selectinload(PaymentRefund.order).selectinload(Order.waiter),
            selectinload(PaymentRefund.order).selectinload(Order.closed_by),
            selectinload(PaymentRefund.order).selectinload(Order.closed_waiter),
            selectinload(PaymentRefund.consignment_order).selectinload(
                ConsignmentOrder.waiter
            ),
            selectinload(PaymentRefund.consignment_order).selectinload(
                ConsignmentOrder.credited_waiter
            ),
        )
    )
    refunds = refunds_result.scalars().all()

    # Vendas por garçom: crédito por pagamento (quem executou a parcial/fechamento)
    # + consignados (crédito na criação) - estornos (por refund.credited_waiter_name).
    direct_waiter_totals = await _direct_payment_waiter_totals(start_dt, end_dt, db)

    by_waiter = [
        {
            "id": None,
            "name": name,
            "total": round(v["sales"], 2),
            "orders": v["orders"],
            "service_charge": v["service_charge"],
            "ticket_medio": 0.0,
        }
        for name, v in direct_waiter_totals.items()
    ]

    # Rankings use the sale or consignment creation date and reverse on refund.
    consignment_waiter_totals: dict[str, dict] = {}
    for consignment in consignment_sales:
        waiter_name = consignment.credited_waiter_name or "N/A"
        entry = consignment_waiter_totals.setdefault(
            waiter_name, {"total": 0.0, "orders": 0}
        )
        entry["total"] += as_float(consignment.product_total)
        entry["orders"] += 1
    for refund in refunds:
        if not refund.sale_was_recognized or refund_from_cancelled_consignment(refund):
            continue
        waiter_name = display_credit_name(refund.credited_waiter_name)
        entry = consignment_waiter_totals.setdefault(
            waiter_name, {"total": 0.0, "orders": 0}
        )
        entry["total"] -= as_float(
            money(sum((item.product_amount for item in refund.items), ZERO))
        )
    by_waiter_map = {w["name"]: w for w in by_waiter}
    for waiter_name, adjustment in consignment_waiter_totals.items():
        if waiter_name in by_waiter_map:
            by_waiter_map[waiter_name]["total"] = as_float(
                money(by_waiter_map[waiter_name]["total"])
                + money(adjustment["total"])
            )
            by_waiter_map[waiter_name]["orders"] += adjustment["orders"]
        else:
            by_waiter_map[waiter_name] = {
                "id": None,
                "name": waiter_name,
                "total": round(adjustment["total"], 2),
                "orders": adjustment["orders"],
                "service_charge": 0.0,
                "ticket_medio": 0.0,
            }
    for entry in by_waiter_map.values():
        entry["ticket_medio"] = (
            round(entry["total"] / entry["orders"], 2)
            if entry["orders"]
            else 0.0
        )
    by_waiter = sorted(by_waiter_map.values(), key=lambda x: x["total"], reverse=True)

    # Hourly values use canonical payment and refund timestamps.
    _, hour_totals = await compute_payment_breakdown(
        start_dt, end_dt, db
    )
    by_hour = [
        {"hour": hour, "total": entry["gross"], "orders": entry["count"]}
        for hour, entry in sorted(hour_totals.items())
    ]

    if format.lower() == "csv":
        headers = ["ID", "Nome", "Total", "Comandas", "Ticket Medio"]
        rows = [[w["id"], w["name"], w["total"], w["orders"], w["ticket_medio"]] for w in by_waiter]
        return _csv_response("dashboard_funcionarios.csv", headers, rows)

    return {
        "period": {"start": start_local.isoformat(), "end": end_local.isoformat()},
        "by_waiter": by_waiter,
        "by_hour": by_hour,
    }


@router.get("/gestao/monthly")
async def dashboard_gestao_monthly(
    year: int | None = Query(None),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not _require_manager(user):
        return {"error": "Acesso restrito ao gerente"}

    if year is not None and not 1900 <= year <= 2100:
        return {"error": "Ano inválido"}

    return await _gestao_monthly_payload(year or today_local().year, db)


@router.get("/gestao")
async def dashboard_gestao(
    start_date: str | None = Query(None),
    end_date: str | None = Query(None),
    chart_year: int | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    format: str = Query("json"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not _require_manager(user):
        return {"error": "Acesso restrito ao gerente"}

    if chart_year is not None and not 1900 <= chart_year <= 2100:
        return {"error": "Ano inválido"}

    start_dt, end_dt, start_local, end_local = _parse_dates(start_date, end_date, default_days=7)
    profit = await compute_period_profit(start_dt, end_dt, db)
    net_service = await _net_service_in_period(start_dt, end_dt, db)

    totals_result = await db.execute(
        select(CashPositionMovement.type, func.sum(CashPositionMovement.amount))
        .group_by(CashPositionMovement.type)
    )
    totals = {t: float(a or 0) for t, a in totals_result.all()}
    cash_position = round(totals.get("entrada", 0.0) - totals.get("saida", 0.0), 2)

    count_result = await db.execute(select(func.count(CashPositionMovement.id)))
    total = int(count_result.scalar_one())

    offset = (page - 1) * page_size
    movements_result = await db.execute(
        select(CashPositionMovement)
        .options(selectinload(CashPositionMovement.created_by))
        .order_by(desc(CashPositionMovement.created_at), desc(CashPositionMovement.id))
        .offset(offset)
        .limit(page_size)
    )
    movements = movements_result.scalars().all()

    movements_payload = [
        {
            "id": m.id,
            "type": m.type,
            "source": m.source,
            "title": m.title,
            "amount": float(m.amount),
            "observation": m.observation,
            "created_by": m.created_by.name if m.created_by else None,
            "created_at": m.created_at.isoformat() if m.created_at else None,
        }
        for m in movements
    ]

    if format.lower() == "csv":
        headers = ["Tipo", "Origem", "Título", "Valor", "Observação", "Usuário", "Data"]
        rows = [
            [
                m["type"], m["source"], m["title"], m["amount"],
                m["observation"] or "", m["created_by"] or "", m["created_at"] or "",
            ]
            for m in movements_payload
        ]
        return _csv_response("dashboard_gestao.csv", headers, rows)

    monthly_payload = await _gestao_monthly_payload(
        chart_year or today_local().year,
        db,
    )

    return {
        "period": {"start": start_local.isoformat(), "end": end_local.isoformat()},
        "net_profit": profit["net_profit"],
        "gross_profit": profit["gross_profit"],
        "total_sales": profit["total_sales"],
        "service_charge": as_float(net_service),
        "billing_total": as_float(money(profit["total_sales"]) + money(net_service)),
        "total_cogs": profit["total_cogs"],
        "total_card_fees": profit["total_card_fees"],
        "total_expenses": profit["total_expenses"],
        "cash_position": cash_position,
        "chart_year": monthly_payload["year"],
        "chart_years": monthly_payload["years"],
        "by_month": monthly_payload["by_month"],
        "movements": movements_payload,
        "movements_pagination": {
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": max(1, (total + page_size - 1) // page_size),
        },
    }
