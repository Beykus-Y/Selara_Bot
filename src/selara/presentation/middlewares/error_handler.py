import asyncio
import hashlib
import logging
import re
import traceback
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from aiogram import BaseMiddleware
from aiogram.exceptions import TelegramBadRequest, TelegramMigrateToChat, TelegramNetworkError
from aiogram.types import CallbackQuery, Message
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from selara.infrastructure.db.models import AdminRuntimeSettingsModel
from selara.infrastructure.db.models import OperationalAlertModel
from selara.infrastructure.db.session import DatabaseFailure, classify_database_failure, describe_session_pool
from selara.infrastructure.security.redaction import redact_sensitive_text
from selara.presentation.send_permissions import log_send_restriction, send_restriction
from selara.presentation.chat_migration import apply_chat_migration, extract_migration_ids_from_exception
from selara.presentation.middlewares.error_alert_config import configure_error_alerts, get_error_alert_config

logger = logging.getLogger(__name__)
_ALERT_DEDUPE_WINDOW = timedelta(minutes=15)
_recent_alerts: dict[str, datetime] = {}
_inflight_alerts: set[str] = set()
_alert_delivery_lock = asyncio.Lock()
_pending_alert_tasks: set[asyncio.Task[None]] = set()
_SECRET_BEARER_PATTERN = re.compile(r"(?i)(authorization\s*:\s*bearer\s+|bearer\s+)([^\s,;]+)")
_SECRET_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)\b([\w.-]*(?:token|password|api[_-]?key|secret))(\s*[:=]\s*)([^\s,;]+)"
)


def _sanitize_operational_alert(text: str) -> str:
    text = _SECRET_BEARER_PATTERN.sub(r"\1[REDACTED]", text)
    return _SECRET_ASSIGNMENT_PATTERN.sub(r"\1\2[REDACTED]", text)


async def notify_operational_error(
    *,
    session_factory: async_sessionmaker[AsyncSession] | None,
    event: Any,
    exc: Exception,
    bot: Any = None,
    database_failure: DatabaseFailure | None = None,
    pool_status: str | None = None,
) -> None:
    settings = get_error_alert_config()
    try:
        now = datetime.now(timezone.utc)
        frames = traceback.extract_tb(exc.__traceback__) if exc.__traceback__ else []
        signature_source = "|".join(
            [type(exc).__module__ + "." + type(exc).__qualname__]
            + [f"{frame.filename}:{frame.name}:{frame.lineno}" for frame in frames[-8:]]
            + [re.sub(r"\b-?\d+\b", "<n>", str(exc)).strip()]
        )
        fingerprint = hashlib.sha256(signature_source.encode("utf-8", errors="replace")).hexdigest()[:12]
        chat = getattr(event, "chat", None) or getattr(getattr(event, "message", None), "chat", None)
        user = getattr(event, "from_user", None)
        if user is None:
            user = getattr(getattr(event, "message", None), "from_user", None)
        raw_text = getattr(event, "text", None) or getattr(event, "caption", None)
        if raw_text is None:
            raw_text = getattr(getattr(event, "message", None), "text", None)
        command_match = re.match(r"^(/[A-Za-z0-9_]+(?:@[A-Za-z0-9_]+)?)", str(raw_text or "").strip())
        command = command_match.group(1) if command_match else "—"
        lines = [
            "🚨 Selara: ошибка при обработке обновления",
            f"Время: {now.isoformat(timespec='seconds')}",
            f"Событие: {type(event).__name__}",
            f"Команда: {command}",
            f"Чат: {getattr(chat, 'title', None) or '—'} (id={getattr(chat, 'id', '—')})",
            f"Пользователь: {getattr(user, 'full_name', None) or '—'} (id={getattr(user, 'id', '—')})",
            f"Ошибка: {type(exc).__name__}: {str(exc)[:500]}",
            f"Отпечаток: {fingerprint}",
        ]
        if database_failure is not None:
            lines.append(f"Категория БД: {database_failure.category} (стадия: {database_failure.stage})")
            if pool_status is not None:
                lines.append(f"Пул БД: {pool_status}")
        if frames:
            formatted_traceback = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-2200:]
            lines.extend(["", "Traceback:", formatted_traceback])
        target_bot = bot or getattr(event, "bot", None)
        if target_bot is None:
            return
        alert_text = redact_sensitive_text(_sanitize_operational_alert("\n".join(lines)))[:3900]
        sanitized_traceback = None
        if frames:
            sanitized_traceback = redact_sensitive_text(
                "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            )[-12000:]
        # A database failure usually means the pool is the problem, so the write below would wait for the same
        # pool. Those alerts go to Telegram only; the log line carries the category and the pool counters.
        if session_factory is not None and database_failure is None:
            try:
                async with session_factory() as session:
                    session.add(
                        OperationalAlertModel(
                            severity="error",
                            source=f"{type(exc).__module__}.{type(exc).__qualname__}"[:160],
                            fingerprint=fingerprint,
                            message=redact_sensitive_text(f"{type(exc).__name__}: {str(exc)}")[:1000],
                            context_json={"event": type(event).__name__, "command": command},
                            sanitized_traceback=sanitized_traceback,
                            created_at=now,
                        )
                    )
                    await session.commit()
                    await session.execute(
                        text(
                            "DELETE FROM operational_alerts WHERE id NOT IN "
                            "(SELECT id FROM operational_alerts ORDER BY id DESC LIMIT 1000)"
                        )
                    )
                    await session.commit()
            except Exception:
                logger.exception("Could not persist sanitized operational alert")

        if not settings.enabled or settings.chat_id is None:
            return

        async with _alert_delivery_lock:
            now = datetime.now(timezone.utc)
            previous = _recent_alerts.get(fingerprint)
            if previous is not None and now - previous < _ALERT_DEDUPE_WINDOW:
                return
            if fingerprint in _inflight_alerts:
                return
            _inflight_alerts.add(fingerprint)
            for key, sent_at in tuple(_recent_alerts.items()):
                if now - sent_at >= _ALERT_DEDUPE_WINDOW:
                    _recent_alerts.pop(key, None)
        delivered = False
        try:
            try:
                await target_bot.send_message(chat_id=settings.chat_id, text=alert_text)
            except TelegramMigrateToChat as migration_exc:
                new_chat_id = getattr(migration_exc, "migrate_to_chat_id", None)
                if new_chat_id is None:
                    raise
                configure_error_alerts(settings.enabled, int(new_chat_id))
                # Same rule as the write above: during a database failure, retry Telegram at once and leave the
                # persisted chat id for the next migration. The in-memory destination is already updated.
                if session_factory is not None and database_failure is None:
                    try:
                        async with session_factory() as session:
                            runtime_settings = await session.get(AdminRuntimeSettingsModel, 1)
                            if runtime_settings is None:
                                session.add(
                                    AdminRuntimeSettingsModel(
                                        id=1,
                                        error_alert_chat_id=int(new_chat_id),
                                        error_alerts_enabled=True,
                                    )
                                )
                                await session.commit()
                            elif runtime_settings.error_alert_chat_id == settings.chat_id:
                                runtime_settings.error_alert_chat_id = int(new_chat_id)
                                await session.commit()
                    except Exception:
                        logger.exception(
                            "Could not persist migrated operational alert chat id",
                            extra={"old_chat_id": settings.chat_id, "new_chat_id": int(new_chat_id)},
                        )
                await target_bot.send_message(chat_id=int(new_chat_id), text=alert_text)
            delivered = True
        finally:
            async with _alert_delivery_lock:
                _inflight_alerts.discard(fingerprint)
                if delivered:
                    _recent_alerts[fingerprint] = datetime.now(timezone.utc)
    except Exception:
        logger.exception("Failed to send operational error alert")


def _is_stale_callback_query_error(exc: TelegramBadRequest) -> bool:
    error_text = str(exc).lower()
    return "query is too old" in error_text or "query id is invalid" in error_text


def _is_closed_topic_error(exc: TelegramBadRequest) -> bool:
    error_text = str(exc).lower()
    return "topic_closed" in error_text or "topic is closed" in error_text


class ErrorHandlerMiddleware(BaseMiddleware):
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] | None = None) -> None:
        self._session_factory = session_factory

    async def __call__(
        self,
        handler: Callable[[Any, dict[str, Any]], Awaitable[Any]],
        event: Any,
        data: dict[str, Any],
    ) -> Any:
        try:
            return await handler(event, data)
        except TelegramMigrateToChat as exc:
            await self._handle_migrate_error(event=event, data=data, exc=exc, source="handler")
            return None
        except TelegramBadRequest as exc:
            if restriction := send_restriction(exc):
                log_send_restriction(exc, restriction)
                return None
            if _is_stale_callback_query_error(exc):
                logger.info("Skipped stale callback query response", extra={"event_type": type(event).__name__})
                return None
            if _is_closed_topic_error(exc):
                logger.info("Skipped response to closed topic", extra={"event_type": type(event).__name__})
                return None
            logger.exception("Unhandled Telegram bad request while processing update")
            await self._notify_admin(event=event, data=data, exc=exc)
            await self._send_fallback_error(event=event, data=data)
            return None
        except TelegramNetworkError as exc:
            logger.warning("Telegram network error while processing update")
            await self._notify_admin(event=event, data=data, exc=exc)
            return None
        except Exception as exc:
            database_failure = classify_database_failure(exc)
            if database_failure is None:
                logger.exception("Unhandled exception while processing update")
            else:
                logger.error(
                    "Database failure while processing update",
                    exc_info=exc,
                    extra={
                        "db_failure_category": database_failure.category,
                        "db_failure_stage": database_failure.stage,
                        "db_pool": describe_session_pool(data.get("db_session")),
                        "event_type": type(event).__name__,
                    },
                )
            await self._notify_admin(event=event, data=data, exc=exc, database_failure=database_failure)
            await self._send_fallback_error(event=event, data=data)
            return None

    async def _notify_admin(
        self,
        *,
        event: Any,
        data: dict[str, Any],
        exc: Exception,
        database_failure: DatabaseFailure | None = None,
    ) -> None:
        task = asyncio.create_task(
            notify_operational_error(
                session_factory=self._session_factory,
                event=event,
                exc=exc,
                bot=data.get("bot"),
                database_failure=database_failure,
                pool_status=describe_session_pool(data.get("db_session")) if database_failure is not None else None,
            )
        )
        _pending_alert_tasks.add(task)
        task.add_done_callback(_pending_alert_tasks.discard)
        await asyncio.sleep(0)

    async def _send_fallback_error(self, *, event: Any, data: dict[str, Any]) -> None:
        try:
            if isinstance(event, Message):
                await event.answer("Произошла ошибка, попробуйте позже.")
                return
            if isinstance(event, CallbackQuery):
                await event.answer("Произошла ошибка, попробуйте позже.", show_alert=True)
                return
        except TelegramMigrateToChat as exc:
            await self._handle_migrate_error(event=event, data=data, exc=exc, source="fallback_error")
        except TelegramBadRequest as exc:
            if _is_stale_callback_query_error(exc):
                logger.info("Skipped fallback response for stale callback query", extra={"event_type": type(event).__name__})
                return
            logger.exception("Failed to send fallback error response")
        except TelegramNetworkError:
            logger.warning("Skipped fallback error response because Telegram API is unavailable")
        except Exception:
            logger.exception("Failed to send fallback error response")

    async def _handle_migrate_error(
        self,
        *,
        event: Any,
        data: dict[str, Any],
        exc: TelegramMigrateToChat,
        source: str,
    ) -> None:
        old_chat_id, new_chat_id = extract_migration_ids_from_exception(event, exc)
        if old_chat_id is None or new_chat_id is None:
            logger.warning(
                "Telegram chat migration detected but ids were not resolved",
                extra={"source": source, "error": str(exc)},
            )
            return

        try:
            if self._session_factory is None:
                await apply_chat_migration(
                    event=event,
                    data=data,
                    old_chat_id=old_chat_id,
                    new_chat_id=new_chat_id,
                    reason=f"telegram_exception:{source}",
                )
                return

            async with self._session_factory() as migration_session:
                migration_data = dict(data)
                migration_data["db_session"] = migration_session
                try:
                    await apply_chat_migration(
                        event=event,
                        data=migration_data,
                        old_chat_id=old_chat_id,
                        new_chat_id=new_chat_id,
                        reason=f"telegram_exception:{source}",
                    )
                except Exception:
                    await migration_session.rollback()
                    raise
                await migration_session.commit()
        except Exception:
            logger.exception(
                "Failed to apply chat migration",
                extra={"old_chat_id": old_chat_id, "new_chat_id": new_chat_id, "source": source},
            )
