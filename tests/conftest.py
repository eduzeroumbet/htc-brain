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
