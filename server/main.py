"""Serve The Primer and persist its data in SQLite."""

from __future__ import annotations

import json
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from server.ai import load_env, router as ai_router
from server.db import (
    apply_store,
    init_db,
    purge_keys,
    read_documents,
    read_voice_log,
    read_settings,
    read_store,
)

KEY_OK = re.compile(r"^(pr-|lk-|lumina-)[^\s]{0,180}$")
# API keys stay on the device that typed them: never stored or served.
SECRET_KEYS = {"pr-llm", "pr-claude-key", "pr-groq-key", "lumina-gemini-key"}

@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    purge_keys(SECRET_KEYS)
    yield


load_env()
app = FastAPI(title="The Primer", docs_url=None, redoc_url=None, lifespan=lifespan)
app.include_router(ai_router)


class StoreWrite(BaseModel):
    items: dict[str, Any] = Field(default_factory=dict)
    deleted: list[str] = Field(default_factory=list)


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _keep(key: str) -> bool:
    return bool(KEY_OK.fullmatch(key)) and key not in SECRET_KEYS


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"ok": "true"}


@app.get("/api/store")
def get_store() -> dict[str, dict[str, str]]:
    return {"items": read_store()}


@app.post("/api/store")
@app.put("/api/store")
def put_store(body: StoreWrite) -> dict[str, int]:
    items = {key: _as_text(value) for key, value in body.items.items() if _keep(key)}
    deleted = [key for key in body.deleted if _keep(key) and key not in items]
    apply_store(items, deleted)
    return {"saved": len(items), "deleted": len(deleted)}


@app.get("/api/settings")
def get_settings() -> dict[str, Any]:
    data = read_settings()
    if data is None:
        raise HTTPException(status_code=404, detail="no settings")
    return data


@app.get("/api/lessons")
def get_lessons() -> list[Any]:
    return read_documents("lessons")


@app.get("/api/sessions")
def get_sessions() -> list[Any]:
    return read_documents("sessions")


@app.get("/api/voice-log")
def voice_log(limit: int = 50) -> list[dict[str, Any]]:
    """What the transcription heard, newest first."""
    return read_voice_log(max(1, min(limit, 500)))


@app.get("/")
def index() -> FileResponse:
    return FileResponse(_ROOT / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/sw.js")
def service_worker() -> FileResponse:
    return FileResponse(
        _ROOT / "sw.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/manifest.webmanifest")
def manifest() -> FileResponse:
    return FileResponse(_ROOT / "manifest.webmanifest", media_type="application/manifest+json")


app.mount("/assets", StaticFiles(directory=_ROOT / "assets"), name="assets")
app.mount("/icons", StaticFiles(directory=_ROOT / "icons"), name="icons")


class _QuietCancel:
    """Hide the CancelledError traceback a request still waiting on OpenAI leaves on Ctrl+C."""

    def filter(self, record) -> bool:  # logging.Filter protocol
        import asyncio

        exc = record.exc_info[1] if record.exc_info else None
        if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt)):
            return False
        return "timeout graceful shutdown exceeded" not in record.getMessage()


if __name__ == "__main__":
    import logging
    import os

    import uvicorn

    logging.getLogger("uvicorn.error").addFilter(_QuietCancel())
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            # 0.0.0.0 so a phone on the same Wi-Fi can open it; PRIMER_HOST=127.0.0.1 to keep it local.
            host=os.environ.get("PRIMER_HOST", "0.0.0.0"),
            port=int(os.environ.get("PRIMER_PORT", "8000")),
            # Ctrl+C: give open requests 1 s, then stop instead of waiting on OpenAI.
            timeout_graceful_shutdown=1,
        )
    )
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    finally:
        print("The Primer fermato.", flush=True)
        # A worker thread may still be blocked on an OpenAI call: don't wait for it.
        # Safe for the data: every SQLite write is committed before its request returns.
        os._exit(0)
