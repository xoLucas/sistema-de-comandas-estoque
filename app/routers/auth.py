from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import hash_password, verify_password, create_access_token
from app.models.user import User
from app.routers.auth_deps import get_current_user

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str
    password: str


class RegisterNameRequest(BaseModel):
    name: str


@router.post("/login")
async def login(req: LoginRequest, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(User).where(User.username == req.username))
    user = result.scalars().first()

    if not user or not verify_password(req.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Usuário ou senha inválidos")

    if user.is_hidden:
        raise HTTPException(status_code=401, detail="Usuário ou senha inválidos")

    if not user.is_active:
        raise HTTPException(status_code=401, detail="Usuário inativo")

    token = create_access_token(data={"sub": str(user.id), "role": user.role})

    return {
        "access_token": token,
        "user": {
            "id": user.id,
            "username": user.username,
            "name": user.name,
            "role": user.role,
            "is_registered": user.is_registered,
            "is_active": user.is_active,
        },
    }


@router.get("/me")
async def get_me(user: User = Depends(get_current_user)):
    return {
        "id": user.id,
        "username": user.username,
        "name": user.name,
        "role": user.role,
        "is_registered": user.is_registered,
        "is_active": user.is_active,
    }


@router.post("/register-name")
async def register_name(
    req: RegisterNameRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if user.is_registered:
        raise HTTPException(status_code=400, detail="Usuário já está registrado")

    user.name = req.name
    user.is_registered = True
    await db.commit()
    await db.refresh(user)

    return {
        "id": user.id,
        "name": user.name,
        "is_registered": user.is_registered,
    }


@router.get("/users")
async def list_users(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if user.role != "gerente":
        raise HTTPException(status_code=403, detail="Acesso restrito ao gerente")

    result = await db.execute(
        select(User)
        .where(User.is_hidden == False)
        .order_by(User.name)
    )
    users = result.scalars().all()

    return [
        {
            "id": u.id,
            "username": u.username,
            "name": u.name,
            "role": u.role,
            "is_registered": u.is_registered,
            "is_active": u.is_active,
        }
        for u in users
    ]


class CreateUserRequest(BaseModel):
    username: str
    password: str
    name: str
    role: str
    is_active: bool = True


@router.post("/users")
async def create_user(
    req: CreateUserRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if user.role != "gerente":
        raise HTTPException(status_code=403, detail="Acesso restrito ao gerente")

    if req.role not in ("garcom", "caixa", "estoquista", "gerente"):
        raise HTTPException(status_code=400, detail="Cargo inválido")

    existing = await db.execute(select(User).where(User.username == req.username))
    if existing.scalars().first():
        raise HTTPException(status_code=400, detail="Usuário já existe")

    new_user = User(
        username=req.username,
        password_hash=hash_password(req.password),
        name=req.name,
        role=req.role,
        is_registered=True,
        is_active=req.is_active,
    )
    db.add(new_user)
    await db.commit()
    await db.refresh(new_user)

    return {
        "id": new_user.id,
        "username": new_user.username,
        "name": new_user.name,
        "role": new_user.role,
        "is_active": new_user.is_active,
    }


class UpdateUserRequest(BaseModel):
    username: str | None = None
    password: str | None = None
    name: str | None = None
    role: str | None = None
    is_active: bool | None = None


@router.put("/users/{user_id}")
async def update_user(
    user_id: int,
    req: UpdateUserRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if current_user.role != "gerente":
        raise HTTPException(status_code=403, detail="Acesso restrito ao gerente")

    result = await db.execute(select(User).where(User.id == user_id))
    target = result.scalars().first()
    if not target:
        raise HTTPException(status_code=404, detail="Usuário não encontrado")

    if req.username is not None:
        username = req.username.strip()
        if not username:
            raise HTTPException(status_code=400, detail="O login não pode ficar vazio")
        existing = await db.execute(
            select(User).where(User.username == username, User.id != user_id)
        )
        if existing.scalars().first():
            raise HTTPException(status_code=400, detail="Já existe um usuário com esse login")
        target.username = username

    if req.password is not None:
        if not req.password.strip():
            raise HTTPException(status_code=400, detail="A senha não pode ficar vazia")
        target.password_hash = hash_password(req.password)

    if req.name is not None:
        name = req.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="O nome não pode ficar vazio")
        target.name = name

    if req.role is not None:
        if req.role not in ("garcom", "caixa", "estoquista", "gerente"):
            raise HTTPException(status_code=400, detail="Cargo inválido")
        if current_user.id == user_id and req.role != "gerente":
            raise HTTPException(status_code=400, detail="Não pode rebaixar a si mesmo")
        target.role = req.role

    if req.is_active is not None:
        if current_user.id == user_id and not req.is_active:
            raise HTTPException(status_code=400, detail="Não pode desativar a si mesmo")
        target.is_active = req.is_active

    await db.commit()
    await db.refresh(target)

    return {
        "id": target.id,
        "username": target.username,
        "name": target.name,
        "role": target.role,
        "is_registered": target.is_registered,
        "is_active": target.is_active,
    }


@router.patch("/users/{user_id}/ativo")
async def toggle_user_active(
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if current_user.role != "gerente":
        raise HTTPException(status_code=403, detail="Acesso restrito ao gerente")

    if current_user.id == user_id:
        raise HTTPException(status_code=400, detail="Não pode desativar a si mesmo")

    result = await db.execute(select(User).where(User.id == user_id))
    target = result.scalars().first()
    if not target:
        raise HTTPException(status_code=404, detail="Usuário não encontrado")

    target.is_active = not target.is_active
    await db.commit()
    await db.refresh(target)

    return {
        "id": target.id,
        "username": target.username,
        "name": target.name,
        "role": target.role,
        "is_active": target.is_active,
    }


@router.delete("/users/{user_id}")
async def delete_user(
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if current_user.role != "gerente":
        raise HTTPException(status_code=403, detail="Acesso restrito ao gerente")

    if current_user.id == user_id:
        raise HTTPException(status_code=400, detail="Não pode excluir a si mesmo")

    result = await db.execute(select(User).where(User.id == user_id))
    target = result.scalars().first()
    if not target:
        raise HTTPException(status_code=404, detail="Usuário não encontrado")

    if target.is_hidden:
        raise HTTPException(status_code=404, detail="Usuário não encontrado")

    target.is_hidden = True
    target.is_active = False
    target.hidden_at = datetime.now(timezone.utc)
    await db.commit()
    return {"message": "Usuário removido da lista com sucesso"}
