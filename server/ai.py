"""OpenAI behind the server: the API key stays in .env and never reaches the browser.

Three endpoints match what the app already knows how to call:
- /api/llm         JSON {system, messages, images, tier, maxTokens} -> {text}
- /api/transcribe  multipart Whisper form (file, ...)              -> {text}
- /api/tts         JSON {text}                                     -> audio/mpeg
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
import uuid
from collections import OrderedDict
from pathlib import Path
from threading import Lock
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from server.db import log_voice

ROOT = Path(__file__).resolve().parent.parent
OPENAI_URL = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")


def load_env(path: Path = ROOT / ".env") -> None:
    """Minimal .env reader: KEY=value lines; real environment variables win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.split(" #", 1)[0].strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def api_key() -> str:
    return env("OPENAI_API_KEY")


def config() -> dict[str, bool]:
    on = bool(api_key())
    return {"llm": on, "transcribe": on, "tts": on}


def _call(
    path: str, body: bytes, content_type: str, timeout: float = 60, retries: int = 1
) -> tuple[bytes, str]:
    """POST to OpenAI. Timeouts, network errors, 429 and 5xx get `retries` more tries."""
    key = api_key()
    if not key:
        raise HTTPException(status_code=503, detail="OPENAI_API_KEY mancante in .env")
    url = env("OPENAI_BASE_URL", OPENAI_URL).rstrip("/") + path
    last = "errore sconosciuto"
    for attempt in range(retries + 1):
        if attempt:
            time.sleep(0.6 * attempt)
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={"Authorization": f"Bearer {key}", "Content-Type": content_type},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read(), r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")
            try:
                detail = json.loads(detail)["error"]["message"]
            except Exception:
                detail = detail[:300]
            last = f"OpenAI {e.code}: {detail}"
            if e.code != 429 and e.code < 500:
                break  # our request is wrong: retrying won't help
        except (TimeoutError, urllib.error.URLError, OSError) as e:
            reason = getattr(e, "reason", e)
            last = "OpenAI non ha risposto in tempo" if isinstance(reason, TimeoutError) or isinstance(e, TimeoutError) else f"OpenAI non raggiungibile: {reason}"
        print(f"⚠️  {path}: {last}" + (" · riprovo" if attempt < retries else ""), flush=True)
    raise HTTPException(status_code=502, detail=last)


def _post_json(path: str, payload: dict[str, Any], timeout: float = 60) -> dict[str, Any]:
    raw, _ = _call(path, json.dumps(payload).encode(), "application/json", timeout)
    return json.loads(raw)


router = APIRouter(prefix="/api")


@router.get("/ai-config")
def ai_config() -> dict[str, bool]:
    return config()


# ---------- LLM ----------

class LlmRequest(BaseModel):
    system: str | None = None
    messages: list[dict[str, Any]] = Field(default_factory=list)
    images: list[str] = Field(default_factory=list)
    tier: str = "fast"
    maxTokens: int = 300


def _content(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


@router.post("/llm")
def llm(body: LlmRequest) -> dict[str, str]:
    fast = env("OPENAI_MODEL", "gpt-4.1-mini")
    model = env("OPENAI_MODEL_SMART", fast) if body.tier == "smart" else fast
    messages: list[dict[str, Any]] = []
    if body.system:
        messages.append({"role": "system", "content": body.system})
    for m in body.messages:
        role = m.get("role") if m.get("role") in {"user", "assistant", "system"} else "user"
        messages.append({"role": role, "content": _content(m.get("content", ""))})
    if body.images and messages:
        last = messages[-1]
        last["content"] = [
            {"type": "text", "text": str(last["content"])},
            *({"type": "image_url", "image_url": {"url": url}} for url in body.images),
        ]
    data = _post_json(
        "/chat/completions",
        {
            "model": model,
            "messages": messages,
            # Reasoning models spend tokens before answering: never starve them.
            "max_completion_tokens": max(body.maxTokens, 1200),
        },
    )
    text = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    return {"text": text.strip()}


# ---------- Speech to text ----------

_EXT = {"audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "mp4", "audio/mpeg": "mp3",
        "audio/wav": "wav", "audio/x-wav": "wav", "audio/aac": "m4a", "audio/x-m4a": "m4a"}


# Phrases Whisper-style models invent on silence or noise (Italian YouTube subtitles, mostly).
_HALLUCINATIONS = (
    "amara.org", "sottotitoli", "sottotitolato", "grazie per la visione", "grazie a tutti per la visione",
    "iscriviti al canale", "alla prossima", "qtss", "www.", "[musica]",
)


def _hallucinated(text: str, prompt: str) -> bool:
    t = text.lower().strip(" .!?…")
    if not t:
        return True
    if any(h in t for h in _HALLUCINATIONS):
        return True
    # The model sometimes reads back its own context instead of the child.
    return len(t) > 25 and t in prompt.lower()


# Generic context only: given Ollie's question, the model sometimes "answers" it on silence
# (it returned "12." for a silent clip after "Quanto fa 7 + 5?"). The question is only logged.
_CONTEXT = "Un bambino della scuola primaria parla in italiano."


@router.post("/transcribe")
def transcribe(file: UploadFile = File(...), prompt: str = Form("")) -> dict[str, str]:
    audio = file.file.read()
    if not audio:
        return {"text": ""}
    # Safari records mp4 even though the app names the file turn.webm: trust the content type.
    ctype = (file.content_type or "audio/webm").split(";")[0].strip()
    name = f"turn.{_EXT.get(ctype, 'webm')}"
    context = _CONTEXT
    fields = {
        "model": env("OPENAI_TRANSCRIBE_MODEL", "gpt-4o-mini-transcribe"),
        "language": env("VOICE_LANGUAGE", "it"),
        "response_format": "json",
        "prompt": context,
    }
    boundary = uuid.uuid4().hex
    parts: list[bytes] = []
    for k, v in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
        f"Content-Type: {ctype}\r\n\r\n".encode()
    )
    parts.append(audio)
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    started = time.monotonic()
    raw, _ = _call("/audio/transcriptions", b"".join(parts), f"multipart/form-data; boundary={boundary}", timeout=15)
    ms = int((time.monotonic() - started) * 1000)
    heard = str(json.loads(raw).get("text", "")).strip()
    dropped = _hallucinated(heard, context)
    log_voice(question=prompt, heard=heard, dropped=dropped, ms=ms, size=len(audio), mime=ctype)
    print(f"🎙️  sentito: «{heard}»{'  (scartato)' if dropped and heard else ''}  · {ms} ms · domanda: «{prompt[:80]}»", flush=True)
    return {"text": "" if dropped else heard}


# ---------- Text to speech ----------

class TtsRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


_TTS_CACHE: OrderedDict[str, bytes] = OrderedDict()
_TTS_LOCK = Lock()
_TTS_MAX = 300  # short phrases repeat a lot ("Giusto!", "Bravo!")

_TTS_STYLE = (
    "Voce calda, dolce e allegra, come una maestra gentile che parla a un bambino di 7 anni. "
    "Ritmo naturale e tranquillo, pronuncia italiana chiara."
)


@router.post("/tts")
def tts(body: TtsRequest) -> Response:
    text = body.text.strip()
    model = env("OPENAI_TTS_MODEL", "gpt-4o-mini-tts")
    voice = env("OPENAI_TTS_VOICE", "coral")
    try:
        speed = min(4.0, max(0.25, float(env("OPENAI_TTS_SPEED", "1.0"))))
    except ValueError:
        speed = 1.0
    cache_key = f"{model}|{voice}|{speed}|{text}"
    with _TTS_LOCK:
        hit = _TTS_CACHE.get(cache_key)
        if hit is not None:
            _TTS_CACHE.move_to_end(cache_key)
    if hit is None:
        payload: dict[str, Any] = {
            "model": model, "voice": voice, "input": text,
            "speed": speed, "response_format": "mp3",
        }
        if "tts-1" not in model:  # only the gpt-4o TTS models accept a style prompt
            payload["instructions"] = _TTS_STYLE
        hit, _ = _call("/audio/speech", json.dumps(payload).encode(), "application/json", timeout=20)
        with _TTS_LOCK:
            _TTS_CACHE[cache_key] = hit
            while len(_TTS_CACHE) > _TTS_MAX:
                _TTS_CACHE.popitem(last=False)
    return Response(hit, media_type="audio/mpeg", headers={"Cache-Control": "private, max-age=86400"})
