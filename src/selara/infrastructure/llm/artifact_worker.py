"""Private renderer entrypoint: run only in the isolated artifact-renderer container."""
import asyncio
import logging

from playwright.async_api import Error as BrowserError, TimeoutError as BrowserTimeout

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from selara.infrastructure.llm.artifact_rendering import render_static_pages

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
log = logging.getLogger(__name__)
_gate = asyncio.Semaphore(1)


class RenderInput(BaseModel):
    pages: list[str] = Field(min_length=1, max_length=3)
    css: str = Field(default="", max_length=12000)


@app.get("/healthz")
async def health():
    return {"ok": True}


@app.post("/render")
async def render(request: Request):
    # Stream with a byte bound; Content-Length alone is not trustworthy.
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 256000:
            raise HTTPException(413, "Слишком большой запрос.")
    try:
        payload = RenderInput.model_validate_json(body)
        try:
            await asyncio.wait_for(_gate.acquire(), timeout=3)
        except TimeoutError as exc:
            raise HTTPException(503, "Рендерер занят другим изображением.") from exc
        try:
            async with asyncio.timeout(45):
                return await render_static_pages(payload.pages, payload.css)
        finally:
            _gate.release()
    except (TimeoutError, BrowserTimeout) as exc:
        log.warning("Artifact render timed out", exc_info=True)
        raise HTTPException(504, "Истекло время отрисовки страницы. Уменьши число страниц или сложность композиции.") from exc
    except BrowserError as exc:
        log.exception("Artifact browser failed")
        raise HTTPException(503, "Браузер рендерера недоступен.") from exc
    except ValueError as exc:
        raise HTTPException(422, "Рендер не прошёл проверку: " + str(exc)[:600]) from exc


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8090, limit_concurrency=4)
