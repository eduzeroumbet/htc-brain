"""Huda responde em nota de voz no WhatsApp (OpenAI TTS gpt-4o-mini-tts, a mesma tecnologia da rádio).

Quando (decidir_voz, chamado pelo consultor antes de responder; só canal "whatsapp" e HUDA_VOICE_REPLIES ligado):
  (a) a última mensagem do cliente foi áudio (inbound["audio"], marcado pelos dois canais do WhatsApp); ou
  (b) o cliente pediu resposta em áudio ("manda um áudio", "send a voice note"…, nos idiomas atendidos): liga a preferência
      do contato em Redis (VOICE_PREF_KEY, 30 dias, renovada a cada pedido) até ele pedir texto ("pode escrever",
      "text please"…), que apaga a preferência. Pedido de texto vence, mesmo vindo num áudio.
Como (whatsapp_voz em brain/channels/__init__.py): texto_falado() faz a versão falada da resposta final (sem markdown,
  emoji, URL, e-mail nem código interno; moedas por extenso; até ~900 caracteres, se maior resume e convida a ler o
  texto) → sintetizar() (POST /v1/audio/speech, response_format "opus" = Ogg/Opus de nota de voz, sem ffmpeg; timeout curto
  e 1 nova tentativa) → envio pelo mesmo canal do cliente. precisa_texto() decide se o texto escrito vai junto (link,
  valor, lista > 3 itens, código de reserva, e-mail ou > 900 caracteres). Falhou o TTS ou o envio do áudio: vai o texto.
Custo: cada síntese vira uma linha em agent_runs (agent "consultant", trigger "tts", custo estimado) — o mesmo controle
  diário de config/budgets.yaml (tokens.per_agent_daily_cap_usd.consultant); os tetos não mudam.
A instrução de interpretação não menciona tecnologia: a Huda nunca se identifica como IA.
"""
from __future__ import annotations

import asyncio
import os
import re
import time
import unicodedata
from typing import Any

import httpx
import structlog

from brain.core import bus, db, guardrails, transcribe
from brain.settings import get_settings

log = structlog.get_logger(__name__)

TTS_URL = "https://api.openai.com/v1/audio/speech"
TTS_TIMEOUT_S = 20.0             # curto: o cliente está esperando; falhou duas vezes, vai o texto
TTS_ATTEMPTS = 2                 # 1 tentativa + 1 nova
SPEECH_MAX_CHARS = 900           # acima disso a fala resume e convida a ler a mensagem escrita
SPEECH_SUMMARY_CHARS = 700       # orçamento do resumo, antes do convite
VOICE_PREF_KEY = "huda:voice_pref:{digits}"   # Redis: "on" = o contato pediu resposta em áudio
VOICE_PREF_TTL_S = 30 * 24 * 3600
REDIS_TIMEOUT_S = 2.0
# custo estimado do gpt-4o-mini-tts: ~USD 0,015 por minuto de áudio (saída) + USD 0,60/M tokens de texto (entrada);
# fala de conversa ~15 caracteres por segundo → 900 caracteres ≈ 1 minuto
TTS_USD_PER_MINUTE = 0.015
TTS_USD_PER_INPUT_TOKEN = 0.60 / 1_000_000
CHARS_PER_MINUTE = 900

AUDIO_PREFIX = "[áudio do cliente, transcrito]"
NOTA_AUDIO = ("Esta resposta vai ao cliente como nota de voz (o sistema converte o seu texto em fala): escreva como quem "
              "fala, frases curtas e naturais, sem listas, emojis nem markdown. Nunca diga que não consegue mandar áudio.")

LANGS = ("pt", "en", "es", "ar", "ru", "fr", "de", "it", "hi")
ACCENTS = {
    "pt": "Brazilian Portuguese (pt-BR), with a natural Brazilian accent",
    "en": "English, with a natural, polished international accent",
    "es": "Spanish, with a natural native Spanish accent",
    "ar": "Gulf Arabic (Khaleeji), with a native Emirati/Gulf accent",
    "ru": "Russian, with a natural native Russian accent",
    "fr": "French, with a natural native French accent",
    "de": "German, with a natural native German accent",
    "it": "Italian, with a natural native Italian accent",
    "hi": "Hindi, with a natural native Indian accent (Hinglish when the text mixes English)",
}
INVITES = {
    "pt": "O resto deixei por escrito aqui na conversa, dá uma olhada com calma.",
    "en": "I've put the rest in writing here in the chat, take a look when you can.",
    "es": "El resto te lo dejé por escrito aquí en el chat, míralo con calma.",
    "ar": "تركت لك باقي التفاصيل مكتوبة هنا في المحادثة، اطّلع عليها براحتك.",
    "ru": "Остальное я написала здесь в чате, посмотрите, когда будет удобно.",
    "fr": "Le reste, je vous l'ai écrit ici dans la conversation, regardez tranquillement.",
    "de": "Den Rest habe ich Ihnen hier im Chat aufgeschrieben, schauen Sie in Ruhe rein.",
    "it": "Il resto te l'ho scritto qui in chat, dai un'occhiata con calma.",
    "hi": "Baaki sab maine yahin chat mein likh diya hai, aaram se dekh lijiye.",
}
# moeda → palavra falada por idioma (ordem: USD, BRL, AED, EUR, GBP, INR, SAR, RUB)
_CUR_KEYS = ("usd", "brl", "aed", "eur", "gbp", "inr", "sar", "rub")
_CUR_WORDS = {
    "pt": ("dólares", "reais", "dirhams", "euros", "libras", "rúpias", "riais sauditas", "rublos"),
    "en": ("dollars", "reais", "dirhams", "euros", "pounds", "rupees", "riyals", "roubles"),
    "es": ("dólares", "reales", "dírhams", "euros", "libras", "rupias", "riales", "rublos"),
    "ar": ("دولار", "ريال برازيلي", "درهم", "يورو", "جنيه إسترليني", "روبية", "ريال", "روبل"),
    "ru": ("долларов", "реалов", "дирхамов", "евро", "фунтов", "рупий", "риялов", "рублей"),
    "fr": ("dollars", "réais", "dirhams", "euros", "livres", "roupies", "riyals", "roubles"),
    "de": ("Dollar", "Real", "Dirham", "Euro", "Pfund", "Rupien", "Riyal", "Rubel"),
    "it": ("dollari", "real", "dirham", "euro", "sterline", "rupie", "riyal", "rubli"),
    "hi": ("dollar", "real", "dirham", "euro", "pound", "rupaye", "riyal", "rubal"),
}
_CUR_CODES = {"US$": "usd", "U$": "usd", "$": "usd", "USD": "usd", "R$": "brl", "BRL": "brl", "AED": "aed", "DH": "aed",
              "DHS": "aed", "€": "eur", "EUR": "eur", "£": "gbp", "GBP": "gbp", "₹": "inr", "INR": "inr", "RS": "inr",
              "RS.": "inr", "SAR": "sar", "RUB": "rub"}
_THOUSAND_WORD = {"pt": "mil", "es": "mil", "en": "thousand", "fr": "mille", "de": "tausend", "it": "mila", "ru": "тысяч",
                  "ar": "ألف", "hi": "hazaar"}
_DECIMAL_SEP = {"en": ".", "hi": "."}   # o resto usa vírgula decimal

# ───────────────────────── limpeza da fala ─────────────────────────
_MD_LINK_RX = re.compile(r"\[([^\]\n]+)\]\((?:https?://|www\.)[^)\s]+\)")
_URL_RX = re.compile(r"(?:https?://|www\.)\S+", re.I)
_DOMAIN_RX = re.compile(r"(?<![@\w])[\w-]+(?:\.[\w-]+)*\.(?:com|net|org|llc|ae|br|io|uk|info)(?:/\S*)?(?![\w.-]*\w)", re.I)
_EMAIL_RX = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# código interno ou de reserva: maiúsculas e dígitos juntos, 5+ caracteres (HCTE-2026-0042, BKG12345, Q7F3KD); "A380" fica
_CODE_RX = re.compile(r"(?<![\w-])(?=[A-Z0-9-]*\d)(?=[A-Z0-9-]*[A-Z])[A-Z0-9][A-Z0-9-]{4,}(?![\w-])")
_BOOKING_WORDS_RX = re.compile(r"(c[oó]digo de reserva|booking (ref|reference|code)|confirmation (number|code)|localizador|"
                               r"\bpnr\b|n[uú]mero da reserva|n[uú]mero de reserva|номер бронирования|رقم الحجز)", re.I)
_BULLET_RX = re.compile(r"(?m)^[ \t]*(?:[-*•▪◦·]|\d{1,2}[.)])[ \t]+")
_DAY_LINE_RX = re.compile(r"(?mi)^[ \t]*(?:[-*•]\s*)?(?:dia|day|día|jour|tag|giorno|день|اليوم|din)\s*\d{1,2}\b")
_EMPHASIS_RX = re.compile(r"(\*\*|__|\*|_|~~|`+)(?=\S)(.+?)(?<=\S)\1")
_HEADING_RX = re.compile(r"(?m)^[ \t]*(#{1,6}|>)[ \t]*")
_THOUSANDS_RX = re.compile(r"(?<![\d.,])(\d{1,3})((?:[.,\u00a0\u202f ]\d{3})+)(?:([.,])(\d{1,2}))?(?![\d])")
_AMOUNT = r"\d{1,3}(?:[.,\u00a0\u202f ]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?"
_SCALE = r"(?:\s?(?P<scale>mil|k|thousand))?"
_CUR_PREFIX_RX = re.compile(rf"(?P<cur>US\$|U\$|R\$|\$|€|£|₹|USD|BRL|AED|EUR|GBP|INR|SAR|RUB|Dhs?\.?|Rs\.?)\s?(?P<num>{_AMOUNT}){_SCALE}(?!\w)",
                            re.I)
_CUR_SUFFIX_RX = re.compile(rf"(?<![\w.,])(?P<num>{_AMOUNT}){_SCALE}\s?(?P<cur>USD|BRL|AED|EUR|GBP|INR|SAR|RUB|€|£)(?!\w)", re.I)
_INSTALLMENTS_RX = re.compile(r"(?<!\w)(\d{1,2})\s?x(?!\w)")


def lang2(language: str | None, default: str = "en") -> str:
    code = (language or "").strip().split("-")[0].split("_")[0].lower()
    return code if code in LANGS else default


def _is_emoji(ch: str) -> bool:
    cp = ord(ch)
    if ch in ("\u200d", "\ufe0f", "\ufe0e", "\u20e3"):
        return True
    if 0x1F000 <= cp <= 0x1FAFF or 0x2600 <= cp <= 0x27BF or 0x2B00 <= cp <= 0x2BFF or 0xE0000 <= cp <= 0xE007F:
        return True
    return unicodedata.category(ch) in ("So", "Cs")


def _sem_emoji(text: str) -> str:
    return "".join(ch for ch in text if not _is_emoji(ch))


def _numero_falado(num: str, lang: str) -> str:
    """"1.200" / "1,200" / "50 000" → "1200"; centavos com o separador decimal do idioma ("1.200,50" → "1200,50")."""
    raw = num.replace("\u00a0", " ").replace("\u202f", " ")
    m = re.fullmatch(r"(\d{1,3}(?:[., ]\d{3})+)(?:([.,])(\d{1,2}))?", raw)
    if m:
        inteiro, cents = re.sub(r"\D", "", m.group(1)), m.group(3)
    else:
        m2 = re.fullmatch(r"(\d+)(?:[.,](\d{1,2}))?", raw)
        inteiro, cents = (m2.group(1), m2.group(2)) if m2 else (re.sub(r"\D", "", raw), None)
    if cents and int(cents):
        return f"{inteiro}{_DECIMAL_SEP.get(lang, ',')}{cents}"
    return inteiro


def _moeda_falada(text: str, lang: str) -> str:
    words = dict(zip(_CUR_KEYS, _CUR_WORDS.get(lang, _CUR_WORDS["en"])))

    def _troca(m: re.Match[str]) -> str:
        key = _CUR_CODES.get(m.group("cur").upper().rstrip("."), _CUR_CODES.get(m.group("cur").upper()))
        if not key:
            return m.group(0)
        scale = f" {_THOUSAND_WORD.get(lang, 'thousand')}" if m.group("scale") else ""
        return f"{_numero_falado(m.group('num'), lang)}{scale} {words[key]}"

    text = _CUR_PREFIX_RX.sub(_troca, text)
    return _CUR_SUFFIX_RX.sub(_troca, text)


def _resumir(sentencas: list[str], limite: int) -> str:
    out: list[str] = []
    total = 0
    for s in sentencas:
        if out and total + len(s) + 1 > limite:
            break
        out.append(s if len(s) <= limite else s[:limite].rsplit(" ", 1)[0] + ".")
        total += len(out[-1]) + 1
    return " ".join(out)


def texto_falado(text: str, language: str | None = None) -> str:
    """Versão falada da resposta final: sem marcador de item, links, URLs, domínios, e-mails, códigos internos, markdown
    nem emojis; moedas por extenso no idioma ("US$ 1.200" → "1200 dólares"), milhar sem separador; listas viram frases.
    Até SPEECH_MAX_CHARS; maior que isso (ou resposta escrita maior que isso), fala os primeiros pontos e convida a ler a
    mensagem escrita. Nada sobra → "" (quem chama manda só o texto)."""
    lang = lang2(language)
    t = guardrails.ITEM_MARKER_RX.sub("", text or "")
    t = _MD_LINK_RX.sub(r"\1", t)
    t = _URL_RX.sub("", t)
    t = _EMAIL_RX.sub("", t)
    t = _DOMAIN_RX.sub("", t)
    t = _CODE_RX.sub("", t)
    t = _sem_emoji(t)
    t = _HEADING_RX.sub("", t)
    t = _BULLET_RX.sub("", t)
    for _ in range(2):
        t = _EMPHASIS_RX.sub(r"\2", t)
    t = t.replace("**", "").replace("__", "").replace("`", "")
    t = _moeda_falada(t, lang)
    t = _THOUSANDS_RX.sub(lambda m: _numero_falado(m.group(0), lang), t)
    if lang in ("pt", "es"):
        t = _INSTALLMENTS_RX.sub(lambda m: f"{m.group(1)} {'vezes' if lang == 'pt' else 'cuotas'}", t)
    # cada linha vira frase; sobras de pontuação de link/código removido saem
    linhas = []
    for linha in t.split("\n"):
        linha = re.sub(r"[ \t]+", " ", linha).strip(" \t:-–—,(")
        linha = re.sub(r"\(\s*\)|\[\s*\]", "", linha).strip()
        if not linha or not any(ch.isalnum() for ch in linha):
            continue
        linhas.append(linha if linha[-1] in ".!?…؟。" else linha + ".")
    falado = re.sub(r"\s+([,.!?;:])", r"\1", " ".join(linhas)).strip()
    if not falado:
        return ""
    if len(falado) > SPEECH_MAX_CHARS or len(text or "") > SPEECH_MAX_CHARS:
        sentencas = [s for s in re.split(r"(?<=[.!?…؟])\s+", falado) if s]
        falado = f"{_resumir(sentencas, SPEECH_SUMMARY_CHARS)} {INVITES[lang]}".strip()
    return falado


def precisa_texto(text: str) -> bool:
    """O texto escrito vai junto com o áudio: link, preço/valor, lista com mais de 3 itens, código de reserva, e-mail ou
    mais de SPEECH_MAX_CHARS caracteres. Fora isso, só o áudio."""
    t = text or ""
    if len(t) > SPEECH_MAX_CHARS:
        return True
    if _URL_RX.search(t) or _MD_LINK_RX.search(t) or _DOMAIN_RX.search(_EMAIL_RX.sub("", t)):
        return True
    if _EMAIL_RX.search(t) or guardrails.tem_valor(t):
        return True
    if _CODE_RX.search(t) or _BOOKING_WORDS_RX.search(t):
        return True
    itens = len(_BULLET_RX.findall(t)) + len([m for m in _DAY_LINE_RX.finditer(t) if not _BULLET_RX.match(m.group(0))])
    return itens > 3


# ───────────────────────── pedido de áudio / de texto ─────────────────────────
def _norm(text: str) -> str:
    t = unicodedata.normalize("NFD", (text or "").lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", t.replace("’", "'"))


# "audio guide"/"audioguia" (passeio com guia de áudio) não é pedido de resposta em áudio
_AUD = r"audios?(?!\s?-?gui)"
_PEDE_AUDIO = [
    # pt
    rf"\b(manda|mande|mandar|envia|envie|enviar|grava|grave|gravar)\b( me)?( um| uns| o)? {_AUD}\b",
    rf"\b(responde|responda|fala|fale|explica|explique|me conta|me explica)\b.{{0,15}}\b(por|em|num|via) {_AUD}\b",
    rf"\b(prefiro|melhor|pode ser) (por |em )?{_AUD}\b", r"\bmensage(m|ns) de voz\b", r"\bnotas? de voz\b",
    rf"\bpor {_AUD}\b",
    # en
    r"\bvoice ?(note|message|memo|msg|recording)s?\b",
    rf"\b(send|record)( me)?( an?| some)? (audio|voice)(?!\s?-?guide)( note| message| msg| clip)?\b",
    r"\b(reply|answer|respond|talk to me|explain)\b.{0,15}\b(by|in|via|with an?) (audio|voice)(?!\s?-?guide)\b",
    r"\bprefer (audio|voice)(?!\s?-?guide)\b",
    # es
    rf"\b(mandame|enviame|grabame|manda|envia|graba)\b( me)?( un| unos)? {_AUD}\b", r"\b(mensaje|nota)s? de voz\b",
    rf"\b(respondeme|contestame|responde|contesta|explicame)\b.{{0,15}}\b(en|por|con un) {_AUD}\b",
    # fr
    r"\b(message|note)s? vocale?s?\b", r"\b(envoie|envoyez)(-moi)?\b( un)? (audio|vocal)\b", r"\bpar vocal\b",
    # de
    r"\bsprach(nachricht|memo|notiz)", r"\b(schick|schicken|sende|senden)\b.{0,20}\b(audio|sprach)",
    # it
    r"\b(messaggio|nota|messaggi|note) vocal[ei]\b", r"\b(mandami|inviami|registrami)\b( un)? (audio|vocale)\b",
    r"\bin vocale\b",
    # ru
    r"голосов(ое|ым|ые|ых)", r"аудиосообщени", r"(запиши|пришли|отправь)\w*.{0,15}аудио",
    # ar
    r"(رسالة|رسايل|رسائل) صوتي", r"تسجيل صوتي", r"\bفويس\b", r"(ارسل|ارسلي|ابعث|ابعثي|سجل|سجلي).{0,15}(صوت|فويس)",
    # hi
    r"\baudio (bhejo|bhej do|bhejiye|bhejna|me bhejo|message)\b", r"\bvoice (bhejo|bhejiye)\b", r"वॉइस", r"ऑडियो",
]
_PEDE_TEXTO = [
    # pt
    r"\bpor escrito\b", r"\b(em|por) texto\b", r"\bprefiro (que (voce )?escreva|texto|ler|escrito)\b",
    r"\bnao (consigo|posso|da pra|da para) (ouvir|escutar)\b", r"\bsem audios?\b",
    r"\b(para|pare|chega) de (mandar |enviar )?audios?\b", r"\bnao (me )?(mande|manda|envie|envia) (mais )?audios?\b",
    # en
    r"\bin writing\b", r"\bprefer (text|texts|writing|reading|messages)\b", r"\b(by|in|via) text\b", r"\btext only\b",
    r"\b(can'?t|cannot|can not|unable to) (listen|hear|play)\b", r"\bno (more )?(audios?|voice)(?!\s?-?guide)( notes?| messages?)?\b",
    r"\bstop (sending )?(audio|voice)", r"\bjust text\b", r"\b(text|type) it( instead| please)?\b",
    r"\b(text|texts|writing),? (please|pls|instead)\b",
    # es
    r"\bprefiero (texto|escrito|leer|que escribas)\b", r"\bno puedo (escuchar|oir)\b", r"\bsin audios?\b",
    r"\b(escribeme|escribime)\b",
    # fr
    r"\bpar ecrit\b", r"\bpas (d'audio|de vocal|de vocaux)\b", r"\bje ne peux pas (ecouter|entendre)\b",
    # de
    r"\bschriftlich\b", r"\b(keine|kein) (sprachnachrichten?|audio)\b", r"\blieber (text|schreiben|lesen)\b",
    r"\bkann (gerade )?nicht (zuhoren|horen)\b",
    # it
    r"\bper iscritto\b", r"\bniente (audio|vocali)\b", r"\bnon posso (ascoltare|sentire)\b",
    # ru
    r"текстом", r"не могу (слушать|послушать)", r"без (аудио|голосовых)",
    # ar
    r"بالكتابة", r"(رسالة|رسايل) نصي", r"لا (استطيع|اقدر) (الاستماع|اسمع)",
    # hi
    r"\blikh(kar| kar| ke)\b", r"\btext (karo|kijiye|bhejo)\b", r"लिखकर",
]
_PEDE_AUDIO_RX = re.compile("|".join(f"(?:{p})" for p in _PEDE_AUDIO), re.I)
_PEDE_TEXTO_RX = re.compile("|".join(f"(?:{p})" for p in _PEDE_TEXTO), re.I)


def pedido_de_formato(text: str) -> str | None:
    """"audio" se o cliente pediu resposta em áudio, "texto" se pediu texto (vence), None se não pediu nada."""
    t = _norm(str(text or "").replace(AUDIO_PREFIX, ""))
    if not t.strip():
        return None
    if _PEDE_TEXTO_RX.search(t):
        return "texto"
    if _PEDE_AUDIO_RX.search(t):
        return "audio"
    return None


def pref_key(number: Any) -> str:
    return VOICE_PREF_KEY.format(digits=re.sub(r"\D", "", str(number or "").split("@", 1)[0]))


async def _redis(op: str, *args: Any, **kwargs: Any) -> Any:
    """Operação no Redis com timeout curto; Redis fora → None (a resposta segue em texto, nunca cai)."""
    try:
        return await asyncio.wait_for(getattr(bus.client(), op)(*args, **kwargs), timeout=REDIS_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001
        log.debug("voice_redis_failed", op=op, error=type(exc).__name__)
        return None


async def preferencia(number: Any) -> bool:
    return await _redis("get", pref_key(number)) == "on"


async def definir_preferencia(number: Any, ligada: bool) -> None:
    if ligada:
        await _redis("set", pref_key(number), "on", ex=VOICE_PREF_TTL_S)
    else:
        await _redis("delete", pref_key(number))
    log.info("voice_preference", on=ligada)


async def lembrar_idioma(number: Any, language: str | None) -> None:
    """Idioma do contato para a dica da transcrição do próximo áudio (transcribe.LANG_KEY)."""
    code = transcribe._iso2(language)
    if code and re.sub(r"\D", "", str(number or "")):
        await _redis("set", transcribe.lang_key(number), code, ex=transcribe.LANG_TTL_S)


async def decidir_voz(event: dict[str, Any], triage: dict[str, Any] | None = None, lead: dict[str, Any] | None = None) -> bool:
    """True = a resposta desta mensagem vai em nota de voz. Só WhatsApp com HUDA_VOICE_REPLIES ligado. Atualiza a preferência
    do contato quando a mensagem pede áudio ou texto e grava o idioma para a próxima transcrição. Nunca levanta."""
    if event.get("channel") != "whatsapp" or not get_settings().huda_voice_replies:
        return False
    number = event.get("channel_user_id")
    try:
        await lembrar_idioma(number, (triage or {}).get("language") or (lead or {}).get("language"))
        if event.get("team_brief"):   # resposta da equipe pelo HTC OS: a mensagem do cliente já foi tratada antes
            return await preferencia(number)
        pedido = pedido_de_formato(str(event.get("text") or ""))
        if pedido == "texto":
            await definir_preferencia(number, False)
            return False
        if pedido == "audio":
            await definir_preferencia(number, True)
            return True
        if event.get("audio"):
            return True
        return await preferencia(number)
    except Exception as exc:  # noqa: BLE001
        log.warning("voice_decision_failed", error=type(exc).__name__)
        return bool(event.get("audio"))


# ───────────────────────── síntese ─────────────────────────
def instrucoes(language: str | None) -> str:
    accent = ACCENTS[lang2(language)]
    return ("Voice affect: a luxury travel concierge based in Dubai; warm, elegant, attentive and confident. "
            "Tone: personal and welcoming, like a voice note sent to a valued client. "
            "Pacing: natural conversational rhythm, relaxed but never slow, with brief natural pauses between ideas; "
            "never sound like a narrator, an advert or an announcement. "
            f"Language and accent: speak {accent}. "
            "Pronunciation: say numbers, prices, dates and times the way a native speaker says them out loud; say place names "
            "such as Burj Khalifa, Abu Dhabi and Palm Jumeirah naturally.")


def custo_estimado(chars: int) -> float:
    return round(chars / CHARS_PER_MINUTE * TTS_USD_PER_MINUTE + chars / 4 * TTS_USD_PER_INPUT_TOKEN, 5)


async def _registrar(status: str, chars: int, model: str, ms: int, erro: str | None = None) -> None:
    """agent_runs (agent consultant, trigger tts): entra no gasto diário do consultor (config/budgets.yaml). Falha só loga."""
    try:
        await db.log_agent_run(agent="consultant", department="customer_care", trigger="tts", model=model,
                               input_summary=f"tts {chars} caracteres", status=status,
                               cost_usd=custo_estimado(chars) if status == "ok" else 0.0, duration_ms=ms, error=erro)
    except Exception as exc:  # noqa: BLE001
        log.warning("tts_cost_log_failed", error=type(exc).__name__)


async def sintetizar(speech: str, language: str | None = None) -> bytes | None:
    """Fala → Ogg/Opus (nota de voz do WhatsApp) pela OpenAI. Timeout curto e 1 nova tentativa (4xx que não seja 429 não
    repete). Sem chave, vazio ou falha → None (registrada em log e em agent_runs; quem chama manda o texto)."""
    s = get_settings()
    key = os.getenv("OPENAI_API_KEY", "").strip()
    if not speech.strip():
        return None
    if not key:
        log.warning("tts_no_key")
        return None
    body = {"model": s.huda_tts_model, "voice": s.huda_tts_voice, "input": speech, "instructions": instrucoes(language),
            "response_format": "opus"}
    t0, erro = time.perf_counter(), ""
    for attempt in range(1, TTS_ATTEMPTS + 1):
        try:
            async with httpx.AsyncClient(timeout=TTS_TIMEOUT_S) as c:
                r = await c.post(TTS_URL, headers={"Authorization": f"Bearer {key}"}, json=body)
            if r.status_code < 400 and r.content:
                await _registrar("ok", len(speech), s.huda_tts_model, int((time.perf_counter() - t0) * 1000))
                return r.content
            erro = f"HTTP {r.status_code}"
            log.warning("tts_failed", attempt=attempt, status=r.status_code, body=r.text[:200])
            if 400 <= r.status_code < 500 and r.status_code != 429:
                break
        except httpx.HTTPError as exc:
            erro = type(exc).__name__
            log.warning("tts_failed", attempt=attempt, error=erro)
    log.error("tts_gave_up", error=erro, chars=len(speech))
    await _registrar("error", len(speech), s.huda_tts_model, int((time.perf_counter() - t0) * 1000), erro)
    return None


async def audio_da_resposta(text: str, language: str | None = None) -> bytes | None:
    """Resposta final → áudio pronto para enviar, ou None (fala vazia depois da limpeza, sem chave ou TTS falhou)."""
    speech = texto_falado(text, language)
    if not speech:
        return None
    return await sintetizar(speech, language)
