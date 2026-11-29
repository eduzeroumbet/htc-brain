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
