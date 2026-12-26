"""Reações de bots cadastrados às publicações confirmadas pelo worker."""

import asyncio
import json
import re
from collections import deque

from telethon.errors import MessageNotModifiedError
from telethon.tl.functions.messages import SendReactionRequest
from telethon.tl.types import ReactionEmoji


class PublicationReactions:
    def __init__(self, publisher, config):
        self.publisher = publisher
        self.destinations = {}
        self.pending = deque()
        self.task = None

        try:
            destinations = json.loads(config or "{}")
            if not isinstance(destinations, dict):
                raise ValueError
        except ValueError:
            print("[Reactions] TELEGRAM_PUBLICATION_REACTIONS_JSON inválido")
            return

        for destination, settings in destinations.items():
            if not re.fullmatch(r"-[1-9][0-9]*", destination) or not isinstance(settings, dict):
                print("[Reactions] Entrada inválida na configuração de destinos")
                continue

            bot_key = settings.get("bot")
            emoji = settings.get("emoji")
            if not isinstance(bot_key, str) or bot_key not in publisher.bots:
                print(f"[Reactions] Bot não cadastrado dest={destination}")
                continue
            if not isinstance(emoji, str) or not emoji.strip():
                print(f"[Reactions] Emoji ausente dest={destination}")
                continue

            self.destinations[destination] = (bot_key, emoji.strip())

    def enqueue(self, destination, message_id):
        destination = str(destination).strip()
        if destination not in self.destinations or not message_id:
            return

        if len(self.pending) >= 64:
            print(f"[Reactions] Fila cheia dest={destination} msg={message_id}")
            return

        self.pending.append((destination, int(message_id)))
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._drain())

    async def _drain(self):
        while self.pending:
            destination, message_id = self.pending.popleft()
            bot_key, emoji = self.destinations[destination]
            try:
                await asyncio.wait_for(self._send(destination, message_id, bot_key, emoji), timeout=8)
            except MessageNotModifiedError:
                print(f"[Reactions] Já aplicada dest={destination} msg={message_id} bot={bot_key}")
            except Exception as error:
                print(f"[Reactions] Falha dest={destination} msg={message_id} bot={bot_key}: {type(error).__name__}")
            else:
                print(f"[Reactions] OK dest={destination} msg={message_id} bot={bot_key}")

    async def _send(self, destination, message_id, bot_key, emoji):
        bot = self.publisher._get_bot(explicit_key=bot_key)
        peer = await self.publisher._resolve_destination(bot, destination)
        await bot["client"](SendReactionRequest(
            peer=peer,
            msg_id=message_id,
            reaction=[ReactionEmoji(emoticon=emoji)],
        ), flood_sleep_threshold=0)
