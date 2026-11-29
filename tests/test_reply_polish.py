"""Pós-processamento da resposta ao cliente (brain/core/guardrails.py): polish_reply e is_no_reply."""
from __future__ import annotations

import pytest

from brain.core import guardrails


def test_travessao_vira_virgula() -> None:
    assert guardrails.polish_reply("Dubai em dezembro — clima perfeito") == "Dubai em dezembro, clima perfeito"
    assert guardrails.polish_reply("Dubai em dezembro – clima perfeito") == "Dubai em dezembro, clima perfeito"


def test_faixa_numerica_vira_hifen() -> None:
    assert guardrails.polish_reply("de 10–20 de dezembro") == "de 10-20 de dezembro"
    assert guardrails.polish_reply("USD 900—1200 por noite") == "USD 900-1200 por noite"


def test_tres_ou_mais_quebras_viram_duas() -> None:
    assert guardrails.polish_reply("Oi!\n\n\n\nTudo bem?") == "Oi!\n\nTudo bem?"
    assert guardrails.polish_reply("Oi!\n \n\t\nTudo bem?") == "Oi!\n\nTudo bem?"
    assert guardrails.polish_reply("Oi!\n\nTudo bem?") == "Oi!\n\nTudo bem?"


def test_travessao_no_inicio_da_linha_nao_vira_virgula_solta() -> None:
    assert guardrails.polish_reply("Opções:\n— Burj Khalifa\n— Deserto") == "Opções:\nBurj Khalifa\nDeserto"


@pytest.mark.parametrize("texto, esperado", [
    ("*(sem necessidade de nova resposta — conversa encerrada)*", True),
    ("(sem resposta)", True),
    ("👋", True),
    ("👍", True),
    (".", True),
    ("Olá, tudo bem?", False),
    ("(" + "Claro! O pacote inclui hotel cinco estrelas, traslado, safári no deserto e jantar no Burj Khalifa" + ")", False),
    ("", False),
])
def test_is_no_reply(texto: str, esperado: bool) -> None:
    assert guardrails.is_no_reply(texto) is esperado
