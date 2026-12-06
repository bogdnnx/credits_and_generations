from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models import Account, Generation, Operation

router = APIRouter()


class TopupIn(BaseModel):
    user_id: str = Field(min_length=1)
    payment_id: str = Field(min_length=1)
    amount: int = Field(gt=0)


class GenerationIn(BaseModel):
    user_id: str = Field(min_length=1)


@router.post("/topup")
async def topup(data: TopupIn, db: AsyncSession = Depends(get_db)):
    async with db.begin():
        #создаём акк если пользователя ещё нет
        await db.execute(
            pg_insert(Account)
            .values(user_id=data.user_id, balance=0)
            .on_conflict_do_nothing(index_elements=[Account.user_id])
        )

        #лчим строку баланса на время транзакции
        account = await db.scalar(
            select(Account).where(Account.user_id == data.user_id).with_for_update()
        )

        inserted_id = await db.scalar(
            pg_insert(Operation)
            .values(
                user_id=data.user_id,
                type="topup",
                amount=data.amount,
                payment_id=data.payment_id,
            )
            .on_conflict_do_nothing(index_elements=[Operation.payment_id])
            .returning(Operation.id)
        )

        # если payment_id уже был ничего не начисляем
        if inserted_id is None:
            existing = await db.scalar(
                select(Operation).where(Operation.payment_id == data.payment_id)
            )
            if existing.user_id != data.user_id or existing.amount != data.amount:
                raise HTTPException(
                    status_code=409,
                    detail="payment_id already used with different data",
                )
            return {"user_id": data.user_id, "balance": account.balance, "applied": False}

        #увеличиваем баланс
        account.balance += data.amount

    return {"user_id": data.user_id, "balance": account.balance, "applied": True}


@router.post("/generations", status_code=201)
async def create_generation(data: GenerationIn, db: AsyncSession = Depends(get_db)):
    cost = settings.generation_cost

    async with db.begin():
        #берём строку аккаунта с блокировкой FOR UPDATE
        account = await db.scalar(
            select(Account).where(Account.user_id == data.user_id).with_for_update()
        )
        if account is None or account.balance < cost:
            raise HTTPException(status_code=402, detail="Not enough credits")

        #списываем кредиты и создаём генерацию
        account.balance -= cost
        generation = Generation(user_id=data.user_id, cost=cost, status="pending")
        db.add(generation)

        # Отправляем INSERT в БД без коммита, чтобы получить generation.id
        await db.flush()

        # 3. Пишем операцию списания
        db.add(
            Operation(
                user_id=data.user_id,
                type="debit",
                amount=-cost,
                generation_id=generation.id,
            )
        )

    return {
        "id": generation.id,
        "user_id": generation.user_id,
        "status": generation.status,
        "balance": account.balance,
    }


class CompleteIn(BaseModel):
    ok: bool


@router.post("/generations/{generation_id}/complete")
async def complete_generation(
    generation_id: int,
    data: CompleteIn,
    db: AsyncSession = Depends(get_db),
):
    async with db.begin():
        #лочим именно строку задачи, чтобы два вебхука не отработали одновременно
        generation = await db.scalar(
            select(Generation).where(Generation.id == generation_id).with_for_update()
        )
        if generation is None:
            raise HTTPException(status_code=404, detail="Generation not found")

        target_status = "done" if data.ok else "failed"

        #овтор с тем же результатом -> идемпотентный ответ, ничего не меняем
        if generation.status == target_status:
            account = await db.scalar(
                select(Account).where(Account.user_id == generation.user_id)
            )
            return {
                "id": generation.id,
                "status": generation.status,
                "refunded": False,
                "balance": account.balance,
            }

        #Задача уже закрыта с другим результатом -> 409 Conflict
        if generation.status != "pending":
            raise HTTPException(
                status_code=409,
                detail=f"Generation already {generation.status}",
            )

        #Переводим статус и при ошибке возвращаем кредиты
        generation.status = target_status
        refunded = False

        if not data.ok:
            account = await db.scalar(
                select(Account)
                .where(Account.user_id == generation.user_id)
                .with_for_update()
            )
            account.balance += generation.cost
            db.add(
                Operation(
                    user_id=generation.user_id,
                    type="refund",
                    amount=generation.cost,
                    generation_id=generation.id,
                )
            )
            refunded = True
            balance = account.balance
        else:
            account = await db.scalar(
                select(Account).where(Account.user_id == generation.user_id)
            )
            balance = account.balance

    return {
        "id": generation.id,
        "status": generation.status,
        "refunded": refunded,
        "balance": balance,
    }


@router.get("/balance")
async def get_balance(user_id: str, db: AsyncSession = Depends(get_db)):
    account = await db.scalar(select(Account).where(Account.user_id == user_id))
    if account is None:
        return {"user_id": user_id, "balance": 0, "operations": []}

    ops = await db.scalars(
        select(Operation)
        .where(Operation.user_id == user_id)
        .order_by(Operation.created_at.desc(), Operation.id.desc())
    )

    return {
        "user_id": user_id,
        "balance": account.balance,
        "operations": [
            {
                "id": op.id,
                "type": op.type,
                "amount": op.amount,
                "payment_id": op.payment_id,
                "generation_id": op.generation_id,
                "created_at": op.created_at,
            }
            for op in ops.all()
        ],
    }