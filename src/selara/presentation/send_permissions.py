import logging
from time import monotonic

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage, SendPhoto

log = logging.getLogger(__name__)
_recent: dict[tuple[int | str, str], float] = {}


def send_restriction(exc: TelegramBadRequest) -> str | None:
    reason = exc.message.lower().removeprefix("bad request: ")
    if isinstance(exc.method, SendPhoto) and reason == "not enough rights to send photos to the chat":
        return "photo"
    if isinstance(exc.method, SendMessage) and reason == "not enough rights to send text messages to the chat":
        return "text"
    return None


def log_send_restriction(exc: TelegramBadRequest, restriction: str) -> None:
    chat_id = exc.method.chat_id
    key = (chat_id, restriction)
    now = monotonic()
    if now < _recent.get(key, 0):
        return
    for expired in [item for item, deadline in _recent.items() if deadline <= now]:
        del _recent[expired]
    _recent[key] = now + 300
    log.info("Telegram denied outgoing response", extra={
        "chat_id": chat_id, "restriction": restriction, "method": type(exc.method).__name__,
    })
