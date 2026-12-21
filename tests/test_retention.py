"""Retenção de logs: exporta JSONL gzip, envia ao S3 pelo AWS CLI, confere o tamanho e só então apaga. Banco e
subprocess (aws) são dublês: nada sai daqui."""
from __future__ import annotations

import gzip
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from brain.core import db, retention
from brain.settings import Settings

AGORA = datetime(2026, 12, 20, 0, 30, tzinfo=timezone.utc)
ANTIGO = AGORA - timedelta(days=120)


class FakeDB:
    """Só agent_runs tem linhas antigas; health_checks existe vazia; as demais tabelas não existem."""

    def __init__(self) -> None:
        self.linhas = {"agent_runs": [{"id": f"r{i}", "agent": "consultant", "status": "ok", "created_at": ANTIGO} for i in range(3)],
                       "health_checks": []}
        self.selects: list[tuple[str, tuple[Any, ...]]] = []
        self.deletes: list[tuple[str, list[Any]]] = []

    async def fetchrow(self, sql: str, *a: Any) -> dict[str, Any]:
        assert sql.startswith("SELECT to_regclass($1)")
        return {"ok": a[0].removeprefix("public.") in self.linhas}

    async def fetch(self, sql: str, *a: Any) -> list[dict[str, Any]]:
        tabela = sql.split(" FROM ", 1)[1].split()[0]
        self.selects.append((tabela, a))
        assert a[0] == AGORA - timedelta(days=90)
        return [dict(r) for r in self.linhas[tabela]]

    async def execute(self, sql: str, *a: Any) -> str:
        assert sql.startswith("DELETE FROM ")
        tabela = sql.split()[2]
        self.deletes.append((tabela, list(a[0])))
        self.linhas[tabela] = [r for r in self.linhas[tabela] if r["id"] not in a[0]]
        return f"DELETE {len(a[0])}"


class AWS:
    """aws CLI falso. cp guarda o tamanho e o conteúdo do arquivo; head-object devolve `tamanho_remoto` (padrão: o real)."""

    def __init__(self) -> None:
        self.cmds: list[list[str]] = []
        self.cp_code = 0
        self.head_code = 0
        self.tamanho_remoto: int | None = None
        self.enviados: dict[str, tuple[int, list[dict[str, Any]]]] = {}

    def __call__(self, cmd: list[str], **kw: Any) -> subprocess.CompletedProcess:
        self.cmds.append(cmd)
        if cmd[1:3] == ["s3", "cp"]:
            if self.cp_code:
                return subprocess.CompletedProcess(cmd, self.cp_code, "", "upload failed: AccessDenied")
            arquivo = Path(cmd[3])
            with gzip.open(arquivo, "rt", encoding="utf-8") as fh:
                linhas = [json.loads(x) for x in fh]
            self.enviados[cmd[4]] = (arquivo.stat().st_size, linhas)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[1:3] == ["s3api", "head-object"]:
            if self.head_code:
                return subprocess.CompletedProcess(cmd, self.head_code, "", "Not Found")
            chave = cmd[cmd.index("--key") + 1]
            tamanho = self.tamanho_remoto if self.tamanho_remoto is not None else self.enviados[f"s3://hcte-backups/{chave}"][0]
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"ContentLength": tamanho}), "")
        raise AssertionError(f"comando inesperado: {cmd}")


@pytest.fixture
def ctx(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    fdb, aws = FakeDB(), AWS()

    def configurar(**env: str) -> None:
        values = {"RETENTION_ENABLED": "true", "RETENTION_DAYS": "90", "BACKUP_S3_BUCKET": "hcte-backups",
                  "AWS_REGION": "me-central-1", "AWS_CLI": "/snap/bin/aws", **env}
        for k, v in values.items():
            monkeypatch.setenv(k, v)
        s = Settings(_env_file=None)  # type: ignore[call-arg]
        monkeypatch.setattr(retention, "get_settings", lambda: s)

    configurar()
    for name in ("fetch", "fetchrow", "execute"):
        monkeypatch.setattr(db, name, getattr(fdb, name))
    monkeypatch.setattr(retention.subprocess, "run", aws)
    monkeypatch.setattr(retention, "agora", lambda: AGORA)
    return {"db": fdb, "aws": aws, "configurar": configurar}


def por_tabela(out: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {r["table"]: r for r in out}


async def test_apaga_so_depois_de_conferir_a_copia(ctx: dict[str, Any]) -> None:
    out = por_tabela(await retention.rodar())
    fdb, aws = ctx["db"], ctx["aws"]
    assert out["agent_runs"]["status"] == "deleted" and out["agent_runs"]["deleted"] == 3
    assert out["health_checks"]["status"] == "nothing"
    assert {out[t]["status"] for t in ("sla_checks", "delivery_failure_events", "htc_os_outbox")} == {"missing"}
    assert fdb.deletes == [("agent_runs", ["r0", "r1", "r2"])] and fdb.linhas["agent_runs"] == []

    (destino, (tamanho, linhas)), = aws.enviados.items()
    assert destino.startswith("s3://hcte-backups/retention/agent_runs/2026/12/agent_runs-20261220T003000Z")
    assert destino.endswith(".jsonl.gz") and tamanho > 0
    assert [x["id"] for x in linhas] == ["r0", "r1", "r2"]
    cp, head = aws.cmds
    assert cp[:2] == ["/snap/bin/aws", "s3"] and "STANDARD_IA" in cp and cp[-2:] == ["--region", "me-central-1"]
    assert head[1:3] == ["s3api", "head-object"] and head[head.index("--bucket") + 1] == "hcte-backups"


@pytest.mark.parametrize("falha", ["cp", "head", "tamanho"])
async def test_nao_apaga_quando_a_copia_falha(ctx: dict[str, Any], falha: str) -> None:
    aws = ctx["aws"]
    if falha == "cp":
        aws.cp_code = 1
    elif falha == "head":
        aws.head_code = 255
    else:
        aws.tamanho_remoto = 1          # objeto no S3 com tamanho diferente do arquivo
    out = por_tabela(await retention.rodar())
    assert out["agent_runs"]["status"] == "upload_failed"
    assert ctx["db"].deletes == [] and len(ctx["db"].linhas["agent_runs"]) == 3


async def test_cli_ausente_nao_apaga_nem_levanta(ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    def sem_cli(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess:
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(retention.subprocess, "run", sem_cli)
    out = por_tabela(await retention.rodar())
    assert out["agent_runs"]["status"] == "upload_failed" and ctx["db"].deletes == []


@pytest.mark.parametrize("env", [{"RETENTION_ENABLED": "false"}, {"BACKUP_S3_BUCKET": ""}])
async def test_desligada_ou_sem_bucket_nao_faz_nada(ctx: dict[str, Any], env: dict[str, str]) -> None:
    ctx["configurar"](**env)
    assert await retention.rodar() == []
    assert ctx["aws"].cmds == [] and ctx["db"].selects == [] and ctx["db"].deletes == []


async def test_retention_days_configuravel(ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    ctx["configurar"](RETENTION_DAYS="30")
    datas: list[datetime] = []

    async def fetch(sql: str, *a: Any) -> list[dict[str, Any]]:
        datas.append(a[0])
        return []

    monkeypatch.setattr(db, "fetch", fetch)
    await retention.rodar()
    assert datas and set(datas) == {AGORA - timedelta(days=30)}


def test_tabelas_protegidas_ficam_de_fora() -> None:
    nomes = {t.nome for t in retention.TABELAS}
    assert nomes == {"agent_runs", "health_checks", "sla_checks", "delivery_failure_events", "htc_os_outbox"}
    proibidas = {"conversations", "messages", "leads", "bookings", "quotes", "payments", "consent_log", "handoff_events",
                 "payment_webhook_events", "htc_os_replies"}
    assert not nomes & proibidas
    outbox = next(t for t in retention.TABELAS if t.nome == "htc_os_outbox")
    assert "status = 'sent'" in outbox.filtro
