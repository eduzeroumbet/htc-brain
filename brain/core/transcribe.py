"""Áudio do cliente → texto. WhatsApp Cloud API entrega um media_id; baixamos com o token e transcrevemos.

Provedor: OpenAI Whisper (OPENAI_API_KEY) ou Groq Whisper (GROQ_API_KEY, mais rápido/barato) — o primeiro disponível.
Sem chave: devolve None e a Huda pede, com jeito, para escrever.

Dica de idioma: a cada resposta no WhatsApp a Huda grava o idioma do contato em Redis (LANG_KEY, 30 dias,
brain/core/voice.py); os dois canais (Cloud API e Evolution) leem com language_hint() e mandam no campo "language".
Primeiro contato ou Redis fora: sem dica (o Whisper detecta sozinho).
Vocabulário: o campo "prompt" sempre leva VOCABULARIO (nomes próprios da casa e dos destinos), nos dois provedores.
"""
from __future__ import annotations

import os
import re
from typing import Any

import httpx
import structlog

from brain.settings import get_settings

log = structlog.get_logger(__name__)
GRAPH = "https://graph.facebook.com/v21.0"
LANG_KEY = "huda:lang:{digits}"            # Redis: idioma ISO 639-1 do contato do WhatsApp (dica para a transcrição)
LANG_TTL_S = 30 * 24 * 3600
# campo "prompt" do /audio/transcriptions (Groq e OpenAI): nomes próprios que o Whisper errava (ex.: "Huda" virava "Ruda")
VOCABULARIO = ("Huda, High Class, Dubai, Abu Dhabi, Burj Khalifa, Burj Al Arab, Atlantis, Address Downtown, "
               "Louvre Abu Dhabi, Ferrari World, Yas Island, Palm Jumeirah, Marina, DXB, AUH")


def lang_key(number: Any) -> str:
    return LANG_KEY.format(digits=re.sub(r"\D", "", str(number or "").split("@", 1)[0]))


def _iso2(language: str | None) -> str | None:
    """"pt-BR" → "pt"; só código de 2 letras (o que o Whisper aceita)."""
    code = (language or "").strip().split("-")[0].split("_")[0].lower()
    return code if len(code) == 2 and code.isalpha() else None


async def language_hint(redis: Any, number: Any) -> str | None:
    """Idioma gravado do contato (ver LANG_KEY) ou None. Redis fora não derruba o inbound."""
    try:
        return _iso2(await redis.get(lang_key(number)))
    except Exception as exc:  # noqa: BLE001
        log.debug("transcribe_lang_hint_failed", error=type(exc).__name__)
        return None


async def download_whatsapp_media(media_id: str) -> tuple[bytes, str] | None:
    s = get_settings()
    headers = {"Authorization": f"Bearer {s.wa_access_token}"}
    async with httpx.AsyncClient(timeout=30) as c:
        meta = await c.get(f"{GRAPH}/{media_id}", headers=headers)
        if meta.status_code >= 400:
            log.error("wa_media_meta_failed", status=meta.status_code, body=meta.text[:200]); return None
        url = meta.json().get("url"); mime = meta.json().get("mime_type", "audio/ogg")
        r = await c.get(url, headers=headers)
        if r.status_code >= 400 or len(r.content) > 25 * 1024 * 1024:
            log.error("wa_media_download_failed", status=r.status_code); return None
        return r.content, mime


async def transcribe(audio: bytes, mime: str, language_hint: str | None = None) -> str | None:
    key, base, model = None, None, None
    if os.getenv("GROQ_API_KEY"):
        key, base, model = os.getenv("GROQ_API_KEY"), "https://api.groq.com/openai/v1", "whisper-large-v3-turbo"
    elif os.getenv("OPENAI_API_KEY"):
        key, base, model = os.getenv("OPENAI_API_KEY"), "https://api.openai.com/v1", "whisper-1"
    if not key:
        return None
    ext = {"audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/aac": "aac", "audio/amr": "amr", "audio/wav": "wav"}.get(mime.split(";")[0], "ogg")
    data: dict[str, Any] = {"model": model, "response_format": "json", "prompt": VOCABULARIO}
    if _iso2(language_hint):   # "pt-BR" também vale (antes só passava com exatamente 2 letras)
        data["language"] = _iso2(language_hint)
    async with httpx.AsyncClient(timeout=90) as c:
        r = await c.post(f"{base}/audio/transcriptions", headers={"Authorization": f"Bearer {key}"}, data=data, files={"file": (f"audio.{ext}", audio, mime.split(";")[0])})
        if r.status_code >= 400:
            log.error("transcribe_failed", status=r.status_code, body=r.text[:300]); return None
        return (r.json().get("text") or "").strip() or None


async def audio_bytes_to_text(audio: bytes, mime: str = "audio/ogg", language_hint: str | None = None) -> str | None:
    """Áudio já baixado (ex.: base64 da Evolution API, WhatsApp no telefone) → texto. Vazio ou > 25 MB → None."""
    if not audio or len(audio) > 25 * 1024 * 1024:
        return None
    return await transcribe(audio, mime or "audio/ogg", language_hint)


async def whatsapp_audio_to_text(media_id: str, language_hint: str | None = None) -> str | None:
    got = await download_whatsapp_media(media_id)
    if not got:
        return None
    return await transcribe(got[0], got[1], language_hint)
