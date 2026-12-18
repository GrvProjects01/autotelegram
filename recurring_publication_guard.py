"""Distinguish scheduled messages from ordinary incoming Telegram messages."""

import asyncio
import time
from contextlib import asynccontextmanager

import publication_ledger

_pending = {}
_recent = {}
_TTL = 120


@asynccontextmanager
async def tracking(destination):
    chat = str(destination).strip()
    finished = asyncio.Event()
    _pending.setdefault(chat, set()).add(finished)
    try:
        yield
    finally:
        _pending[chat].remove(finished)
        if not _pending[chat]:
            del _pending[chat]
        finished.set()


def remember(destination, message_id):
    now = time.monotonic()
    for key, expires in list(_recent.items()):
        if expires <= now:
            del _recent[key]
    key = (str(destination).strip(), str(message_id))
    _recent[key] = now + _TTL
    publication_ledger.remember_recurring(*key)


async def is_recurring(chat_id, message_id):
    chat = str(chat_id).strip()
    # Telegram can deliver the incoming update before the send call returns.
    pending = tuple(_pending.get(chat, ()))
    if pending:
        await asyncio.gather(*(finished.wait() for finished in pending))
    key = (chat, str(message_id))
    return _recent.get(key, 0) > time.monotonic() or publication_ledger.is_recurring(*key)
