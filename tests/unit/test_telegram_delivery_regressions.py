from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import EditMessageText, SendPhoto

from selara.presentation.handlers import stats, voice


@pytest.mark.parametrize(("sections", "expected"), [
    (["a", "b"], "a\n\nb"), (["a", None, " ", ""], "a"), ([None], ""),
])
def test_optional_profile_sections(sections, expected):
    assert stats._join_profile_sections(sections) == expected


@pytest.mark.asyncio
async def test_photo_denial_falls_back_to_profile_text():
    method = SendPhoto(chat_id=1, photo="id")
    denied = TelegramBadRequest(method=method, message="not enough rights to send photos to the chat")
    message = SimpleNamespace(answer_photo=AsyncMock(side_effect=denied), answer=AsyncMock())
    await stats._send_text_or_photo(message, html_text="profile", chart_bytes=b"png", filename="p.png")
    message.answer.assert_awaited_once_with("profile", parse_mode="HTML", reply_markup=None)


@pytest.mark.asyncio
async def test_delivery_waits_then_edits_without_retranscribing(monkeypatch):
    flood = TelegramRetryAfter(method=EditMessageText(text="ok"), message="flood", retry_after=29)
    edit = AsyncMock(side_effect=[flood, None])
    reply = AsyncMock()
    sleep = AsyncMock()
    monkeypatch.setattr("asyncio.sleep", sleep)
    await voice._deliver_chunks(1, edit, reply, ["result"])
    sleep.assert_awaited_once_with(29)
    assert edit.await_count == 2
    reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_exhausted_delivery_stops_before_next_chunk(monkeypatch):
    flood = TelegramRetryAfter(method=EditMessageText(text="ok"), message="flood", retry_after=1)
    edit = AsyncMock(side_effect=flood)
    reply = AsyncMock()
    sleep = AsyncMock()
    monkeypatch.setattr("asyncio.sleep", sleep)
    await voice._deliver_chunks(1, edit, reply, ["one", "two"])
    assert sleep.await_count == 2
    assert edit.await_count == 3
    reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_deliveries_share_chat_wait(monkeypatch):
    import asyncio

    waiting, resume = asyncio.Event(), asyncio.Event()

    async def hold(_seconds):
        waiting.set()
        await resume.wait()

    monkeypatch.setattr(asyncio, "sleep", hold)
    flood = TelegramRetryAfter(method=EditMessageText(text="ok"), message="flood", retry_after=1)
    first = asyncio.create_task(voice._deliver_chunks(1, AsyncMock(side_effect=[flood, None]), AsyncMock(), ["a"]))
    await waiting.wait()
    edit = AsyncMock()
    second = asyncio.create_task(voice._deliver_chunks(1, edit, AsyncMock(), ["b"]))
    await voice._deliver_chunks(2, AsyncMock(), AsyncMock(), ["c"])
    edit.assert_not_awaited()
    resume.set()
    await asyncio.gather(first, second)
    edit.assert_awaited_once_with("b")


@pytest.mark.asyncio
@pytest.mark.parametrize("reason, expected_alerts", [
    ("not enough rights to send text messages to the chat", 0), ("bad markup", 1),
])
async def test_text_restriction_handling(reason, expected_alerts, monkeypatch):
    from aiogram.methods import SendMessage
    from selara.presentation.middlewares.error_handler import ErrorHandlerMiddleware

    middleware = ErrorHandlerMiddleware()
    alert = AsyncMock()
    monkeypatch.setattr(middleware, "_notify_admin", alert)
    monkeypatch.setattr(middleware, "_send_fallback_error", AsyncMock())
    denied = TelegramBadRequest(method=SendMessage(chat_id=1, text="x"), message=reason)
    handler = AsyncMock(side_effect=denied)
    await middleware(handler, object(), {})
    handler.assert_awaited_once()
    assert alert.await_count == expected_alerts
