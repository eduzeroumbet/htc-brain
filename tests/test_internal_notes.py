import pytest

from brain.core import guardrails


def test_tira_nota_interna_vazada():
    txt = ("Sou a assistente digital da High Class; a equipe de Dubai entra comigo na hora de fechar.\n\n"
           "(Nota interna: tentei acionar `escalate_to_human(trigger_id='explicit_request')` mas a ferramenta não carregou.)")
    out = guardrails.strip_internal_notes(txt)
    assert "Nota interna" not in out and "escalate_to_human" not in out
    assert out.startswith("Sou a assistente digital")
    assert guardrails.check_reply(out) is None


def test_check_reply_bloqueia_citacao_de_ferramenta():
    assert guardrails.check_reply("vou chamar `promise_proposal(lead)` agora") == "internal_context_leak"
    assert guardrails.check_reply("Nota interna: cliente quer desconto") == "internal_context_leak"


def test_texto_normal_passa():
    t = "Março é ótimo em Dubai. Em Abu Dhabi, a Grande Mesquita pela manhã vale muito. De qual cidade você sai?"
    assert guardrails.strip_internal_notes(t) == t
    assert guardrails.check_reply(t) is None


def test_toolsearch_liberado_e_resto_na_allowlist():
    assert guardrails.tool_denied("ToolSearch", ["mcp__crm__update_lead"]) is None
    assert guardrails.tool_denied("Bash", ["mcp__crm__update_lead"]) is not None


# ───────── narração do próprio envio (produção, 22/12/2026: "Now sending the reply to the client.") ─────────
CORPO = "Que ótimo! Para quando vocês pensam a viagem e quantas pessoas vão?"
NARRACOES = [
    "Now sending the reply to the client.",
    "Sending the reply now.",
    "Here is the reply to the client:",
    "Agora envio a resposta ao cliente.",
    "Vou enviar a resposta ao cliente:",
    "Resposta ao cliente:",
    "Enviando la respuesta al cliente.",
    "Reply:",
    "Resposta:",
    "**Resposta:**",
    "Respuesta:",
]
LEGITIMAS = [
    "Te envio a proposta em 30 minutos.",
    "I'll send your proposal within 30 minutes.",
    "Envio a resposta da equipe assim que confirmarem o hotel.",
    "Te respondo em seguida com os valores.",
    "Sua resposta me ajuda a montar o roteiro: prefere praia ou deserto?",
]


@pytest.mark.parametrize("narracao", NARRACOES)
def test_tira_paragrafo_de_narracao_do_envio(narracao):
    assert guardrails.strip_internal_notes(f"{narracao}\n\n{CORPO}") == CORPO
    assert guardrails.strip_internal_notes(f"{CORPO}\n\n{narracao}") == CORPO


@pytest.mark.parametrize("narracao", NARRACOES)
def test_tira_so_a_primeira_linha_de_narracao(narracao):
    assert guardrails.strip_internal_notes(f"{narracao}\n{CORPO}\nAbraço!") == f"{CORPO}\nAbraço!"


@pytest.mark.parametrize("frase", LEGITIMAS)
def test_frase_legitima_ao_cliente_fica(frase):
    assert guardrails.strip_internal_notes(frase) == frase
    assert guardrails.strip_internal_notes(f"{frase}\n{CORPO}") == f"{frase}\n{CORPO}"
    assert guardrails.strip_internal_notes(f"{CORPO}\n\n{frase}") == f"{CORPO}\n\n{frase}"


def test_paragrafo_longo_que_cita_o_cliente_fica():
    longo = ("Sending the reply to the client is something our team does personally: " + "x " * 80).strip()
    assert len(longo) > guardrails.MAX_NARRATION_CHARS
    assert guardrails.strip_internal_notes(longo) == longo


def test_narracao_no_meio_do_paragrafo_nao_e_cortada_pela_regra_da_primeira_linha():
    t = f"{CORPO}\nResposta:\nok"
    assert guardrails.strip_internal_notes(t) == t
