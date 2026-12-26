"""Notifica o GRV Reaction Manager após uma publicação por bot."""

import asyncio
from collections import deque
from urllib.parse import urlsplit

import httpx


class PublicationReactions:
    def __init__(self, publisher, url, token):
        self.publisher = publisher
        self.url = url or ""
        self.token = token or ""
        self.pending = deque()
        self.task = None

        parsed = urlsplit(self.url)
        self.enabled = bool(self.token and parsed.scheme == "https" and parsed.hostname)

    def enqueue(self, destination, message_id, automation):
        if not self.enabled or not message_id:
            return

        destination = str(destination).strip()
        if len(self.pending) >= 64:
            print(f"[GRV Reactions] Fila cheia dest={destination} msg={message_id}")
            return

        try:
            bot = self.publisher._get_bot(automation)
            publisher_id = str(bot["telegram_id"])
            if not publisher_id.isdigit():
                raise ValueError("Publicador sem ID confirmado")
        except (KeyError, TypeError, ValueError, RuntimeError) as error:
            print(f"[GRV Reactions] Publicador indisponível dest={destination}: {type(error).__name__}")
            return

        self.pending.append((destination, int(message_id), publisher_id))
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._drain())

    async def _drain(self):
        async with httpx.AsyncClient(timeout=12, follow_redirects=False) as client:
            while self.pending:
                destination, message_id, publisher_id = self.pending.popleft()
                try:
                    response = await client.post(
                        self.url,
                        headers={"X-Rocfort-Reaction-Token": self.token},
                        json={
                            "chat_id": destination,
                            "message_id": message_id,
                            "publisher_bot_id": publisher_id,
                            "source": "rocfort",
                        },
                    )
                    result = response.json()
                    if not response.is_success or result.get("ok") is not True:
                        print(f"[GRV Reactions] Rejeitada dest={destination} msg={message_id} status={response.status_code}")
                    elif not result.get("ignored"):
                        sent = result.get("successful_reactions", 0)
                        failed = result.get("failed_reactions", 0)
                        print(f"[GRV Reactions] OK dest={destination} msg={message_id} sent={sent} failed={failed}")
                except Exception as error:
                    print(f"[GRV Reactions] Falha dest={destination} msg={message_id}: {type(error).__name__}")
