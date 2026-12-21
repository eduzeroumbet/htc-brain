"""Retenção de logs e telemetria de alto volume: copia para o S3 do backup, confere e só então apaga.

Diário às 04:30 (Asia/Dubai, brain/core/scheduler.py). Para cada tabela de TABELAS que existir no banco:
  1. lê as linhas com mais de RETENTION_DAYS (padrão 90) — no máximo MAX_LINHAS por tabela por rodada;
  2. grava JSONL gzip num arquivo temporário;
  3. envia com o AWS CLI (mesmo padrão do cron brain-backup: `aws s3 cp`, STANDARD_IA) para
     s3://BACKUP_S3_BUCKET/BACKUP_S3_PREFIX/<tabela>/<AAAA>/<MM>/<tabela>-<carimbo>.jsonl.gz;
  4. confere com `aws s3api head-object` que o objeto existe com o tamanho exato do arquivo;
  5. só então apaga, pelos ids exportados (nada que não esteja na cópia).
Cópia ou conferência falhou = não apaga nada daquela tabela (tenta de novo amanhã). RETENTION_ENABLED=false ou
BACKUP_S3_BUCKET vazio = não faz nada.

Fora de propósito: conversas, mensagens, leads, reservas, cotações, pagamentos, consentimentos, descadastros, transbordos,
idempotência de webhook de pagamento — nada disso está em TABELAS. Eventos do bus vivem no Redis (stream com maxlen), não no banco.
Nunca levanta exceção para o scheduler.
"""
from __future__ import annotations

import asyncio
import gzip
import json
import os
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import structlog

from brain.core import db
from brain.core.logsafe import redact
from brain.settings import get_settings

log = structlog.get_logger(__name__)

MAX_LINHAS = 50_000           # por tabela por rodada (cabe em memória); o resto fica para o dia seguinte
LOTE_DELETE = 5_000
AWS_TIMEOUT_S = 600


@dataclass(frozen=True)
class Tabela:
    nome: str
    coluna: str               # data usada no corte
    filtro: str = "true"      # condição extra (SQL fixo, sem dado externo)


TABELAS: tuple[Tabela, ...] = (
    Tabela("agent_runs", "created_at"),                 # execução dos agentes (custo, tokens, erro)
    Tabela("health_checks", "checked_at"),              # SysOps a cada 5 min
    Tabela("sla_checks", "checked_at"),                 # Auditor a cada hora
    Tabela("delivery_failure_events", "occurred_at"),   # falhas permanentes de entrega (o painel mostra 30 dias)
    # fila do HTC OS: só o que já foi entregue; o último evento "lead" de cada contato fica (é a impressão do perfil que
    # evita reenviar o lead ao painel — htc_os.sincronizar_lead)
    Tabela("htc_os_outbox", "created_at",
           "status = 'sent' AND NOT (event_type = 'lead' AND id = (SELECT max(o2.id) FROM htc_os_outbox o2 "
           "WHERE o2.external_id IS NOT DISTINCT FROM htc_os_outbox.external_id AND o2.event_type = 'lead'))"),
)


def agora() -> datetime:
    return datetime.now(timezone.utc)


def _erro(exc: BaseException) -> str:
    return redact(f"{type(exc).__name__}: {exc}"[:300])


async def _aws(*args: str) -> subprocess.CompletedProcess:
    """AWS CLI em thread (o scheduler não trava). Credenciais pelo papel da instância ou pelo ambiente, nunca na linha."""
    s = get_settings()
    cmd = [s.aws_cli, *args, *(("--region", s.aws_region) if s.aws_region else ())]
    return await asyncio.to_thread(subprocess.run, cmd, capture_output=True, text=True, timeout=AWS_TIMEOUT_S)


async def enviar_e_conferir(arquivo: Path, chave: str) -> bool:
    """aws s3 cp + head-object: True só se o objeto existe no bucket com o mesmo tamanho do arquivo local."""
    s = get_settings()
    bucket = s.backup_s3_bucket.strip()
    try:
        r = await _aws("s3", "cp", str(arquivo), f"s3://{bucket}/{chave}", "--storage-class", "STANDARD_IA", "--only-show-errors")
        if r.returncode != 0:
            log.error("retention_upload_failed", key=chave, code=r.returncode, error=redact((r.stderr or "")[-300:]))
            return False
        r = await _aws("s3api", "head-object", "--bucket", bucket, "--key", chave, "--output", "json")
        if r.returncode != 0:
            log.error("retention_verify_failed", key=chave, code=r.returncode, error=redact((r.stderr or "")[-300:]))
            return False
        remoto = int(json.loads(r.stdout or "{}").get("ContentLength", -1))
    except Exception as exc:  # noqa: BLE001 — CLI ausente, timeout, JSON inválido: não apaga
        log.error("retention_upload_failed", key=chave, error=_erro(exc))
        return False
    local = arquivo.stat().st_size
    if remoto != local:
        log.error("retention_verify_failed", key=chave, local_bytes=local, remote_bytes=remoto)
        return False
    return True


async def _exportar(t: Tabela, corte: datetime, destino: Path) -> list[Any]:
    """Grava as linhas antigas em JSONL gzip; devolve os ids exportados."""
    rows = await db.fetch(
        f"SELECT * FROM {t.nome} WHERE {t.coluna} < $1 AND ({t.filtro}) ORDER BY {t.coluna}, id LIMIT $2", corte, MAX_LINHAS)
    ids: list[Any] = []
    with gzip.open(destino, "wt", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(dict(r), ensure_ascii=False, default=str) + "\n")
            ids.append(r["id"])
    return ids


async def _apagar(t: Tabela, ids: list[Any]) -> int:
    """Apaga só os ids que foram para a cópia conferida, em lotes."""
    total = 0
    for i in range(0, len(ids), LOTE_DELETE):
        lote = ids[i:i + LOTE_DELETE]
        res = await db.execute(f"DELETE FROM {t.nome} WHERE id = ANY($1)", lote)
        total += int(res.split()[-1]) if res else 0
    return total


async def _existe(nome: str) -> bool:
    row = await db.fetchrow("SELECT to_regclass($1) IS NOT NULL AS ok", f"public.{nome}")
    return bool((row or {}).get("ok"))


async def reter_tabela(t: Tabela, corte: datetime, carimbo: str) -> dict[str, Any]:
    if not await _existe(t.nome):
        return {"table": t.nome, "status": "missing"}
    with tempfile.TemporaryDirectory(prefix="retention-") as tmp:
        arquivo = Path(tmp) / f"{t.nome}-{carimbo}.jsonl.gz"
        ids = await _exportar(t, corte, arquivo)
        if not ids:
            return {"table": t.nome, "status": "nothing"}
        prefixo = get_settings().backup_s3_prefix.strip().strip("/")
        chave = "/".join(p for p in (prefixo, t.nome, carimbo[:4], carimbo[4:6], arquivo.name) if p)
        if not await enviar_e_conferir(arquivo, chave):
            return {"table": t.nome, "status": "upload_failed", "rows": len(ids)}
    apagadas = await _apagar(t, ids)
    log.info("retention_table_done", table=t.nome, exported=len(ids), deleted=apagadas, key=chave)
    return {"table": t.nome, "status": "deleted", "rows": len(ids), "deleted": apagadas, "key": chave}


async def rodar() -> list[dict[str, Any]]:
    """Job diário. Nunca levanta exceção; uma tabela com problema não impede as outras."""
    s = get_settings()
    if not s.retention_enabled:
        return []
    if not s.backup_s3_bucket.strip():
        log.warning("retention_skipped", reason="BACKUP_S3_BUCKET vazio: sem cópia não se apaga nada")
        return []
    agora_utc = agora()
    corte = agora_utc - timedelta(days=max(1, int(s.retention_days)))
    carimbo = agora_utc.strftime("%Y%m%dT%H%M%SZ") + f"-{os.getpid()}"
    out = []
    for t in TABELAS:
        try:
            out.append(await reter_tabela(t, corte, carimbo))
        except Exception as exc:  # noqa: BLE001
            log.error("retention_table_failed", table=t.nome, error=_erro(exc))
            out.append({"table": t.nome, "status": "error"})
    log.info("retention_done", days=s.retention_days, cutoff=corte.isoformat(), results=out)
    return out
