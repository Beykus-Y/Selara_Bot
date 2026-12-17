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
