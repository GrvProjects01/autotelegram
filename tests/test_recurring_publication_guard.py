import asyncio

import recurring_publication_guard as guard


def test_recurring_publication_survives_process_cache_loss(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_PUBLICATION_LEDGER_DB", str(tmp_path / "ledger.sqlite3"))
    monkeypatch.setattr(guard, "_recent", {})
    guard.remember("-100123", 42)
    guard._recent.clear()

    assert asyncio.run(guard.is_recurring(-100123, 42))
    assert not asyncio.run(guard.is_recurring(-100124, 42))
    assert not asyncio.run(guard.is_recurring(-100123, 43))
