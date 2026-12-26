import os
import recurring_publication_guard
import re
import copy
import asyncio
import httpx
import time
import fcntl
import tempfile
import hashlib
import gc
import json
import unicodedata

from collections import defaultdict, OrderedDict
from types import SimpleNamespace
import sys

from telethon import TelegramClient, events
from telethon.errors import ChatForwardsRestrictedError
from telethon.tl.types import (
    Channel,
    Chat,
    MessageEntityTextUrl,
    MessageMediaWebPage,
)

from dotenv import load_dotenv
from api_address import resolve_api_url
from album_buttons_addon import publish_album_buttons, publish_bot_album
from publication_reactions import PublicationReactions
from publication_translation import LANGUAGES, translate_publication
from telegram_buttons import TelegramButtonPublisher


# ============================================================
# CONFIGURAÇÃO
# ============================================================

load_dotenv()

API_ID = int(os.environ["TELEGRAM_API_ID"])
API_HASH = os.environ["TELEGRAM_API_HASH"]

LOVABLE_API_URL = os.getenv("LOVABLE_API_URL", "").rstrip("/")
WORKER_API_URL = resolve_api_url(os.getenv("WORKER_API_URL"))
print(f"[Config] API do painel: {WORKER_API_URL}")
WORKER_SECRET = os.environ["LOVABLE_WORKER_SECRET"]

SESSION_NAME = os.getenv(
    "TELEGRAM_SESSION_NAME",
    "telegram_main"
)

WORKER_ID = os.getenv(
    "TELEGRAM_WORKER_ID",
    "telegram-main"
)

WORKER_VERSION = "1.5.0-inline-buttons"

# Diagnóstico dos updates recebidos do Telegram.
EVENT_DEBUG = os.getenv("TELEGRAM_EVENT_DEBUG", "1").strip() == "1"

HEARTBEAT_INTERVAL = int(os.getenv("TELEGRAM_HEARTBEAT_INTERVAL", "120"))
CHAT_SYNC_INTERVAL = int(os.getenv("TELEGRAM_CHAT_SYNC_INTERVAL", str(15 * 60)))

# ============================================================
# AJUSTES DE PRODUÇÃO / MEMÓRIA
# ============================================================

AUTOMATIONS_CACHE_TTL = 5
ENTITY_CACHE_MAX = 1500
MESSAGE_LINK_CACHE_MAX = 5000
MESSAGE_LINK_CACHE_TTL = 6 * 60 * 60
FINGERPRINT_CACHE_MAX = 5000
CACHE_MAINTENANCE_INTERVAL = 5 * 60
MEDIA_SEND_CONCURRENCY = 1

SOURCE_RECOVERY_INTERVAL = int(
    os.getenv("TELEGRAM_SOURCE_RECOVERY_INTERVAL", "30")
)
SOURCE_RECOVERY_MAX_MESSAGES = int(
    os.getenv("TELEGRAM_SOURCE_RECOVERY_MAX_MESSAGES", "500")
)
SOURCE_RECOVERY_STATE_FILE = os.getenv(
    "TELEGRAM_SOURCE_RECOVERY_STATE_FILE",
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "source_recovery_state.json"
    )
)


# ============================================================
# CLIENT
# ============================================================

client = TelegramClient(
    SESSION_NAME,
    API_ID,
    API_HASH
)

button_publisher = TelegramButtonPublisher(
    API_ID,
    API_HASH
)
publication_reactions = PublicationReactions(
    button_publisher, os.getenv("GRV_REACTION_URL"), os.getenv("GRV_REACTION_TOKEN")
)


# ============================================================
# CACHE
# ============================================================

ENTITY_CACHE = OrderedDict()
MESSAGE_LINK_CACHE = OrderedDict()

AUTOMATIONS_CACHE = {
    "data": [],
    "expires_at": 0.0
}

MEDIA_SEND_SEMAPHORE = asyncio.Semaphore(
    MEDIA_SEND_CONCURRENCY
)


def cache_set_lru(cache, key, value, max_size):
    if key in cache:
        cache.pop(key, None)

    cache[key] = value

    while len(cache) > max_size:
        cache.popitem(last=False)


def entity_cache_get(key):
    value = ENTITY_CACHE.get(key)

    if value is not None:
        ENTITY_CACHE.move_to_end(key)

    return value


def entity_cache_set(key, value):
    cache_set_lru(
        ENTITY_CACHE,
        key,
        value,
        ENTITY_CACHE_MAX
    )


def message_link_cache_set(key, links):
    cache_set_lru(
        MESSAGE_LINK_CACHE,
        key,
        {
            "links": links,
            "expires_at": (
                time.monotonic()
                +
                MESSAGE_LINK_CACHE_TTL
            )
        },
        MESSAGE_LINK_CACHE_MAX
    )


def message_link_cache_get(key):
    item = MESSAGE_LINK_CACHE.get(key)

    if not item:
        return []

    if item["expires_at"] <= time.monotonic():
        MESSAGE_LINK_CACHE.pop(key, None)
        return []

    MESSAGE_LINK_CACHE.move_to_end(key)

    return item.get("links", []) or []


def cleanup_local_caches():
    now = time.monotonic()

    expired_fp = [
        key
        for key, expires_at
        in FINGERPRINT_CACHE.items()
        if expires_at <= now
    ]

    for key in expired_fp:
        FINGERPRINT_CACHE.pop(key, None)

    if len(FINGERPRINT_CACHE) > FINGERPRINT_CACHE_MAX:
        excess = (
            len(FINGERPRINT_CACHE)
            -
            FINGERPRINT_CACHE_MAX
        )

        for key in list(FINGERPRINT_CACHE.keys())[:excess]:
            FINGERPRINT_CACHE.pop(key, None)

    expired_links = [
        key
        for key, item
        in MESSAGE_LINK_CACHE.items()
        if item.get("expires_at", 0) <= now
    ]

    for key in expired_links:
        MESSAGE_LINK_CACHE.pop(key, None)

    while len(MESSAGE_LINK_CACHE) > MESSAGE_LINK_CACHE_MAX:
        MESSAGE_LINK_CACHE.popitem(last=False)

    while len(ENTITY_CACHE) > ENTITY_CACHE_MAX:
        ENTITY_CACHE.popitem(last=False)


def automation_has_inline_buttons(automation):
    return TelegramButtonPublisher.has_buttons(automation)


async def cache_maintenance_loop():
    while True:
        try:
            cleanup_local_caches()
            gc.collect()

            print(
                "[Memory] Cache:",
                f"entities={len(ENTITY_CACHE)}",
                f"links={len(MESSAGE_LINK_CACHE)}",
                f"fingerprints={len(FINGERPRINT_CACHE)}"
            )

        except Exception as error:
            print(
                "[Memory] Erro na manutenção:",
                type(error).__name__,
                str(error)
            )

        await asyncio.sleep(
            CACHE_MAINTENANCE_INTERVAL
        )


# ============================================================
# ANTI-DUPLICAÇÃO / LOCK
# ============================================================

PROCESS_LOCK_HANDLE = None
PROCESSING_KEYS = set()
PROCESSING_KEYS_LOCK = asyncio.Lock()

FINGERPRINT_CACHE = {}
FINGERPRINT_CACHE_LOCK = asyncio.Lock()
FINGERPRINT_TTL_SECONDS = 30

SELF_PUBLISHED_CACHE = {}
SELF_PUBLISHED_CACHE_LOCK = asyncio.Lock()
SELF_PUBLISHED_TTL_SECONDS = 120


def acquire_process_lock():
    global PROCESS_LOCK_HANDLE

    safe_session = re.sub(
        r"[^a-zA-Z0-9_.-]+",
        "_",
        str(SESSION_NAME)
    )

    lock_path = os.path.join(
        tempfile.gettempdir(),
        f"{safe_session}_{WORKER_ID}.lock"
    )

    PROCESS_LOCK_HANDLE = open(
        lock_path,
        "w"
    )

    try:
        fcntl.flock(
            PROCESS_LOCK_HANDLE.fileno(),
            fcntl.LOCK_EX | fcntl.LOCK_NB
        )

        PROCESS_LOCK_HANDLE.seek(0)
        PROCESS_LOCK_HANDLE.truncate()
        PROCESS_LOCK_HANDLE.write(
            str(os.getpid())
        )
        PROCESS_LOCK_HANDLE.flush()

        print(
            "[Worker Lock] Processo exclusivo adquirido."
        )

    except BlockingIOError:
        raise RuntimeError(
            "Já existe outro Worker rodando com esta sessão "
            "neste computador/servidor. Feche o outro processo "
            "antes de iniciar este Worker."
        )


async def claim_processing_key(key):
    async with PROCESSING_KEYS_LOCK:
        if key in PROCESSING_KEYS:
            return False
        PROCESSING_KEYS.add(key)
        return True


async def release_processing_key(key):
    async with PROCESSING_KEYS_LOCK:
        PROCESSING_KEYS.discard(key)


def normalize_text_for_fingerprint(text):
    text = text or ""
    return " ".join(text.split())


def media_signature(message):
    media = getattr(message, "media", None)

    if media is None:
        return "no-media"

    parts = [type(media).__name__]

    photo = getattr(media, "photo", None)
    if photo is not None:
        parts.append(f"photo:{getattr(photo, 'id', '')}")

    document = getattr(media, "document", None)
    if document is not None:
        parts.append(f"document:{getattr(document, 'id', '')}")

    webpage = getattr(media, "webpage", None)
    if webpage is not None:
        parts.append(f"webpage:{getattr(webpage, 'id', '')}")

    return "|".join(str(part) for part in parts)


def build_message_fingerprint(source_id, automation_id, message, grouped_id=None):
    normalized_text = normalize_text_for_fingerprint(
        getattr(message, "message", "")
    )

    signature = media_signature(message)

    raw = "|".join([
        str(automation_id),
        str(source_id),
        str(grouped_id if grouped_id is not None else getattr(message, "id", "")),
        normalized_text,
        signature
    ])

    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_album_fingerprint(source_id, automation_id, grouped_id, messages):
    components = []

    for message in messages:
        components.append(
            "|".join([
                str(getattr(message, "id", "")),
                normalize_text_for_fingerprint(getattr(message, "message", "")),
                media_signature(message)
            ])
        )

    raw = "|".join([
        str(automation_id),
        str(source_id),
        str(grouped_id),
        "||".join(components)
    ])

    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def claim_fingerprint(fingerprint):
    now = time.monotonic()

    async with FINGERPRINT_CACHE_LOCK:
        expired = [
            key
            for key, expires_at in FINGERPRINT_CACHE.items()
            if expires_at <= now
        ]

        for key in expired:
            FINGERPRINT_CACHE.pop(key, None)

        expires_at = FINGERPRINT_CACHE.get(fingerprint)

        if expires_at is not None and expires_at > now:
            return False

        FINGERPRINT_CACHE[fingerprint] = now + FINGERPRINT_TTL_SECONDS

        if len(FINGERPRINT_CACHE) > FINGERPRINT_CACHE_MAX:
            excess = (
                len(FINGERPRINT_CACHE)
                -
                FINGERPRINT_CACHE_MAX
            )

            for key in list(FINGERPRINT_CACHE.keys())[:excess]:
                FINGERPRINT_CACHE.pop(key, None)

        return True


async def remember_self_published(chat_id, message_id):
    key = (
        str(chat_id).strip(),
        str(message_id).strip()
    )

    async with SELF_PUBLISHED_CACHE_LOCK:
        now = time.monotonic()

        expired = [
            cache_key
            for cache_key, expires_at
            in SELF_PUBLISHED_CACHE.items()
            if expires_at <= now
        ]

        for cache_key in expired:
            SELF_PUBLISHED_CACHE.pop(cache_key, None)

        SELF_PUBLISHED_CACHE[key] = (
            now + SELF_PUBLISHED_TTL_SECONDS
        )


async def is_self_published(chat_id, message_id):
    key = (
        str(chat_id).strip(),
        str(message_id).strip()
    )

    async with SELF_PUBLISHED_CACHE_LOCK:
        now = time.monotonic()

        expires_at = SELF_PUBLISHED_CACHE.get(key)

        if (
            expires_at is not None
            and expires_at > now
        ):
            return True

        if expires_at is not None:
            SELF_PUBLISHED_CACHE.pop(key, None)

        return False


async def is_self_published_album(chat_id, messages):
    for message in messages:
        if await is_self_published(
            chat_id,
            getattr(message, "id", "")
        ):
            return True

    return False


# ============================================================
# ENDPOINTS
# ============================================================

AUTOMATIONS_ENDPOINT = "/api/public/worker/automations"
LOGS_ENDPOINT = "/api/public/worker/logs"
HEARTBEAT_ENDPOINT = "/api/public/worker/heartbeat"
CHATS_SYNC_ENDPOINT = "/api/public/worker/chats/sync"
MESSAGE_LINK_UPSERT_ENDPOINT = "/api/public/worker/message-links/upsert"
MESSAGE_LINK_FIND_ENDPOINT = "/api/public/worker/message-links/find"
MESSAGE_LINK_REMOVE_ENDPOINT = "/api/public/worker/message-links/remove"


# ============================================================
# LOVABLE
# ============================================================

HTTP_CLIENT = None


async def get_http_client():
    global HTTP_CLIENT

    if (
        HTTP_CLIENT is None
        or HTTP_CLIENT.is_closed
    ):
        HTTP_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=15,
                read=60,
                write=60,
                pool=15
            ),
            limits=httpx.Limits(
                max_connections=20,
                max_keepalive_connections=10
            )
        )

    return HTTP_CLIENT


async def close_http_client():
    global HTTP_CLIENT

    if (
        HTTP_CLIENT is not None
        and not HTTP_CLIENT.is_closed
    ):
        await HTTP_CLIENT.aclose()


async def lovable_request(
    path,
    method="GET",
    data=None
):

    headers = {
        "x-worker-secret": WORKER_SECRET,
        "Content-Type": "application/json"
    }

    url = f"{WORKER_API_URL}{path}"
    http = await get_http_client()

    try:
        if method == "POST":
            response = await http.post(url, json=data, headers=headers)
        elif method == "PUT":
            response = await http.put(url, json=data, headers=headers)
        elif method == "DELETE":
            response = await http.request("DELETE", url, json=data, headers=headers)
        else:
            response = await http.get(url, headers=headers)

        response.raise_for_status()

        if not response.content:
            return {}

        return response.json()

    except httpx.HTTPStatusError as error:
        print(f"[Lovable] HTTP {error.response.status_code}")
        print("[Lovable] URL:", url)
        try:
            print("[Lovable] Resposta:", error.response.text)
        except Exception:
            pass
        raise

    except httpx.RequestError as error:
        print("[Lovable] Erro de conexão:", str(error))
        raise


# ============================================================
# AUTOMAÇÕES
# ============================================================

async def load_automations(force_refresh=False):
    now = time.monotonic()

    if (
        not force_refresh
        and AUTOMATIONS_CACHE["expires_at"] > now
    ):
        return AUTOMATIONS_CACHE["data"]

    result = await lovable_request(AUTOMATIONS_ENDPOINT)
    automations = result.get("automations", []) or []

    AUTOMATIONS_CACHE["data"] = automations
    AUTOMATIONS_CACHE["expires_at"] = now + AUTOMATIONS_CACHE_TTL

    return automations


def debug_automations(automations):
    print("\n================ DEBUG AUTOMAÇÕES ================")
    print("[DEBUG] Automações recebidas:", len(automations))

    for index, automation in enumerate(automations, start=1):
        replacements = automation.get("replacements", []) or []
        blacklist = automation.get("blacklist", []) or []
        buttons = TelegramButtonPublisher.normalize_buttons(automation)

        print(f"\n[DEBUG] Automação #{index}")
        print("[DEBUG] ID:", automation.get("id"))
        print("[DEBUG] Nome:", automation.get("name"))
        print("[DEBUG] Source:", automation.get("source_chat_id"))
        print("[DEBUG] Destination:", automation.get("destination_chat_id"))
        print("[DEBUG] Replacements:", len(replacements))
        print("[DEBUG] Blacklist:", len(blacklist))
        print("[DEBUG] Buttons:", len(buttons))

    print("\n===================================================\n")


async def get_matching_automations(source_id):
    automations = await load_automations()
    source_id_text = str(source_id).strip()
    matches = []
    configured_sources = []

    for automation in automations:
        source = automation.get("source_chat_id")
        if source is None:
            continue

        source_text = str(source).strip()
        if not source_text:
            continue

        configured_sources.append(source_text)

        if source_text == source_id_text:
            matches.append(automation)

    if EVENT_DEBUG:
        print(
            "[Match] chat recebido:",
            source_id_text,
            "| automações encontradas:",
            len(matches)
        )

        if not matches:
            print("[Match] Nenhuma automação para este chat.")
            print("[Match] Origens configuradas:", configured_sources)

    return matches


# ============================================================
# HEARTBEAT
# ============================================================

async def send_heartbeat():
    me = await client.get_me()

    display_name = (
        f"{me.first_name or ''} "
        f"{me.last_name or ''}"
    ).strip()

    payload = {
        "worker_id": WORKER_ID,
        "telegram_user_id": str(me.id),
        "telegram_display_name": display_name,
        "telegram_username": me.username,
        "status": "online",
        "version": WORKER_VERSION
    }

    response = await lovable_request(
        HEARTBEAT_ENDPOINT,
        "POST",
        payload
    )

    print("[Heartbeat] enviado.")

    if isinstance(response, dict):
        account_id = response.get("telegram_account_id")
        if account_id:
            print("[Heartbeat] Conta Lovable:", account_id)

    return response


async def heartbeat_loop():
    """Heartbeat adaptativo.

    Em sucesso mantém o intervalo normal. Em falha de backend/rede, tenta de
    novo em 10s em vez de ficar 60s silencioso. Isso reduz falso "offline" no
    painel sem gerar tempestade de requests, pois http_resilience já aplica
    retry/backoff dentro de cada tentativa.
    """
    while True:
        delay = HEARTBEAT_INTERVAL
        try:
            await send_heartbeat()
        except Exception as error:
            delay = 10
            print(
                "[Heartbeat] erro:",
                type(error).__name__,
                str(error),
                f"| retry_em={delay}s",
            )

        await asyncio.sleep(delay)


# ============================================================
# CHATS / ENTIDADES
# ============================================================

def get_chat_type(entity):
    if isinstance(entity, Channel):
        if getattr(entity, "megagroup", False):
            return "supergroup"
        return "channel"

    if isinstance(entity, Chat):
        return "group"

    return None


async def warm_entity_cache():
    print("[Entities] Carregando entidades...")
    count = 0

    async for dialog in client.iter_dialogs():
        entity_cache_set(str(dialog.id), dialog.input_entity)
        count += 1

    print(f"[Entities] {count} entidades carregadas.")


async def resolve_destination_entity(destination_chat_id):
    destination_str = str(destination_chat_id).strip()
    cached = entity_cache_get(destination_str)

    if cached is not None:
        return cached

    try:
        entity = await client.get_input_entity(int(destination_str))
        entity_cache_set(destination_str, entity)
        return entity
    except Exception:
        pass

    async for dialog in client.iter_dialogs():
        dialog_id = str(dialog.id)
        entity_cache_set(dialog_id, dialog.input_entity)
        if dialog_id == destination_str:
            return dialog.input_entity

    raise ValueError(f"Não foi possível resolver o chat {destination_str}")


async def sync_telegram_chats():
    print("[Chats] Sincronizando...")
    me = await client.get_me()
    chats = []

    async for dialog in client.iter_dialogs():
        entity = dialog.entity
        entity_cache_set(str(dialog.id), dialog.input_entity)

        chat_type = get_chat_type(entity)
        if not chat_type:
            continue

        username = getattr(entity, "username", None)
        title = (
            dialog.name
            or getattr(entity, "title", None)
            or "Sem nome"
        )

        chats.append({
            "telegram_chat_id": str(dialog.id),
            "title": title,
            "username": username,
            "type": chat_type,
            "is_private": not bool(username)
        })

    response = await lovable_request(
        CHATS_SYNC_ENDPOINT,
        "POST",
        {
            "telegram_user_id": str(me.id),
            "chats": chats
        }
    )

    print("[Chats] Sincronizados:", response.get("synced", len(chats)))
    chats.clear()
    gc.collect()

    return response


async def chat_sync_loop():
    while True:
        try:
            await sync_telegram_chats()
        except Exception as error:
            print("[Chats] erro:", type(error).__name__, str(error))

        await asyncio.sleep(CHAT_SYNC_INTERVAL)


# ============================================================
# MESSAGE LINKS
# ============================================================

def message_link_key(source_chat_id, source_message_id, automation_id):
    return f"{source_chat_id}:{source_message_id}:{automation_id}"


async def save_message_link(
    automation_id,
    source_chat_id,
    source_message_id,
    destination_chat_id,
    destination_message_id,
    source_grouped_id=None
):
    link = {
        "automation_id": automation_id,
        "source_chat_id": str(source_chat_id),
        "source_message_id": int(source_message_id),
        "source_grouped_id": (
            str(source_grouped_id)
            if source_grouped_id
            else None
        ),
        "destination_chat_id": str(destination_chat_id),
        "destination_message_id": int(destination_message_id)
    }

    key = message_link_key(
        source_chat_id,
        source_message_id,
        automation_id
    )

    message_link_cache_set(key, [link])

    print(
        "[Link] Registrado localmente:",
        source_message_id,
        "→",
        destination_message_id
    )

    try:
        await lovable_request(
            MESSAGE_LINK_UPSERT_ENDPOINT,
            "POST",
            link
        )
        print("[Link] Persistido no Lovable.")
    except Exception as error:
        print(
            "[Link] Persistência remota falhou, cache local ativo:",
            type(error).__name__
        )


async def find_message_links(
    source_chat_id,
    source_message_id,
    automation_id=None
):
    local_links = []

    if automation_id:
        key = message_link_key(
            source_chat_id,
            source_message_id,
            automation_id
        )
        local_links = message_link_cache_get(key) or []
    else:
        suffix = f":{source_message_id}:"
        now = time.monotonic()

        for key, item in list(MESSAGE_LINK_CACHE.items()):
            if item.get("expires_at", 0) <= now:
                MESSAGE_LINK_CACHE.pop(key, None)
                continue

            if key.startswith(f"{source_chat_id}:") and suffix in key:
                local_links.extend(item.get("links", []) or [])

    if local_links:
        return local_links

    payload = {
        "source_chat_id": str(source_chat_id),
        "source_message_id": int(source_message_id)
    }

    if automation_id:
        payload["automation_id"] = automation_id

    try:
        response = await lovable_request(
            MESSAGE_LINK_FIND_ENDPOINT,
            "POST",
            payload
        )

        links = response.get("links", []) or []

        for link in links:
            key = message_link_key(
                link["source_chat_id"],
                link["source_message_id"],
                link["automation_id"]
            )
            message_link_cache_set(key, [link])

        return links

    except Exception as error:
        print("[Link] Busca remota falhou:", type(error).__name__)
        return []


async def remove_message_links(
    source_chat_id,
    source_message_id,
    automation_id=None
):
    keys_to_remove = []

    for key in MESSAGE_LINK_CACHE.keys():
        prefix = f"{source_chat_id}:{source_message_id}:"
        if key.startswith(prefix):
            if (
                automation_id is None
                or key.endswith(f":{automation_id}")
            ):
                keys_to_remove.append(key)

    for key in keys_to_remove:
        MESSAGE_LINK_CACHE.pop(key, None)

    payload = {
        "source_chat_id": str(source_chat_id),
        "source_message_id": int(source_message_id)
    }

    if automation_id:
        payload["automation_id"] = automation_id

    try:
        await lovable_request(
            MESSAGE_LINK_REMOVE_ENDPOINT,
            "POST",
            payload
        )
    except Exception:
        pass


# ============================================================
# TEXTO RICO
# ============================================================

def utf16_length(text):
    if not text:
        return 0
    return len(text.encode("utf-16-le")) // 2


def normalize_replacement_rule(rule):
    if not isinstance(rule, dict):
        return None

    find = (
        rule.get("match")
        or rule.get("find")
        or rule.get("source")
        or rule.get("from")
        or rule.get("original")
        or rule.get("old_value")
        or rule.get("oldValue")
        or ""
    )

    replacement = None
    for key in (
        "replacement",
        "replace",
        "target",
        "to",
        "new_value",
        "destination",
        "newValue"
    ):
        if key in rule:
            replacement = rule.get(key)
            break

    if replacement is None:
        replacement = ""

    find = str(find)
    replacement = str(replacement)

    if not find:
        return None

    if rule.get("enabled", True) is False:
        return None

    case_sensitive = rule.get("case_sensitive", False)

    try:
        priority = int(rule.get("priority", 0) or 0)
    except (TypeError, ValueError):
        priority = 0

    return {
        "match": find,
        "replacement": replacement,
        "case_sensitive": bool(case_sensitive),
        "priority": priority,
        "_raw": rule,
    }


def get_active_replacements(automation):
    raw_replacements = automation.get("replacements", []) or []
    normalized = []

    for index, rule in enumerate(raw_replacements, start=1):
        normalized_rule = normalize_replacement_rule(rule)
        if normalized_rule is None:
            continue
        normalized.append(normalized_rule)

    normalized = sorted(
        normalized,
        key=lambda x: x.get("priority", 0)
    )

    return normalized


def replace_value(value, replacements):
    if not value:
        return value

    result = value

    for rule in replacements:
        find = rule.get("match", "")
        replacement = rule.get("replacement", "")

        if not find:
            continue

        if rule.get("case_sensitive", False):
            result = result.replace(find, replacement)
        else:
            result = re.sub(
                re.escape(find),
                lambda _: replacement,
                result,
                flags=re.IGNORECASE,
            )

    return result


def find_replacement_occurrences(text, replacements):
    occurrences = []
    working_text = text

    for rule in replacements:
        find = rule.get("match", "")
        replacement = rule.get("replacement", "")

        if not find:
            continue

        flags = 0 if rule.get("case_sensitive", False) else re.IGNORECASE
        pattern = re.compile(re.escape(find), flags)
        replacement_length = utf16_length(replacement)
        pieces = []
        cursor = 0
        offset = 0

        # Process each match once so a rule cannot match its own replacement.
        for match in pattern.finditer(working_text):
            unchanged = working_text[cursor:match.start()]
            pieces.append(unchanged)
            offset += utf16_length(unchanged)
            occurrences.append({
                "start": offset,
                "old_length": utf16_length(match.group()),
                "new_length": replacement_length,
            })
            pieces.append(replacement)
            offset += replacement_length
            cursor = match.end()

        if pieces:
            pieces.append(working_text[cursor:])
            working_text = "".join(pieces)

    return working_text, occurrences


def adjust_entities_for_replacements(entities, occurrences, max_text_len=0):
    if not entities:
        return []

    result = copy.deepcopy(entities)

    for occurrence in occurrences:
        replace_start = occurrence["start"]
        old_length = occurrence["old_length"]
        new_length = occurrence["new_length"]
        replace_end = replace_start + old_length
        delta = new_length - old_length

        for entity in result:
            entity_start = entity.offset
            entity_end = entity.offset + entity.length

            if replace_end <= entity_start:
                entity.offset += delta
            elif replace_start < entity_end and replace_end > entity_start:
                entity.length = max(0, entity.length + delta)

    valid_entities = []
    for entity in result:
        if getattr(entity, "length", 0) <= 0:
            continue
        if max_text_len > 0:
            if entity.offset >= max_text_len:
                continue
            if entity.offset + entity.length > max_text_len:
                entity.length = max_text_len - entity.offset
        valid_entities.append(entity)

    return valid_entities


def process_hidden_urls(entities, replacements):
    result = copy.deepcopy(entities or [])

    for entity in result:
        if isinstance(entity, MessageEntityTextUrl):
            entity.url = replace_value(entity.url or "", replacements)

    return result


def check_blacklist(text, entities, automation):
    blacklist = automation.get("blacklist", []) or []
    if not blacklist:
        return False
    hidden_urls = []

    for entity in (entities or []):
        if isinstance(entity, MessageEntityTextUrl):
            if entity.url:
                hidden_urls.append(entity.url)

    visible_text = text or ""
    content = visible_text + "\n" + "\n".join(hidden_urls)
    normalized_content = unicodedata.normalize("NFKC", content).casefold()
    exact_candidates = {
        unicodedata.normalize("NFKC", value).casefold().strip()
        for value in (visible_text, content, *hidden_urls)
    }

    for rule in blacklist:
        if not rule.get("enabled", True):
            continue

        term = rule.get("term", "")
        if not term:
            continue

        match_type = rule.get("match_type", "contains")
        detected = False

        if match_type == "contains":
            detected = unicodedata.normalize("NFKC", term).casefold() in normalized_content
        elif match_type == "exact":
            detected = unicodedata.normalize("NFKC", term).casefold().strip() in exact_candidates
        elif match_type == "regex":
            try:
                detected = bool(re.search(term, content, flags=re.IGNORECASE))
            except re.error:
                continue

        if detected and rule.get("action", "block") == "block":
            return True

    return False


def process_rich_text(text, entities, automation):
    text = text or ""
    entities = copy.deepcopy(entities or [])

    if check_blacklist(text, entities, automation):
        return None, []

    replacements = get_active_replacements(automation)

    entities = process_hidden_urls(entities, replacements)

    processed_text, occurrences = find_replacement_occurrences(
        text,
        replacements
    )

    final_len = utf16_length(processed_text)
    processed_entities = adjust_entities_for_replacements(
        entities,
        occurrences,
        max_text_len=final_len
    )

    return processed_text, processed_entities


# ============================================================
# LOGS
# ============================================================

async def send_log(
    automation_id,
    source_message_id,
    status,
    original_text="",
    processed_text="",
    destination_message_id=None,
    blocked_reason=None,
    error_message=None
):
    payload = {
        "automation_id": automation_id,
        "source_message_id": (
            str(source_message_id)
            if source_message_id is not None
            else None
        ),
        "destination_message_id": (
            str(destination_message_id)
            if destination_message_id is not None
            else None
        ),
        "original_text": original_text,
        "processed_text": processed_text,
        "status": status,
        "blocked_reason": blocked_reason,
        "error_message": error_message
    }

    try:
        await lovable_request(LOGS_ENDPOINT, "POST", payload)
    except Exception as error:
        print("[Logs] Falha:", str(error))


# ============================================================
# PUBLICAR COM BOTÃO
# ============================================================

async def try_publish_with_inline_buttons(
    message,
    destination,
    processed_text,
    processed_entities,
    preserve_media,
    preserve_caption,
    preserve_formatting,
    automation,
):
    if not automation_has_inline_buttons(automation):
        return None

    if not button_publisher.available:
        print(
            "[Buttons] Automação possui botões, mas o bot publicador "
            "não está disponível. Seguindo com publicação normal sem botão."
        )
        return None

    entities = (
        processed_entities
        if preserve_formatting
        else []
    )

    if message.media and preserve_media:
        temp_file_path = None
        try:
            temp_file_path = await client.download_media(message)

            if temp_file_path:
                return await button_publisher.send_file(
                    destination_chat_id=destination,
                    file_path=temp_file_path,
                    caption=(processed_text if preserve_caption else ""),
                    entities=(
                        entities
                        if preserve_caption
                        else []
                    ),
                    automation=automation,
                )

            if processed_text:
                return await button_publisher.send_text(
                    destination_chat_id=destination,
                    text=processed_text,
                    entities=entities,
                    automation=automation,
                )

            return None

        except Exception as error:
            print(
                "[Buttons] Falha ao publicar mídia com botão; "
                "fallback para fluxo atual:",
                type(error).__name__,
                str(error)
            )
            return None
        finally:
            if temp_file_path and os.path.exists(temp_file_path):
                try:
                    os.remove(temp_file_path)
                except OSError:
                    pass

    if not processed_text:
        return None

    try:
        return await button_publisher.send_text(
            destination_chat_id=destination,
            text=processed_text,
            entities=entities,
            automation=automation,
        )
    except Exception as error:
        print(
            "[Buttons] Falha ao publicar texto com botão; "
            "fallback para fluxo atual:",
            type(error).__name__,
            str(error)
        )
        return None


# ============================================================
# PUBLICAR MENSAGEM NORMAL
# ============================================================

async def publish_single_message(
    message,
    source_id,
    automation
):
    if await recurring_publication_guard.is_recurring(source_id, message.id):
        return

    automation_id = automation["id"]

    processing_key = (
        f"single:"
        f"{source_id}:"
        f"{message.id}:"
        f"{automation_id}"
    )

    claimed = await claim_processing_key(processing_key)
    if not claimed:
        return

    fingerprint = build_message_fingerprint(
        source_id=source_id,
        automation_id=automation_id,
        message=message
    )

    fingerprint_claimed = await claim_fingerprint(fingerprint)
    if not fingerprint_claimed:
        await release_processing_key(processing_key)
        return

    started_at = time.monotonic()

    try:
        existing_links = await find_message_links(
            source_chat_id=source_id,
            source_message_id=message.id,
            automation_id=automation_id
        )

        if existing_links:
            return

        original_text = message.message or ""

        (
            processed_text,
            processed_entities
        ) = process_rich_text(
            original_text,
            message.entities or [],
            automation
        )

        if processed_text is None:
            await send_log(
                automation_id=automation_id,
                source_message_id=message.id,
                status="blocked",
                original_text=original_text,
                blocked_reason="blacklist"
            )
            return

        destination = automation.get("destination_chat_id")
        if not destination or str(destination).strip() == str(source_id).strip():
            return

        preserve_media = automation.get("preserve_media", True)
        preserve_caption = automation.get("preserve_caption", True)
        preserve_formatting = (
            automation.get("preserve_formatting", True)
            or automation.get("translation_language") in LANGUAGES
        )

        has_caption = bool(message.media) and not isinstance(message.media, MessageMediaWebPage)
        includes_text = not has_caption or not preserve_media or preserve_caption
        translated_text, translated_entities, automation = await translate_publication(
            client,
            processed_text if includes_text else "",
            processed_entities if includes_text else [],
            automation,
            limit=1024 if has_caption and preserve_media else 4096,
        )
        if includes_text:
            processed_text, processed_entities = translated_text, translated_entities

        sent = await try_publish_with_inline_buttons(
            message=message,
            destination=destination,
            processed_text=processed_text,
            processed_entities=processed_entities,
            preserve_media=preserve_media,
            preserve_caption=preserve_caption,
            preserve_formatting=preserve_formatting,
            automation=automation,
        )
        published_by_bot = sent is not None

        if sent is None:
            destination_entity = await resolve_destination_entity(destination)

            if message.media and preserve_media:
                async with MEDIA_SEND_SEMAPHORE:
                    try:
                        sent = await client.send_file(
                            destination_entity,
                            message.media,
                            caption=(processed_text if preserve_caption else ""),
                            formatting_entities=(
                                processed_entities
                                if preserve_caption and preserve_formatting
                                else []
                            )
                        )
                    except ChatForwardsRestrictedError:
                        print(
                            "[Protected Media] Conteúdo restrito na origem. "
                            "Baixando mídia temporariamente para bypass..."
                        )
                        temp_file_path = None
                        try:
                            temp_file_path = await client.download_media(message)

                            sent = await client.send_file(
                                destination_entity,
                                temp_file_path,
                                caption=(processed_text if preserve_caption else ""),
                                formatting_entities=(
                                    processed_entities
                                    if preserve_caption and preserve_formatting
                                    else []
                                )
                            )
                            print("[Protected Media] Envio com bypass concluído!")
                        except Exception as download_err:
                            print(
                                "[Protected Media Error] Falha no bypass de download:",
                                str(download_err)
                            )
                            sent = await client.send_message(
                                destination_entity,
                                processed_text or "🔒 Conteúdo protegido indisponível.",
                                formatting_entities=(
                                    processed_entities if preserve_formatting else []
                                )
                            )
                        finally:
                            if temp_file_path and os.path.exists(temp_file_path):
                                os.remove(temp_file_path)

            else:
                if not processed_text:
                    return

                sent = await client.send_message(
                    destination_entity,
                    processed_text,
                    formatting_entities=(
                        processed_entities if preserve_formatting else []
                    )
                )

        if sent:
            elapsed = time.monotonic() - started_at
            print(f"[Publish] Publicada: {message.id} → {sent.id} ({elapsed:.2f}s)")

            await remember_self_published(destination, sent.id)

            await save_message_link(
                automation_id=automation_id,
                source_chat_id=source_id,
                source_message_id=message.id,
                destination_chat_id=destination,
                destination_message_id=sent.id
            )
            if published_by_bot:
                publication_reactions.enqueue(destination, sent.id, automation)

            await send_log(
                automation_id=automation_id,
                source_message_id=message.id,
                destination_message_id=sent.id,
                status="published",
                original_text=original_text,
                processed_text=processed_text
            )

    finally:
        await release_processing_key(processing_key)


# ============================================================
# ÁLBUM
# ============================================================

@client.on(events.Album())
async def album_handler(event):
    source_id = event.chat_id

    if getattr(event, "out", False):
        if await is_self_published_album(source_id, event.messages):
            return

    for message in event.messages:
        if await recurring_publication_guard.is_recurring(source_id, message.id):
            return

    matches = await get_matching_automations(source_id)
    if not matches:
        return

    media_messages = [msg for msg in event.messages if msg.media]
    if not media_messages:
        return

    caption_index = 0
    caption_message = media_messages[0]

    for index, message in enumerate(media_messages):
        if message.message and message.message.strip():
            caption_index = index
            caption_message = message
            break

    original_caption = caption_message.message or ""
    original_entities = caption_message.entities or []

    for automation in matches:
        automation_id = automation["id"]

        publish_via_bot = automation_has_inline_buttons(automation)

        processing_key = (
            f"album:"
            f"{source_id}:"
            f"{event.grouped_id}:"
            f"{automation_id}"
        )

        claimed = await claim_processing_key(processing_key)
        if not claimed:
            continue

        fingerprint = build_album_fingerprint(
            source_id=source_id,
            automation_id=automation_id,
            grouped_id=event.grouped_id,
            messages=media_messages
        )

        fingerprint_claimed = await claim_fingerprint(fingerprint)
        if not fingerprint_claimed:
            await release_processing_key(processing_key)
            continue

        started_at = time.monotonic()

        try:
            existing_links = await find_message_links(
                source_chat_id=source_id,
                source_message_id=caption_message.id,
                automation_id=automation_id
            )

            if existing_links:
                continue

            (
                processed_caption,
                processed_entities
            ) = process_rich_text(
                original_caption,
                original_entities,
                automation
            )

            if processed_caption is None:
                await send_log(
                    automation_id=automation_id,
                    source_message_id=caption_message.id,
                    status="blocked",
                    original_text=original_caption,
                    blocked_reason="blacklist"
                )
                continue

            destination = automation.get("destination_chat_id")
            if not destination or str(destination).strip() == str(source_id).strip():
                continue

            if not publish_via_bot:
                destination_entity = await resolve_destination_entity(destination)

            preserve_media = automation.get("preserve_media", True)
            preserve_caption = automation.get("preserve_caption", True)
            preserve_formatting = (
                automation.get("preserve_formatting", True)
                or automation.get("translation_language") in LANGUAGES
            )

            if not preserve_media or preserve_caption:
                processed_caption, processed_entities, _ = await translate_publication(
                    client, processed_caption, processed_entities, automation,
                    limit=1024 if preserve_media else 4096, include_buttons=False,
                )

            if not preserve_media:
                if not processed_caption:
                    continue

                entities = processed_entities if preserve_formatting else []
                if publish_via_bot:
                    _, _, send_automation = await translate_publication(client, "", [], automation)
                    sent = await button_publisher.send_text(
                        destination, processed_caption, entities, send_automation,
                    )
                else:
                    sent = await client.send_message(
                        destination_entity, processed_caption, formatting_entities=entities,
                    )

                await remember_self_published(destination, sent.id)
                await save_message_link(
                    automation_id=automation_id,
                    source_chat_id=source_id,
                    source_message_id=caption_message.id,
                    source_grouped_id=event.grouped_id,
                    destination_chat_id=destination,
                    destination_message_id=sent.id
                )
                if publish_via_bot:
                    publication_reactions.enqueue(destination, sent.id, automation)
                continue

            captions = ["" for _ in media_messages]
            album_entities = [[] for _ in media_messages]

            if preserve_caption:
                captions[caption_index] = processed_caption
                if preserve_formatting:
                    album_entities[caption_index] = processed_entities

            async with MEDIA_SEND_SEMAPHORE:
                sent_messages = None
                if publish_via_bot:
                    sent_messages = await publish_bot_album(
                        sys.modules[__name__], destination, media_messages,
                        captions, album_entities, automation,
                    )
                else:
                    try:
                        medias = [m.media for m in media_messages]
                        sent_messages = await client.send_file(
                            destination_entity,
                            medias,
                            caption=captions,
                            formatting_entities=album_entities
                        )
                    except ChatForwardsRestrictedError:
                        print(
                            "[Protected Album] Álbum restrito detectado. "
                            "Baixando mídias para bypass..."
                        )
                        temp_files = []
                        try:
                            for msg in media_messages:
                                path = await client.download_media(msg)
                                temp_files.append(path)

                            sent_messages = await client.send_file(
                                destination_entity,
                                temp_files,
                                caption=captions,
                                formatting_entities=album_entities
                            )
                            print("[Protected Album] Bypass de álbum enviado com sucesso!")
                        except Exception as album_err:
                            print("[Protected Album Error] Falha no bypass do álbum:", str(album_err))
                            sent_msg = await client.send_message(
                                destination_entity,
                                processed_caption or "🔒 Conteúdo de álbum protegido indisponível.",
                                formatting_entities=(processed_entities if preserve_formatting else [])
                            )
                            sent_messages = [sent_msg]
                        finally:
                            for file_path in temp_files:
                                if file_path and os.path.exists(file_path):
                                    os.remove(file_path)

                if not isinstance(sent_messages, list):
                    sent_messages = [sent_messages]

                confirmed_media = (
                    len(sent_messages) == len(media_messages)
                    and all(getattr(msg, "id", None) and getattr(msg, "media", None)
                            for msg in sent_messages)
                )
                if publish_via_bot and confirmed_media and captions[caption_index].strip():
                    confirmed_media = (
                        (sent_messages[caption_index].message or "").strip()
                        == captions[caption_index].strip()
                    )
                if publish_via_bot:
                    immediate_commit = globals().get("commit_publication_local")
                    for source_message, sent_message in zip(media_messages, sent_messages):
                        if callable(immediate_commit) and getattr(sent_message, "id", None):
                            immediate_commit(
                                automation_id=automation_id,
                                source_chat_id=source_id,
                                source_message_id=source_message.id,
                                source_grouped_id=event.grouped_id,
                                destination_chat_id=destination,
                                destination_message_id=sent_message.id,
                            )

                elapsed = time.monotonic() - started_at
                print(f"[Album] Publicado: {len(sent_messages)} itens ({elapsed:.2f}s)")

                for source_message, destination_message in zip(media_messages, sent_messages):
                    if not getattr(destination_message, "id", None):
                        continue
                    await remember_self_published(destination, destination_message.id)
                    await save_message_link(
                        automation_id=automation_id,
                        source_chat_id=source_id,
                        source_message_id=source_message.id,
                        source_grouped_id=event.grouped_id,
                        destination_chat_id=destination,
                        destination_message_id=destination_message.id
                    )

                if publish_via_bot and confirmed_media:
                    try:
                        await publish_album_buttons(
                            sys.modules[__name__], destination, sent_messages[caption_index], automation,
                        )
                    except Exception as error:
                        print(f"[Album] Falha ao anexar botões ao álbum: {type(error).__name__}")

                if publish_via_bot and confirmed_media:
                    publication_reactions.enqueue(destination, sent_messages[0].id, automation)

                await send_log(
                    automation_id=automation_id,
                    source_message_id=caption_message.id,
                    destination_message_id=(
                        getattr(sent_messages[0], "id", None) if sent_messages else None
                    ),
                    status="published" if confirmed_media else "error",
                    error_message=None if confirmed_media else "album_media_not_confirmed",
                    original_text=original_caption,
                    processed_text=processed_caption
                )

        except Exception as error:
            print(f"[Album] Publicação falhou: {type(error).__name__}")
            await send_log(
                automation_id=automation_id,
                source_message_id=caption_message.id,
                status="error",
                error_message=f"album_publication_failed: {type(error).__name__}",
            )
        finally:
            await release_processing_key(processing_key)


# ============================================================
# NOVA MENSAGEM
# ============================================================

@client.on(events.NewMessage())
async def new_message_handler(event):
    message = event.message
    source_id = event.chat_id

    if source_id is None:
        return

    if getattr(event, "out", False):
        if await is_self_published(source_id, message.id):
            return

    if getattr(message, "grouped_id", None):
        return

    matches = await get_matching_automations(source_id)
    if not matches:
        return

    for automation in matches:
        try:
            await publish_single_message(message, source_id, automation)
        except Exception as error:
            print("[NewMessage] ERRO:", type(error).__name__, str(error))


# ============================================================
# EDITAR MENSAGEM
# ============================================================

@client.on(events.MessageEdited())
async def edited_message_handler(event):
    source_id = event.chat_id
    message = event.message

    if source_id is None:
        return

    matches = await get_matching_automations(source_id)
    if not matches:
        return

    for automation in matches:
        links = await find_message_links(
            source_chat_id=source_id,
            source_message_id=message.id,
            automation_id=automation["id"]
        )

        if not links:
            continue

        processed_text, processed_entities = process_rich_text(
            message.message or "",
            message.entities or [],
            automation
        )

        if processed_text is None:
            for link in links:
                deleted = False

                if automation_has_inline_buttons(automation) and button_publisher.available:
                    try:
                        await button_publisher.delete_messages(
                            link["destination_chat_id"],
                            [int(link["destination_message_id"])],
                        )
                        deleted = True
                    except Exception as error:
                        print(
                            "[Edit] Bot não conseguiu apagar mensagem bloqueada:",
                            str(error)
                        )

                if not deleted:
                    try:
                        destination_entity = await resolve_destination_entity(
                            link["destination_chat_id"]
                        )
                        await client.delete_messages(
                            destination_entity,
                            [int(link["destination_message_id"])],
                            revoke=True
                        )
                    except Exception as error:
                        print("[Edit] Erro apagando mensagem bloqueada:", str(error))
            continue

        preserve_caption = automation.get("preserve_caption", True)
        preserve_formatting = (
            automation.get("preserve_formatting", True)
            or automation.get("translation_language") in LANGUAGES
        )

        if message.media and not preserve_caption:
            continue

        processed_text, processed_entities, automation = await translate_publication(
            client, processed_text, processed_entities, automation,
            limit=1024 if (
                message.media and not isinstance(message.media, MessageMediaWebPage)
                and automation.get("preserve_media", True)
            ) else 4096,
        )

        for link in links:
            destination_message_id = int(link["destination_message_id"])
            edited = False

            if automation_has_inline_buttons(automation) and button_publisher.available:
                try:
                    await button_publisher.edit_message(
                        destination_chat_id=link["destination_chat_id"],
                        destination_message_id=destination_message_id,
                        text=processed_text,
                        entities=(
                            processed_entities if preserve_formatting else []
                        ),
                        automation=automation,
                    )
                    edited = True
                except Exception as error:
                    print(
                        "[Edit] Falha ao editar pelo bot; tentando sessão principal:",
                        type(error).__name__,
                        str(error)
                    )

            if not edited:
                try:
                    destination_entity = await resolve_destination_entity(
                        link["destination_chat_id"]
                    )

                    await client.edit_message(
                        destination_entity,
                        destination_message_id,
                        processed_text,
                        formatting_entities=(
                            processed_entities if preserve_formatting else []
                        )
                    )
                    edited = True
                except Exception as error:
                    print("[Edit] ERRO:", type(error).__name__, str(error))

            if edited:
                await send_log(
                    automation_id=automation["id"],
                    source_message_id=message.id,
                    destination_message_id=destination_message_id,
                    status="edited",
                    original_text=message.message or "",
                    processed_text=processed_text
                )


# ============================================================
# EXCLUIR MENSAGEM
# ============================================================

@client.on(events.MessageDeleted())
async def deleted_message_handler(event):
    source_id = event.chat_id
    if source_id is None:
        return

    automations = await load_automations()
    automations_by_id = {
        str(automation.get("id")): automation
        for automation in automations
        if automation.get("id") is not None
    }

    for source_message_id in event.deleted_ids:
        links = await find_message_links(
            source_chat_id=source_id,
            source_message_id=source_message_id
        )

        if not links:
            continue

        for link in links:
            destination_chat_id = str(link["destination_chat_id"])
            destination_message_id = int(link["destination_message_id"])
            automation = automations_by_id.get(str(link.get("automation_id")))
            deleted = False

            if (
                automation
                and automation_has_inline_buttons(automation)
                and button_publisher.available
            ):
                try:
                    await button_publisher.delete_messages(
                        destination_chat_id,
                        [destination_message_id],
                    )
                    deleted = True
                except Exception as error:
                    print(
                        "[Delete] Bot não conseguiu apagar; tentando sessão principal:",
                        type(error).__name__,
                        str(error)
                    )

            if not deleted:
                try:
                    destination_entity = await resolve_destination_entity(
                        destination_chat_id
                    )
                    await client.delete_messages(
                        destination_entity,
                        [destination_message_id],
                        revoke=True
                    )
                except Exception as error:
                    print("[Delete] ERRO:", type(error).__name__, str(error))

            await send_log(
                automation_id=link["automation_id"],
                source_message_id=source_message_id,
                destination_message_id=link["destination_message_id"],
                status="deleted"
            )

        await remove_message_links(
            source_chat_id=source_id,
            source_message_id=source_message_id
        )


# ============================================================
# RECUPERAÇÃO DE MENSAGENS PERDIDAS DA FONTE
# ============================================================

def load_source_recovery_state():
    try:
        with open(
            SOURCE_RECOVERY_STATE_FILE,
            "r",
            encoding="utf-8"
        ) as state_file:
            raw_state = json.load(state_file)

        if not isinstance(raw_state, dict):
            return {}

        state = {}
        for source_id, message_id in raw_state.items():
            try:
                state[str(source_id).strip()] = int(message_id)
            except (TypeError, ValueError):
                continue
        return state

    except Exception:
        return {}


def save_source_recovery_state(state):
    state_directory = os.path.dirname(
        os.path.abspath(SOURCE_RECOVERY_STATE_FILE)
    )
    os.makedirs(state_directory, exist_ok=True)
    temporary_path = SOURCE_RECOVERY_STATE_FILE + ".tmp"

    with open(temporary_path, "w", encoding="utf-8") as state_file:
        json.dump(state, state_file, ensure_ascii=False, indent=2, sort_keys=True)
        state_file.flush()
        os.fsync(state_file.fileno())

    os.replace(temporary_path, SOURCE_RECOVERY_STATE_FILE)


def active_source_ids(automations):
    sources = []
    seen = set()

    for automation in automations:
        source = automation.get("source_chat_id")
        if source is None:
            continue

        source_text = str(source).strip()
        if not source_text or source_text in seen:
            continue

        seen.add(source_text)
        sources.append(source_text)

    return sources


def source_id_value(source_text):
    if source_text.lstrip("-").isdigit():
        return int(source_text)
    return source_text


async def recover_source_messages(source_text, last_message_id):
    source_id = source_id_value(source_text)
    source_entity = await resolve_destination_entity(source_id)

    recovered_messages = []

    async for message in client.iter_messages(
        source_entity,
        min_id=int(last_message_id),
        limit=SOURCE_RECOVERY_MAX_MESSAGES
    ):
        recovered_messages.append(message)

    if not recovered_messages:
        return int(last_message_id)

    recovered_messages.sort(key=lambda item: int(item.id))

    processed_albums = set()
    newest_message_id = int(last_message_id)

    for message in recovered_messages:
        newest_message_id = max(newest_message_id, int(message.id))
        grouped_id = getattr(message, "grouped_id", None)

        if grouped_id:
            if grouped_id in processed_albums:
                continue

            album_messages = [
                album_message
                for album_message in recovered_messages
                if getattr(album_message, "grouped_id", None) == grouped_id
            ]

            processed_albums.add(grouped_id)

            await album_handler(
                SimpleNamespace(
                    chat_id=source_id,
                    grouped_id=grouped_id,
                    messages=album_messages,
                    out=any(bool(getattr(item, "out", False)) for item in album_messages)
                )
            )
            continue

        await new_message_handler(
            SimpleNamespace(
                chat_id=source_id,
                message=message,
                out=bool(getattr(message, "out", False))
            )
        )

    return newest_message_id


async def source_recovery_loop():
    state = load_source_recovery_state()

    while True:
        try:
            automations = await load_automations()
            sources = active_source_ids(automations)

            for source_text in sources:
                source_id = source_id_value(source_text)
                source_entity = await resolve_destination_entity(source_id)

                if source_text not in state:
                    latest_messages = await client.get_messages(
                        source_entity,
                        limit=1
                    )
                    latest_id = (
                        int(latest_messages[0].id)
                        if latest_messages
                        else 0
                    )
                    state[source_text] = latest_id
                    save_source_recovery_state(state)
                    continue

                newest_id = await recover_source_messages(
                    source_text,
                    state[source_text]
                )

                if newest_id > state[source_text]:
                    state[source_text] = newest_id
                    save_source_recovery_state(state)

        except Exception as error:
            print("[Recovery] ERRO:", type(error).__name__, str(error))

        await asyncio.sleep(max(5, SOURCE_RECOVERY_INTERVAL))


# ============================================================
# MAIN
# ============================================================

async def main():
    print("=================================")
    print(" TELEGRAM WORKER")
    print(f" VERSION {WORKER_VERSION}")
    print("=================================")

    acquire_process_lock()
    await client.start()

    me = await client.get_me()
    print("[Telegram] Conectado! User ID:", me.id)

    await warm_entity_cache()
    await button_publisher.start()

    try:
        automations = await load_automations(force_refresh=True)
        print("[Lovable] Automações ativas:", len(automations))
        debug_automations(automations)
    except Exception as error:
        print("[Lovable] ERRO:", type(error).__name__, str(error))

    try:
        await send_heartbeat()
    except Exception:
        pass

    try:
        await sync_telegram_chats()
    except Exception:
        pass

    asyncio.create_task(heartbeat_loop())
    asyncio.create_task(chat_sync_loop())
    asyncio.create_task(cache_maintenance_loop())
    asyncio.create_task(source_recovery_loop())

    print("[Worker] ONLINE com Bypass, Entidades e Botões Inline")
    print("=================================")

    try:
        await client.run_until_disconnected()
    finally:
        await button_publisher.close()
        await close_http_client()


if __name__ == "__main__":
    asyncio.run(main())
