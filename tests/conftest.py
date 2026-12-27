"""Testes do cérebro: `pip install -e '.[dev]' && pytest tests`.

Os testes de banco (test_consent_db.py) só rodam com HTC_TEST_DATABASE_URL apontando para um Postgres 16 descartável
(com pgvector); eles aplicam db/migrations ali. Nunca aponte para produção.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("ANTHROPIC_API_KEY", "x")
os.environ.setdefault("DATABASE_URL", os.environ.get("HTC_TEST_DATABASE_URL", "postgresql://x:x@localhost/x"))
os.environ.setdefault("REDIS_URL", "redis://localhost")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def voz_sem_redis(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Preferência de áudio e idioma do contato (brain/core/voice.py) num dict por teste: o consultor chama decidir_voz em
    toda resposta do WhatsApp e nenhum teste pode tocar um Redis de verdade."""
    from brain.core import voice
    store: dict[str, str] = {}

    async def fake(op: str, *args: object, **kwargs: object) -> object:
        if op == "get":
            return store.get(str(args[0]))
        if op == "set":
            store[str(args[0])] = str(args[1])
            return True
        if op == "delete":
            return 1 if store.pop(str(args[0]), None) is not None else 0
        return None

    monkeypatch.setattr(voice, "_redis", fake)
    return store


class RedisRajada:
    """Dublê em memória do Redis usado por brain/core/rajada.py (lock por conversa, marca de áudio, notas de quem cedeu a vez)."""

    def __init__(self) -> None:
        self.kv: dict[str, object] = {}

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool:
        if nx and key in self.kv:
            return False
        self.kv[key] = value
        return True

    async def get(self, key: str) -> object:
        return self.kv.get(key)

    async def incr(self, key: str) -> int:
        self.kv[key] = int(self.kv.get(key) or 0) + 1  # type: ignore[call-overload]
        return int(self.kv[key])  # type: ignore[call-overload]

    async def decr(self, key: str) -> int:
        self.kv[key] = int(self.kv.get(key) or 0) - 1  # type: ignore[call-overload]
        return int(self.kv[key])  # type: ignore[call-overload]

    async def expire(self, key: str, seconds: int) -> bool:
        return key in self.kv

    async def delete(self, *keys: str) -> int:
        return sum(1 for k in keys if self.kv.pop(k, None) is not None)

    async def eval(self, script: str, numkeys: int, key: str, token: str) -> int:   # só o _RELEASE_LUA
        if self.kv.get(key) == token:
            del self.kv[key]
            return 1
        return 0

    async def rpush(self, key: str, *values: str) -> int:
        lista = self.kv.setdefault(key, [])
        lista.extend(values)  # type: ignore[union-attr]
        return len(lista)  # type: ignore[arg-type]

    async def lrange(self, key: str, start: int, end: int) -> list[str]:
        lista = list(self.kv.get(key) or [])  # type: ignore[call-overload]
        return lista[start:] if end == -1 else lista[start:end + 1]


@pytest.fixture(autouse=True)
def rajada_sem_redis(monkeypatch: pytest.MonkeyPatch) -> RedisRajada:
    """Rajada (brain/core/rajada.py) num Redis em memória por teste: o consultor pega o lock da conversa em toda resposta e
    nenhum teste pode tocar um Redis de verdade."""
    from brain.core import rajada
    fake = RedisRajada()
    monkeypatch.setattr(rajada, "_redis", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def voz_sem_rede(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nota de voz sem rede: o roteiro de fala (LLM) não roda (vale o texto_falado) e a ElevenLabs fica sem chave (vai à
    OpenAI, que os testes simulam). Os testes do roteiro e da ElevenLabs (test_huda_voz_eleven.py) religam cada um."""
    from brain.core import voice

    async def sem_roteiro(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(voice, "roteiro_de_fala", sem_roteiro)
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
