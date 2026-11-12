"""handle_webhook da Meta: só processa entries de páginas/contas do brain (o app também está assinado na Deobeauty)."""
from __future__ import annotations

from typing import Any

import pytest

from brain.channels import meta_dm
from brain.settings import Settings

PAGINA_BRAIN = "1253783911161807"
DEOBEAUTY = "797038763482962"


def payload(*page_ids: str) -> dict[str, Any]:
    return {"object": "page", "entry": [
        {"id": pid, "time": 1, "messaging": [
            {"sender": {"id": f"psid-{pid}"}, "recipient": {"id": pid}, "message": {"mid": f"m-{pid}", "text": "olá"}},
        ]} for pid in page_ids
    ]}


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Settings só do ambiente do teste (sem .env); bus.publish capturado."""
    def make(**overrides: str) -> Settings:
        values = {"META_PAGE_ID": PAGINA_BRAIN, "META_IG_ACCOUNT_ID": "", "META_DM_CONTAS_EXTRAS": "", **overrides}
        for k, v in values.items():
            monkeypatch.setenv(k, v)
        s = Settings(_env_file=None)  # type: ignore[call-arg]
        monkeypatch.setattr(meta_dm, "get_settings", lambda: s)
        return s

    published: list[tuple[str, dict[str, Any]]] = []

    async def publish(stream: str, event: dict[str, Any]) -> str:
        published.append((stream, event))
        return f"{len(published)}-0"

    warnings: list[str] = []
    real_warning = meta_dm.log.warning

    def warning(event: str, **kw: Any) -> None:
        warnings.append(event)
        real_warning(event, **kw)

    monkeypatch.setattr(meta_dm.bus, "publish", publish)
    monkeypatch.setattr(meta_dm.log, "warning", warning)
    make()
    return {"published": published, "warnings": warnings, "configure": make}


async def test_entry_da_pagina_propria_e_processada(env: dict[str, Any]) -> None:
    assert await meta_dm.handle_webhook(payload(PAGINA_BRAIN)) == 1
    assert len(env["published"]) == 1
    assert env["published"][0][1]["channel_user_id"] == f"psid-{PAGINA_BRAIN}"


async def test_entry_da_deobeauty_e_ignorada_e_nao_publica(env: dict[str, Any]) -> None:
    assert await meta_dm.handle_webhook(payload(DEOBEAUTY)) == 0
    assert env["published"] == []
    assert "meta_webhook_unhandled" not in env["warnings"]


async def test_payload_misto_so_processa_a_conta_do_brain(env: dict[str, Any]) -> None:
    assert await meta_dm.handle_webhook(payload(DEOBEAUTY, PAGINA_BRAIN)) == 1
    assert [e["channel_user_id"] for _, e in env["published"]] == [f"psid-{PAGINA_BRAIN}"]


async def test_conta_extra_e_ig_sao_do_brain(env: dict[str, Any]) -> None:
    env["configure"](META_IG_ACCOUNT_ID="17841400000000000", META_DM_CONTAS_EXTRAS=" 111 , 222 ")
    assert await meta_dm.handle_webhook(payload("17841400000000000", "222", DEOBEAUTY)) == 2
    assert len(env["published"]) == 2


async def test_sem_contas_configuradas_aceita_tudo(env: dict[str, Any]) -> None:
    env["configure"](META_PAGE_ID="")
    assert await meta_dm.handle_webhook(payload(DEOBEAUTY)) == 1
    assert len(env["published"]) == 1


async def test_entry_propria_sem_mensagem_ainda_avisa_unhandled(env: dict[str, Any]) -> None:
    p = {"object": "page", "entry": [{"id": PAGINA_BRAIN, "messaging": [{"sender": {"id": "x"}, "read": {"watermark": 1}}]}]}
    assert await meta_dm.handle_webhook(p) == 0
    assert "meta_webhook_unhandled" in env["warnings"]
