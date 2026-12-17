from __future__ import annotations

import asyncio
import logging
from weakref import WeakValueDictionary

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter

from aiogram import Bot, F, Router
from aiogram.types import Message

from selara.application.daily_summary.transcription import TranscriptionJob, is_transcription_enabled
from selara.core.chat_settings import ChatSettings
from selara.core.config import Settings
from selara.infrastructure.stt import SttClient, SttClientError
from selara.infrastructure.stt.client import _MAX_FILE_SIZE
from selara.infrastructure.stt.cooldown import claim_stt_cooldown
from selara.infrastructure.stt.daily_summary_queue import DailySummaryTranscriptionQueue

router = Router(name="voice")
log = logging.getLogger(__name__)

_PENDING_TEXT = "🎙 Распознаю..."


def _split_transcription(text: str, *, max_len: int = 4000) -> list[str]:
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, max_len + 1)
        if split_at <= 0:
            split_at = remaining.rfind(" ", 0, max_len + 1)
        if split_at <= 0:
            split_at = max_len
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    return chunks


_delivery_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()


async def _deliver_chunks(chat_id, edit, reply, chunks: list[str]) -> None:
    lock = _delivery_locks.setdefault(chat_id, asyncio.Lock())
    async with lock:
        for index, chunk in enumerate(chunks):
            send = edit if index == 0 else reply
            for attempt in range(3):
                try:
                    await send(chunk)
                    break
                except TelegramRetryAfter as exc:
                    if attempt == 2 or exc.retry_after > 120:
                        log.warning("Voice delivery exhausted chat_id=%s chunk=%s", chat_id, index)
                        return
                    await asyncio.sleep(exc.retry_after)
                except TelegramBadRequest as exc:
                    if send is edit and "message is not modified" in exc.message.lower():
                        break
                    if send is edit and any(reason in exc.message.lower() for reason in (
                        "message to edit not found", "message can't be edited",
                    )):
                        send = reply
                        continue
                    raise
            else:
                log.warning("Voice delivery incomplete chat_id=%s chunk=%s", chat_id, index)
                return


async def _transcribe_and_reply(
    message: Message, bot: Bot, stt_client: SttClient, settings: Settings,
    *, file_id: str, filename: str, file_size: int | None,
) -> None:
    # #12: Telegram reports file_size on the message itself -- check it
    # before downloading anything, instead of downloading a file that's
    # going to be rejected by _validate_audio's size check afterward anyway.
    if file_size is not None and file_size > _MAX_FILE_SIZE:
        mb = file_size / (1024 * 1024)
        await message.reply(f"❌ Файл слишком большой ({mb:.1f} МБ). Максимум — 25 МБ.")
        return

    if message.from_user is None or not await claim_stt_cooldown(
        redis_url=settings.redis_url, chat_id=message.chat.id, user_id=message.from_user.id,
        cooldown_seconds=settings.stt_cooldown_seconds,
    ):
        return

    status = await message.reply(_PENDING_TEXT)

    try:
        file = await bot.get_file(file_id)
        audio_bytes = await bot.download_file(file.file_path)  # type: ignore[arg-type]
        raw = audio_bytes.read() if hasattr(audio_bytes, "read") else bytes(audio_bytes)
    except Exception as exc:
        log.warning("voice: не удалось скачать файл: %s", exc)
        await _deliver_chunks(message.chat.id, status.edit_text, message.reply, ["❌ Не удалось загрузить голосовое сообщение."])
        return

    try:
        text = await stt_client.transcribe_with_retry(raw, filename=filename)
    except SttClientError as exc:
        log.warning("voice: STT ошибка: %s", exc.message)
        await _deliver_chunks(message.chat.id, status.edit_text, message.reply, [f"❌ Не удалось распознать: {exc.message}"])
        return

    await _deliver_chunks(message.chat.id, status.edit_text, message.reply, _split_transcription(text))


def _maybe_enqueue_for_daily_summary(
    message: Message,
    *,
    chat_settings: ChatSettings | None,
    daily_summary_stt_queue: DailySummaryTranscriptionQueue | None,
    message_type: str,
    file_id: str,
    filename: str,
    duration: int | None,
) -> None:
    """Fire-and-forget enqueue for the daily summary's own transcription --
    entirely separate from the instant reply above: it never blocks it, never
    reuses its result, and a failure here is invisible to the user. See
    infrastructure/stt/daily_summary_queue.py for why this can't just transcribe
    inline (the archive row for this message doesn't exist yet at this point)."""
    if daily_summary_stt_queue is None or chat_settings is None:
        return
    if message.chat.type not in {"group", "supergroup"}:
        return
    if not chat_settings.save_message or not is_transcription_enabled(chat_settings, message_type=message_type):
        return
    daily_summary_stt_queue.enqueue(
        TranscriptionJob(
            chat_id=message.chat.id,
            telegram_message_id=message.message_id,
            file_id=file_id,
            filename=filename,
            message_type=message_type,
            duration_seconds=float(duration or 0),
        )
    )


@router.message(F.voice)
async def voice_message_handler(
    message: Message,
    bot: Bot,
    stt_client: SttClient,
    settings: Settings,
    chat_settings: ChatSettings | None = None,
    daily_summary_stt_queue: DailySummaryTranscriptionQueue | None = None,
    settings_source: str | None = None,
) -> None:
    voice = message.voice
    if voice is None:
        return
    _maybe_enqueue_for_daily_summary(
        message,
        chat_settings=chat_settings,
        daily_summary_stt_queue=daily_summary_stt_queue,
        message_type="voice",
        file_id=voice.file_id,
        filename="voice.ogg",
        duration=getattr(voice, "duration", None),
    )
    if (chat_settings is not None and not chat_settings.instant_stt_enabled) or settings_source == "default_after_db_error":
        return
    await _transcribe_and_reply(
        message, bot, stt_client, settings, file_id=voice.file_id, filename="voice.ogg", file_size=voice.file_size,
    )


@router.message(F.video_note)
async def video_note_message_handler(
    message: Message,
    bot: Bot,
    stt_client: SttClient,
    settings: Settings,
    chat_settings: ChatSettings | None = None,
    daily_summary_stt_queue: DailySummaryTranscriptionQueue | None = None,
    settings_source: str | None = None,
) -> None:
    """#4: video circle messages ("кружки") carry an audio track in the same
    mp4 container Telegram voice notes don't use but Whisper already
    accepts (see SttClient._validate_audio's allowed formats) -- no
    separate audio-extraction step needed, just pass the file through."""
    video_note = message.video_note
    if video_note is None:
        return
    _maybe_enqueue_for_daily_summary(
        message,
        chat_settings=chat_settings,
        daily_summary_stt_queue=daily_summary_stt_queue,
        message_type="video_note",
        file_id=video_note.file_id,
        filename="video_note.mp4",
        duration=getattr(video_note, "duration", None),
    )
    if (chat_settings is not None and not chat_settings.instant_stt_enabled) or settings_source == "default_after_db_error":
        return
    await _transcribe_and_reply(
        message, bot, stt_client, settings,
        file_id=video_note.file_id, filename="video_note.mp4", file_size=video_note.file_size,
    )
