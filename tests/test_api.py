import asyncio

from httpx import AsyncClient


async def test_insufficient_credits(client: AsyncClient) -> None:
    # Новый пользователь -> 402
    r1 = await client.post("/generations", json={"user_id": "u1"})
    assert r1.status_code == 402

    # Баланс меньше 10 -> 402
    await client.post("/topup", json={"user_id": "u1", "payment_id": "p1", "amount": 9})
    r2 = await client.post("/generations", json={"user_id": "u1"})
    assert r2.status_code == 402

    bal = (await client.get("/balance", params={"user_id": "u1"})).json()
    assert bal["balance"] == 9


async def test_topup_validation_and_duplicate_payment_id(client: AsyncClient) -> None:
    # Сумма <= 0 -> 422
    for bad in (0, -10):
        r = await client.post(
            "/topup",
            json={"user_id": "u1", "payment_id": f"bad-{bad}", "amount": bad},
        )
        assert r.status_code == 422

    # Первое пополнение
    r1 = await client.post("/topup", json={"user_id": "u1", "payment_id": "pay-1", "amount": 50})
    assert r1.status_code == 200
    assert r1.json()["balance"] == 50
    assert r1.json()["applied"] is True

    # Повтор с тем же payment_id -> кредиты не зачисляются второй раз
    r2 = await client.post("/topup", json={"user_id": "u1", "payment_id": "pay-1", "amount": 50})
    assert r2.status_code == 200
    assert r2.json()["balance"] == 50
    assert r2.json()["applied"] is False

    # Тот же payment_id, но другая сумма -> 409
    r3 = await client.post("/topup", json={"user_id": "u1", "payment_id": "pay-1", "amount": 100})
    assert r3.status_code == 409

    bal = (await client.get("/balance", params={"user_id": "u1"})).json()
    assert bal["balance"] == 50
    assert len(bal["operations"]) == 1


async def test_refund_on_failed_generation(client: AsyncClient) -> None:
    await client.post("/topup", json={"user_id": "u2", "payment_id": "p2", "amount": 20})

    gen = await client.post("/generations", json={"user_id": "u2"})
    assert gen.status_code == 201
    gen_data = gen.json()
    assert gen_data["status"] == "pending"
    assert gen_data["balance"] == 10

    # Ошибка генерации -> failed + возврат 10 кредитов
    comp = await client.post(f"/generations/{gen_data['id']}/complete", json={"ok": False})
    assert comp.status_code == 200
    assert comp.json()["status"] == "failed"
    assert comp.json()["refunded"] is True
    assert comp.json()["balance"] == 20

    bal = (await client.get("/balance", params={"user_id": "u2"})).json()
    assert bal["balance"] == 20
    assert sorted(op["type"] for op in bal["operations"]) == ["debit", "refund", "topup"]


async def test_complete_idempotency_conflict_and_not_found(client: AsyncClient) -> None:
    # Несуществующая задача -> 404
    r_missing = await client.post("/generations/999999/complete", json={"ok": True})
    assert r_missing.status_code == 404

    await client.post("/topup", json={"user_id": "u3", "payment_id": "p3", "amount": 30})
    gen1 = (await client.post("/generations", json={"user_id": "u3"})).json()
    gen2 = (await client.post("/generations", json={"user_id": "u3"})).json()

    # Повторный complete(ok=false) не возвращает кредиты второй раз
    c1 = await client.post(f"/generations/{gen1['id']}/complete", json={"ok": False})
    c2 = await client.post(f"/generations/{gen1['id']}/complete", json={"ok": False})
    assert c1.status_code == 200 and c1.json()["refunded"] is True
    assert c2.status_code == 200 and c2.json()["refunded"] is False
    assert c2.json()["balance"] == 20

    # Другой результат после failed -> 409
    c_conflict = await client.post(f"/generations/{gen1['id']}/complete", json={"ok": True})
    assert c_conflict.status_code == 409

    # Повторный complete(ok=true) идемпотентен, а ok=false после done -> 409
    d1 = await client.post(f"/generations/{gen2['id']}/complete", json={"ok": True})
    d2 = await client.post(f"/generations/{gen2['id']}/complete", json={"ok": True})
    assert d1.status_code == 200 and d1.json()["status"] == "done"
    assert d2.status_code == 200 and d2.json()["status"] == "done"

    d_conflict = await client.post(f"/generations/{gen2['id']}/complete", json={"ok": False})
    assert d_conflict.status_code == 409


async def test_concurrent_debits(client: AsyncClient) -> None:
    # Баланс 20: из 10 одновременных запросов пройти должны ровно 2
    await client.post("/topup", json={"user_id": "u_race", "payment_id": "p_race", "amount": 20})

    responses = await asyncio.gather(
        *[client.post("/generations", json={"user_id": "u_race"}) for _ in range(10)]
    )

    statuses = [r.status_code for r in responses]
    assert statuses.count(201) == 2
    assert statuses.count(402) == 8

    bal = (await client.get("/balance", params={"user_id": "u_race"})).json()
    assert bal["balance"] == 0
    assert sum(1 for op in bal["operations"] if op["type"] == "debit") == 2


async def test_concurrent_failed_complete(client: AsyncClient) -> None:
    # 10 одновременных коллбеков ok=false должны вернуть кредиты ровно один раз
    await client.post("/topup", json={"user_id": "u_ref", "payment_id": "p_ref", "amount": 10})
    gen = (await client.post("/generations", json={"user_id": "u_ref"})).json()

    responses = await asyncio.gather(
        *[client.post(f"/generations/{gen['id']}/complete", json={"ok": False}) for _ in range(10)]
    )

    assert all(r.status_code == 200 for r in responses)
    assert sum(1 for r in responses if r.json()["refunded"] is True) == 1

    bal = (await client.get("/balance", params={"user_id": "u_ref"})).json()
    assert bal["balance"] == 10
    assert sum(1 for op in bal["operations"] if op["type"] == "refund") == 1