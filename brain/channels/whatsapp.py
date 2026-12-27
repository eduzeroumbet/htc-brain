"""WhatsApp Cloud API (Meta). Webhook de entrada + envio (texto, documento, template fora da janela de 24h)."""
from __future__ import annotations

import contextlib
import hashlib
import hmac
from typing import Any

import httpx
import structlog

from brain.channels import delivery_failures
from brain.core import bus, db
from brain.core.retry import PermanentError, http_failure
from brain.settings import get_settings

log = structlog.get_logger(__name__)
GRAPH = "https://graph.facebook.com/v21.0"
AUDIO_FALLBACK = "[áudio recebido — transcrição indisponível: peça com jeito para escrever ou resuma o que entendeu]"

_unsigned_warned = False   # aviso de webhook sem assinatura: uma vez por processo


def verify_signature(body: bytes, signature_header: str | None) -> bool:
    s = get_settings()
    secret = s.wa_app_secret
    if not secret:
        # sem segredo não há como conferir: recusa, salvo WEBHOOK_ALLOW_UNSIGNED=true (aviso uma vez por processo)
        global _unsigned_warned
        if not s.webhook_allow_unsigned:
            return False
        if not _unsigned_warned:
            _unsigned_warned = True
            log.warning("webhook_unsigned_accepted", channel="whatsapp",
                        hint="defina o segredo do app e desligue WEBHOOK_ALLOW_UNSIGNED")
        return True
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(digest, signature_header.split("=", 1)[1])


def _restricted(errors: Any) -> bool:
    return delivery_failures.COUNTRY_RESTRICTED in delivery_failures.extract_error_codes({"errors": errors})


def referral_de_anuncio(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Click to WhatsApp: messages[].referral com source_type "ad" → origem de anúncio do lead (leads.ad_referral)."""
    r = msg.get("referral")
    if not isinstance(r, dict) or str(r.get("source_type") or "").lower() != "ad":
        return None
    out = {"source_type": "ad", "source_id": r.get("source_id"), "ad_id": r.get("source_id"), "source_url": r.get("source_url"),
           "headline": r.get("headline"), "ctwa_clid": r.get("ctwa_clid")}
    return {k: v for k, v in out.items() if v}


async def _clear_via_phone(number: str) -> None:
    """O cliente passou a falar pelo número oficial: apaga a marca de origem do telefone (whatsapp_phone.route_phone).
    Redis fora não derruba o inbound."""
    from brain.channels.whatsapp_phone import via_key  # import tardio: whatsapp_phone importa este módulo
    try:
        await bus.client().delete(via_key(number))
    except Exception as exc:  # noqa: BLE001
        log.debug("wa_phone_via_clear_failed", error=type(exc).__name__)


async def _language_hint(number: str, transcribe: Any) -> str | None:
    """Idioma gravado do contato para a transcrição (transcribe.language_hint). Redis fora = sem dica."""
    try:
        return await transcribe.language_hint(bus.client(), number)
    except Exception as exc:  # noqa: BLE001
        log.debug("wa_lang_hint_failed", error=type(exc).__name__)
        return None


def _marca_audio(msg: dict[str, Any]) -> Any:
    """Áudio: marca o cliente como "em transcrição" até a mensagem ir para o stream (rajada.audio_em_transcricao), para a
    Huda não responder antes de ouvir. Outros tipos: sem marca."""
    if msg.get("type") == "audio":
        from brain.core import rajada
        return rajada.audio_em_transcricao("whatsapp", msg.get("from"))
    return contextlib.nullcontext()


async def handle_webhook(payload: dict[str, Any]) -> int:
    """Normaliza e publica cada mensagem recebida. Retorna quantas publicou."""
    n = 0
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            contacts = {c["wa_id"]: c.get("profile", {}).get("name") for c in value.get("contacts", [])}
            if _restricted(value.get("errors")):  # erro no nível do value: sem destinatário → mercado unknown, só alerta
                await delivery_failures.handle_permanent_failure(
                    category=delivery_failures.CAT_COUNTRY_RESTRICTED, source="webhook", to=None,
                    ref=delivery_failures.webhook_ref(value), error_code=delivery_failures.COUNTRY_RESTRICTED)
            for msg in value.get("messages", []):
                if _restricted(msg.get("errors")):
                    await delivery_failures.handle_permanent_failure(
                        category=delivery_failures.CAT_COUNTRY_RESTRICTED, source="webhook", to=msg.get("from"),
                        ref=f"wamid:{msg.get('id')}", wamid=msg.get("id"), error_code=delivery_failures.COUNTRY_RESTRICTED)
                    continue
                async with _marca_audio(msg):   # áudio em transcrição segura a janela da rajada (brain/core/rajada.py)
                    text, media = "", None
                    t = msg.get("type")
                    if t == "text":
                        text = msg["text"]["body"]
                    elif t == "audio":
                        media = msg[t].get("id")
                        from brain.core import transcribe
                        hint = await _language_hint(msg["from"], transcribe)
                        transcript = await transcribe.whatsapp_audio_to_text(media, hint)
                        text = f"[áudio do cliente, transcrito] {transcript}" if transcript else AUDIO_FALLBACK
                    elif t in ("image", "document", "video"):
                        media = msg[t].get("id")
                        text = msg[t].get("caption", "") or f"[{t} recebido]"
                    elif t == "interactive":
                        i = msg["interactive"]
                        text = (i.get("button_reply") or i.get("list_reply") or {}).get("title", "")
                    elif t == "button":   # resposta rápida de template ("Stop promotions"): o texto do botão é a mensagem do cliente
                        text = (msg.get("button") or {}).get("text") or (msg.get("button") or {}).get("payload") or "[button]"
                    elif t == "location":
                        text = f"[location] {msg['location'].get('latitude')},{msg['location'].get('longitude')}"
                    else:
                        text = f"[{t}]"
                    inbound = {
                        "channel": "whatsapp", "channel_user_id": msg["from"], "display_name": contacts.get(msg["from"]),
                        "phone": f"+{msg['from']}", "text": text, "media_url": media, "message_id": msg.get("id"),
                    }
                    if t == "audio":
                        inbound["audio"] = True   # o cliente falou: a Huda responde em nota de voz (brain/core/voice.py)
                    referral = referral_de_anuncio(msg)
                    if referral:
                        inbound["referral"] = referral
                    await _clear_via_phone(msg["from"])
                    await bus.publish(bus.INBOUND, inbound)
                    n += 1
            for status in value.get("statuses", []):
                if status.get("status") == "failed" and _restricted(status.get("errors")):
                    await delivery_failures.handle_permanent_failure(
                        category=delivery_failures.CAT_COUNTRY_RESTRICTED, source="webhook", to=status.get("recipient_id"),
                        ref=f"wamid:{status.get('id')}", wamid=status.get("id"), error_code=delivery_failures.COUNTRY_RESTRICTED)
                elif status.get("status") == "failed":
                    errs = [{"code": e.get("code"), "title": e.get("title"), "detail": (e.get("error_data") or {}).get("details")} for e in status.get("errors", [])]
                    log.error("wa_delivery_failed", id=status.get("id"), to=status.get("recipient_id"), errors=errs)
                    await bus.publish(bus.ALERTS, {"kind": "channel", "severity": "high", "text": f"WhatsApp não entregou mensagem para {status.get('recipient_id')}: {errs}"})
                else:
                    log.debug("wa_status", id=status.get("id"), status=status.get("status"))
    return n


async def send(event: dict[str, Any]) -> str | None:
    s = get_settings()
    to = event["channel_user_id"]
    url = f"{GRAPH}/{s.wa_phone_number_id}/messages"
    headers = {"Authorization": f"Bearer {s.wa_access_token}"}
    body: dict[str, Any]
    if event.get("template"):
        body = {"messaging_product": "whatsapp", "to": to, "type": "template", "template": event["template"]}
    elif event.get("document_url"):
        body = {"messaging_product": "whatsapp", "to": to, "type": "document",
                "document": {"link": event["document_url"], "filename": event.get("filename", "cotacao.pdf"), "caption": event.get("text", "")[:1000]}}
    elif event.get("image_url"):   # foto do item do catálogo (catalog.send_item_photos), legenda curta
        body = {"messaging_product": "whatsapp", "to": to, "type": "image",
                "image": {"link": event["image_url"], "caption": str(event.get("text") or "")[:1000]}}
    else:
        body = {"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"preview_url": True, "body": event["text"][:4096]}}
    async with httpx.AsyncClient(timeout=20, headers=headers) as c:
        r = await c.post(url, json=body)
        if r.status_code >= 400:
            try:
                err = r.json()
            except ValueError:
                err = {}
            err = err if isinstance(err, dict) else {}
            if delivery_failures.COUNTRY_RESTRICTED in delivery_failures.extract_error_codes(err):
                # 130497: falha permanente. Não retenta, não loga número nem corpo; registra e oferece outro canal.
                await delivery_failures.handle_permanent_failure(
                    category=delivery_failures.CAT_COUNTRY_RESTRICTED, source="sync", to=to, ref=delivery_failures.outbound_ref(event),
                    lead_id=event.get("lead_id"), error_code=delivery_failures.COUNTRY_RESTRICTED,
                    fbtrace_id=(err.get("error") or {}).get("fbtrace_id"), offer_alt_route=event.get("kind") not in ("ceo_alert", "team_alert"))
                # erro tipado para a fila: sem retentativa, direto ao stream dlq (sem número nem corpo na mensagem)
                raise PermanentError(f"whatsapp HTTP {r.status_code} code={delivery_failures.COUNTRY_RESTRICTED}",
                                     code=delivery_failures.COUNTRY_RESTRICTED)
            log.error("wa_send_failed", status=r.status_code, body=r.text[:500])
            # janela de 24h fechada → precisa de template aprovado
            if "131047" in r.text or "131026" in r.text:
                await db.execute("INSERT INTO agent_runs (agent, trigger, input_summary, status, error) VALUES ('_channels','send','whatsapp template_required','error',$1)", r.text[:500])
            try:
                code = (r.json().get("error") or {}).get("code")
            except Exception:  # noqa: BLE001
                code = None
            raise http_failure("whatsapp", r.status_code, r.headers.get("Retry-After"), code)  # 5xx/429 → retry; 4xx → DLQ
        msg_id = r.json().get("messages", [{}])[0].get("id")
        await bus.publish("delivery", {"channel": "whatsapp", "to": to, "id": msg_id})
        return msg_id   # wamid: quem precisa do id (resposta da equipe pelo HTC OS) usa; o dispatch ignora


async def send_audio(to: str, audio: bytes, mime: str = "audio/ogg") -> str | None:
    """Nota de voz: upload em /{phone_number_id}/media (type audio/ogg) e mensagem type "audio" com o id.
    "voice": true pede a exibição como mensagem de voz (Ogg/Opus); se a Graph recusar o campo (400), reenvia sem ele.
    Falha levanta (http_failure); quem chama (channels._whatsapp_voz) cai para o texto. Sem número nem corpo no log."""
    s = get_settings()
    headers = {"Authorization": f"Bearer {s.wa_access_token}"}
    async with httpx.AsyncClient(timeout=30, headers=headers) as c:
        up = await c.post(f"{GRAPH}/{s.wa_phone_number_id}/media", data={"messaging_product": "whatsapp", "type": mime},
                          files={"file": ("huda.ogg", audio, mime)})
        if up.status_code >= 400:
            log.error("wa_audio_upload_failed", status=up.status_code)
            raise http_failure("whatsapp media", up.status_code, up.headers.get("Retry-After"))
        media_id = (up.json() or {}).get("id")
        if not media_id:
            raise http_failure("whatsapp media", 502)
        body: dict[str, Any] = {"messaging_product": "whatsapp", "to": to, "type": "audio",
                                "audio": {"id": media_id, "voice": True}}
        r = await c.post(f"{GRAPH}/{s.wa_phone_number_id}/messages", json=body)
        if r.status_code == 400:
            body["audio"] = {"id": media_id}
            r = await c.post(f"{GRAPH}/{s.wa_phone_number_id}/messages", json=body)
        if r.status_code >= 400:
            log.error("wa_audio_send_failed", status=r.status_code)
            raise http_failure("whatsapp audio", r.status_code, r.headers.get("Retry-After"))
        msg_id = (r.json().get("messages") or [{}])[0].get("id")
        await bus.publish("delivery", {"channel": "whatsapp", "to": to, "id": msg_id, "kind": "audio"})
        return msg_id
