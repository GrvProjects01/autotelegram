"""Roteamento estrito de publicacao para evitar duplicidade e midia incompleta.

Regra:
- automacao sem botoes validos -> fluxo humano normal;
- automacao com botoes validos -> somente o bot publicador envia;
- falha do bot nunca vira fallback humano silencioso;
- midia individual com botoes e baixada e validada antes do upload;
- preview de link/webpage nao e tratado como arquivo de midia;
- sucesso Telegram e registrado localmente IMEDIATAMENTE antes de qualquer HTTP/log;
- erros de bookkeeping da rotacao depois de um envio bem-sucedido nao podem
  transformar sucesso no Telegram em falsa falha e gerar duplicidade.
"""

import os
import shutil
import tempfile


class ButtonPublicationError(RuntimeError):
    pass


def _has_buttons(worker, automation):
    try:
        return bool(worker.automation_has_inline_buttons(automation))
    except Exception:
        return False


def _has_downloadable_media(message):
    media = getattr(message, "media", None)
    if media is None:
        return False
    return bool(
        getattr(media, "photo", None) is not None
        or getattr(media, "document", None) is not None
    )


def _expected_document_size(message):
    media = getattr(message, "media", None)
    document = getattr(media, "document", None)
    if document is None:
        return None
    try:
        value = int(getattr(document, "size", 0) or 0)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _source_media_metadata(message):
    """Extrai metadata reutilizavel do documento original.

    Ao baixar um video da sessao humana e reupar pelo bot, confiar apenas na
    autodeteccao do arquivo temporario pode perder atributos de video (dimensoes,
    duracao, streaming). Mantemos os atributos TL originais localmente e os
    repassamos ao uploader do bot. Nada disso sai para Lovable/banco.
    """
    media = getattr(message, "media", None)
    document = getattr(media, "document", None) if media is not None else None
    if document is None:
        return None

    attributes = list(getattr(document, "attributes", None) or [])
    mime_type = str(getattr(document, "mime_type", "") or "").strip() or None
    is_video = bool(mime_type and mime_type.lower().startswith("video/"))
    if not is_video:
        for attribute in attributes:
            if type(attribute).__name__ == "DocumentAttributeVideo":
                is_video = True
                break

    return {
        "attributes": attributes,
        "mime_type": mime_type,
        "is_video": is_video,
        "size": int(getattr(document, "size", 0) or 0) or None,
    }


async def _download_media_checked(worker, message, session_key, attempts=2):
    last_error = None

    for attempt in range(1, attempts + 1):
        temp_dir = tempfile.mkdtemp(prefix=f"strict_media_{session_key}_")
        try:
            path = await worker.client.download_media(message, file=temp_dir)
            if not path:
                raise RuntimeError("download_media retornou caminho vazio")

            path = os.fspath(path)
            if not os.path.exists(path):
                raise RuntimeError(f"arquivo baixado nao existe: {path}")

            size = os.path.getsize(path)
            if size <= 0:
                raise RuntimeError("arquivo baixado possui 0 bytes")

            expected = _expected_document_size(message)
            if expected and size < expected:
                raise RuntimeError(
                    f"download incompleto: local={size} esperado={expected}"
                )

            print(
                f"[Strict Media:{session_key}] download validado "
                f"tentativa={attempt} bytes={size}"
            )
            return temp_dir, path

        except Exception as error:
            last_error = error
            shutil.rmtree(temp_dir, ignore_errors=True)
            print(
                f"[Strict Media:{session_key}] download falhou "
                f"tentativa={attempt}:",
                type(error).__name__,
                str(error),
            )

    raise RuntimeError(
        f"midia nao pode ser baixada integralmente: {last_error}"
    )


def register(worker, base, session_key="primary"):
    original_try_publish = worker.try_publish_with_inline_buttons
    original_commit_rotation = base._commit_rotation

    async def safe_commit_rotation(key, next_cursor):
        try:
            await original_commit_rotation(key, next_cursor)
        except Exception as error:
            print(
                f"[Strict Routing:{session_key}] cursor da rotacao nao persistiu "
                f"automacao={key}; envio ja concluido:",
                type(error).__name__,
                str(error),
            )

    base._commit_rotation = safe_commit_rotation

    async def strict_try_publish_with_inline_buttons(
        message,
        destination,
        processed_text,
        processed_entities,
        preserve_media,
        preserve_caption,
        preserve_formatting,
        automation,
    ):
        if not _has_buttons(worker, automation):
            return None

        automation_id = str(automation.get("id") or "").strip() or "unknown"
        bot_key = ""
        try:
            bot_key = worker.button_publisher._automation_bot_key(automation)
        except Exception:
            pass

        entities = processed_entities if preserve_formatting else []

        try:
            if _has_downloadable_media(message) and preserve_media:
                async with worker.MEDIA_SEND_SEMAPHORE:
                    temp_dir = None
                    try:
                        temp_dir, file_path = await _download_media_checked(
                            worker,
                            message,
                            session_key,
                            attempts=2,
                        )

                        send_automation = dict(automation)
                        source_metadata = _source_media_metadata(message)
                        if source_metadata:
                            send_automation["_source_media_metadata"] = source_metadata

                        sent = await worker.button_publisher.send_file(
                            destination_chat_id=destination,
                            file_path=file_path,
                            caption=(processed_text if preserve_caption else ""),
                            entities=(entities if preserve_caption else []),
                            automation=send_automation,
                        )
                    finally:
                        if temp_dir:
                            shutil.rmtree(temp_dir, ignore_errors=True)

            else:
                if not processed_text:
                    raise ButtonPublicationError(
                        "automacao possui botoes, mas a mensagem nao possui texto nem midia publicavel"
                    )

                sent = await worker.button_publisher.send_text(
                    destination_chat_id=destination,
                    text=processed_text,
                    entities=entities,
                    automation=automation,
                )

            if sent is None:
                raise ButtonPublicationError("bot publisher retornou resultado vazio")

            # CRITICO: Telegram ja confirmou o envio. Registra SINCRONAMENTE no
            # SQLite antes de prints, HTTP, logs ou qualquer await adicional.
            immediate_commit = getattr(worker, "commit_publication_local", None)
            if callable(immediate_commit):
                immediate_commit(
                    automation_id=automation_id,
                    source_chat_id=getattr(message, "chat_id", None) or getattr(message, "peer_id", None) or "",
                    source_message_id=getattr(message, "id", None),
                    destination_chat_id=destination,
                    destination_message_id=sent.id,
                    source_grouped_id=getattr(message, "grouped_id", None),
                )

            print(
                f"[Strict Routing:{session_key}] BOT OK "
                f"automacao={automation_id} bot={bot_key or '-'} "
                f"source={getattr(message, 'id', None)} dest_msg={sent.id}"
            )
            return sent

        except Exception as error:
            print(
                f"[Strict Routing:{session_key}] BOT FAIL SEM FALLBACK HUMANO "
                f"automacao={automation_id} bot={bot_key or '-'} "
                f"source={getattr(message, 'id', None)}:",
                type(error).__name__,
                str(error),
            )

            try:
                await worker.send_log(
                    automation_id=automation.get("id"),
                    source_message_id=getattr(message, "id", None),
                    status="error",
                    original_text=getattr(message, "message", "") or "",
                    processed_text=processed_text or "",
                    error_message=(
                        "button_publication_failed_no_human_fallback: "
                        f"{type(error).__name__}: {error}"
                    ),
                )
            except Exception:
                pass

            raise ButtonPublicationError(str(error)) from error

    worker.try_publish_with_inline_buttons = strict_try_publish_with_inline_buttons

    print(
        f"[Strict Routing:{session_key}] ativo: "
        "com botoes=bot apenas; sem botoes=sessao humana"
    )

    return original_try_publish
