"""Rajada de mensagens = UMA resposta (teste real de 27/12/2026: duas mensagens seguidas, duas respostas contraditórias).

Funciona com os INBOUND_WORKERS consumidores do stream inbound (cada mensagem cai num worker) e com o Redis:

- janela por conversa (INBOUND_DEBOUNCE_SECONDS, padrão 8 s, contada da ÚLTIMA mensagem): cada mensagem é registrada e
  espera a janela; só o worker da última mensagem da conversa responde, com todas as mensagens ainda sem resposta.
- áudio em transcrição segura a janela: o canal marca `rajada:audio:<canal>:<usuário>` antes de transcrever e apaga
  depois de publicar (audio_em_transcricao). Enquanto houver marca, ninguém responde por aquele cliente.
- lock por conversa (`rajada:lock:<conversa>`, SET NX com token): uma resposta em preparo por vez. Mensagem que chega
  durante a geração entra no próximo turno; se chegou mensagem nova antes do envio, a resposta em preparo é descartada e
  quem responde é o worker da mensagem nova (que espera o lock e gera com tudo). Nunca duas respostas para o mesmo conjunto.
- avisos do sistema da mensagem que cedeu a vez (gatilho, MICE) passam para quem responde (guardar_notas / tomar_notas).

Redis fora do ar: segue sem lock (registra no log); o atendimento nunca para por isso.
"""
from __future__ import annotations

import asyncio
import json
import secrets
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import structlog

from brain.settings import get_settings

log = structlog.get_logger(__name__)

LOCK_KEY = "rajada:lock:{conv}"
AUDIO_KEY = "rajada:audio:{canal}:{usuario}"
NOTAS_KEY = "rajada:notas:{conv}"
LOCK_TTL_S = 330            # acima do timeout do consultor (240 s) + ferramentas; lock órfão some sozinho
LOCK_WAIT_MAX_S = 340       # espera máxima por outra resposta em preparo na mesma conversa
LOCK_POLL_S = 0.5
AUDIO_TTL_S = 180           # marca de áudio órfã (worker caiu no meio da transcrição) some sozinha
AUDIO_WAIT_MAX_S = 90       # nunca segura o cliente mais que isso por um áudio
AUDIO_POLL_S = 1.0
NOTAS_TTL_S = 900

# libera só o próprio lock (outro worker pode ter assumido depois de o TTL vencer)
_RELEASE_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


def _redis() -> Any:
    """Cliente Redis (os testes trocam por um dublê em memória, tests/conftest.py)."""
    from brain.core import bus
    return bus.client()


async def _sleep(segundos: float) -> None:
    await asyncio.sleep(segundos)


def janela_s() -> float:
    try:
        return max(0.0, float(get_settings().inbound_debounce_s))
    except Exception:  # noqa: BLE001
        return 8.0


def _audio_key(canal: str, usuario: str) -> str:
    return AUDIO_KEY.format(canal=canal, usuario=usuario)


# ───────────────────────── áudio em transcrição ─────────────────────────

@asynccontextmanager
async def audio_em_transcricao(canal: str, usuario: str | None) -> AsyncIterator[None]:
    """Marca o cliente como "mandando áudio" do início da transcrição até a publicação no stream (o `with` envolve as duas).
    Contador: dois áudios seguidos somam. Redis fora: segue sem marca."""
    key = _audio_key(canal, str(usuario or ""))
    marcado = False
    if usuario:
        try:
            r = _redis()
            await r.incr(key)
            await r.expire(key, AUDIO_TTL_S)
            marcado = True
        except Exception as exc:  # noqa: BLE001
            log.debug("rajada_audio_mark_failed", error=type(exc).__name__)
    try:
        yield
    finally:
        if marcado:
            try:
                r = _redis()
                if int(await r.decr(key)) <= 0:
                    await r.delete(key)
            except Exception as exc:  # noqa: BLE001
                log.debug("rajada_audio_unmark_failed", error=type(exc).__name__)


async def audio_pendente(canal: str, usuario: str | None) -> bool:
    if not usuario:
        return False
    try:
        v = await _redis().get(_audio_key(canal, str(usuario)))
        return int(v or 0) > 0
    except Exception as exc:  # noqa: BLE001
        log.debug("rajada_audio_read_failed", error=type(exc).__name__)
        return False


async def esperar_audio(canal: str, usuario: str | None, maximo_s: float = AUDIO_WAIT_MAX_S) -> float:
    """Espera o áudio em transcrição desse cliente terminar (no máximo `maximo_s`). Devolve quanto esperou."""
    esperou = 0.0
    while esperou < maximo_s and await audio_pendente(canal, usuario):
        await _sleep(AUDIO_POLL_S)
        esperou += AUDIO_POLL_S
    return esperou


# ───────────────────────── lock por conversa ─────────────────────────

async def adquirir(conversation_id: str, espera_max_s: float = LOCK_WAIT_MAX_S) -> str | None:
    """Pega o lock da conversa, esperando outra resposta em preparo terminar. Devolve o token (para liberar) ou None
    (Redis fora: segue sem lock). Passou da espera máxima: segue mesmo assim (o lock velho já teria vencido)."""
    token = secrets.token_hex(8)
    key = LOCK_KEY.format(conv=conversation_id)
    inicio = time.monotonic()
    esperas = 0
    while True:
        try:
            if await _redis().set(key, token, nx=True, ex=LOCK_TTL_S):
                if esperas:
                    log.info("rajada_lock_waited", conversation=str(conversation_id)[:8], polls=esperas)
                return token
        except Exception as exc:  # noqa: BLE001
            log.warning("rajada_lock_unavailable", error=type(exc).__name__)
            return None
        esperas += 1
        if esperas * LOCK_POLL_S >= espera_max_s or time.monotonic() - inicio >= espera_max_s:
            log.warning("rajada_lock_timeout", conversation=str(conversation_id)[:8])
            return None
        await _sleep(LOCK_POLL_S)


async def liberar(conversation_id: str, token: str | None) -> None:
    if not token:
        return
    try:
        await _redis().eval(_RELEASE_LUA, 1, LOCK_KEY.format(conv=conversation_id), token)
    except Exception as exc:  # noqa: BLE001
        log.debug("rajada_lock_release_failed", error=type(exc).__name__)


# ───────────────────────── avisos de quem cedeu a vez ─────────────────────────

async def guardar_notas(conversation_id: str, notas: list[str]) -> None:
    """A mensagem cedeu a vez a uma mais nova: os avisos do sistema dela (gatilho, MICE) vão para quem responder."""
    notas = [n for n in notas or [] if n]
    if not notas:
        return
    try:
        r = _redis()
        key = NOTAS_KEY.format(conv=conversation_id)
        await r.rpush(key, *[json.dumps(n, ensure_ascii=False) for n in notas])
        await r.expire(key, NOTAS_TTL_S)
    except Exception as exc:  # noqa: BLE001
        log.debug("rajada_notes_save_failed", error=type(exc).__name__)


async def tomar_notas(conversation_id: str) -> list[str]:
    try:
        r = _redis()
        key = NOTAS_KEY.format(conv=conversation_id)
        itens = await r.lrange(key, 0, -1)
        if itens:
            await r.delete(key)
        return [json.loads(i) for i in itens or []]
    except Exception as exc:  # noqa: BLE001
        log.debug("rajada_notes_take_failed", error=type(exc).__name__)
        return []
