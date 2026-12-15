"""DLQ da fila: listar e reprocessar. `python -m scripts.dlq list` · `python -m scripts.dlq replay <id> [<id> …]` · `replay --all`.

Cada entrada guarda fila de origem, motivo, tentativas, horários e o payload. O replay republica o payload na fila de
origem com o contador zerado e o histórico preservado em `_delivery.replays`, apaga a entrada da DLQ e registra
auditoria em `dlq:replayed` — tudo atômico: a mesma entrada nunca é reprocessada duas vezes.
A listagem mostra só metadados (o payload tem dados de cliente).
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import time
from datetime import datetime, timezone

from brain.core import bus, retry


def _ts(v) -> str:
    try:
        return datetime.fromtimestamp(float(v), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    except (TypeError, ValueError):
        return "-"


async def list_entries(count: int) -> None:
    rows = await bus.dlq_entries(count)
    if not rows:
        print("DLQ vazia.")
        return
    for dlq_id, r in rows:
        payload = r.get("payload") or {}
        print(f"{dlq_id}  fila={r.get('source_stream')}  tentativas={r.get('attempts')}  morto={_ts(r.get('dead_at'))}  "
              f"canal={payload.get('channel', '-')}  motivo={str(r.get('reason', ''))[:160]}")
    print(f"\n{len(rows)} entrada(s). Reprocessar: python -m scripts.dlq replay <id>")


LOTE = 1000


async def _faixa(inicio: str, fim: str, count: int) -> list[tuple[str, dict]]:
    return [(i, json.loads(f["json"])) for i, f in await bus.client().xrange(bus.DLQ, min=inicio, max=fim, count=count)]


async def _um(dlq_id: str, rec: dict) -> bool:
    audit = {"dlq_id": dlq_id, "stream": rec["source_stream"], "by": getpass.getuser(), "at": time.time(),
             "attempts": rec.get("attempts"), "reason": rec.get("reason")}
    ok = await bus.dlq_replay(dlq_id, retry.for_replay(rec, dlq_id), rec["source_stream"], audit)
    print(f"{dlq_id}: {'republicada em ' + rec['source_stream'] if ok else 'ignorada (já reprocessada)'}")
    return bool(ok)


async def replay(ids: list[str], replay_all: bool) -> int:
    """Por id: busca cada entrada direto (antes só enxergava as 10 mil mais antigas e dizia que a entrada não existia).
    --all: percorre a DLQ inteira em lotes, até a última entrada que existia ao começar (o que morrer durante a rodada fica
    para a próxima)."""
    done = 0
    if not replay_all:
        for dlq_id in ids:
            achou = await _faixa(dlq_id, dlq_id, 1)
            if not achou:
                print(f"{dlq_id}: não está na DLQ (já reprocessada?)")
                continue
            done += int(await _um(dlq_id, achou[0][1]))
        return done
    ultima = await bus.client().xrevrange(bus.DLQ, count=1)
    if not ultima:
        return 0
    fim, cursor = ultima[0][0], "-"
    while True:
        lote = await _faixa(cursor, fim, LOTE)
        for dlq_id, rec in lote:
            done += int(await _um(dlq_id, rec))
        if len(lote) < LOTE:
            return done
        cursor = "(" + lote[-1][0]


def main() -> None:
    ap = argparse.ArgumentParser(prog="python -m scripts.dlq")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list")
    ls.add_argument("-n", type=int, default=50)
    rp = sub.add_parser("replay")
    rp.add_argument("ids", nargs="*")
    rp.add_argument("--all", action="store_true")
    a = ap.parse_args()
    if a.cmd == "list":
        asyncio.run(list_entries(a.n))
    else:
        if not a.ids and not a.all:
            ap.error("informe ids ou --all")
        n = asyncio.run(replay(a.ids, a.all))
        print(f"{n} reprocessada(s).")


if __name__ == "__main__":
    main()
