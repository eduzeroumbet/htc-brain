"""Messenger e Instagram DM (Meta Graph API) — mesmo webhook, dois canais.

Também recebe, na mesma rota (/webhooks/meta, objeto "page"), o campo "leadgen" da assinatura da página (Lead Ads):
busca o lead na Graph API com META_PAGE_ACCESS_TOKEN e manda ao HTC OS como source "meta_ads", channel "form".
Nada é enviado ao cliente a partir do formulário.
"""
from __future__ import annotations

import hashlib
import hmac
import re
from typing import Any

import httpx
import structlog

from brain.core import bus, db
from brain.core.logsafe import redact
from brain.core.retry import http_failure
from brain.settings import get_settings

log = structlog.get_logger(__name__)
GRAPH = "https://graph.facebook.com/v21.0"
LEADGEN_FIELDS = "created_time,ad_id,adgroup_id,campaign_id,form_id,field_data"
_transport: httpx.AsyncBaseTransport | None = None   # testes trocam por httpx.MockTransport (sem rede)

_unsigned_warned = False   # aviso de webhook sem assinatura: uma vez por processo


def verify_signature(body: bytes, signature_header: str | None) -> bool:
    s = get_settings()
    secret = s.meta_app_secret
    if not secret:
        # sem segredo não há como conferir: recusa, salvo WEBHOOK_ALLOW_UNSIGNED=true (aviso uma vez por processo)
        global _unsigned_warned
        if not s.webhook_allow_unsigned:
            return False
        if not _unsigned_warned:
            _unsigned_warned = True
            log.warning("webhook_unsigned_accepted", channel="meta",
                        hint="defina o segredo do app e desligue WEBHOOK_ALLOW_UNSIGNED")
        return True
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(digest, signature_header.split("=", 1)[1])


def _contas_do_brain() -> set[str]:
    """Páginas/contas IG cujos eventos o brain processa. O app Meta também está assinado em páginas de outros negócios."""
    s = get_settings()
    ids = [s.meta_page_id, s.meta_ig_account_id, getattr(s, "meta_official_page_id", ""),  # oficial: só se vier a existir no settings
           *s.meta_dm_contas_extras.split(",")]
    return {str(i).strip() for i in ids if i and str(i).strip()}


def referral_de_anuncio(r: Any) -> dict[str, Any] | None:
    """messaging[].referral (ou message/postback.referral) vindo de anúncio (source "ADS") → origem do lead (leads.ad_referral)."""
    if not isinstance(r, dict) or not (str(r.get("source") or "").upper() == "ADS" or r.get("ad_id")):
        return None
    ctx = r.get("ads_context_data") if isinstance(r.get("ads_context_data"), dict) else {}
    out = {"source_type": "ad", "source_id": r.get("ad_id"), "ad_id": r.get("ad_id"), "headline": ctx.get("ad_title"),
           "ref": r.get("ref"), "type": r.get("type"), "source": r.get("source")}
    return {k: v for k, v in out.items() if v}


def _referral_do_evento(ev: dict[str, Any]) -> dict[str, Any] | None:
    for r in (ev.get("referral"), (ev.get("message") or {}).get("referral"), (ev.get("postback") or {}).get("referral")):
        ref = referral_de_anuncio(r)
        if ref:
            return ref
    return None


async def buscar_leadgen(leadgen_id: str) -> dict[str, Any] | None:
    """GET /{leadgen_id} na Graph API. None = falhou (registrado sem token: só status, código e fbtrace_id da Meta)."""
    token = get_settings().meta_page_access_token
    if not token:
        log.error("meta_leadgen_fetch_failed", leadgen_id=leadgen_id, error="META_PAGE_ACCESS_TOKEN vazio")
        return None
    try:   # token no cabeçalho, nunca na URL (a URL pode aparecer em mensagens de erro)
        async with httpx.AsyncClient(timeout=10, transport=_transport) as c:
            r = await c.get(f"{GRAPH}/{leadgen_id}", params={"fields": LEADGEN_FIELDS},
                            headers={"Authorization": f"Bearer {token}"})
    except Exception as exc:  # noqa: BLE001 — timeout, rede
        log.error("meta_leadgen_fetch_failed", leadgen_id=leadgen_id, error=type(exc).__name__)
        return None
    try:
        dados = r.json()
    except ValueError:
        dados = None
    if r.status_code >= 400:
        err = (dados.get("error") if isinstance(dados, dict) else None) or {}
        log.error("meta_leadgen_fetch_failed", leadgen_id=leadgen_id, status=r.status_code, code=err.get("code"),
                  subcode=err.get("error_subcode"), type=err.get("type"), fbtrace_id=err.get("fbtrace_id"))
        return None
    if not isinstance(dados, dict):
        log.error("meta_leadgen_fetch_failed", leadgen_id=leadgen_id, status=r.status_code, error="resposta_invalida")
        return None
    return dados


async def handle_leadgen(value: dict[str, Any]) -> bool:
    """change.field == "leadgen" → evento "lead" no HTC OS (idempotente por event_id leadgen:{id}). True = publicado agora."""
    from brain.integrations import htc_os
    leadgen_id = str(value.get("leadgen_id") or "").strip()
    if not re.fullmatch(r"\d{1,32}", leadgen_id):
        log.warning("meta_leadgen_invalido", page_id=value.get("page_id"))
        return False
    if not htc_os.enabled():
        log.info("meta_leadgen_ignorado", leadgen_id=leadgen_id, reason="htc_os_desligado")
        return False
    if await htc_os.ja_enfileirado(htc_os.event_id_leadgen(leadgen_id)):   # reentrega da Meta: não consulta a Graph de novo
        log.info("meta_leadgen_duplicado", leadgen_id=leadgen_id)
        return False
    dados = await buscar_leadgen(leadgen_id)
    if dados is None:
        return False
    ok = await htc_os.publicar(htc_os.montar_evento_leadgen(leadgen_id, dados, value))
    log.info("meta_leadgen", leadgen_id=leadgen_id, form_id=dados.get("form_id") or value.get("form_id"),
             ad_id=dados.get("ad_id") or value.get("ad_id"), delivered=ok)
    return ok


async def handle_webhook(payload: dict[str, Any]) -> int:
    n = 0
    formularios = 0
    obj = payload.get("object")  # "page" (Messenger) ou "instagram"
    channel = "instagram" if obj == "instagram" else "messenger"
    contas = _contas_do_brain()  # vazio = nenhuma configurada → aceita tudo
    entries = payload.get("entry", [])
    ignoradas = 0
    for entry in entries:
        if contas and str(entry.get("id", "")) not in contas:
            log.info("meta_webhook_outra_conta", entry_id=entry.get("id"), object=obj)
            ignoradas += 1
            continue
        for change in entry.get("changes", []) or []:   # Lead Ads: assinatura da página no campo "leadgen"
            if change.get("field") == "leadgen" and isinstance(change.get("value"), dict):
                formularios += 1
                try:
                    await handle_leadgen(change["value"])
                except Exception as exc:  # noqa: BLE001 — o formulário nunca derruba o webhook das mensagens
                    log.error("meta_leadgen_failed", error=redact(f"{type(exc).__name__}: {exc}"[:200]))
        # "standby": a página tem outro app como receptor primário (ex.: Caixa de Entrada do Business Suite) — tratamos igual.
        for ev in [*entry.get("messaging", []), *entry.get("standby", [])]:
            msg = ev.get("message")
            referral = None if (msg or {}).get("is_echo") else _referral_do_evento(ev)
            if not msg or msg.get("is_echo"):
                if ev.get("referral"):
                    log.info("meta_referral", sender=ev.get("sender", {}).get("id"), referral=ev["referral"])
                sender = (ev.get("sender") or {}).get("id")
                if referral and sender:   # clique no anúncio sem mensagem (conversa já aberta): fica no lead, sem sobrescrever
                    try:
                        await db.gravar_referral_anuncio(channel, str(sender), referral)
                    except Exception as exc:  # noqa: BLE001
                        log.error("meta_referral_save_failed", error=redact(f"{type(exc).__name__}: {exc}"[:200]))
                continue
            text = msg.get("text", "")
            media = None
            for att in msg.get("attachments", []) or []:
                media = (att.get("payload") or {}).get("url")
                text = text or f"[{att.get('type')}]"
            inbound = {
                "channel": channel, "channel_user_id": ev["sender"]["id"], "text": text, "media_url": media,
                "message_id": msg.get("mid"),
            }
            if referral:
                inbound["referral"] = referral
            await bus.publish(bus.INBOUND, inbound)
            n += 1
    if n == 0 and not formularios and not (entries and ignoradas == len(entries)):
        import json as _json
        log.warning("meta_webhook_unhandled", payload=_json.dumps(payload)[:1500])
    return n


async def _send(recipient_id: str, text: str, platform: str) -> None:
    s = get_settings()
    url = f"{GRAPH}/{s.meta_page_id}/messages" if platform == "messenger" else f"{GRAPH}/{s.meta_ig_account_id}/messages"
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(url, params={"access_token": s.meta_page_access_token},
                         json={"recipient": {"id": recipient_id}, "message": {"text": text[:2000]}, "messaging_type": "RESPONSE"})
        if r.status_code >= 400:
            log.error("meta_send_failed", platform=platform, status=r.status_code, body=r.text[:400])
            raise http_failure(platform, r.status_code, r.headers.get("Retry-After"))  # 5xx/429 → retry; 4xx → DLQ


async def send_messenger(event: dict[str, Any]) -> None:
    await _send(event["channel_user_id"], event["text"], "messenger")


async def send_instagram(event: dict[str, Any]) -> None:
    await _send(event["channel_user_id"], event["text"], "instagram")
