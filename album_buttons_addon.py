"""Publish bot albums and attach inline buttons to the existing post."""

import shutil

from telethon import functions

from publication_translation import translate_publication
from strict_publication_router import _download_media_checked

async def publish_bot_album(worker, destination, messages, captions, entities, automation):
    publisher = worker.button_publisher
    bot = publisher._get_bot(automation)
    peer = await publisher._resolve_destination(bot, destination)
    downloads = []
    try:
        for message in messages:
            downloads.append(await _download_media_checked(worker, message, "album"))
        result = await bot["client"].send_file(
            peer,
            [path for _, path in downloads],
            caption=captions,
            formatting_entities=entities,
            parse_mode=None,
            supports_streaming=True,
        )
    finally:
        for directory, _ in downloads:
            shutil.rmtree(directory, ignore_errors=True)
    return result if isinstance(result, list) else [result]


async def publish_album_buttons(worker, destination, parent, automation):
    if not getattr(parent, "id", None) or not getattr(parent, "media", None):
        raise ValueError("O álbum não foi confirmado pelo Telegram")

    publisher = worker.button_publisher
    if not publisher.has_buttons(automation):
        return None

    _, _, translated = await translate_publication(worker.client, "", [], automation)
    keyboard = publisher.build_keyboard(translated)
    if not keyboard:
        return None

    bot = publisher._get_bot(automation)
    peer = await publisher._resolve_destination(bot, destination)
    client = bot["client"]
    return await client(functions.messages.EditMessageRequest(
        peer=peer,
        id=parent.id,
        reply_markup=client.build_reply_markup(keyboard),
    ))
