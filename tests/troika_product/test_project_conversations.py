"""Project conversations share authenticated account data across device tokens."""
import pytest

from troika_product.access import AccessRegistry
from troika_product.proactive import ProactiveStore
from troika_product.memory import MemoryStore


@pytest.fixture
def workspace(tmp_path):
    db = tmp_path / "access.db"
    registry = AccessRegistry(db)
    user = registry.create_user("projects@example.test")
    def device(user, platform):
        return registry.authenticate(registry.issue_device_token(
            registry.create_device(user, name=platform, platform=platform)))
    pc, phone = device(user, "windows"), device(user, "android")
    other = device(registry.create_user("other@example.test"), "android")
    for principal, channel in [(pc, "pc-dialog"), (phone, "phone-dialog"), (other, "other-dialog")]:
        assert registry.claim_session(principal, channel)
    store = ProactiveStore(db)
    site = store.create_project(pc, name="Сайт Тройки", summary="Запуск")
    book = store.create_project(pc, name="Каталог")
    return store, MemoryStore(db), pc, phone, other, site, book


def test_independent_conversations_and_ambiguous_replay(workspace):
    store, _, pc, phone, other, site, book = workspace
    start = store.project_turn(pc, "pc-dialog", "продолжим сайт Тройки")
    store.add_alias(pc, book.id, "витрина")
    assert store.project_turn(phone, "phone-dialog", "переключись на витрину").project_id == book.id
    assert store.project_turn(pc, "pc-dialog", "продолжай").project_id == site.id
    store.create_project(pc, name="Сайт магазина")
    query = "Запомни для сайта выбираем белый фон"
    pending = store.project_turn(phone, "phone-dialog", query)
    assert "Сайт Тройки" in pending.reply and "Сайт магазина" in pending.reply
    assert store.project_turn(phone, "phone-dialog", "не понял").reply
    choice = store.project_turn(phone, "phone-dialog", "сайт Тройки")
    assert choice.project_id == site.id and choice.message == query
    assert store.project_turn(pc, "pc-dialog", "привет").project_id == ""
    with pytest.raises(PermissionError):
        store.project_turn(other, "pc-dialog", "продолжай")
    with pytest.raises(LookupError):
        store.bind_project(other, "other-dialog", site.id)
    assert store.create_task(pc, title="Проверить форму", project_id=start.project_id).project_id == site.id

def test_decisions_through_chat_handler(tmp_path, monkeypatch):
    import asyncio
    import json
    from hermes_state import SessionDB
    from tests.gateway.test_product_assistant import _adapter
    from tests.gateway.test_product_auth import _ChatRequest

    adapter = _adapter(tmp_path)
    adapter._session_db = SessionDB(tmp_path / "history.db")
    registry = adapter._access_registry
    user = registry.create_user("cross-device@example.test")
    def device(platform):
        return registry.issue_device_token(registry.create_device(user, name=platform, platform=platform))
    pc, phone = device("windows"), device("android")
    p = registry.authenticate(pc)
    store = adapter._proactive_store
    site = store.create_project(p, name="Сайт Тройки")
    book = store.create_project(p, name="Каталог")
    def chat(token, channel, message):
        request = _ChatRequest(token, {"messages": [{"role": "user", "content": message}]})
        request.headers["X-Hermes-Session-Id"] = channel
        response = asyncio.run(adapter._handle_chat_completions(request))
        assert response.status == 200, response.body
        return json.loads(response.body)["choices"][0]["message"]["content"]
    site_command = "Запомни, для сайта Тройки используем тёмную тему"
    assert "Сайт Тройки" in chat(pc, "chat-pc", site_command)
    assert "Сайт Тройки" in chat(pc, "chat-pc", site_command)
    assert "всех проектов" in chat(pc, "chat-pc", "Запомни, во всех проектах сначала покажи план")
    assert len(store.list_notes(p, project_id=site.id)) == 1
    assert [m.content for m in adapter._memory_store.list_memories(p)] == ["сначала покажи план"]
    assert store.list_notes(p, project_id=book.id) == []
    assert "Сайт Тройки" in chat(phone, "chat-phone", site_command)

def test_versioned_decisions_and_explicit_migration(workspace):
    from troika_product.project_decisions import handle_decision
    store, memory, pc, phone, other, site, book = workspace
    def decide(text, history=()):
        turn = store.project_turn(pc, "pc-dialog", text)
        return handle_decision(store, memory, pc, turn, history)
    decide("продолжим сайт Тройки")
    proposal = [{"role": "assistant", "content": "Начинаем с главной страницы."}]
    assert "главной" in decide("Запомни, делаем так", proposal).reply
    decide("Решили, начнём с макета")
    assert len(store.list_notes(pc, project_id=site.id)) == 1
    memory.set_preferences(pc, automatic_enabled=True)
    assert "Сайт Тройки" in decide("Решили, начнём с макета").reply
    assert "Подтвердите" in decide("Решили, возможно выберем синий").reply
    old = store.add_note(pc, kind="decision", content="Прежнее решение", project_id=site.id)
    store.change_decision(phone, site.id, old["id"], content="Новое решение", source="phone-dialog")
    assert "Прежнее решение" not in store.assistant_context(pc, project_id=site.id)
    assert "Новое решение" in store.assistant_context(pc, project_id=site.id)
    with store._connect() as db:
        assert [r[0] for r in db.execute("SELECT content FROM troika_decision_versions WHERE note_id=? ORDER BY id",
                                        (old["id"],))] == ["Прежнее решение", "Новое решение"]
    with pytest.raises(LookupError):
        store.change_decision(other, site.id, old["id"], delete=True)
    store.change_decision(pc, site.id, old["id"], delete=True)
    assert "Новое решение" not in store.assistant_context(pc, project_id=site.id)
    legacy = memory.create_memory(pc, title="Выбор бумаги", content="Используем матовую бумагу")
    store.save_decision(phone, book.id, None, move_memory_id=legacy.id, source="phone-dialog")
    assert memory.list_memories(pc) == []
    assert store.list_notes(pc, project_id=book.id)[0]["content"] == legacy.content


@pytest.mark.asyncio
async def test_background_receipt_keeps_original_project(tmp_path):
    import asyncio
    import threading
    from tests.troika_product.test_development_runtime import runtime_client
    gate, entered = threading.Event(), threading.Event()

    class Team:
        def __init__(self, **kwargs):
            pass

        def run(self, task, initial):
            assert "Макет утверждён" in task
            entered.set()
            assert gate.wait(20)
            return {"document": {"kind": "docx", "args": {"title": "Макет", "sections": [
                {"heading": "Итог", "body": "Макет утверждён.", "bullets": []}]}},
                "files": [{"path": "content.json", "content": "{}"}], "review": {"status": "passed"}}

    async with runtime_client(tmp_path, Team) as (client, adapter, headers, registry, user, device):
        pc = registry.authenticate(headers["Authorization"].split()[1])
        registry.claim_session(pc, "first-chat")
        store = adapter._proactive_store = ProactiveStore(registry.database_path)
        adapter._memory_store = MemoryStore(registry.database_path)
        site = store.create_project(pc, name="Сайт Тройки")
        shop = store.create_project(pc, name="Магазин")
        store.save_decision(pc, site.id, "Макет утверждён")
        response = await client.post("/v1/runs", headers=headers, json={"conversation_id": "first-chat",
                                     "input": "Подготовь отчёт для сайта Тройки", "idempotency_key": "first-delivery"})
        assert response.status == 202, await response.text()
        run = (await response.json())["run_id"]
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            assert store.project_turn(pc, "first-chat", "Переключись на магазин").project_id == shop.id
        finally:
            gate.set()
        await asyncio.wait_for(asyncio.gather(*list(adapter._background_tasks)), 15)
        result = store.card(pc, site.id)["last_result"]
        assert adapter._run_statuses[run]["status"] == "completed"
        assert result["review"] == "passed" and result["execution"] == "not_run"
        assert result["availability"] == "Ожидает сохранения"
        store.receive_delivery(pc, result["delivery_id"])
        assert store.card(pc, site.id)["last_result"]["availability"] == "Сохранён на устройстве"
        assert store.card(pc, shop.id)["last_result"] is None

@pytest.mark.asyncio
async def test_native_run_and_card_across_devices(tmp_path, monkeypatch):
    import json
    from aiohttp import ClientSession
    from unittest.mock import patch
    from hermes_state import SessionDB
    from tests.gateway.test_product_assistant import _adapter

    adapter = _adapter(tmp_path)
    adapter._session_db = SessionDB(tmp_path / "history.db")
    registry = adapter._access_registry
    owner = registry.create_user("cross-device@example.test")
    other = registry.create_user("isolation@example.test")
    def headers(user, platform):
        token = registry.issue_device_token(registry.create_device(user, name=platform, platform=platform))
        return {"Authorization": "Bearer " + token}
    pc, phone, outsider = headers(owner, "windows"), headers(owner, "android"), headers(other, "android")
    with patch("tools.job_runner.cleanup_orphan_jobs", return_value=0), patch("tools.job_runner.ensure_watchdog_started"):
        assert await adapter.connect()
    try:
        port = adapter._site._server.sockets[0].getsockname()[1]
        async with ClientSession(base_url=f"http://127.0.0.1:{port}") as client:
            async def turn(auth, channel, text):
                r = await client.post("/v1/runs", headers=auth, json={"input": text, "session_id": channel,
                                                                      "artifact_delivery": "device"})
                assert r.status == 202, await r.text()
                run = (await r.json())["run_id"]
                async with client.get(f"/v1/runs/{run}/events", headers=auth) as events:
                    assert events.status == 200
                    lines = (await events.text()).splitlines()
                completed = [json.loads(line[6:]) for line in lines if line.startswith("data: ")]
                assert completed[-1]["event"] == "run.completed", completed
                return completed[-1]["output"]
            async def create_project(name):
                r = await client.post("/v1/assistant/projects", headers=pc, json={"name": name})
                return (await r.json())["project"]["id"]
            site = await create_project("Сайт Тройки")
            catalog = await create_project("Каталог")
            await client.post("/v1/assistant/tasks", headers=pc, json={"project_id": site, "title": "Сверстать главную"})
            assert "Сайт Тройки" in await turn(pc, "pc-one", "Запомни, для сайта Тройки используем тёмную тему")
            assert "всех проектов" in await turn(pc, "pc-one", "Запомни, во всех проектах сначала покажи план")
            reply = await turn(phone, "phone-two", "Продолжим сайт Тройки")
            assert "тёмную тему" in reply and "Следующий шаг: Сверстать главную" in reply
            assert "тёмную тему" not in await turn(pc, "pc-one", "Переключись на Каталог")
            assert "Сверстать главную" in await turn(phone, "phone-two", "Что осталось?")

            captured = {}
            class Agent:
                def run_conversation(self, **kwargs):
                    captured["history"] = kwargs["conversation_history"]
                    return {"final_response": "Начну с плана."}

            def create_agent(**kwargs):
                captured["prompt"] = kwargs["ephemeral_system_prompt"]
                return Agent()

            monkeypatch.setattr(adapter, "_create_agent", create_agent)
            assert "плана" in await turn(pc, "pc-one", "Подготовь структуру")
            assert "сначала покажи план" in captured["prompt"]
            assert "тёмную тему" not in captured["prompt"]
            assert "тёмную тему" not in str(captured["history"])
            response = await client.put(f"/v1/assistant/projects/{catalog}/active",
                                        headers={**pc, "X-Hermes-Session-Id": "pc-third"})
            assert response.status == 200
            assert "Сверстать главную" in await turn(phone, "phone-two", "Что осталось?")
            card = await (await client.get("/v1/assistant/projects", params={"card": site}, headers=phone)).json()
            assert card["project"]["decisions"][0]["source"] == "pc-one"
            assert "Исправила" in await turn(phone, "phone-two", "Исправь решение на Используем светлую тему")
            assert "светлую тему" in await turn(phone, "phone-two", "Что решили по сайту?")
            assert "Удалила" in await turn(phone, "phone-two", "Удали решение")
            assert "светлую тему" not in await turn(phone, "phone-two", "Что решили по сайту?")
            assert (await client.get("/v1/assistant/projects", params={"card": site}, headers=outsider)).status == 404
            assert (await client.get("/v1/memories", headers=phone)).status == 200
    finally:
        await adapter.disconnect()
