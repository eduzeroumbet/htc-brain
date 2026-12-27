"""Adaptadores de canal. Cada um normaliza o inbound para o evento padrão e sabe enviar o outbound.

Evento inbound padrão (publicado em bus.INBOUND):
{
  "channel": "whatsapp|instagram|messenger|telegram|email|webchat",
  "channel_user_id": "...", "display_name": "...", "phone": "...", "email": "...",
  "text": "...", "media_url": "...", "message_id": "...", "market_code": "BR" (opcional, ex.: webchat por idioma do site),
  "referral": {"source_type": "ad", "source_id", "ad_id", "headline", ...} (opcional: mensagem vinda de anúncio da Meta),
  "audio": true (opcional: WhatsApp, o cliente mandou áudio; brain/core/voice.py),
  "mode": "builder", "builder": {...} (opcional: webchat da página "Crie seu roteiro" do HTC OS, brain/integrations/roteiro_api.py)
}

Evento outbound: "purpose": "marketing" para follow-up, campanha e template promocional (exige "lead_id");
"voice": true (+ "language", "voice_client_msg", "voice_client_name" opcionais) = resposta da Huda em nota de voz no
WhatsApp (_whatsapp_voz; brain/core/voice.py).
"image_url" (+ "text" = legenda curta) = foto de item do catálogo (catalog.send_item_photos): imagem no WhatsApp; nos canais
sem mídia vira texto com a legenda e o link (foto_como_link).
"session_reply" para resposta de atendimento (livre só dentro da janela aberta pelo cliente); "transactional" ou sem "purpose"
= transacional (config/consent.yaml: unclassified_purpose). O gate é consent.motivo_bloqueio(event) (RG-CONSENT-001).
"""
from __future__ import annotations

from typing import Any

import structlog

from brain.channels import email as email_ch
from brain.channels import delivery_failures, meta_dm, telegram, webchat, whatsapp, whatsapp_phone
from brain.core import consent, voice

log = structlog.get_logger(__name__)


async def whatsapp_send(event: dict[str, Any]) -> str | None:
    """Despachante do WhatsApp: responde pelo canal de origem. Telefone (Evolution API) se o transporte efetivo (painel,
    depois WA_TRANSPORT) é "phone" OU se o cliente escreveu pelo telefone (marca wa_phone:via:<número>); senão Cloud API."""
    if await whatsapp_phone.route_phone(event.get("channel_user_id") or event.get("to")):
        return await whatsapp_phone.send(event)
    return await whatsapp.send(event)


async def _whatsapp_voz(event: dict[str, Any]) -> str | None:
    """Envio final do canal "whatsapp". Sem "voice" (ou template/documento): texto como sempre (whatsapp_send).
    Com "voice": audio_da_resposta (roteiro de fala com "voice_client_msg"/"voice_client_name", ou texto_falado) →
    sintetizar → nota de voz pelo mesmo canal do cliente (mesmo critério do whatsapp_send:
    telefone/Evolution se route_phone, que respeita a marca wa_phone:via:<número>; senão Cloud API). precisa_texto decide
    se o texto escrito vai junto (depois do áudio). Falha no TTS ou no envio do áudio: vai só o texto (a resposta nunca se
    perde). Áudio enviado e o texto falhou: a fila retenta só o texto (o evento sai daqui com voice=False)."""
    if not event.get("voice") or event.get("template") or event.get("document_url") or event.get("image_url"):
        return await whatsapp_send(event)
    text = str(event.get("text") or "")
    to = event.get("channel_user_id") or event.get("to")
    try:
        audio = await voice.audio_da_resposta(text, event.get("language"), cliente_msg=event.get("voice_client_msg"),
                                              nome=event.get("voice_client_name"))
    except Exception as exc:  # noqa: BLE001
        log.warning("voice_tts_failed", error=type(exc).__name__)
        audio = None
    if not audio:
        return await whatsapp_send(event)
    try:
        if await whatsapp_phone.route_phone(to):
            msg_id = await whatsapp_phone.send_audio(str(to), audio)
        else:
            msg_id = await whatsapp.send_audio(str(to), audio)
    except Exception as exc:  # noqa: BLE001 — sem número nem texto no log
        log.warning("voice_send_failed", error=type(exc).__name__)
        return await whatsapp_send(event)
    event["voice"] = False   # retentativa deste evento (texto falhou) não repete o áudio
    event["voice_sent"] = True
    if voice.precisa_texto(text):
        await whatsapp_send(event)
    log.info("voice_reply_sent", with_text=voice.precisa_texto(text), lead_id=event.get("lead_id"))
    return msg_id


SENDERS = {
    "whatsapp": _whatsapp_voz,
    "instagram": meta_dm.send_instagram,
    "messenger": meta_dm.send_messenger,
    "telegram": telegram.send,
    "email": email_ch.send,
    "webchat": webchat.send,
}
# canais cujo sender manda imagem por URL ("image_url"); nos outros a foto vira texto com a legenda e o link
IMAGE_CHANNELS = {"whatsapp"}


def foto_como_link(event: dict[str, Any]) -> dict[str, Any]:
    """Canal sem envio de mídia: a foto do item vai como legenda + link da foto (catalog.send_item_photos)."""
    if not event.get("image_url") or event.get("channel") in IMAGE_CHANNELS:
        return event
    legenda = str(event.get("text") or "").strip()
    texto = f"{legenda}\n{event['image_url']}" if legenda else str(event["image_url"])
    return {**{k: v for k, v in event.items() if k != "image_url"}, "text": texto}


async def dispatch(event: dict[str, Any]) -> None:
    sender = SENDERS.get(event["channel"])
    if not sender:
        raise ValueError(f"canal sem sender: {event['channel']}")
    event = foto_como_link(event)
    motivo = await consent.motivo_bloqueio(event)
    if motivo:  # registro só com ids e motivo; nada de telefone, e-mail ou texto da mensagem
        log.warning("marketing_blocked", lead_id=event.get("lead_id"), channel=event["channel"], author=event.get("author"),
                    purpose=event.get("purpose") or "unclassified", template=bool(event.get("template")), reason=motivo)
        return
    if (event["channel"] == "whatsapp" and delivery_failures.br_paused(event)
            and not await whatsapp_phone.route_phone(event.get("channel_user_id") or event.get("to"))):
        # Brasil pausado (WA_BR_DELIVERY_ENABLED=false, só na Cloud API): não chama a Graph API; registra e oferece outro canal.
        # route_phone = mesmo critério do whatsapp_send (transporte efetivo ou origem do cliente): pelo telefone a trava não vale.
        await delivery_failures.handle_permanent_failure(
            category=delivery_failures.CAT_BR_PAUSED, source="guard", to=event["channel_user_id"],
            ref=delivery_failures.outbound_ref(event), lead_id=event.get("lead_id"))
        return
    await sender(event)
