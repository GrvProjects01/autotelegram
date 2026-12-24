import pytest
import pytest_asyncio
from telethon.types import MessageEntityBold


@pytest_asyncio.fixture(scope="module")
async def worker_module(tmp_path_factory):
    with pytest.MonkeyPatch.context() as env:
        env.setenv("TELEGRAM_API_ID", "1")
        env.setenv("TELEGRAM_API_HASH", "test")
        env.setenv("LOVABLE_WORKER_SECRET", "test")
        env.setenv("TELEGRAM_SESSION_NAME", str(tmp_path_factory.mktemp("worker") / "test"))

        import worker

        yield worker


def test_self_containing_replacement_keeps_utf16_formatting(worker_module):
    text, occurrences = worker_module.find_replacement_occurrences(
        "🔥 VIP vip",
        [{"match": "VIP", "replacement": "VIP club"}, {"match": "club", "replacement": "✨"}],
    )
    entities = worker_module.adjust_entities_for_replacements(
        [MessageEntityBold(offset=7, length=3)], occurrences,
        max_text_len=worker_module.utf16_length(text),
    )

    assert text == "🔥 VIP ✨ VIP ✨"
    assert len(occurrences) == 4
    assert [(entity.offset, entity.length) for entity in entities] == [(9, 5)]


def test_identical_replacement_terminates(worker_module):
    text, occurrences = worker_module.find_replacement_occurrences(
        "VIP VIP", [{"match": "VIP", "replacement": "VIP"}],
    )

    assert text == "VIP VIP"
    assert [change["start"] for change in occurrences] == [0, 4]
