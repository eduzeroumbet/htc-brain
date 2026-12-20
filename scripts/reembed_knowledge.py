"""Recalcula o embedding de todo trecho de knowledge_chunks sem vetor ou gerado por outro modelo (troca de provedor).

Uso: python -m scripts.reembed_knowledge   (ou `make reembed-knowledge`)
Provedor e modelo vêm de EMBED_PROVIDER (brain/tools/knowledge.py). Lotes de 16; idempotente: rodar de novo só pega o que
faltou. Se o serviço falhar no meio, o que já foi gravado fica e o script sai com código 1.
"""
from __future__ import annotations

import asyncio
import sys

from brain.core import db
from brain.tools.knowledge import embed_many, embed_model

BATCH = 16


async def main(close_pool: bool = True) -> int:
    model = embed_model()
    updated, last_id = 0, 0
    try:
        while True:
            rows = await db.fetch(
                "SELECT id, content FROM knowledge_chunks WHERE (embedding IS NULL OR embedding_model IS DISTINCT FROM $1) "
                "AND id > $2 ORDER BY id LIMIT $3",
                model, last_id, BATCH,
            )
            if not rows:
                break
            try:
                vecs = await embed_many([r["content"] for r in rows])
            except Exception as exc:  # noqa: BLE001
                print(f"falha no embedding ({model}) a partir do id {rows[0]['id']}: {exc}")
                print(f"atualizados: {updated} trechos (rode de novo para continuar)")
                return 1
            for r, vec in zip(rows, vecs):
                await db.execute("UPDATE knowledge_chunks SET embedding = $1::vector, embedding_model = $2 WHERE id = $3",
                                 str(vec), model, r["id"])
            updated += len(rows)
            last_id = rows[-1]["id"]
        print(f"atualizados: {updated} trechos (modelo {model})")
        return 0
    finally:
        if close_pool:
            await db.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
