"""WhatsApp da Huda num TELEFONE (WhatsApp Web multi-device via Evolution API v2 / Baileys). Webhook de entrada + envio.

Liga com WA_TRANSPORT=phone (padrão: cloud = brain/channels/whatsapp.py, que continua no código). O inbound sai no MESMO
formato do canal da Cloud API (channel "whatsapp"), então a Huda responde pelo mesmo pipeline, persona e regras.
A trava do Brasil (WA_BR_DELIVERY_ENABLED / 130497) é da Cloud API e não vale aqui (delivery_failures.br_paused).

Evolution: base EVOLUTION_URL, instância EVOLUTION_INSTANCE, header `apikey` = EVOLUTION_API_KEY.
Evolution → cérebro: POST /webhooks/evolution com EVOLUTION_WEBHOOK_TOKEN (header X-Evolution-Token ou ?token=).
Guia: docs/WHATSAPP_TELEFONE.md.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import re
import secrets
import time
from typing import Any
from urllib.parse import quote

import httpx
import structlog

from brain.channels.whatsapp import AUDIO_FALLBACK, referral_de_anuncio
from brain.core import bus
from brain.core.retry import TransientError, http_failure
from brain.settings import get_settings

log = structlog.get_logger(__name__)

TEXT_LIMIT = 4096
UPSERT_EVENTS = ("messages.upsert",)
STATE_KEY = "wa_phone:connection"          # Redis: último estado da conexão e último QR (tela do dashboard)
TRANSPORT_KEY = "wa_phone:transport"       # Redis, sem expiração: transporte escolhido no painel; vence WA_TRANSPORT
TRANSPORTS = ("cloud", "phone")
VIA_KEY = "wa_phone:via:{digits}"         # Redis, por número: cliente escreveu pelo telefone → responde pelo telefone
VIA_TTL_S = 30 * 24 * 3600                 # 30 dias, renovado a cada inbound do Evolution; inbound pela Cloud apaga
WEBHOOK_EVENTS = ["MESSAGES_UPSERT", "CONNECTION_UPDATE", "QRCODE_UPDATED"]
BRAIN_WEBHOOK_URL = "http://brain:8000/webhooks/evolution"   # serviço brain na rede do compose (uvicorn --port 8000)
IGNORED_TYPES = {"protocolMessage", "senderKeyDistributionMessage", "messageContextInfo", "ephemeralMessage"}
_estado: dict[str, Any] = {}               # cópia em memória (Redis fora do ar não apaga a tela)
_transporte: dict[str, str] = {}           # última escolha do painel lida/gravada (Redis fora do ar não volta ao ambiente)


class TelefoneDesconectado(Exception):
    """Transporte "phone" pedido com a instância fora do estado "open"."""


def phone_transport() -> bool:
    """Só o ambiente (WA_TRANSPORT). O transporte efetivo, que considera a escolha do painel, é effective_transport()."""
    return get_settings().wa_transport.strip().lower() == "phone"


async def effective_transport() -> tuple[str, str]:
    """(transporte, origem): escolha gravada pelo painel no Redis → ("…", "painel"); senão WA_TRANSPORT → ("…", "ambiente")."""
    try:
        raw = await bus.client().get(TRANSPORT_KEY)
        if raw in TRANSPORTS:
            _transporte["valor"] = raw
        else:
            _transporte.pop("valor", None)
    except Exception as exc:  # noqa: BLE001 — Redis fora: fica a última escolha conhecida
        log.debug("wa_transport_read_failed", error=type(exc).__name__)
    if _transporte.get("valor"):
        return _transporte["valor"], "painel"
    return ("phone" if phone_transport() else "cloud"), "ambiente"


async def is_phone() -> bool:
    return (await effective_transport())[0] == "phone"


def via_key(number: Any) -> str:
    return VIA_KEY.format(digits=_digits(number))


async def _mark_via_phone(number: str) -> None:
    """Marca de origem: o cliente falou pelo telefone pareado. Redis fora não derruba o inbound."""
    try:
        await bus.client().set(via_key(number), "phone", ex=VIA_TTL_S)
    except Exception as exc:  # noqa: BLE001
        log.debug("wa_phone_via_write_failed", error=type(exc).__name__)


async def route_phone(to: str | None) -> bool:
    """Responde pelo canal de origem: True se o transporte global é phone OU se o número tem a marca wa_phone:via:<dígitos>
    (o cliente escreveu pelo telefone). Redis fora: só o transporte global."""
    if await is_phone():
        return True
    if not _digits(to):
        return False
    try:
        return await bus.client().get(via_key(to)) == "phone"
    except Exception as exc:  # noqa: BLE001
        log.debug("wa_phone_via_read_failed", error=type(exc).__name__)
        return False


async def set_transport(transport: str) -> dict[str, Any]:
    """Escolha do painel (HTC OS / dashboard), persistente no Redis. "phone" só com a instância no estado "open"
    (senão TelefoneDesconectado); ao gravar "phone" roda a configuração idempotente da instância e do webhook.
    Erro do Redis ao gravar sobe para a rota."""
    if transport not in TRANSPORTS:
        raise ValueError(f"transporte inválido: {transport}")
    if transport == "phone" and await live_state() != "open":
        raise TelefoneDesconectado
    await bus.client().set(TRANSPORT_KEY, transport)
    _transporte["valor"] = transport
    log.info("wa_transport_set", transport=transport)
    out: dict[str, Any] = {"transport": transport, "transport_source": "painel"}
    if transport == "phone":
        out["setup_ok"] = await ensure_instance(attempts=1)
    return out


def verify_token(header: str | None, query: str | None) -> bool:
    """Token do webhook (header X-Evolution-Token OU ?token=), tempo constante. Sem token configurado = recusa tudo."""
    secret = get_settings().evolution_webhook_token
    if not secret:
        return False
    ok = False
    for cand in (header, query):
        if cand and secrets.compare_digest(cand.encode(), secret.encode()):
            ok = True
    return ok


def _digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value or "").split("@", 1)[0].split(":", 1)[0])


def _base() -> str:
    return get_settings().evolution_url.rstrip("/")


def _instance() -> str:
    return quote(get_settings().evolution_instance, safe="")


def _client(timeout: float = 20) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout, headers={"apikey": get_settings().evolution_api_key})


def _event_name(payload: dict[str, Any]) -> str:
    """"messages.upsert" e "MESSAGES_UPSERT" (webhook por evento) → "messages.upsert"."""
    return str(payload.get("event") or "").strip().lower().replace("_", ".")


# ───────────────────────── entrada ─────────────────────────

def _ignored_jid(jid: str) -> bool:
    return not jid or jid.endswith(("@g.us", "@broadcast", "@newsletter")) or jid.startswith("status@")


def _sender_jid(key: dict[str, Any]) -> str | None:
    """JID do cliente. Endereçamento LID (@lid) não é telefone: usa o número que a Evolution manda junto, se houver."""
    jid = str(key.get("remoteJid") or "")
    if jid.endswith("@lid"):
        alt = key.get("remoteJidAlt") or key.get("senderPn")
        return str(alt) if alt else None
    return jid


def _unwrap(message: dict[str, Any]) -> dict[str, Any]:
    """Mensagens temporárias, de visualização única e documento com legenda vêm embrulhadas."""
    for wrapper in ("ephemeralMessage", "viewOnceMessage", "viewOnceMessageV2", "documentWithCaptionMessage"):
        inner = (message.get(wrapper) or {}).get("message")
        if isinstance(inner, dict):
            return {**{k: v for k, v in message.items() if k != wrapper}, **_unwrap(inner)}
    return message


def _message_type(data: dict[str, Any], message: dict[str, Any]) -> str:
    mt = str(data.get("messageType") or "")
    if mt and mt in message:
        return mt
    for k in message:
        if k not in IGNORED_TYPES and k not in ("base64", "mediaUrl"):
            return k
    return mt


def _context_infos(data: dict[str, Any], message: dict[str, Any]) -> list[dict[str, Any]]:
    out = [data.get("contextInfo")]
    out += [v.get("contextInfo") for v in message.values() if isinstance(v, dict)]
    return [c for c in out if isinstance(c, dict)]


def referral_from_context(data: dict[str, Any], message: dict[str, Any]) -> dict[str, Any] | None:
    """Click to WhatsApp no telefone: contextInfo.externalAdReply / conversionSource / ctwa → mesmo formato de
    whatsapp.referral_de_anuncio (leads.ad_referral)."""
    for ctx in _context_infos(data, message):
        ad = ctx.get("externalAdReply") if isinstance(ctx.get("externalAdReply"), dict) else {}
        source = " ".join(str(ctx.get(k) or "") for k in ("conversionSource", "entryPointConversionSource",
                                                          "entryPointConversionApp")).lower()
        is_ad = (str(ad.get("sourceType") or "").lower() == "ad" or bool(ad.get("ctwaClid"))
                 or "ctwa" in source or "ads" in source or "_ad" in source)
        if not is_ad:
            continue
        r = referral_de_anuncio({"referral": {
            "source_type": "ad", "source_id": ad.get("sourceId"), "source_url": ad.get("sourceUrl"),
            "headline": ad.get("title"), "ctwa_clid": ad.get("ctwaClid") or ctx.get("ctwaClid")}})
        if r:
            return r
    return None


def _media_base64(data: dict[str, Any], message: dict[str, Any]) -> str | None:
    """webhook_base64: a Evolution manda a mídia em data.message.base64 (algumas versões em data.base64)."""
    b64 = message.get("base64") or data.get("base64")
    return b64 if isinstance(b64, str) and b64 else None


def _b64decode(value: str) -> bytes | None:
    try:
        return base64.b64decode(value.split(",", 1)[1] if value.startswith("data:") else value, validate=False)
    except (binascii.Error, ValueError):
        return None


async def _download_audio(message_id: str | None) -> tuple[bytes, str] | None:
    """Sem base64 no webhook: pede à Evolution (POST /chat/getBase64FromMediaMessage/{instance})."""
    if not message_id or not get_settings().evolution_api_key:
        return None
    try:
        async with _client(timeout=30) as c:
            r = await c.post(f"{_base()}/chat/getBase64FromMediaMessage/{_instance()}",
                             json={"message": {"key": {"id": message_id}}, "convertToMp4": False})
        if r.status_code >= 400:
            log.warning("wa_phone_media_download_failed", status=r.status_code)
            return None
        body = r.json()
        raw = _b64decode(str(body.get("base64") or ""))
        return (raw, str(body.get("mimetype") or "audio/ogg")) if raw else None
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("wa_phone_media_download_failed", error=type(exc).__name__)
        return None


async def _audio_text(data: dict[str, Any], message: dict[str, Any], message_id: str | None, number: str | None = None) -> str:
    from brain.core import transcribe
    audio = message.get("audioMessage") or {}
    got: tuple[bytes, str] | None = None
    b64 = _media_base64(data, message)
    if b64:
        raw = _b64decode(b64)
        got = (raw, str(audio.get("mimetype") or "audio/ogg")) if raw else None
    if not got:
        got = await _download_audio(message_id)
    hint = None
    if got and number:
        try:
            hint = await transcribe.language_hint(bus.client(), number)   # idioma gravado do contato (30 dias)
        except Exception as exc:  # noqa: BLE001
            log.debug("wa_phone_lang_hint_failed", error=type(exc).__name__)
    transcript = await transcribe.audio_bytes_to_text(got[0], got[1], hint) if got else None
    return f"[áudio do cliente, transcrito] {transcript}" if transcript else AUDIO_FALLBACK


async def normalize(data: dict[str, Any]) -> dict[str, Any] | None:
    """Um data de messages.upsert → evento inbound padrão (o mesmo do canal da Cloud API) ou None se for ignorado."""
    key = data.get("key") or {}
    if key.get("fromMe"):
        return None
    jid = _sender_jid(key)
    if jid is None:
        log.warning("wa_phone_lid_sem_numero", message_id=key.get("id"))
        return None
    if _ignored_jid(jid):
        return None
    number = _digits(jid)
    message = _unwrap(data.get("message") or {})
    if not number or not message:
        return None
    mt = _message_type(data, message)
    if mt in IGNORED_TYPES:
        return None
    body = message.get(mt) if isinstance(message.get(mt), dict) else {}
    media: str | None = None
    if mt == "conversation":
        text = str(message.get("conversation") or "")
    elif mt == "extendedTextMessage":
        text = str(body.get("text") or "")
    elif mt == "audioMessage":
        text = await _audio_text(data, message, key.get("id"), number)
        media = body.get("url")
    elif mt in ("imageMessage", "videoMessage", "documentMessage"):
        kind = mt.removesuffix("Message")
        media = body.get("url")
        text = str(body.get("caption") or "") or f"[{kind} recebido]"
    elif mt in ("buttonsResponseMessage", "templateButtonReplyMessage", "listResponseMessage"):
        text = str(body.get("selectedDisplayText") or body.get("title") or "")
    elif mt in ("locationMessage", "liveLocationMessage"):
        text = f"[location] {body.get('degreesLatitude')},{body.get('degreesLongitude')}"
    else:
        text = f"[{mt.removesuffix('Message') or 'unknown'}]"
    inbound: dict[str, Any] = {
        "channel": "whatsapp", "channel_user_id": number, "display_name": data.get("pushName") or None,
        "phone": f"+{number}", "text": text, "media_url": media, "message_id": key.get("id"),
    }
    if mt == "audioMessage":
        inbound["audio"] = True   # o cliente falou: a Huda responde em nota de voz (brain/core/voice.py)
    referral = referral_from_context(data, message)
    if referral:
        inbound["referral"] = referral
    return inbound


async def handle_webhook(payload: dict[str, Any]) -> int:
    """Evento da Evolution. Mensagens viram inbound no bus; conexão e QR atualizam o estado da tela. Retorna quantas publicou."""
    event = _event_name(payload)
    data = payload.get("data")
    if event == "connection.update":
        await _on_connection(data if isinstance(data, dict) else {})
        return 0
    if event == "qrcode.updated":
        await _on_qrcode(data if isinstance(data, dict) else {})
        return 0
    if event not in UPSERT_EVENTS:
        log.debug("wa_phone_event_ignored", evolution_event=event)  # "event" é o nome reservado do structlog: passava duas vezes e levantava TypeError
        return 0
    items = data if isinstance(data, list) else (data.get("messages") if isinstance(data, dict) and
                                                  isinstance(data.get("messages"), list) else [data])
    n = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        async with _marca_audio(item):   # áudio em transcrição segura a janela da rajada (brain/core/rajada.py)
            inbound = await normalize(item)
            if inbound:
                inbound["transport"] = "phone"          # a resposta volta pelo mesmo WhatsApp (route_phone)
                await _mark_via_phone(inbound["channel_user_id"])
                await bus.publish(bus.INBOUND, inbound)
                n += 1
    return n


def _marca_audio(data: dict[str, Any]) -> Any:
    """Áudio de cliente: marca "em transcrição" até ir para o stream (rajada.audio_em_transcricao). Outros: sem marca."""
    try:
        key = data.get("key") or {}
        message = _unwrap(data.get("message") or {})
        jid = None if key.get("fromMe") else _sender_jid(key)
        if jid and not _ignored_jid(jid) and message and _message_type(data, message) == "audioMessage":
            from brain.core import rajada
            return rajada.audio_em_transcricao("whatsapp", _digits(jid))
    except Exception as exc:  # noqa: BLE001 — a marca é só otimização: nunca derruba o inbound
        log.debug("wa_phone_audio_mark_skipped", error=type(exc).__name__)
    return contextlib.nullcontext()


# ───────────────────────── estado da conexão (tela do dashboard) ─────────────────────────

async def get_state() -> dict[str, Any]:
    try:
        raw = await bus.client().get(STATE_KEY)
        if raw:
            _estado.update(json.loads(raw))
    except Exception as exc:  # noqa: BLE001 — Redis fora: fica a cópia em memória
        log.debug("wa_phone_state_read_failed", error=type(exc).__name__)
    return dict(_estado)


async def _save_state(**fields: Any) -> dict[str, Any]:
    current = await get_state()
    current.update(fields, updated_at=time.time())
    _estado.update(current)
    try:
        await bus.client().set(STATE_KEY, json.dumps(current, default=str))
    except Exception as exc:  # noqa: BLE001
        log.warning("wa_phone_state_write_failed", error=type(exc).__name__)
    return current


async def _on_connection(data: dict[str, Any]) -> None:
    state = str(data.get("state") or data.get("connection") or "").lower()
    if not state:
        return
    previous = (await get_state()).get("state")
    fields: dict[str, Any] = {"state": state}
    if data.get("wuid"):
        fields["number"] = _digits(data["wuid"])
    if data.get("profileName"):
        fields["profile_name"] = data["profileName"]
    atual = await get_state()
    if state == "open":
        fields.update(qr=None, pairing_code=None, down_since=None, down_alerted=False)
    elif not atual.get("down_since"):
        fields.update(down_since=time.time(), down_alerted=False)   # começo da queda: o monitor conta 5 min daqui
    await _save_state(**fields)
    log.info("wa_phone_connection", state=state, previous=previous, reason=data.get("statusReason"))
    if state == "open" and atual.get("down_alerted"):
        await _avisar_conexao(voltou=True, desde=atual.get("down_since"), estado=previous)
    if state == "close" and previous != "close":
        await bus.publish(bus.ALERTS, {
            "kind": "channel", "severity": "high",
            "text": "WhatsApp da Huda (telefone) desconectou. Abra o dashboard → WhatsApp no telefone e reconecte "
                    f"(motivo: {data.get('statusReason') or 'não informado'})."})


QUEDA_ALERTA_S = 5 * 60   # conexão fora de "open" por mais que isto → 1 alerta ao HTC OS (por queda) e aviso na volta


async def verificar_conexao(agora: float | None = None) -> bool:
    """Scheduler, a cada minuto. A instância (site e cartão mandam o cliente para esse número) está fora de "open" há mais
    de QUEDA_ALERTA_S e a queda ainda não foi alertada → 1 alerta. True = alertou agora. Nunca levanta exceção."""
    try:
        st = await get_state()
        desde = st.get("down_since")
        if not st.get("state") or st["state"] == "open" or not desde or st.get("down_alerted"):
            return False
        if (agora if agora is not None else time.time()) - float(desde) < QUEDA_ALERTA_S:
            return False
        await _save_state(down_alerted=True)   # marca antes de enviar: falha no envio não vira alerta repetido
        await _avisar_conexao(voltou=False, desde=desde, estado=st["state"])
        return True
    except Exception as exc:  # noqa: BLE001
        log.error("wa_phone_monitor_failed", error=f"{type(exc).__name__}: {exc}"[:200])
        return False


async def _avisar_conexao(*, voltou: bool, desde: Any, estado: str | None) -> None:
    """Alerta (queda > 5 min) ou aviso de volta: HTC OS (htc_os_outbox, evento de alerta do sistema) e stream de alertas."""
    from brain.integrations import htc_os   # import tardio: htc_os importa o banco
    s = get_settings()
    numero = _digits(s.huda_phone_number) or (await get_state()).get("number") or ""
    minutos = max(0, int((time.time() - float(desde)) // 60)) if desde else None
    instancia = s.evolution_instance
    if voltou:
        texto = f"WhatsApp da Huda (instância '{instancia}') reconectou" + (f" depois de {minutos} min fora." if minutos is not None else ".")
    else:
        texto = (f"WhatsApp da Huda (instância '{instancia}') fora do ar há {minutos} min (estado '{estado}'). Clientes do site e do "
                 "cartão não recebem resposta. Abra o dashboard → WhatsApp no telefone e reconecte.")
    log.warning("wa_phone_down_alert", voltou=voltou, state=estado, minutes=minutos)
    if htc_os.enabled():   # HTC_OS_URL vazio = integração desligada (nada vai à fila)
        await htc_os.publicar(htc_os.montar_alerta_sistema(
            f"wa_phone_{'up' if voltou else 'down'}:{instancia}:{int(float(desde or 0))}", texto, numero=numero,
            trigger="wa_phone_disconnected", severity="low" if voltou else "high", resolvido=voltou))
    if voltou:   # a queda já teve o aviso imediato no stream de alertas ("desconectou", _on_connection); a volta fecha o ciclo
        await bus.publish(bus.ALERTS, {"kind": "channel", "severity": "low", "text": texto})


async def _on_qrcode(data: dict[str, Any]) -> None:
    qr = data.get("qrcode") if isinstance(data.get("qrcode"), dict) else data
    await _save_state(qr=qr.get("base64"), pairing_code=qr.get("pairingCode"), state="connecting")


# ───────────────────────── Evolution: instância, QR, código de pareamento ─────────────────────────

async def _get_json(c: httpx.AsyncClient, path: str) -> Any:
    r = await c.get(f"{_base()}{path}")
    if r.status_code >= 400:
        raise http_failure("evolution", r.status_code)
    return r.json()


def _instance_names(found: Any) -> set[str]:
    """Nomes das instâncias na resposta de /instance/fetchInstances (formatos v2 antigo e novo)."""
    return {str((i.get("instance", i) if isinstance(i, dict) else {}).get("instanceName")
                or (i.get("name") if isinstance(i, dict) else "")) for i in found or []}


async def live_state() -> str | None:
    """Estado da instância agora na Evolution ("open", "connecting", "close"…); None se não der para saber."""
    if not get_settings().evolution_api_key:
        return None
    try:
        async with _client(timeout=15) as c:
            st = await _get_json(c, f"/instance/connectionState/{_instance()}")
        return ((st or {}).get("instance") or {}).get("state")
    except Exception as exc:  # noqa: BLE001
        log.warning("wa_phone_state_failed", error=type(exc).__name__)
        return None


async def connection_status() -> dict[str, Any]:
    """Estado para a tela: o que a Evolution diz agora (estado, número) + último QR, sem nunca levantar.
    Com transporte efetivo "phone" e a instância ausente, roda a configuração idempotente (instância + webhook)."""
    s = get_settings()
    transport, source = await effective_transport()
    out: dict[str, Any] = {"transport": transport, "transport_source": source, "instance": s.evolution_instance,
                           "huda_phone_number": s.huda_phone_number, "configured": bool(s.evolution_api_key)}
    saved = await get_state()
    out.update(state=saved.get("state"), number=saved.get("number"), profile_name=saved.get("profile_name"),
               qr=saved.get("qr"), updated_at=saved.get("updated_at"))
    if not s.evolution_api_key:
        return out
    try:
        async with _client(timeout=15) as c:
            found: Any = None
            try:
                found = await _get_json(c, f"/instance/fetchInstances?instanceName={_instance()}")
            except Exception as exc:  # noqa: BLE001 — sem a lista não dá para afirmar que a instância falta
                log.debug("wa_phone_fetch_instance_failed", error=type(exc).__name__)
            if transport == "phone" and found is not None and s.evolution_instance not in _instance_names(found):
                out["setup_ok"] = await ensure_instance(attempts=1)
            st = await _get_json(c, f"/instance/connectionState/{_instance()}")
            out["state"] = ((st or {}).get("instance") or {}).get("state") or out["state"]
            try:
                inst = next((i for i in (found or []) if isinstance(i, dict)), {})
                inst = inst.get("instance", inst)
                if inst.get("ownerJid") or inst.get("owner"):
                    out["number"] = _digits(inst.get("ownerJid") or inst.get("owner"))
                out["profile_name"] = inst.get("profileName") or out["profile_name"]
            except Exception as exc:  # noqa: BLE001 — número é só exibição
                log.debug("wa_phone_fetch_instance_failed", error=type(exc).__name__)
            if out["state"] != "open":
                qr = await _get_json(c, f"/instance/connect/{_instance()}")
                if isinstance(qr, dict) and qr.get("base64"):
                    out["qr"] = qr["base64"]
                    await _save_state(qr=qr["base64"])
            else:
                out["qr"] = None
        out["error"] = None
    except Exception as exc:  # noqa: BLE001 — a tela mostra o erro, não cai
        out["error"] = f"Evolution indisponível ({type(exc).__name__})"
        log.warning("wa_phone_status_failed", error=type(exc).__name__)
    return out


async def pairing_code(number: str) -> dict[str, Any]:
    """Código de pareamento de 8 caracteres (Aparelhos conectados → Conectar com número de telefone)."""
    digits = _digits(number)
    if not 8 <= len(digits) <= 15:
        raise ValueError("número inválido: informe com DDI, só dígitos (ex.: 5511999998888)")
    async with _client(timeout=20) as c:
        body = await _get_json(c, f"/instance/connect/{_instance()}?number={digits}")
    code = (body or {}).get("pairingCode") if isinstance(body, dict) else None
    await _save_state(pairing_code=code, qr=(body or {}).get("base64") if isinstance(body, dict) else None)
    return {"pairing_code": code}


async def restart() -> dict[str, Any]:
    """Reinicia a conexão da instância (não apaga instância nem desconecta o aparelho)."""
    async with _client(timeout=20) as c:
        r = await c.post(f"{_base()}/instance/restart/{_instance()}")
    if r.status_code >= 400:
        raise http_failure("evolution", r.status_code)
    log.info("wa_phone_restart")
    return {"ok": True}


def webhook_url() -> str:
    return f"{BRAIN_WEBHOOK_URL}?token={quote(get_settings().evolution_webhook_token, safe='')}"


async def ensure_instance(attempts: int = 6, wait_s: float = 10.0) -> bool:
    """Transporte efetivo "phone" (partida, escolha no painel ou status sem instância): cria a instância se não existir
    e aponta o webhook dela para o cérebro. Idempotente; tenta algumas vezes (a Evolution pode subir depois do cérebro);
    falha só loga."""
    s = get_settings()
    if not (s.evolution_api_key and await is_phone()):
        return False
    if not s.evolution_webhook_token:
        log.error("wa_phone_setup_sem_webhook_token")
    for attempt in range(1, attempts + 1):
        try:
            async with _client(timeout=20) as c:
                r = await c.get(f"{_base()}/instance/fetchInstances", params={"instanceName": s.evolution_instance})
                found = r.json() if r.status_code < 400 else []
                if s.evolution_instance not in _instance_names(found):
                    r = await c.post(f"{_base()}/instance/create", json={
                        "instanceName": s.evolution_instance, "integration": "WHATSAPP-BAILEYS", "qrcode": True,
                        "rejectCall": False, "groupsIgnore": True, "alwaysOnline": False, "readMessages": False})
                    if r.status_code >= 400 and "already in use" not in r.text:
                        raise http_failure("evolution create", r.status_code)
                    log.info("wa_phone_instance_created", instance=s.evolution_instance)
                r = await c.post(f"{_base()}/webhook/set/{_instance()}", json={"webhook": {
                    "enabled": True, "url": webhook_url(), "byEvents": False, "base64": True, "events": WEBHOOK_EVENTS}})
                if r.status_code >= 400:
                    raise http_failure("evolution webhook", r.status_code)
            log.info("wa_phone_setup_ok", instance=s.evolution_instance)
            return True
        except Exception as exc:  # noqa: BLE001 — nunca derruba o cérebro
            log.error("wa_phone_setup_failed", attempt=attempt, error=f"{type(exc).__name__}: {exc}"[:200])
            if attempt < attempts:
                await asyncio.sleep(wait_s)
    return False


# ───────────────────────── envio ─────────────────────────

def split_text(text: str, limit: int = TEXT_LIMIT) -> list[str]:
    """Partes de até `limit` caracteres, cortando de preferência em quebra de linha ou espaço."""
    text = text or ""
    parts: list[str] = []
    while len(text) > limit:
        cut = max(text.rfind("\n", 0, limit), text.rfind(" ", 0, limit))
        cut = cut if cut > limit // 2 else limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text or not parts:
        parts.append(text)
    return parts


async def _typing(c: httpx.AsyncClient, number: str) -> None:
    """"Digitando..." curto antes da resposta; falhou, segue sem."""
    try:
        await c.post(f"{_base()}/chat/sendPresence/{_instance()}",
                     json={"number": number, "presence": "composing", "delay": 1200}, timeout=5)
    except Exception as exc:  # noqa: BLE001
        log.debug("wa_phone_presence_failed", error=type(exc).__name__)


async def _post(c: httpx.AsyncClient, path: str, body: dict[str, Any]) -> str | None:
    try:
        r = await c.post(f"{_base()}{path}", json=body)
    except (httpx.TimeoutException, httpx.TransportError) as exc:
        raise TransientError(f"whatsapp_phone {type(exc).__name__}") from None
    if r.status_code >= 400:
        # sem número e sem corpo no log (podem trazer dados do cliente)
        log.error("wa_phone_send_failed", status=r.status_code, path=path.split("/{", 1)[0].rsplit("/", 1)[0])
        raise http_failure("whatsapp_phone", r.status_code, r.headers.get("Retry-After"))
    try:
        return ((r.json() or {}).get("key") or {}).get("id")
    except (ValueError, AttributeError):
        return None


async def send(event: dict[str, Any]) -> str | None:
    """Texto (quebrado em partes de 4096) ou documento por URL. Template da Cloud API não existe no telefone:
    envia o texto equivalente (event["text"]) ou, sem texto, registra e não envia.
    4xx → PermanentError (sem retentativa); 5xx/429/timeout → TransientError (a fila retenta)."""
    to = _digits(event["channel_user_id"])
    text = str(event.get("text") or "")
    if event.get("template"):
        if not text:
            log.warning("wa_phone_template_sem_texto", lead_id=event.get("lead_id"), kind=event.get("kind"))
            return None
        log.info("wa_phone_template_como_texto", lead_id=event.get("lead_id"), kind=event.get("kind"))
    ids: list[str | None] = []
    async with _client() as c:
        await _typing(c, to)
        if event.get("document_url"):
            filename = event.get("filename", "cotacao.pdf")
            body = {"number": to, "mediatype": "document", "media": event["document_url"], "fileName": filename,
                    "caption": text[:1000]}
            if str(filename).lower().endswith(".pdf"):
                body["mimetype"] = "application/pdf"
            ids.append(await _post(c, f"/message/sendMedia/{_instance()}", body))
        elif event.get("image_url"):   # foto do item do catálogo (catalog.send_item_photos), legenda curta
            ids.append(await _post(c, f"/message/sendMedia/{_instance()}",
                                   {"number": to, "mediatype": "image", "media": event["image_url"], "caption": text[:1000]}))
        else:
            for part in split_text(text):
                ids.append(await _post(c, f"/message/sendText/{_instance()}", {"number": to, "text": part}))
    msg_id = next((i for i in ids if i), None)
    await bus.publish("delivery", {"channel": "whatsapp", "to": to, "id": msg_id})
    return msg_id


async def send_audio(to: str, audio: bytes) -> str | None:
    """Nota de voz pela Evolution v2: POST /message/sendWhatsAppAudio/{instance} com o áudio em base64 (Ogg/Opus do TTS).
    Esse endpoint manda como mensagem de voz (ptt); a conversão, se precisar, é da Evolution (o cérebro não tem ffmpeg).
    "Gravando áudio..." curto antes. Falha levanta (como send); quem chama (channels._whatsapp_voz) cai para o texto."""
    number = _digits(to)
    async with _client(timeout=60) as c:
        try:
            await c.post(f"{_base()}/chat/sendPresence/{_instance()}",
                         json={"number": number, "presence": "recording", "delay": 1500}, timeout=5)
        except Exception as exc:  # noqa: BLE001
            log.debug("wa_phone_presence_failed", error=type(exc).__name__)
        msg_id = await _post(c, f"/message/sendWhatsAppAudio/{_instance()}",
                             {"number": number, "audio": base64.b64encode(audio).decode()})
    await bus.publish("delivery", {"channel": "whatsapp", "to": number, "id": msg_id, "kind": "audio"})
    return msg_id
