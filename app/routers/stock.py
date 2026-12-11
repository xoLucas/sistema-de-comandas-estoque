from fastapi import APIRouter, Depends, Query
from decimal import Decimal
from pydantic import BaseModel, Field
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.models.category import Category
from app.models.product import Product
from app.models.stock_history import StockHistory
from app.models.notification import Notification
from app.models.supplier import Supplier
from app.models.user import User
from app.routers.auth_deps import get_current_user, can_manage_stock, can_view_product_cost
from app.routers.ws import broadcast_stock_update
from app.services.pricing_service import calculate_selling_price
from app.services.stock_service import (
    is_pack,
    pack_stock_for_product,
    stock_status,
    validate_pack_configuration,
)
from app.services.notification_service import notify_stock_alert, broadcast_stock_notification
from app.services.money_service import ZERO, cost, money, rate


def _build_stock_broadcast_info(product: Product) -> tuple[int, int, str]:
    """Return (product_id, stock, status) for a product, handling packs correctly."""
    if is_pack(product):
        return product.id, pack_stock_for_product(product), stock_status(product)
    return product.id, product.stock, stock_status(product)


PACK_UNIT_INACTIVE_ERROR = (
    "Produto unitário vinculado está inativo. "
    "Reative o produto unitário antes de ativar o engradado."
)


async def _deactivate_linked_packs(db: AsyncSession, unit: Product) -> list[Product]:
    """Deactivate every active pack linked to a unit product."""
    result = await db.execute(
        select(Product).where(
            Product.pack_unit_product_id == unit.id,
            Product.active == True,
        )
    )
    linked_packs = list(result.scalars().all())
    for linked_pack in linked_packs:
        linked_pack.active = False
    return linked_packs


router = APIRouter(prefix="/api/estoque", tags=["estoque"])


class StockBatchItem(BaseModel):
    product_id: int
    quantity: int


class StockBatchRequest(BaseModel):
    items: list[StockBatchItem]


class ProductUpdate(BaseModel):
    code: str | None = None
    name: str | None = None
    category: str | None = None
    cost: Decimal | None = None
    margin_pct: Decimal | None = None
    price: Decimal | None = None
    stock: int | None = None
    min_stock: int | None = None
    printer: str | None = None
    active: bool | None = None
    supplier_ids: list[int] | None = None
    pack_unit_product_id: int | None = None
    pack_size: int | None = Field(default=None, ge=1)


class ProductCreate(BaseModel):
    code: str | None = None
    name: str
    category: str
    cost: Decimal = ZERO
    margin_pct: Decimal = ZERO
    price: Decimal | None = None
    stock: int | None = None
    min_stock: int = 10
    printer: str | None = None
    active: bool = True
    supplier_ids: list[int] = []
    pack_unit_product_id: int | None = None
    pack_size: int = Field(default=1, ge=1)


class StockMovementRequest(BaseModel):
    type: str  # entrada or saida
    quantity: int
    note: str | None = None


def _apply_pricing(
    product: Product,
    cost_value: Decimal | None,
    margin_pct: Decimal | None,
    price: Decimal | None,
) -> None:
    """Apply cost/margin/price ensuring selling_price = cost / (1 - margin_pct / 100).

    If a price is explicitly provided it is respected. The formula is only used
    to recalculate the price when no price is supplied and cost/margin are set.
    """
    if cost_value is not None:
        product.cost = cost(cost_value)
    if margin_pct is not None:
        product.margin_pct = rate(margin_pct)
    if price is not None:
        product.price = money(price)

    if (price is None or price <= ZERO) and product.cost > ZERO and product.margin_pct >= ZERO:
        calculated = calculate_selling_price(product.cost, product.margin_pct)
        if calculated > 0:
            product.price = calculated


async def _notify_stock_status(db: AsyncSession, product: Product) -> Notification | None:
    return await notify_stock_alert(db, product)


async def _default_printer_for_category(
    db: AsyncSession, category: str
) -> str | None:
    category_name = (category or "").strip()
    if not category_name:
        return None
    result = await db.execute(
        select(Category.printer).where(func.lower(Category.name) == func.lower(category_name))
    )
    printer = result.scalar_one_or_none()
    if printer:
        return printer
    # Fallback heuristic while categories are being populated
    category_lower = category_name.lower()
    if any(k in category_lower for k in ("carnes", "acompanhamentos", "espetinho", "salgadinho", "cozinha")):
        return "cozinha"
    if any(
        k in category_lower
        for k in (
            "bebidas",
            "cerveja",
            "dose",
            "whisky",
            "gin",
            "vodka",
            "rum",
            "água",
            "refrigerante",
            "gelo",
            "carvão",
            "bar",
        )
    ):
        return "bar"
    return None


async def _apply_pack_stock_change(
    product: Product,
    quantity: int,
    movement_type: str,
    note: str,
    db: AsyncSession,
) -> tuple[Product, int, Notification | None]:
    """Apply stock movement to a product. For packs, adjust the linked unit product.

    Returns the product whose physical stock changed, the quantity moved, and an optional stock notification.
    """
    notification = None
    if is_pack(product):
        validate_pack_configuration(product)
        unit = await db.scalar(
            select(Product)
            .where(Product.id == product.pack_unit_product_id)
            .with_for_update()
        )
        if not unit:
            raise ValueError("Produto unitário vinculado não encontrado")
        size = product.pack_size
        unit_quantity = quantity * size

        if movement_type == "saida" and unit.stock < unit_quantity:
            raise ValueError(
                f"Estoque insuficiente no produto unitário {unit.name}. "
                f"Disponível: {unit.stock}, necessário: {unit_quantity}"
            )

        if movement_type == "entrada":
            unit.stock += unit_quantity
        else:
            unit.stock -= unit_quantity

        db.add(StockHistory(
            product_id=unit.id,
            type=movement_type,
            quantity=unit_quantity,
            unit_cost_snapshot=unit.cost,
            source_product_id=product.id,
            source_quantity=quantity,
            conversion_factor=size,
            note=f"{note} (engradado: {product.name}, {quantity} x {size})",
        ))
        notification = await _notify_stock_status(db, product)
        return unit, unit_quantity, notification
    else:
        product = await db.scalar(
            select(Product).where(Product.id == product.id).with_for_update()
        )
        if movement_type == "saida" and product.stock < quantity:
            raise ValueError(
                f"Estoque insuficiente para {product.name}. Disponível: {product.stock}"
            )

        if movement_type == "entrada":
            product.stock += quantity
        else:
            product.stock -= quantity

        db.add(StockHistory(
            product_id=product.id,
            type=movement_type,
            quantity=quantity,
            unit_cost_snapshot=product.cost,
            source_quantity=quantity,
            conversion_factor=1,
            note=note,
        ))
        notification = await _notify_stock_status(db, product)
        return product, quantity, notification


def _product_to_dict(p: Product, user: User, include_suppliers: bool = False) -> dict:
    pack = is_pack(p)
    data = {
        "id": p.id,
        "code": p.code,
        "name": p.name,
        "category": p.category,
        "price": float(p.price),
        "stock": pack_stock_for_product(p) if pack else p.stock,
        "min_stock": p.min_stock,
        "printer": p.printer,
        "active": p.active,
        "is_pack": pack,
        "pack_size": p.pack_size if pack else None,
        "pack_unit_product_id": p.pack_unit_product_id,
        "pack_unit_product_name": p.pack_unit_product.name if pack and p.pack_unit_product else None,
        "status": stock_status(p),
        "pct_of_min": round((p.stock / p.min_stock * 100) if p.min_stock > 0 and not pack else 100, 1),
    }
    if pack:
        data["pct_of_min"] = round(
            (pack_stock_for_product(p) / p.min_stock * 100) if p.min_stock > 0 else 100, 1
        )
    if can_view_product_cost(user):
        data["cost"] = float(p.cost)
        data["margin_pct"] = float(p.margin_pct)
        if include_suppliers:
            data["suppliers"] = [{"id": s.id, "name": s.name} for s in p.suppliers]
    return data


@router.get("")
async def list_stock(
    category: str | None = Query(None),
    status: str | None = Query(None),
    search: str | None = Query(None),
    sort: str = Query("name"),
    inactive_only: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    query = select(Product).options(selectinload(Product.pack_unit_product))

    if category:
        query = query.where(Product.category == category)
    if search:
        query = query.where(Product.name.ilike(f"%{search}%"))
    if inactive_only:
        query = query.where(Product.active == False)
    else:
        query = query.where(Product.active == True)

    result = await db.execute(query)
    products = result.scalars().all()

    data = []
    for p in products:
        st = stock_status(p)
        if status and st != status:
            continue
        data.append(_product_to_dict(p, user))

    if sort == "name":
        data.sort(key=lambda x: x["name"])
    elif sort == "stock":
        data.sort(key=lambda x: x["stock"])
    elif sort == "pct":
        data.sort(key=lambda x: x["pct_of_min"])

    categories_result = await db.execute(select(Category.name).order_by(Category.name))
    categories = [row[0] for row in categories_result.all()]

    counts = {"em_falta": 0, "em_risco": 0, "em_conformidade": 0}
    for item in data:
        counts[item["status"]] += 1

    return {
        "items": data,
        "categories": categories,
        "counts": counts,
    }


@router.get("/{product_id}")
async def get_product(
    product_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(Product).where(Product.id == product_id).options(
            selectinload(Product.suppliers),
            selectinload(Product.pack_unit_product),
        )
    )
    product = result.scalars().first()
    if not product:
        return {"error": "Produto não encontrado"}

    data = _product_to_dict(product, user, include_suppliers=True)
    if not is_pack(product):
        linked_result = await db.execute(
            select(Product)
            .where(Product.pack_unit_product_id == product.id)
            .order_by(Product.name)
        )
        data["linked_packs"] = [
            {
                "id": linked.id,
                "name": linked.name,
                "active": linked.active,
                "stock": (
                    product.stock // linked.pack_size
                    if linked.pack_size and linked.pack_size > 0
                    else 0
                ),
            }
            for linked in linked_result.scalars().all()
        ]
    return data


@router.post("")
async def create_product(
    req: ProductCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not can_manage_stock(user):
        return {"error": "Acesso não permitido"}

    category_result = await db.execute(
        select(Category).where(func.lower(Category.name) == func.lower(req.category))
    )
    category = category_result.scalar_one_or_none()
    if not category:
        return {"error": "Categoria não cadastrada"}

    if req.pack_unit_product_id is not None:
        unit_result = await db.execute(select(Product).where(Product.id == req.pack_unit_product_id))
        unit_product = unit_result.scalars().first()
        if not unit_product:
            return {"error": "Produto unitário do engradado não encontrado"}
        if unit_product.pack_unit_product_id is not None:
            return {"error": "Não é permitido vincular um engradado a outro engradado"}
        if req.pack_size < 2:
            return {"error": "Engradado deve conter pelo menos 2 unidades"}
        if req.active and not unit_product.active:
            return {"error": PACK_UNIT_INACTIVE_ERROR}

    product_printer = req.printer
    if product_printer is None:
        product_printer = category.printer

    product = Product(
        code=req.code,
        name=req.name,
        category=category.name,
        cost=req.cost,
        margin_pct=req.margin_pct,
        price=req.price if req.price is not None else 0.0,
        stock=0,
        min_stock=req.min_stock,
        printer=product_printer,
        active=req.active,
        pack_unit_product_id=req.pack_unit_product_id,
        pack_size=req.pack_size if req.pack_unit_product_id is not None else 1,
    )
    _apply_pricing(product, req.cost, req.margin_pct, req.price)

    if product.pack_unit_product_id is not None and cost(product.cost or ZERO) <= ZERO:
        unit = await db.scalar(
            select(Product).where(Product.id == product.pack_unit_product_id)
        )
        if unit and unit.cost and unit.cost > ZERO:
            product.cost = cost(unit.cost * (product.pack_size or 1))

    if req.supplier_ids:
        supplier_result = await db.execute(select(Supplier).where(Supplier.id.in_(req.supplier_ids)))
        product.suppliers = supplier_result.scalars().all()

    db.add(product)
    changed_product = None
    notification = None
    try:
        await db.flush()
        if (req.stock or 0) > 0:
            changed_product, _, notification = await _apply_pack_stock_change(
                product, req.stock, "entrada", "Estoque inicial", db
            )
        await db.commit()
    except (IntegrityError, ValueError) as exc:
        await db.rollback()
        if isinstance(exc, ValueError):
            return {"error": str(exc)}
        return {"error": "Código do produto já cadastrado"}

    if changed_product:
        if notification:
            await broadcast_stock_notification(notification.id)
        await broadcast_stock_update(*_build_stock_broadcast_info(changed_product))
        if is_pack(product):
            await broadcast_stock_update(*_build_stock_broadcast_info(product))

    result = await db.execute(
        select(Product).where(Product.id == product.id).options(
            selectinload(Product.suppliers),
            selectinload(Product.pack_unit_product),
        )
    )
    product = result.scalars().first()
    return _product_to_dict(product, user, include_suppliers=True)


@router.put("/{product_id}")
async def update_product(
    product_id: int,
    req: ProductUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not can_manage_stock(user):
        return {"error": "Acesso não permitido"}

    result = await db.execute(
        select(Product).where(Product.id == product_id).options(selectinload(Product.suppliers))
    )
    product = result.scalars().first()
    if not product:
        return {"error": "Produto não encontrado"}

    if req.code is not None:
        product.code = req.code or None
    if req.name is not None:
        product.name = req.name
    if req.category is not None:
        category_result = await db.execute(
            select(Category).where(func.lower(Category.name) == func.lower(req.category))
        )
        category = category_result.scalar_one_or_none()
        if not category:
            return {"error": "Categoria não cadastrada"}
        product.category = category.name
        if req.printer is None:
            product.printer = category.printer
    if req.printer is not None:
        product.printer = req.printer
    previous_cost = cost(product.cost or ZERO)
    _apply_pricing(product, req.cost, req.margin_pct, req.price)
    if req.min_stock is not None:
        product.min_stock = req.min_stock
    if req.active is not None:
        product.active = req.active
    if req.supplier_ids is not None:
        supplier_result = await db.execute(select(Supplier).where(Supplier.id.in_(req.supplier_ids)))
        product.suppliers = supplier_result.scalars().all()

    if req.pack_unit_product_id is not None:
        unit_result = await db.execute(select(Product).where(Product.id == req.pack_unit_product_id))
        unit_product = unit_result.scalars().first()
        if not unit_product:
            return {"error": "Produto unitário do engradado não encontrado"}
        if unit_product.id == product.id:
            return {"error": "Produto não pode ser engradado de si mesmo"}
        if unit_product.pack_unit_product_id is not None:
            return {"error": "Não é permitido vincular um engradado a outro engradado"}
        product.pack_unit_product_id = req.pack_unit_product_id
    if req.pack_size is not None:
        if is_pack(product) and req.pack_size < 2:
            return {"error": "Engradado deve conter pelo menos 2 unidades"}
        if not is_pack(product) and req.pack_size != 1:
            return {"error": "Produto unitário deve usar quantidade por engradado igual a 1"}
        product.pack_size = req.pack_size
    elif is_pack(product) and product.pack_size < 2:
        return {
            "error": (
                "O engradado possui quantidade por engradado inválida. "
                "Corrija esse campo antes de atualizar o produto."
            )
        }

    linked_unit = None
    if is_pack(product):
        linked_unit = await db.scalar(
            select(Product).where(Product.id == product.pack_unit_product_id)
        )
        if product.active:
            if not linked_unit:
                await db.rollback()
                return {"error": "Produto unitário do engradado não encontrado"}
            if not linked_unit.active:
                await db.rollback()
                return {"error": PACK_UNIT_INACTIVE_ERROR}
        if (
            req.cost is None
            and linked_unit
            and linked_unit.cost
            and linked_unit.cost > ZERO
        ):
            product.cost = cost(linked_unit.cost * (product.pack_size or 1))

    if not is_pack(product) and cost(product.cost or ZERO) != previous_cost:
        linked_packs = await db.execute(
            select(Product).where(Product.pack_unit_product_id == product.id)
        )
        for linked_pack in linked_packs.scalars().all():
            if linked_pack.pack_size and linked_pack.pack_size >= 2:
                linked_pack.cost = cost((product.cost or ZERO) * linked_pack.pack_size)

    deactivated_packs: list[Product] = []
    if not is_pack(product) and not product.active:
        deactivated_packs = await _deactivate_linked_packs(db, product)

    stock_changed = False
    if req.stock is not None and not is_pack(product) and req.stock != product.stock:
        product.stock = req.stock
        await _notify_stock_status(db, product)
        stock_changed = True

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return {"error": "Código do produto já cadastrado"}

    if stock_changed:
        await broadcast_stock_update(*_build_stock_broadcast_info(product))

    result = await db.execute(
        select(Product).where(Product.id == product.id).options(
            selectinload(Product.suppliers),
            selectinload(Product.pack_unit_product),
        )
    )
    product = result.scalars().first()
    response = _product_to_dict(product, user, include_suppliers=True)
    if deactivated_packs:
        response["deactivated_packs"] = [
            {"id": linked_pack.id, "name": linked_pack.name}
            for linked_pack in deactivated_packs
        ]
    return response


@router.post("/{product_id}/movimentacao")
async def add_stock_movement(
    product_id: int,
    req: StockMovementRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not can_manage_stock(user):
        return {"error": "Acesso não permitido"}

    if req.type not in ("entrada", "saida"):
        return {"error": "Tipo deve ser entrada ou saida"}
    if req.quantity <= 0:
        return {"error": "Quantidade deve ser maior que zero"}

    result = await db.execute(
        select(Product).where(Product.id == product_id).options(selectinload(Product.pack_unit_product))
    )
    product = result.scalars().first()
    if not product:
        return {"error": "Produto não encontrado"}

    try:
        changed_product, moved_quantity, notification = await _apply_pack_stock_change(
            product, req.quantity, req.type, req.note or "Movimentação manual", db
        )
        await db.commit()
        await db.refresh(changed_product)
        if notification:
            await broadcast_stock_notification(notification.id)
        await broadcast_stock_update(*_build_stock_broadcast_info(changed_product))
        if is_pack(product):
            await broadcast_stock_update(*_build_stock_broadcast_info(product))
    except ValueError as e:
        await db.rollback()
        return {"error": str(e)}

    result = await db.execute(
        select(Product).where(Product.id == product_id).options(
            selectinload(Product.suppliers),
            selectinload(Product.pack_unit_product),
        )
    )
    product = result.scalars().first()

    return {
        "product": _product_to_dict(product, user, include_suppliers=True),
        "movement": {
            "type": req.type,
            "quantity": req.quantity,
            "note": req.note,
        },
    }


@router.get("/{product_id}/historico")
async def get_stock_history(
    product_id: int,
    type_filter: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(Product).where(Product.id == product_id)
    )
    product = result.scalars().first()
    if not product:
        return {"error": "Produto não encontrado"}

    query = select(StockHistory).where(
        (StockHistory.product_id == product_id)
        | (StockHistory.source_product_id == product_id)
    )
    if type_filter in ("entrada", "saida"):
        query = query.where(StockHistory.type == type_filter)
    query = query.order_by(StockHistory.created_at.desc())

    result = await db.execute(query)
    history = result.scalars().all()

    return {
        "product_id": product_id,
        "items": [
            {
                "id": h.id,
                "type": h.type,
                "quantity": h.quantity,
                "source_quantity": h.source_quantity,
                "conversion_factor": h.conversion_factor,
                "physical_product_id": h.product_id,
                "note": h.note,
                "table_id": h.table_id,
                "order_id": h.order_id,
                "created_at": h.created_at.isoformat() if h.created_at else None,
            }
            for h in history
        ],
    }


@router.post("/carregamento")
async def add_stock_batch(
    req: StockBatchRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not can_manage_stock(user):
        return {"error": "Acesso não permitido"}

    updated = []
    stock_notifications = []
    products_to_broadcast = set()
    for entry in req.items:
        result = await db.execute(
            select(Product).where(Product.id == entry.product_id).options(selectinload(Product.pack_unit_product))
        )
        product = result.scalars().first()
        if not product:
            continue
        try:
            changed_product, _, notification = await _apply_pack_stock_change(
                product, entry.quantity, "entrada", "Carregamento em lote", db
            )
            products_to_broadcast.add(changed_product)
            if is_pack(product):
                products_to_broadcast.add(product)
            if notification:
                stock_notifications.append(notification)
            updated.append(
                {
                    "id": product.id,
                    "name": product.name,
                    "added": entry.quantity,
                    "new_stock": pack_stock_for_product(product) if is_pack(product) else changed_product.stock,
                }
            )
        except ValueError as exc:
            await db.rollback()
            return {"error": f"Erro ao carregar {product.name}: {exc}"}

    await db.commit()

    for notification in stock_notifications:
        await broadcast_stock_notification(notification.id)

    for p in products_to_broadcast:
        await broadcast_stock_update(*_build_stock_broadcast_info(p))

    return {"message": "Carregamento realizado com sucesso", "items": updated}


@router.put("/{product_id}/min-stock")
async def update_min_stock(
    product_id: int,
    min_stock: int = Query(ge=0),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not can_manage_stock(user):
        return {"error": "Acesso não permitido"}

    result = await db.execute(select(Product).where(Product.id == product_id))
    product = result.scalars().first()

    if not product:
        return {"error": "Produto não encontrado"}

    product.min_stock = min_stock
    notification = await _notify_stock_status(db, product)
    await db.commit()

    if notification:
        await broadcast_stock_notification(notification.id)

    await broadcast_stock_update(*_build_stock_broadcast_info(product))

    return {
        "id": product.id,
        "name": product.name,
        "min_stock": product.min_stock,
    }
