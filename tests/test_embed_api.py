"""Rota de máquina POST /internal/embed (+ /health) em brain/integrations/embed_api.py.

TEI é httpx.MockTransport (knowledge._transport): nada sai daqui.
"""
from __future__ import annotations

import json
import secrets

import httpx
import pytest
from fastapi.testclient import TestClient

from brain.integrations import htc_os
from brain.settings import Settings
from brain.tools import knowledge


@pytest.fixture
def token(monkeypatch: pytest.MonkeyPatch) -> str:
    tk = secrets.token_hex(16)
    monkeypatch.setenv("HTC_OS_HUB_TOKEN", tk)
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    monkeypatch.setattr(htc_os, "get_settings", lambda: s)
    return tk


@pytest.fixture
def tei(monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.setenv("EMBED_PROVIDER", "local")
    monkeypatch.setenv("EMBED_URL", "http://embeddings:80")
    estado: dict = {"falha": False, "pedidos": []}

    def handler(request: httpx.Request) -> httpx.Response:
        if estado["falha"]:
            return httpx.Response(500, text="segredo interno do TEI")
        inputs = json.loads(request.content)["inputs"]
        estado["pedidos"].append(inputs)
        return httpx.Response(200, json=[[0.123456789, -0.5, 1 / 3]] * len(inputs))

    monkeypatch.setattr(knowledge, "_transport", httpx.MockTransport(handler))
    return estado


@pytest.fixture
def client() -> TestClient:
    from brain import main
    return TestClient(main.app)   # sem `with`: não sobe banco, workers nem scheduler


@pytest.mark.parametrize("header", [None, "Bearer errado", "Basic xyz"])
def test_recusa_sem_bearer_valido(token: str, tei: dict, client: TestClient, header: str | None) -> None:
    headers = {} if header is None else {"Authorization": header}
    assert client.post("/internal/embed", json={"inputs": ["a"]}, headers=headers).status_code == 401
    assert client.get("/internal/embed/health", headers=headers).status_code == 401
    assert tei["pedidos"] == []


def test_sem_token_configurado_recusa_tudo(monkeypatch: pytest.MonkeyPatch, tei: dict, client: TestClient) -> None:
    monkeypatch.setenv("HTC_OS_HUB_TOKEN", "")
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    monkeypatch.setattr(htc_os, "get_settings", lambda: s)
    r = client.post("/internal/embed", json={"inputs": ["a"]}, headers={"Authorization": "Bearer "})
    assert r.status_code == 401


@pytest.mark.parametrize("body", [{"inputs": ["x"] * 17}, {"inputs": []}, {"inputs": [""]}, {"inputs": ["ok", 3]},
                                  {"inputs": "texto"}, {}, ["x"]])
def test_corpo_invalido_422(token: str, tei: dict, client: TestClient, body: object) -> None:
    r = client.post("/internal/embed", json=body, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 422 and tei["pedidos"] == []


def test_ok_devolve_vetores_e_modelo(token: str, tei: dict, client: TestClient) -> None:
    r = client.post("/internal/embed", json={"inputs": ["Burj Khalifa", "y" * 5000]},
                    headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert r.json() == {"model": "BAAI/bge-m3", "dim": 3, "vectors": [[0.123457, -0.5, 0.333333]] * 2}
    assert tei["pedidos"] == [["Burj Khalifa", "y" * 4000]]


def test_falha_do_tei_503_sem_detalhe(token: str, tei: dict, client: TestClient) -> None:
    tei["falha"] = True
    h = {"Authorization": f"Bearer {token}"}
    r = client.post("/internal/embed", json={"inputs": ["a"]}, headers=h)
    assert r.status_code == 503 and r.json() == {"error": "embeddings indisponivel"}
    r = client.get("/internal/embed/health", headers=h)
    assert r.status_code == 503 and r.json() == {"error": "embeddings indisponivel"}


def test_health_ok(token: str, tei: dict, client: TestClient) -> None:
    r = client.get("/internal/embed/health", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200 and r.json() == {"ok": True, "model": "BAAI/bge-m3"}
