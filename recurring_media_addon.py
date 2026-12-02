"""Suporte de imagem/video/audio para mensagens recorrentes (bot e sessao).

Estende o scheduler existente sem criar outro relogio:
- media_url opcional (HTTPS);
- media_type: image|video|audio|voice;
- audio/voice pode ser enviado como voice note nativa do Telegram;
- baixa arquivo temporario com limite de tamanho;
- transport=bot usa TelegramButtonPublisher.send_file;
- transport=session usa a sessao Telethon dona da tarefa;
- texto vira caption quando existe midia;
- arquivo temporario e sempre removido.

IMPORTANTE: este addon e uma camada da cadeia do scheduler. Os hooks anteriores
sao capturados em register(), nao no import do modulo. Assim, quando
transport=session e registrado antes de media, a validacao de sessao nao e
perdida pela camada de midia.
"""

import ipaddress
import os
import subprocess
import tempfile
from urllib.parse import urlparse

import httpx
from telethon.errors import FloodWaitError

from publication_translation import translate_publication
import recurring_messages_addon as recurring
import recurring_session_transport_addon as session_transport


_registered = False
_original_is_valid = None
_original_process_one = None
_original_config_signature = None

DEFAULT_MAX_MEDIA_MB = 80
ALLOWED_MEDIA_TYPES = {"image", "video", "audio", "voice"}


def _media_url(item):
    return str(
        item.get("media_url")
        or item.get("attachment_url")
        or item.get("file_url")
        or ""
    ).strip()


def _media_type(item):
    value = str(item.get("media_type") or item.get("attachment_type") or "").strip().lower()
    aliases = {
        "photo": "image",
        "image": "image",
        "img": "image",
        "video": "video",
        "mp4": "video",
        "audio": "audio",
        "mp3": "audio",
        "m4a": "audio",
        "ogg": "voice",
        "opus": "voice",
        "voice": "voice",
        "voice_note": "voice",
        "voice-message": "voice",
        "voice_message": "voice",
    }
    return aliases.get(value, value)


def _send_as_voice_note(item):
    media_type = _media_type(item)
    if "send_as_voice_note" in item:
        return recurring._truthy(item.get("send_as_voice_note"), False)
    return media_type in {"audio", "voice"}


def _has_text(item):
    return bool(str(item.get("message_text") or item.get("text") or "").strip())


def _has_media(item):
    return bool(_media_url(item))


def _safe_media_url(url):
    try:
        parsed = urlparse(str(url or "").strip())
    except Exception:
        return False

    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return False

    host = parsed.hostname.strip().lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost"):
        return False

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True

    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
    )


def _previous_is_valid(item):
    # Antes de register() (ex.: teste unitario isolado), a camada imediatamente
    # anterior correta e a de session transport, nao o validador bot-only base.
    validator = _original_is_valid or session_transport._is_valid
    return validator(item)


def _is_valid(item):
    if not isinstance(item, dict):
        return False

    clone = dict(item)
    # Validadores anteriores exigem texto. Para post somente com midia, usamos
    # sentinela apenas durante a validacao, sem alterar o payload real.
    if not _has_text(item) and _has_media(item):
        clone["message_text"] = "__media_only__"

    if not _previous_is_valid(clone):
        return False

    if not (_has_text(item) or _has_media(item)):
        return False

    if _has_media(item):
        if not _safe_media_url(_media_url(item)):
            return False
        if _media_type(item) not in ALLOWED_MEDIA_TYPES:
            return False

    return True


def _config_signature(item):
    previous = _original_config_signature or session_transport._config_signature
    base = previous(item)
    media_bits = "|".join([
        _media_url(item),
        _media_type(item),
        str(item.get("media_filename") or ""),
        "voice=1" if _send_as_voice_note(item) else "voice=0",
    ])
    return f"{base}:media:{media_bits}"


def _max_media_bytes():
    try:
        mb = int(os.getenv("TELEGRAM_RECURRING_MAX_MEDIA_MB", str(DEFAULT_MAX_MEDIA_MB)))
    except (TypeError, ValueError):
        mb = DEFAULT_MAX_MEDIA_MB
    mb = max(1, min(mb, 200))
    return mb * 1024 * 1024


def _suffix_for(item, response):
    filename = str(item.get("media_filename") or "").strip()
    if filename:
        _, ext = os.path.splitext(filename)
        if ext and len(ext) <= 10:
            return ext

    path = urlparse(_media_url(item)).path
    _, ext = os.path.splitext(path)
    if ext and len(ext) <= 10:
        return ext

    content_type = str(response.headers.get("content-type") or "").lower()
    if "jpeg" in content_type:
        return ".jpg"
    if "png" in content_type:
        return ".png"
    if "webp" in content_type:
        return ".webp"
    if "mp4" in content_type:
        return ".mp4"
    if "quicktime" in content_type:
        return ".mov"
    if "ogg" in content_type or "opus" in content_type:
        return ".ogg"
    if "mpeg" in content_type or "mp3" in content_type:
        return ".mp3"
    if "mp4a" in content_type or "m4a" in content_type:
        return ".m4a"
    return ".bin"


async def _download_media(item):
    url = _media_url(item)
    if not _safe_media_url(url):
        raise ValueError("media_url invalida: somente HTTPS publico e permitido")

    limit = _max_media_bytes()
    timeout = httpx.Timeout(connect=15, read=120, write=30, pool=15)

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as http:
        async with http.stream("GET", url) as response:
            response.raise_for_status()

            declared = response.headers.get("content-length")
            if declared:
                try:
                    if int(declared) > limit:
                        raise ValueError(
                            f"midia excede limite de {limit // (1024 * 1024)} MB"
                        )
                except ValueError as error:
                    if "excede limite" in str(error):
                        raise

            suffix = _suffix_for(item, response)
            fd, path = tempfile.mkstemp(prefix="recurring_media_", suffix=suffix)
            total = 0
            try:
                with os.fdopen(fd, "wb") as handle:
                    async for chunk in response.aiter_bytes(1024 * 256):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > limit:
                            raise ValueError(
                                f"midia excede limite de {limit // (1024 * 1024)} MB"
                            )
                        handle.write(chunk)
                    handle.flush()
                    os.fsync(handle.fileno())

                if total <= 0:
                    raise ValueError("download de midia retornou arquivo vazio")
                return path, total
            except Exception:
                try:
                    os.remove(path)
                except OSError:
                    pass
                raise


def _generate_video_thumbnail(video_path):
    """Gera uma thumb JPEG local para videos enviados a partir do Storage.

    Telegram exige thumbnail pequena; usamos ffmpeg empacotado por imageio-ffmpeg
    para evitar depender do binario do sistema.
    """
    try:
        import imageio_ffmpeg
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as error:
        print(f"[Recurring Media] thumbnail indisponivel: ffmpeg helper: {error}")
        return None

    fd, thumb_path = tempfile.mkstemp(prefix="recurring_thumb_", suffix=".jpg")
    os.close(fd)

    filters = "scale=320:320:force_original_aspect_ratio=decrease"
    command = [
        ffmpeg,
        "-y",
        "-ss", "0.2",
        "-i", video_path,
        "-frames:v", "1",
        "-vf", filters,
        "-q:v", "5",
        "-an",
        thumb_path,
    ]

    try:
        result = subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=30,
            check=False,
        )
        if result.returncode != 0 or not os.path.exists(thumb_path):
            detail = result.stderr.decode("utf-8", errors="ignore")[-500:]
            print(f"[Recurring Media] falha gerando thumbnail: {detail}")
            try:
                os.remove(thumb_path)
            except OSError:
                pass
            return None

        size = os.path.getsize(thumb_path)
        if size <= 0:
            os.remove(thumb_path)
            return None

        # Telegram aceita thumbs pequenas; se passar de ~190 KB, reduzimos.
        if size > 190 * 1024:
            retry = [
                ffmpeg,
                "-y",
                "-ss", "0.2",
                "-i", video_path,
                "-frames:v", "1",
                "-vf", "scale=240:240:force_original_aspect_ratio=decrease",
                "-q:v", "8",
                "-an",
                thumb_path,
            ]
            result = subprocess.run(
                retry,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=30,
                check=False,
            )
            if result.returncode != 0 or not os.path.exists(thumb_path):
                try:
                    os.remove(thumb_path)
                except OSError:
                    pass
                return None

        print(
            f"[Recurring Media] thumbnail gerada: {os.path.basename(thumb_path)} "
            f"bytes={os.path.getsize(thumb_path)}"
        )
        return thumb_path
    except Exception as error:
        print(f"[Recurring Media] thumbnail falhou: {type(error).__name__}: {error}")
        try:
            os.remove(thumb_path)
        except OSError:
            pass
        return None


async def _send_bot_media(worker, item, destination, text, bot_key):
    path, size = await _download_media(item)
    thumb_path = None
    try:
        send_config = dict(item)
        send_config["telegram_bot_key"] = bot_key
        send_config.setdefault("buttons", item.get("buttons") or [])
        send_config.setdefault("buttons_enabled", item.get("buttons_enabled", True))
        if _send_as_voice_note(item):
            bot = worker.button_publisher._get_bot(send_config)
            resolved = await worker.button_publisher._resolve_destination(
                bot, destination
            )
            # Telethon envia como mensagem de voz nativa (bolha com waveform),
            # nao como documento/arquivo anexado.
            try:
                import telegram_rich_text
                entities = telegram_rich_text.build_entities(item, text or "")
            except Exception:
                entities = []
            caption, entities, send_config = await translate_publication(
                worker.client, text or "", entities, send_config, limit=1024,
            )
            sent = await bot["client"].send_file(
                resolved,
                path,
                caption=caption,
                formatting_entities=entities or [],
                buttons=worker.button_publisher.build_keyboard(send_config),
                voice_note=True,
                supports_streaming=False,
            )
            worker.button_publisher._remember_destination_bot(destination, bot["key"])
        else:
            if _media_type(item) == "video":
                thumb_path = _generate_video_thumbnail(path)
                if thumb_path:
                    send_config["_generated_video_thumb"] = thumb_path
            sent = await worker.button_publisher.send_file(
                destination,
                path,
                text,
                [],
                send_config,
            )
        return sent, size
    finally:
        if thumb_path:
            try:
                os.remove(thumb_path)
            except OSError:
                pass
        try:
            os.remove(path)
        except OSError:
            pass


async def _send_session_media(worker, item, destination_id, text):
    path, size = await _download_media(item)
    try:
        destination = await session_transport._resolve_session_destination(
            worker, destination_id
        )
        sent = await worker.client.send_file(
            destination,
            path,
            caption=text or "",
            supports_streaming=_media_type(item) == "video",
            voice_note=_send_as_voice_note(item),
        )
        return sent, size
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


async def _process_media(worker, store, item, session_key):
    now = __import__("time").time()
    recurring_id = str(item.get("id") or "").strip()
    destination = str(item.get("destination_chat_id") or "").strip()
    transport = session_transport._transport(item)
    text = str(item.get("message_text") or item.get("text") or "").strip()
    interval_seconds = recurring._safe_interval(item.get("interval_minutes")) * 60
    delete_previous = recurring._truthy(item.get("delete_previous"), True)

    state = store.get_or_create(item, now)
    if state is None:
        return

    # Mesmo no caminho de midia, troca BOT -> SESSION com envio imediato deve
    # liberar o relogio persistido anterior.
    if transport == "session":
        session_transport._adopt_session_transport_now(
            store, item, state, session_key, now
        )

    pending_id = state.get("pending_delete_message_id")
    if pending_id and delete_previous:
        if transport == "session":
            deleted = await session_transport._delete_session_message(
                worker, destination, pending_id, session_key
            )
        else:
            bot_key = str(item.get("telegram_bot_key") or "").strip()
            deleted = await recurring._delete_message(
                worker,
                destination,
                pending_id,
                state.get("pending_delete_bot_key") or state.get("last_bot_key") or bot_key,
                session_key,
            )
        if deleted:
            store.clear_pending_delete(recurring_id, pending_id, __import__("time").time())
            state["pending_delete_message_id"] = None
            state["pending_delete_bot_key"] = None

    if now < float(state.get("next_run_at") or 0):
        return

    try:
        if transport == "session":
            if recurring._truthy(item.get("buttons_enabled"), False):
                print(
                    f"[Recurring Media:{session_key}] botoes ignorados id={recurring_id}; "
                    "transport=session"
                )
            sent, size = await _send_session_media(
                worker, item, destination, text
            )
            transport_key = f"session:{session_key}"
        else:
            bot_key = str(item.get("telegram_bot_key") or "").strip()
            sent, size = await _send_bot_media(
                worker, item, destination, text, bot_key
            )
            transport_key = bot_key

        sent_id = getattr(sent, "id", None)
        if sent_id is None:
            raise RuntimeError("Telegram nao retornou message_id para recorrencia com midia")

        if transport == "session":
            remember = getattr(worker, "remember_self_published", None)
            if callable(remember):
                await remember(destination, sent_id)

        sent_at = __import__("time").time()
        next_run = sent_at + interval_seconds
        previous_id = state.get("last_message_id") if delete_previous else None
        previous_transport = state.get("last_bot_key") if previous_id else None

        store.commit_send(
            recurring_id,
            sent_id,
            transport_key,
            previous_id,
            previous_transport or (transport_key if previous_id else None),
            next_run,
            sent_at,
        )

        state.update({
            "last_message_id": str(sent_id),
            "last_bot_key": transport_key,
            "pending_delete_message_id": str(previous_id) if previous_id else None,
            "pending_delete_bot_key": previous_transport or (transport_key if previous_id else None),
            "next_run_at": next_run,
            "last_sent_at": sent_at,
        })

        print(
            f"[Recurring Media:{session_key}] SEND OK id={recurring_id} "
            f"transport={transport} type={_media_type(item)} bytes={size} "
            f"dest={destination} msg={sent_id} next={recurring._utc_iso(next_run)}"
        )

        if previous_id:
            if transport == "session":
                deleted = await session_transport._delete_session_message(
                    worker, destination, previous_id, session_key
                )
            else:
                deleted = await recurring._delete_message(
                    worker,
                    destination,
                    previous_id,
                    previous_transport or transport_key,
                    session_key,
                )
            if deleted:
                store.clear_pending_delete(recurring_id, previous_id, __import__("time").time())
                state["pending_delete_message_id"] = None
                state["pending_delete_bot_key"] = None

        await recurring._report_state(worker, item, state, "ok")

    except FloodWaitError as error:
        wait_seconds = max(1, int(getattr(error, "seconds", 60) or 60))
        next_run = __import__("time").time() + wait_seconds + 5
        session_transport._defer_state(store, recurring_id, next_run)
        state["next_run_at"] = next_run
        await recurring._report_state(
            worker,
            item,
            state,
            "error",
            error=f"Telegram FloodWait: aguardar {wait_seconds}s",
        )
    except Exception as error:
        print(
            f"[Recurring Media:{session_key}] SEND FAIL id={recurring_id} "
            f"transport={transport} dest={destination}: {type(error).__name__}: {error}"
        )
        await recurring._report_state(worker, item, state, "error", error=error)


async def _process_one(worker, store, item, session_key):
    if _has_media(item):
        return await _process_media(worker, store, item, session_key)
    previous = _original_process_one or session_transport._process_one
    return await previous(worker, store, item, session_key)


def register():
    global _registered, _original_is_valid, _original_process_one, _original_config_signature
    if _registered:
        return

    # CAPTURA TARDIA: nesse ponto session_transport.register() ja foi chamado
    # pelo entrypoint. Isso preserva toda a cadeia anterior em vez de voltar ao
    # validador bot-only capturado no import do modulo.
    _original_is_valid = recurring._is_valid
    _original_process_one = recurring._process_one
    _original_config_signature = recurring._config_signature

    recurring._is_valid = _is_valid
    recurring._config_signature = _config_signature
    recurring._process_one = _process_one
    _registered = True
    print("[Recurring Media] suporte image/video/audio/voice registrado (chain-safe)")
