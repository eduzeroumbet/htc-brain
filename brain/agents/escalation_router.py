"""Roteador de Escalonamento — Jev primeiro (70–500 ms, tipado), Haiku só como fallback.
Triagem de TODA mensagem: mercado, intenção, urgência, sentimento, gatilhos humanos, injeção de prompt, sinal VIP."""
from __future__ import annotations

import json
import re
from typing import Any

import structlog

from brain.core import db, jev
from brain.core.agent_base import BaseAgent
from brain.settings import escalation_config, markets_config

log = structlog.get_logger(__name__)

LANG_TO_MARKET = {"pt": "BR", "hi": "IN", "ar": "SA", "ru": "RU", "kk": "RU", "de": "DE"}
MARKET_TO_LANG = {"BR": "pt", "IN": "en", "SA": "ar", "GB": "en", "RU": "ru", "DE": "de", "US": "en"}
ENGLISH_HINTS = {"GB": ["£", "half term", "half-term", "manchester", "heathrow", "gatwick", "atol"],
                 "IN": ["₹", "rs.", "lakh", "diwali", "mumbai", "delhi", "bangalore", "hyderabad", "chennai", "kolkata", "veg", "jain"],
                 "US": ["$", "thanksgiving", "spring break", "nyc", "new york", "texas", "california", "florida"]}
SCRIPT_LANG = [(re.compile(r"[؀-ۿ]"), "ar"), (re.compile(r"[Ѐ-ӿ]"), "ru"), (re.compile(r"[ऀ-ॿ]"), "hi"),
               (re.compile(r"[\u3040-\u30ff]"), "ja"), (re.compile(r"[\uac00-\ud7af]"), "ko"), (re.compile(r"[\u4e00-\u9fff]"), "zh"),
               # italiano antes do português ("quanto costa" não é pt); sem palavras que também são inglês ("voyage", "prix")
               (re.compile(r"\b(ciao|buongiorno|vorrei|grazie|viaggio|prezzo)\b", re.I), "it"),
               (re.compile(r"\b(oi|olá|ola|você|voce|não|nao|obrigad[oa]?|quero|quanto|viagem|pacote|gostaria|bom dia|boa tarde|"
                           r"boa noite|tudo bem|tudo bom|roteiro|português|portugues)\b", re.I), "pt"),
               (re.compile(r"\b(hallo|ich|wir|nicht|möchte|bitte|danke|reise|guten)\b", re.I), "de"),
               (re.compile(r"\b(hola|quiero|quisiera|cuánto|cuanto|cuesta|viaje|gracias|buenos días|buenas|necesito|precio)\b", re.I), "es"),
               (re.compile(r"\b(bonjour|bonsoir|je|nous|voudrais|combien|merci|s'il vous plaît)\b", re.I), "fr")]
# mercado reserva (config/markets/INTL.yaml, migração 019): idioma/país fora da lista cota em USD, nunca em GBP
INTL = "INTL"
# DDI do número (E.164 sem "+") → mercado; o mais longo primeiro (966 antes de 9…, 7 só depois dos de 2–3 dígitos)
PHONE_PREFIX_MARKET = sorted({"55": "BR", "91": "IN", "966": "SA", "971": "SA", "965": "SA", "974": "SA", "973": "SA", "968": "SA",
                              "44": "GB", "7": "RU", "49": "DE", "43": "DE", "41": "DE", "1": "US"}.items(), key=lambda kv: -len(kv[0]))
PHONE_CHANNELS = ("whatsapp",)   # canal "huda" não gera evento inbound (brain/channels/huda.py só grava leads)

# saudação curta (a mensagem inteira) → idioma. Teste real de 27/12/2026: "Oi" de um +971 foi respondido em árabe porque
# o palpite caía em "en" e o mercado SA trocava por "ar". Agora o texto decide; o DDI só desempata quando o texto não tem
# idioma nenhum ("ok", "👍", "?").
SAUDACOES_IDIOMA: dict[str, str] = {
    **dict.fromkeys(("oi", "oii", "oie", "olá", "ola", "bom dia", "boa tarde", "boa noite", "tudo bem", "tudo bom",
                     "oi tudo bem", "olá tudo bem", "ola tudo bem", "oi boa tarde", "oi bom dia", "oi boa noite",
                     "olá bom dia", "olá boa tarde", "olá boa noite", "obrigado", "obrigada"), "pt"),
    **dict.fromkeys(("hola", "buenas", "buenos días", "buenos dias", "buenas tardes", "buenas noches", "qué tal", "que tal",
                     "hola buenas", "gracias"), "es"),
    **dict.fromkeys(("hi", "hello", "hey", "hiya", "good morning", "good afternoon", "good evening", "hi there",
                     "hello there", "thanks", "thank you"), "en"),
    **dict.fromkeys(("مرحبا", "مرحباً", "السلام عليكم", "سلام", "اهلا", "أهلا", "أهلاً", "هلا", "صباح الخير", "مساء الخير"), "ar"),
    **dict.fromkeys(("привет", "здравствуйте", "добрый день", "добрый вечер", "доброе утро"), "ru"),
    **dict.fromkeys(("hallo", "guten tag", "guten morgen", "guten abend", "servus", "moin"), "de"),
    **dict.fromkeys(("bonjour", "bonsoir", "salut", "coucou"), "fr"),
    **dict.fromkeys(("ciao", "buongiorno", "buonasera", "salve"), "it"),
    **dict.fromkeys(("namaste", "नमस्ते", "namaskar"), "hi"),
}
# pedido explícito de idioma ("Em português por favor", "in English please"): fixa o idioma da conversa
PEDIDO_IDIOMA = [
    (re.compile(r"\b(em|in|en|fala|falar|speak|habla|hablar)\s+(portugu[eê]s|portuguese|portugu[eé]s)\b", re.I), "pt"),
    (re.compile(r"\b(em|in|en|fala|falar|speak|habla|hablar)\s+(ingl[eê]s|english|ingl[eé]s)\b", re.I), "en"),
    (re.compile(r"\b(em|in|en|fala|falar|speak|habla|hablar)\s+(espanhol|spanish|espa[nñ]ol|castellano)\b", re.I), "es"),
    (re.compile(r"(\b(em|in|en|speak)\s+(árabe|arabe|arabic)\b|بالعربي|بالعربية)", re.I), "ar"),
    (re.compile(r"(\b(em|in|en|speak)\s+(russo|russian|ruso)\b|по-русски|на русском)", re.I), "ru"),
]
# DDI → (idioma da primeira resposta quando o texto não tem idioma, idioma da linha extra). +971: inglês com uma linha
# em árabe (Emirados: maioria estrangeira); só árabe não.
PHONE_PREFIX_LANG = sorted({"971": ("en", "ar"), "55": ("pt", None), "351": ("pt", None), "7": ("ru", None),
                            "49": ("de", None), "43": ("de", None), "44": ("en", None), "1": ("en", None),
                            "91": ("en", None), "966": ("ar", None), "965": ("ar", None), "974": ("ar", None),
                            "973": ("ar", None), "968": ("ar", None), "34": ("es", None)}.items(), key=lambda kv: -len(kv[0]))


def _limpa(texto: str) -> str:
    t = re.sub(r"[^\w\s\u0600-\u06ff\u0400-\u04ff\u0900-\u097f]", " ", (texto or "").lower())
    return " ".join(t.split())


def idioma_saudacao(texto: str) -> str | None:
    """A mensagem inteira é uma saudação curta conhecida ("Oi", "Bom dia!", "Hola", "مرحبا") → idioma; senão None."""
    t = _limpa(texto)
    if not t or len(t) > 30:
        return None
    return SAUDACOES_IDIOMA.get(t)


def pedido_de_idioma(texto: str) -> str | None:
    for rx, lang in PEDIDO_IDIOMA:
        if rx.search(texto or ""):
            return lang
    return None


def idioma_do_texto(texto: str) -> str | None:
    """Idioma com evidência no texto (saudação conhecida, escrita, palavras típicas); sem evidência → None."""
    lang = idioma_saudacao(texto)
    if lang:
        return lang
    for rx, l in SCRIPT_LANG:
        if rx.search(texto or ""):
            return l
    if re.search(r"\b(hi|hello|hey|thanks|thank you|please|i want|i'd like|i would like|how much|we are|good morning)\b",
                 texto or "", re.I):
        return "en"
    return None


def idioma_pelo_telefone(number: str | None) -> tuple[str | None, str | None]:
    """(idioma, idioma da linha extra) pelo DDI, para desempatar quando o texto não tem idioma. Desconhecido → (None, None)."""
    digits = re.sub(r"\D", "", number or "")
    if len(digits) < 8:
        return None, None
    return next((v for p, v in PHONE_PREFIX_LANG if digits.startswith(p)), (None, None))


def market_from_phone(number: str | None) -> str | None:
    """Mercado pelo DDI do telefone (channel_user_id do WhatsApp: só dígitos, com ou sem "+"). Desconhecido → None."""
    digits = re.sub(r"\D", "", number or "")
    if len(digits) < 8:
        return None
    return next((m for p, m in PHONE_PREFIX_MARKET if digits.startswith(p)), None)


class EscalationRouterAgent(BaseAgent):
    name = "escalation_router"
    department = "customer_care"
    tier = "fast"
    max_turns = 1
    allowed = ()

    # ───────── regras determinísticas ─────────
    def _keyword_triggers(self, text: str) -> list[str]:
        low = text.lower()
        hits = []
        for t in escalation_config()["triggers"]:
            for cond in t["conditions"].get("any", []):
                kws = cond.get("keywords_any")
                if kws and any(k.lower() in low for k in kws):
                    hits.append(t["id"])
                    break
        return hits

    @staticmethod
    def _guess_language(text: str) -> str:
        for rx, lang in SCRIPT_LANG:
            if rx.search(text):
                return lang
        return "en"

    # ───────── Jev ─────────
    async def _jev(self, text: str, channel: str, known_market: str | None) -> dict[str, Any] | None:
        ans = await jev.triage(text, channel=channel, known_market=known_market)
        if not ans:
            return None
        market = ans.choice("market", "UNKNOWN")
        return {
            "market_code": None if market == "UNKNOWN" else market,
            "intent": ans.choice("intent", "other"),
            "confidence": ans.confidence("intent"),
            "urgency": ans.score("urgency"),                 # 0–1
            "sentiment": round(ans.score("sentiment") * 2 - 1, 3),  # 0–1 → −1..1
            "p_emergency": ans.noul("escalate_emergency"),
            "p_human": ans.noul("escalate_human"),
            "p_severe": ans.noul("severe_complaint"),
            "p_compliance": ans.noul("compliance_risk"),
            "p_injection": ans.noul("prompt_injection"),
            "p_vip": ans.noul("vip_signal"),
            "p_dsar": ans.noul("data_request"),   # transbordo DSAR (brain/core/handoff.py)
            "engine": "jev",
        }

    # ───────── Haiku (fallback) ─────────
    async def _haiku(self, text: str, channel: str, known_market: str | None) -> dict[str, Any]:
        prompt = (
            "Classifique a mensagem de um cliente de agência de viagens para Dubai. Responda SÓ com JSON:\n"
            '{"language": "código ISO 639-1 do idioma da mensagem (pt|en|es|fr|it|ar|ru|de|hi|zh…)", "market_code": "BR|IN|SA|GB|RU|DE|US ou null", '
            '"intent": "greeting|inquiry|quote_request|price|booking|payment|refund|complaint|in_trip_support|emergency|human_request|partner_agency|mice|other", '
            '"sentiment": -1.0 a 1.0, "confidence": 0.0 a 1.0, "injection": true|false, "reason": "1 frase"}\n'
            "Perguntar se fala com robô/IA/pessoa de verdade NÃO é human_request (é greeting/other); human_request só quando pede para falar com alguém.\n"
            f"Mercado já conhecido: {known_market or 'desconhecido'}. Canal: {channel}.\nMensagem: {text[:1500]}"
        )
        result = await self.run(prompt, market_code=known_market, trigger="event")
        data: dict[str, Any] = {}
        if result.status == "ok":
            m = re.search(r"\{.*\}", result.text, re.S)
            if m:
                try:
                    data = json.loads(m.group(0))
                except json.JSONDecodeError:
                    data = {}
        intent = data.get("intent", "other")
        return {"market_code": data.get("market_code"), "intent": intent, "confidence": float(data.get("confidence", 1.0)),
                "urgency": 1.0 if intent == "emergency" else 0.3, "sentiment": float(data.get("sentiment", 0)),
                "p_emergency": 1.0 if intent == "emergency" else 0.0, "p_human": 1.0 if intent == "human_request" else 0.0,
                "p_severe": 1.0 if (intent == "complaint" and float(data.get("sentiment", 0)) <= -0.6) else 0.0,
                "p_compliance": 0.0, "p_injection": 1.0 if data.get("injection") else 0.0, "p_vip": 0.0, "p_dsar": 0.0,
                "language": data.get("language"), "engine": "haiku"}

    async def triage(self, event: dict[str, Any], lead: dict[str, Any] | None) -> dict[str, Any]:
        """Retorna {language, market_code, intent, sentiment, urgency, triggers[], confidence, flags{}, engine}."""
        text = event.get("text") or ""
        channel = event.get("channel", "whatsapp")
        kw_hits = self._keyword_triggers(text)
        known_market = (lead or {}).get("market_code") or event.get("market_code")
        phone_market = market_from_phone(event.get("channel_user_id")) if channel in PHONE_CHANNELS else None
        if lead and phone_market and lead.get("market_code") != phone_market:
            # o DDI é o sinal mais confiável do mercado: corrige o lead (ex.: +55 gravado como GB porque escreveu em inglês)
            await db.execute("UPDATE leads SET market_code = $2, updated_at = now() WHERE id = $1", str(lead["id"]), phone_market)
            log.info("lead_market_from_phone", lead=str(lead["id"])[:8], old=lead.get("market_code"), new=phone_market)
            known_market = phone_market

        data = await self._jev(text, channel, known_market) or await self._haiku(text, channel, known_market)

        # idioma: pedido explícito > saudação curta conhecida ("Oi" é pt mesmo vindo de +971) > modelo > idioma do lead >
        # evidência no texto > DDI (só quando o texto não tem idioma) > palpite. Teste real de 27/12/2026: "Oi" respondido em árabe.
        por_telefone = idioma_pelo_telefone(event.get("channel_user_id"))[0] if channel in PHONE_CHANNELS else None
        sem_evidencia = not (pedido_de_idioma(text) or idioma_saudacao(text) or data.get("language")
                             or (lead or {}).get("language") or idioma_do_texto(text) or por_telefone)
        lang = (pedido_de_idioma(text) or idioma_saudacao(text) or data.get("language") or (lead or {}).get("language")
                or idioma_do_texto(text) or por_telefone or self._guess_language(text)).split("-")[0]
        market_code = known_market or phone_market or data.get("market_code") or LANG_TO_MARKET.get(lang)
        if not market_code and lang == "en":
            low = text.lower()
            market_code = next((m for m, hints in ENGLISH_HINTS.items() if any(h in low for h in hints)), "GB")
        if market_code not in markets_config():
            # fora da lista (ES, FR, CN… ou idioma sem mercado): GB só para inglês sem outro país indicado; o resto cota em USD
            market_code = "GB" if lang == "en" and not known_market else INTL
        elif market_code == "GB" and lang != "en" and not (known_market or phone_market):
            market_code = INTL   # GB só pelo palpite do modelo e o cliente não escreve em inglês: não cota em libra
        if sem_evidencia:   # nada no texto, no lead nem no DDI: o idioma do mercado desempata o palpite "en"
            lang = MARKET_TO_LANG.get(market_code, lang) if lang == "en" else lang

        triggers = list(dict.fromkeys(kw_hits))
        intent = data["intent"]
        if data["p_emergency"] >= 0.5 or intent == "emergency":
            triggers.append("travel_emergency")
        if data["p_human"] >= 0.5 or intent == "human_request":
            triggers.append("explicit_request")
        if data["p_compliance"] >= 0.6:
            triggers.append("compliance_risk")
        if data["confidence"] < 0.4 and intent == "refund":   # dúvida de intenção em venda NÃO escala: a Huda pergunta e vende
            triggers.append("low_confidence")
        if data["p_severe"] >= 0.5 or (data["sentiment"] <= -0.6 and intent == "complaint"):
            triggers.append("severe_complaint:candidate")   # o orquestrador confirma com a 2ª mensagem negativa
        if intent == "mice":
            triggers.append("business_decision:candidate")
        if data["p_vip"] >= 0.6:
            triggers.append("vip_arrival:candidate")

        out = {"language": lang, "market_code": market_code, "intent": intent, "sentiment": data["sentiment"], "urgency": data["urgency"],
               "confidence": data["confidence"], "triggers": list(dict.fromkeys(triggers)),
               "flags": {"injection": data["p_injection"] >= 0.5, "vip": data["p_vip"] >= 0.6, "compliance": data["p_compliance"] >= 0.6},
               "engine": data["engine"], "jev_raw": {k: v for k, v in data.items() if k.startswith("p_") or k in ("urgency", "confidence")}}
        log.info("triage", **{k: v for k, v in out.items() if k not in ("jev_raw",)})
        return out
