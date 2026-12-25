"""Transcrição de áudio sem rede: o /audio/transcriptions é um httpx.MockTransport."""
from __future__ import annotations

from typing import Any

import httpx
import pytest

from brain.core import transcribe


@pytest.fixture
def capturado(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    reqs: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        reqs.append(request)
        return httpx.Response(200, json={"text": "Oi Huda"})

    real = httpx.AsyncClient
    monkeypatch.setattr(transcribe.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return reqs


def _campos(req: httpx.Request) -> dict[str, Any]:
    """Campos de formulário do multipart (data=...), sem o arquivo."""
    corpo = req.read().decode("utf-8", "replace")
    out: dict[str, Any] = {}
    for parte in corpo.split("--" + req.headers["content-type"].split("boundary=")[1]):
        if 'name="' in parte and "filename=" not in parte:
            nome = parte.split('name="', 1)[1].split('"', 1)[0]
            out[nome] = parte.split("\r\n\r\n", 1)[1].rsplit("\r\n", 1)[0]
    return out


@pytest.mark.parametrize(("env", "host", "modelo"), [
    ("GROQ_API_KEY", "api.groq.com", "whisper-large-v3-turbo"),
    ("OPENAI_API_KEY", "api.openai.com", "whisper-1"),
])
async def test_transcribe_envia_prompt_com_vocabulario(monkeypatch: pytest.MonkeyPatch, capturado: list[httpx.Request],
                                                       env: str, host: str, modelo: str) -> None:
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv(env, "chave-teste")
    assert await transcribe.transcribe(b"OggS...", "audio/ogg; codecs=opus", "pt-BR") == "Oi Huda"
    (req,) = capturado
    assert req.url.host == host and req.url.path.endswith("/audio/transcriptions")
    data = _campos(req)
    assert "Huda" in data["prompt"] and "Abu Dhabi" in data["prompt"] and "Burj Khalifa" in data["prompt"]
    assert data["prompt"] == transcribe.VOCABULARIO
    assert data["model"] == modelo and data["language"] == "pt"
