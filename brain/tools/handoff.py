"""Handoff humano: abre caso no Chatwoot, registra escalonamento, avisa o CEO. ask_team: pergunta à equipe pelo HTC OS."""
from __future__ import annotations

from typing import Any

import httpx

from brain.core import bus, db
from brain.integrations import htc_os
from brain.settings import escalation_config, get_settings
from brain.tools import create_sdk_mcp_server, err, ok, tool

SERVER = "handoff"


async def _chatwoot_open(lead: dict[str, Any], summary: str, severity: str) -> int | None:
    s = get_settings()
    if not (s.chatwoot_url and s.chatwoot_api_token and s.chatwoot_human_inbox_id):
        return None
    base = f"{s.chatwoot_url}/api/v1/accounts/{s.chatwoot_account_id}"
    h = {"api_access_token": s.chatwoot_api_token}
    async with httpx.AsyncClient(timeout=20, headers=h) as c:
        contact = await c.post(f"{base}/contacts", json={
            "inbox_id": s.chatwoot_human_inbox_id, "name": lead.get("display_name") or lead["channel_user_id"],
            "phone_number": lead.get("phone"), "email": lead.get("email"),
            "identifier": f"{lead['channel']}:{lead['channel_user_id']}"})
        cid = (contact.json().get("payload") or {}).get("contact", {}).get("id") or contact.json().get("id")
        conv = await c.post(f"{base}/conversations", json={
            "inbox_id": s.chatwoot_human_inbox_id, "contact_id": cid, "status": "open",
            "custom_attributes": {"severity": severity, "market": lead.get("market_code")}})
        conv_id = conv.json().get("id")
        await c.post(f"{base}/conversations/{conv_id}/messages", json={"content": summary, "message_type": "outgoing", "private": True})
        return conv_id


@tool("escalate_to_human", "Abre um caso humano. trigger_id deve ser um dos ids de config/escalation.yaml. Inclua resumo em português, ação sugerida e severidade.", {"lead_id": str, "conversation_id": str, "trigger_id": str, "summary": str, "suggested_action": str})
async def escalate_to_human(args: dict[str, Any]) -> dict[str, Any]:
    cfg = escalation_config()
    trig = next((t for t in cfg["triggers"] if t["id"] == args["trigger_id"]), None)
    if not trig:
        return err(f"trigger desconhecido: {args['trigger_id']}")
    lead = await db.fetchrow("SELECT * FROM leads WHERE id = $1", args["lead_id"])
    if not lead:
        return err("lead não encontrado")
    text = (f"[{trig['label']} · {trig['severity']}] {lead.get('display_name') or lead['channel_user_id']} "
            f"({lead.get('market_code')}, {lead['channel']})\n\nResumo: {args['summary']}\n\nAção sugerida: {args.get('suggested_action','')}")
    cw_id = await _chatwoot_open(lead, text, trig["severity"])
    row = await db.fetchrow(
        """INSERT INTO escalations (conversation_id, lead_id, trigger_id, severity, summary, suggested_action, chatwoot_conversation_id, notified_ceo)
           VALUES ($1,$2,$3,$4,$5,$6,$7,$8) RETURNING id""",
        args.get("conversation_id"), args["lead_id"], trig["id"], trig["severity"], args["summary"], args.get("suggested_action"),
        cw_id, bool(trig.get("notify_ceo")),
    )
    await db.execute("UPDATE conversations SET status = 'human', escalation_trigger = $2, chatwoot_conversation_id = $3 WHERE id = $1",
                     args.get("conversation_id"), trig["id"], cw_id)
    if trig.get("notify_ceo"):
        await bus.publish(bus.ALERTS, {"kind": "escalation", "severity": trig["severity"], "text": text,
                                       "call": bool(trig.get("call_ceo")), "escalation_id": str(row["id"])})  # type: ignore[index]
    htc_os.ao_transbordar(args["lead_id"], args.get("conversation_id"), ref=f"escalation:{row['id']}", trigger=trig["id"],  # type: ignore[index]
                          severity=trig["severity"], suggested_action=args.get("suggested_action"), summary=args["summary"])
    return ok({"escalation_id": str(row["id"]), "chatwoot_conversation_id": cw_id, "sla_minutes": trig["sla_minutes"],  # type: ignore[index]
               "ai_reply_before_handoff": trig.get("ai_reply_before_handoff", "")})


ASK_TEAM_INSTRUCTION = ("Diga ao cliente, no idioma e no tom da conversa, que você vai confirmar esse ponto com a equipe e já retorna. "
                        "Não prometa prazo exato, não invente o dado que falta e continue ajudando com o que você já sabe.")


@tool("ask_team", "Pergunta à equipe algo que você não sabe e precisa para continuar (preço fechado, disponibilidade, confirmação de fornecedor ou de reserva, regra que a base não tem). A resposta da equipe volta para você na conversa. Devolve o que dizer ao cliente agora.", {"lead_id": str, "conversation_id": str, "question": str, "context": str})
async def ask_team(args: dict[str, Any]) -> dict[str, Any]:
    question = (args.get("question") or "").strip()
    if not question:
        return err("question obrigatória")
    lead = await db.fetchrow("SELECT id FROM leads WHERE id = $1", args["lead_id"])
    if not lead:
        return err("lead não encontrado")
    request_id = htc_os.pedir_equipe(args["lead_id"], args.get("conversation_id"), question, args.get("context"))
    if request_id is None and args.get("conversation_id"):
        # HTC OS desligado: a pergunta não pode se perder → transbordo "pedido de humano" com alerta à equipe (e-mail/WhatsApp)
        from brain.core import handoff as transbordo
        ev = await transbordo.registrar(args["conversation_id"], args["lead_id"],
                                        {"trigger": "human_request", "detected_by": "ask_team", "details": {"source": "ask_team"}})
        if ev["novo"]:
            transbordo.alertar_em_segundo_plano(ev["id"])
    return ok({"request_id": request_id, "client_instruction": ASK_TEAM_INSTRUCTION})


@tool("request_ceo_decision", "Registra uma decisão que só o CEO pode tomar (desconto acima do limite, novo fornecedor, aumento de orçamento...). Retorna id; o dashboard mostra para aprovar/recusar.", {"kind": str, "context": str, "recommendation": str, "amount_usd": float, "market_code": str, "requested_by": str})
async def request_ceo_decision(args: dict[str, Any]) -> dict[str, Any]:
    row = await db.fetchrow(
        """INSERT INTO decisions (kind, context, recommendation, requested_by, amount_usd, market_code)
           VALUES ($1,$2,$3,$4,$5,$6) RETURNING id""",
        args["kind"], args["context"], args["recommendation"], args.get("requested_by") or "ai", args.get("amount_usd"), args.get("market_code"),
    )
    await bus.publish(bus.ALERTS, {"kind": "decision", "severity": "medium", "text": f"Decisão pendente: {args['kind']} — {args['context'][:300]}"})
    return ok({"decision_id": str(row["id"]), "status": "pending"})  # type: ignore[index]


@tool("notify_ceo", "Manda uma mensagem curta ao CEO pelo WhatsApp (use só para emergências, briefing e aprovações).", {"text": str, "severity": str})
async def notify_ceo(args: dict[str, Any]) -> dict[str, Any]:
    await bus.publish(bus.ALERTS, {"kind": "note", "severity": args.get("severity") or "low", "text": args["text"]})
    return ok({"queued": True})


def server():
    return create_sdk_mcp_server(SERVER, "1.0.0", [escalate_to_human, ask_team, request_ceo_decision, notify_ceo])
