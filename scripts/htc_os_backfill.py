"""Backfill do HTC OS: manda ao painel os leads e conversas dos últimos N dias (padrão 30) como "lead" + "message" (última troca).

`python -m scripts.htc_os_backfill [--dias 30] [--seco]`  (na VM: docker compose exec brain python -m scripts.htc_os_backfill --seco)

Serve para as conversas que ficaram sem resposta enquanto a Huda estava fora do ar aparecerem no painel: nelas o "summary"
começa com "[sem resposta desde …]". event_id determinístico (lead: perfil; message: ids da última troca) — rodar de novo não
duplica nada (a fila htc_os_outbox ignora o event_id repetido e o painel deduplica por ele).
--seco só lista (sem enviar, sem gravar). A listagem mostra só metadados: nada de telefone, nome ou texto de mensagem.
"""
from __future__ import annotations

import argparse
import asyncio
from typing import Any

from brain.core import db
from brain.integrations import htc_os


async def candidatos(dias: int) -> list[dict[str, Any]]:
    """Um registro por lead com atividade nos últimos `dias`: o lead, a conversa mais recente e a última troca."""
    leads = await db.fetch(
        """SELECT DISTINCT ON (l.id) l.*, c.id AS conversation_id, coalesce(c.last_message_at, l.updated_at) AS last_activity
           FROM leads l LEFT JOIN conversations c ON c.lead_id = l.id
           WHERE coalesce(c.last_message_at, l.updated_at) >= now() - make_interval(days => $1) AND l.channel = ANY($2::text[])
           ORDER BY l.id, c.last_message_at DESC NULLS LAST""", dias, list(htc_os.CANAIS))
    # a última troca de todas as conversas numa consulta só (antes era uma consulta por lead, inclusive com --seco)
    por_conversa: dict[Any, dict[str, dict[str, Any]]] = {}
    convs = [lead["conversation_id"] for lead in leads if lead.get("conversation_id")]
    if convs:
        rows = await db.fetch(
            """SELECT DISTINCT ON (conversation_id, direction) conversation_id, id, direction, body, created_at FROM messages
               WHERE conversation_id = ANY($1::uuid[]) AND body IS NOT NULL AND (direction = 'out' OR author = 'client')
               ORDER BY conversation_id, direction, created_at DESC""", convs)
        for r in rows:
            por_conversa.setdefault(r["conversation_id"], {})[r["direction"]] = r
    out = []
    for lead in leads:
        ultimas = por_conversa.get(lead.get("conversation_id"), {})
        cli, huda = ultimas.get("in"), ultimas.get("out")
        sem_resposta = bool(cli and (not huda or huda["created_at"] < cli["created_at"]))
        out.append({"lead": lead, "in": cli, "out": huda, "sem_resposta": sem_resposta})
    return sorted(out, key=lambda c: c["lead"]["last_activity"])


def eventos(c: dict[str, Any]) -> list[tuple[dict[str, Any], str | None]]:
    """[(payload, fingerprint)] — "lead" sempre; "message" quando há mensagem do cliente."""
    lead = c["lead"]
    fp = htc_os.impressao(lead)
    out = [(htc_os.montar_evento("lead", lead, event_id=f"backfill:lead:{lead['id']}:{fp[:16]}", at=lead["last_activity"]), fp)]
    cli, huda = c["in"], c["out"]
    if cli:
        resumo = lead.get("notes") or ""
        if c["sem_resposta"]:
            resumo = f"[sem resposta desde {cli['created_at']:%d/%m %H:%M} UTC] {resumo}".strip()
        out.append((htc_os.montar_evento(
            "message", lead, event_id=f"backfill:message:{lead['conversation_id']}:{cli['id']}:{huda['id'] if huda else 0}",
            message=cli["body"], reply=huda["body"] if huda and not c["sem_resposta"] else None, summary=resumo,
            at=max(cli["created_at"], huda["created_at"]) if huda else cli["created_at"]), None))
    return out


async def main(dias: int, seco: bool) -> int:
    if not seco and not htc_os.enabled():
        print("HTC_OS_URL vazio: integração desligada. Configure HTC_OS_URL e HTC_OS_HUB_TOKEN no .env ou rode com --seco.")
        return 2
    try:
        lista = await candidatos(dias)
        enviados = falhas = 0
        for c in lista:
            lead = c["lead"]
            linha = (f"{str(lead['id'])[:8]}  canal={lead['channel']:<9} mercado={lead.get('market_code') or '-':<3} "
                     f"última={lead['last_activity']:%Y-%m-%d %H:%M}Z  {'SEM RESPOSTA' if c['sem_resposta'] else ''}")
            if seco:
                print(linha)
                continue
            oks = [await htc_os.publicar(p, fingerprint=fp) for p, fp in eventos(c)]
            enviados += sum(oks)
            falhas += len(oks) - sum(oks)
            print(f"{linha}  eventos={len(oks)} entregues={sum(oks)}")
        pend = sum(c["sem_resposta"] for c in lista)
        print(f"\n{len(lista)} lead(s) nos últimos {dias} dias; {pend} sem resposta da Huda.")
        if not seco:
            print(f"{enviados} evento(s) entregue(s) agora; {falhas} não entregue(s) agora (já estavam na fila ou ficaram pendentes "
                  "para o reprocessamento do scheduler: veja htc_os_outbox).")
        return 0
    finally:
        await db.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(prog="python -m scripts.htc_os_backfill")
    ap.add_argument("--dias", type=int, default=30, help="janela em dias (padrão 30)")
    ap.add_argument("--seco", action="store_true", help="só lista; não envia nem grava")
    a = ap.parse_args()
    raise SystemExit(asyncio.run(main(a.dias, a.seco)))
