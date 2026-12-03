"""Translate an automation's outgoing text using its existing Telegram session."""

import asyncio
from copy import copy
from html import unescape
import re
import unicodedata

from telethon import types
from telethon.errors import BadRequestError
from telethon.tl.functions.messages import TranslateTextRequest

LANGUAGES = frozenset({"en", "es", "pt", "fr", "de", "it"})
_LITERAL = re.compile(r"(?:https?://|tg://|www\.|t\.me/)\S+|(?<!\w)[@#][\w]+|[\w.+-]+@[\w.-]+\.[a-z]{2,}", re.I)
_PROTECTED_ENTITIES = {
    "MessageEntityUrl", "MessageEntityEmail", "MessageEntityMention",
    "MessageEntityMentionName", "InputMessageEntityMentionName",
    "MessageEntityHashtag", "MessageEntityCashtag", "MessageEntityBotCommand",
    "MessageEntityPhone", "MessageEntityBankCard", "MessageEntityCode",
    "MessageEntityPre", "MessageEntityCustomEmoji",
}


_MARKUP_TAG = re.compile(
    r"</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|blockquote|"
    r"tg-spoiler|tg-emoji|span|a)(?:\s+[^<>]*?)?\s*>",
    re.IGNORECASE,
)
_ENGLISH_CTAS = (
    (re.compile(r"(?:get |unlock |gain )?full access(?: now)?|"
                r"(?:tenha |obtenha |libere )?acesso (?:completo|total)(?: agora)?", re.I),
     "Full Access"),
    (re.compile(r"(?:the )?best vip groups?(?: (?:here|now))?|"
                r"(?:os )?melhores grupos vip(?: aqui)?", re.I),
     "VIP Groups"),
)


_SMALL_CAPS = str.maketrans("ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘʀꜱᴛᴜᴠᴡʏᴢ", "abcdefghijklmnoprstuvwyz")
_PORTUGUESE_WORD = re.compile(
    r"\b(?:acess[eo]|agora|ainda|aqui|canais|clique|completo[as]?|conteúdo[as]?|"
    r"daqui|depois|dessa|desse|entre|essa|esse|gente|liber[ae]r?|mais|"
    r"melhor(?:es)?|n[aã]o|ninguém|nosso[as]?|novo[as]?|para|quebrada|"
    r"seja|temos|tudo|veja|vers[aã]o|voc[eê]s?)\b",
    re.IGNORECASE,
)


def _translation_input(value):
    return unicodedata.normalize("NFKC", value).translate(_SMALL_CAPS)


async def _translate_batch(client, language, texts, timeout):
    request = TranslateTextRequest(
        to_lang=language,
        text=[types.TextWithEntities(text=value, entities=[]) for value in texts],
    )
    response = await asyncio.wait_for(client(request), timeout=timeout)
    if len(response.result) != len(texts):
        raise ValueError("Incomplete translation")
    return [item.text.strip() for item in response.result]


async def _translate_resilient(client, language, texts, timeout):
    """Isolate rejected segments without discarding a complete translation."""
    answers = [None] * len(texts)
    last_error = None
    # Bound both the requests and the time spent on each publication.
    deadline = asyncio.get_running_loop().time() + timeout
    pending = [(i, min(i + 4, len(texts))) for i in range(0, len(texts), 4)]
    attempts = 0
    while pending and attempts < 32:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        start, end = pending.pop(0)
        attempts += 1
        try:
            answers[start:end] = await _translate_batch(
                client, language, texts[start:end], timeout=remaining,
            )
        except BadRequestError as error:
            last_error = error
            # Large/invalid input can poison a vector. Global failures such as
            # quota exhaustion should not trigger a burst of smaller requests.
            reason = getattr(error, "message", "")
            if reason in {"TO_LANG_INVALID", "TRANSLATE_REQ_QUOTA_EXCEEDED", "TRANSLATIONS_DISABLED"}:
                break
            if end - start > 1:
                middle = (start + end) // 2
                pending[0:0] = [(start, middle), (middle, end)]
        except (asyncio.TimeoutError, OSError) as error:
            last_error = error
            break
    if any(answer is None or answer == "" for answer in answers):
        reason = getattr(last_error, "message", "")
        reason = reason if re.fullmatch(r"[A-Z_]{3,60}", reason) else type(last_error).__name__
        unresolved = sum(not answer for answer in answers)
        print(f"[Translation] {language}: incomplete ({unresolved}/{len(texts)}), {reason}")
    return answers


def plain_button_label(label):
    """Inline keyboard labels are plain text, even when the message is rich text."""
    return _MARKUP_TAG.sub("", unescape(label)).strip()


def _short_english_cta(label):
    # Keep surrounding emoji and only shorten whole, recognized calls to action.
    match = re.fullmatch(r"([^\w]*)([\w][\w \t]*?)([^\w]*)", label)
    if match:
        start, words, end = match.groups()
        for pattern, short in _ENGLISH_CTAS:
            if pattern.fullmatch(" ".join(words.split())):
                return start + short + end
    return label


def _utf16_len(text):
    return len(text.encode("utf-16-le")) // 2


def _split(text, entities):
    # Telegram entity offsets are UTF-16 units. Split only at valid boundaries
    # so formatting and hyperlink targets can be copied to each new span.
    offsets = {0: 0}
    offset = 0
    for index, character in enumerate(text, start=1):
        offset += 2 if ord(character) > 0xffff else 1
        offsets[offset] = index

    boundaries = {0, offset}
    protected = []
    for entity in entities:
        start, end = entity.offset, entity.offset + entity.length
        if start not in offsets or end not in offsets or start >= end:
            raise ValueError("Invalid Telegram entity span")
        boundaries.update((start, end))
        if type(entity).__name__ in _PROTECTED_ENTITIES:
            protected.append((start, end))

    for match in _LITERAL.finditer(text):
        start = _utf16_len(text[:match.start()])
        end = start + _utf16_len(match.group())
        boundaries.update((start, end))
        protected.append((start, end))

    # A mixed-language paragraph can make Telegram skip an entire block.
    # Run each line independently, except inside a protected entity.
    for index, character in offsets.items():
        if character < len(text) and text[character] in "\r\n":
            if not any(left <= index < right for left, right in protected):
                boundaries.update((index, index + 1))

    edges = sorted(boundaries)
    return [
        (start, end, text[offsets[start]:offsets[end]],
         any(left <= start and end <= right for left, right in protected))
        for start, end in zip(edges, edges[1:])
    ]


async def translate_publication(client, text, entities, automation, *, limit=4096, include_buttons=True):
    """Return transformed values or the original publication on provider failure."""
    language = automation.get("translation_language")
    if language not in LANGUAGES:
        return text, entities, automation

    try:
        segments = _split(text, entities)
        buttons = (
            automation.get("buttons") or []
            if include_buttons and automation.get("buttons_enabled") is not False
            else []
        )
        sources = {}
        for _, _, value, protected in segments:
            if not protected and any(ch.isalpha() for ch in value):
                sources[value.strip()] = None
        for button in buttons:
            if isinstance(button, dict) and button.get("enabled", True):
                label = plain_button_label(str(button.get("text") or button.get("label") or ""))
                if label and any(ch.isalpha() for ch in label) and not _LITERAL.search(label):
                    sources[label] = None
        if not sources:
            return text, entities, automation

        answers = await _translate_resilient(
            client, language, [_translation_input(source) for source in sources], timeout=8,
        )
        for source, value in zip(sources, answers):
            if value is None:
                value = source
            if not _MARKUP_TAG.search(source):
                value = _MARKUP_TAG.sub("", value).strip()
            sources[source] = value or source

        if language == "en":
            body_sources = {
                value.strip() for _, _, value, protected in segments
                if not protected and value.strip() in sources
            }
            retry = [
                source for source in sources if source in body_sources
                and _PORTUGUESE_WORD.search(_translation_input(sources[source]))
            ]
            if retry:
                try:
                    retried = await _translate_resilient(
                        client,
                        language,
                        [_translation_input(sources[source]).lower() for source in retry],
                        timeout=4,
                    )
                    for source, value in zip(retry, retried):
                        if not value:
                            continue
                        value = _MARKUP_TAG.sub("", value).strip()
                        if value and not _PORTUGUESE_WORD.search(value):
                            sources[source] = value.upper() if source.isupper() else value
                except Exception as error:
                    print(f"[Translation] English retry: {type(error).__name__}")

        output = []
        offsets = {0: 0}
        new_offset = 0
        for _, end, value, protected in segments:
            if not protected and value.strip() in sources:
                left = len(value) - len(value.lstrip())
                right = len(value.rstrip())
                value = value[:left] + sources[value.strip()] + value[right:]
            output.append(value)
            new_offset += _utf16_len(value)
            offsets[end] = new_offset
        translated_text = "".join(output)
        if len(translated_text) > limit:
            raise ValueError("Translated text exceeds Telegram limit")

        translated_entities = []
        for entity in entities:
            updated = copy(entity)
            updated.offset = offsets[entity.offset]
            updated.length = offsets[entity.offset + entity.length] - updated.offset
            translated_entities.append(updated)

        def translate_button(button):
            if not isinstance(button, dict) or not button.get("enabled", True):
                return button
            label = plain_button_label(str(button.get("text") or button.get("label") or ""))
            if label not in sources or _LITERAL.search(label):
                return button
            translated = plain_button_label(sources[label]) or label
            if language == "en":
                translated = _short_english_cta(translated)
            return {**button, "text": translated}

        if buttons:
            automation = {**automation, "buttons": [translate_button(button) for button in buttons]}
        return translated_text, translated_entities, automation
    except Exception as error:
        print(f"[Translation] {language}: {type(error).__name__}; usando a publicação original.")
        return text, entities, automation
