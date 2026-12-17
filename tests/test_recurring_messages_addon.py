import time

import recurring_messages_addon as recurring


def test_interval_is_clamped():
    assert recurring._safe_interval("15") == 15
    assert recurring._safe_interval(0) == 1
    assert recurring._safe_interval(999999) == recurring.MAX_INTERVAL_MINUTES


def test_session_ownership_defaults_to_primary():
    item = {"id": "1"}
    assert recurring._belongs_to_session(item, "primary") is True
    assert recurring._belongs_to_session(item, "marca_b") is False


def test_valid_recurring_bot_message():
    item = {
        "id": "1",
        "enabled": True,
        "transport": "bot",
        "destination_chat_id": "-100123",
        "telegram_bot_key": "closeflix",
        "message_text": "Teste",
        "interval_minutes": 15,
    }
    assert recurring._is_valid(item) is True


def test_disabled_item_is_invalid():
    item = {
        "id": "1",
        "enabled": False,
        "transport": "bot",
        "destination_chat_id": "-100123",
        "telegram_bot_key": "closeflix",
        "message_text": "Teste",
    }
    assert recurring._is_valid(item) is False


def test_store_persists_schedule(tmp_path):
    store = recurring.RecurringStateStore(str(tmp_path / "state.sqlite3"))
    now = time.time()
    item = {
        "id": "abc",
        "enabled": True,
        "destination_chat_id": "-100123",
        "telegram_bot_key": "closeflix",
        "message_text": "Teste",
        "interval_minutes": 15,
        "send_immediately": False,
    }
    state = store.get_or_create(item, now)
    assert state["next_run_at"] >= now + 899

    store.commit_send("abc", 10, "closeflix", None, None, now + 1800, now)
    state2 = store.get_or_create(item, now + 1)
    assert state2["last_message_id"] == "10"


def test_default_state_path_is_isolated_per_session():
    primary = recurring._default_state_path("primary")
    marca_b = recurring._default_state_path("marca_b")
    assert primary != marca_b
    assert primary.endswith("recurring_messages_state_primary.sqlite3")
    assert marca_b.endswith("recurring_messages_state_marca_b.sqlite3")


def test_default_state_path_sanitizes_session_key():
    path = recurring._default_state_path("Marca B / VIP")
    assert path.endswith("recurring_messages_state_marca_b___vip.sqlite3")


def test_failed_deletion_survives_later_sends_and_keeps_original_chat_and_sender(tmp_path):
    import asyncio
    from unittest.mock import AsyncMock, patch

    import recurring_messages_addon as recurring
    import recurring_session_transport_addon as transport

    path = tmp_path / "recurring.sqlite"
    store = recurring.RecurringStateStore(path)
    item = {"id": "job", "destination_chat_id": "-10011"}
    store.get_or_create(item, 100)
    store.commit_send("job", 2, "session:primary", 1, "bot-old", 160, 100,
                      destination="-10022", previous_destination="-10011")
    store.settle_deletion("job", "-10011", "1", 110, False)
    store.commit_send("job", 3, "bot-new", 2, "session:primary", 280, 220,
                      destination="-10033", previous_destination="-10022")
    store = recurring.RecurringStateStore(path)
    delete_bot = AsyncMock(return_value=True)
    delete_session = AsyncMock(return_value=True)
    worker = object()

    async def retry():
        with patch.object(recurring, "_delete_message", delete_bot), patch.object(
            transport, "_delete_session_message", delete_session,
        ):
            await recurring.drain_deletions(worker, store, "job", "primary")

    asyncio.run(retry())
    delete_bot.assert_awaited_once_with(worker, "-10011", "1", "bot-old", "primary")
    delete_session.assert_awaited_once_with(worker, "-10022", "2", "primary")
    assert not store.pending_deletions("job", float("inf"))


def test_unknown_legacy_destination_is_not_assumed_after_task_moves(tmp_path):
    import recurring_messages_addon as recurring

    store = recurring.RecurringStateStore(tmp_path / "recurring.sqlite")
    item = {"id": "job", "destination_chat_id": "-10011"}
    store.get_or_create(item, 100)
    with store._connect() as db:
        db.execute("""UPDATE recurring_message_state
                      SET last_message_id='7', pending_delete_message_id='6',
                          last_bot_key='bot', pending_delete_bot_key='bot'
                      WHERE recurring_id='job'""")

    moved = {**item, "destination_chat_id": "-10022"}
    for now in (200, 300):
        state = store.get_or_create(moved, now)
        assert state["last_destination_chat_id"] == ""
        assert not store.pending_deletions("job", now)


def test_due_send_waits_for_cleanup_in_same_chat_only(tmp_path):
    import asyncio
    from unittest.mock import AsyncMock, patch

    import recurring_messages_addon as recurring

    store = recurring.RecurringStateStore(tmp_path / "recurring.sqlite")
    item = {"id": "job", "destination_chat_id": "-10011"}
    state = store.get_or_create(item, 100)
    state["next_run_at"] = 150
    store.commit_send("job", 2, "bot", 1, "bot", 150, 100,
                      destination="-10011", previous_destination="-10011")
    worker = object()

    async def check():
        with patch.object(recurring, "_delete_message", AsyncMock(return_value=False)), patch.object(
            recurring, "_report_state", AsyncMock(),
        ) as report:
            assert not await recurring.due_after_cleanup(
                worker, store, item, state, "primary", "-10011", 200, True,
            )
            report.assert_awaited_once()
            assert await recurring.due_after_cleanup(
                worker, store, item, state, "primary", "-10022", 200, True,
            )

    asyncio.run(check())


def test_delete_requires_telegram_to_stop_returning_the_message():
    import asyncio
    from unittest.mock import AsyncMock

    import pytest

    client = AsyncMock()
    client.get_messages.side_effect = [object(), None]

    with pytest.raises(RuntimeError, match="ainda retorna"):
        asyncio.run(recurring.delete_and_confirm(client, "chat", "42"))

    asyncio.run(recurring.delete_and_confirm(client, "chat", "42"))
    client.delete_messages.assert_awaited_with("chat", [42], revoke=True)
    client.get_messages.assert_awaited_with("chat", ids=42)
