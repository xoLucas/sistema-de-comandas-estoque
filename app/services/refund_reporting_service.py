"""Shared predicates for refunds in product/COGS/ranking aggregates.

Cancelled consignments are excluded from product quantities, COGS and rankings
in every period (the same treatment already applied to fully refunded direct
orders through ``Order.is_estorno``). Their refunds therefore must not subtract
from those aggregates again, otherwise the cancellation period would show
negative quantities or costs.

Revenue, cash, card fees and service/tips keep the transaction model: the
payment enters on its date and the refund leaves on the refund date.
"""

from __future__ import annotations

from sqlalchemy import and_, or_

from app.models.consignment import ConsignmentOrder
from app.models.order import Order
from app.models.payment import PaymentRefund


def refund_reverses_product_metrics(refund: PaymentRefund) -> bool:
    """Return whether a refund reverses product/COGS/ranking aggregates.

    Requires ``PaymentRefund.order`` and ``PaymentRefund.consignment_order``
    to be loaded when the corresponding ids are present.
    """
    if not refund.sale_was_recognized:
        return False
    if refund.consignment_order_id is not None:
        consignment = refund.consignment_order
        return consignment is not None and consignment.status != "cancelado"
    if refund.order_id is not None:
        order = refund.order
        return order is not None and not order.is_estorno
    return True


def refund_from_cancelled_consignment(refund: PaymentRefund) -> bool:
    """Return whether the refund belongs to a cancelled consignment.

    Used by net-of-refund aggregates that still keep fully refunded direct
    sales on the positive side (waiter totals and customer consumption).
    """
    if refund.consignment_order_id is None:
        return False
    consignment = refund.consignment_order
    return consignment is not None and consignment.status == "cancelado"


def refund_reverses_product_metrics_clause():
    """SQL predicate equivalent to :func:`refund_reverses_product_metrics`.

    The query must outer join ``Order`` and ``ConsignmentOrder``.
    """
    return and_(
        PaymentRefund.sale_was_recognized == True,  # noqa: E712
        or_(
            and_(
                PaymentRefund.consignment_order_id.is_not(None),
                ConsignmentOrder.status != "cancelado",
            ),
            and_(
                PaymentRefund.consignment_order_id.is_(None),
                or_(
                    PaymentRefund.order_id.is_(None),
                    Order.is_estorno == False,  # noqa: E712
                ),
            ),
        ),
    )


def refund_not_from_cancelled_consignment_clause():
    """SQL predicate: the refund is not tied to a cancelled consignment.

    The query must outer join ``ConsignmentOrder``.
    """
    return or_(
        PaymentRefund.consignment_order_id.is_(None),
        ConsignmentOrder.status != "cancelado",
    )
