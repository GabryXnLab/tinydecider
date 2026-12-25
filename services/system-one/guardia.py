"""Guardia al confine: riconosce segreti nello `state` (e nelle domande) prima che escano verso un fornitore cloud o Colab.

Funzione pura (niente log, niente I/O). In dubbio non si esce: un falso positivo costa una
risposta locale, un falso negativo fa uscire un segreto. Restituisce solo il NOME del pattern,
mai il testo trovato.
"""
import json
import re

_SOLO_MASCHERA = r"(?![*•#xX.\-]+(?:[\s\"',;\\@]|$))"  # «password: ********» è un valore oculato, non un segreto
_NON_ALNUM = r"(?<![A-Za-z0-9])"

# Sotto gli 8 caratteri vale solo per le parole che dicono «password»: `token: abc` resta testo.
_CHIAVE_PWD = r"(?:password|passwd|pwd)[\"'\\]*\s*"
# Segnaposto, tipi e parole di diagnostica che compaiono al posto del valore.
_NON_PASSWORD = (r"(?!(?:none|null|nil|true|false|undefined|empty|string|str|bytes|bool|input|reset|hidden|required|optional"
                 r"|wrong|invalid|expired|missing|changed|errata|sbagliata|scaduta|vuota|assente|mancante)(?![A-Za-z0-9]))")
# Niente `$VAR`, `<segnaposto>`, né percorsi: `PWD=/…` è in ogni dump d'ambiente.
_VALORE_CORTO = _NON_PASSWORD + _SOLO_MASCHERA + r"(?![$<{%\[/~.])[^\s\"',;\\()&]"
_FINE = r"(?=[\"'\\]*(?:[ \t]*(?:[,;&}\]\r\n]|$)|\\[nrt]))"

# Cookie dal nome qualunque: conta il valore opaco (lettere e cifre), salvo preferenze, statistiche e attributi.
_COOKIE_INNOCUI = r"(?!(?:lang|locale|theme|consent|tz|timezone|path|domain|expires|max-age|samesite|_g[A-Za-z0-9_]*|_fbp|utm[A-Za-z0-9_]*)=)"
# Senza `=`: ogni nome si guarda una volta sola, anche su «a=a=a=…».
_OPACO = r"[A-Za-z0-9._~+/%-]"

# Ordine = priorità del nome restituito.
_PATTERN: list[tuple[str, re.Pattern]] = [
    ("pem", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")),
    ("sk", re.compile(_NON_ALNUM + r"sk-[A-Za-z0-9_-]{20,}")),
    ("github", re.compile(
        _NON_ALNUM + r"(?:(?:ghp|gho|ghs|ghu|ghr)_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{22,})")),
    ("aws", re.compile(_NON_ALNUM + r"(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])")),
    ("google", re.compile(_NON_ALNUM + r"(?:AIza[A-Za-z0-9_-]{35}|ya29\.[A-Za-z0-9_-]{30,})")),
    ("stripe", re.compile(_NON_ALNUM + r"[sr]k_live_[A-Za-z0-9]{16,}")),
    ("jwt", re.compile(
        r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{5,}\.eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}")),
    ("huggingface", re.compile(_NON_ALNUM + r"hf_[A-Za-z0-9]{30,}")),
    ("telegram", re.compile(r"(?<![0-9])[0-9]{8,10}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])")),
    ("slack", re.compile(_NON_ALNUM + r"xox[abposre]-[A-Za-z0-9-]{10,}")),
    # Credenziali dentro un URL (`schema://utente:password@host`); `:***@` dei log di CI è una maschera.
    ("url", re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]*://[^\s/:@]*:(?![*•#xX.\-]+@)[^\s/@]+@")),
    ("bearer", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}", re.I)),
    ("basic", re.compile(r"authorization[\"'\\]*\s*[:=]\s*[\"'\\]*basic\s+[A-Za-z0-9+/=]{8,}", re.I)),
    # Solo i cookie che portano una sessione: lingua e tema non sono segreti.
    ("cookie", re.compile(
        r"cookie[\"'\\]*\s*[:=](?:(?!cookie)[^\r\n])*?"
        + r"(?<![A-Za-z0-9_.-])(?=[A-Za-z0-9_.-]*?(?:sess|sid|token|auth))[A-Za-z0-9_.-]++=[A-Za-z0-9._~+/%=-]{16,}", re.I)),
    ("cookie", re.compile(
        # Possessivi: il corpo che segue accetta anche gli spazi, e rilasciarli uno a uno costa il cubo.
        r"cookie[\"'\\]*\s*[:=]\s*+[\"'\\]*+(?:(?!cookie)[^\r\n\"\\])*?(?<![A-Za-z0-9_.-])" + _COOKIE_INNOCUI + r"[A-Za-z0-9_.-]+="
        + rf"(?={_OPACO}*[A-Za-z])(?={_OPACO}*[0-9]){_OPACO}{{16,}}", re.I)),
    # Anche la forma JSON (`"password": "v"`, o con virgolette escapate dentro una stringa).
    ("coppia", re.compile(
        r"(?:password|passwd|token|secret(?:[_-]?(?:access[_-]?)?key)?|api[_-]?key)[\"'\\]*\s*[:=]\s*[\"'\\]*" + _SOLO_MASCHERA
        + r"[^\s\"',;\\]{8,}", re.I)),
    # `=` è un'assegnazione: basta il valore. Dopo `:` in prosa («password: reset link sent») serve una cifra o un
    # simbolo, oppure che il valore chiuda la riga o il campo. Oltre 256 caratteri è un segreto comunque: senza tetto
    # «pwd:pwd:pwd:…(» costa il quadrato della lunghezza.
    ("coppia", re.compile(_CHIAVE_PWD + r"=\s*[\"'\\]*" + _VALORE_CORTO + r"{4,}", re.I)),
    ("coppia", re.compile(
        _CHIAVE_PWD + r":\s*[\"'\\]*(?:" + _VALORE_CORTO + r"{257}|(?=[^\s\"',;\\()&]{0,256}[^A-Za-z\s\"',;\\()&])" + _VALORE_CORTO
        + r"{4,256}(?![^\s\"',;\\&])|" + _VALORE_CORTO + r"{4,256}" + _FINE + ")", re.I)),
]

# L'esame costa circa 0,7 s e 64 MiB per MiB di testo, nel ciclo del servizio: oltre il tetto non si guarda e non si esce.
LUNGHEZZA_MAX = 512 * 1024


def controlla(state) -> str | None:
    """Nome del primo pattern di segreto trovato in `state` («dimensione» se è troppo lungo per esaminarlo), o None."""
    testo = state if isinstance(state, str) else json.dumps(state, ensure_ascii=False)
    if len(testo) > LUNGHEZZA_MAX:
        return "dimensione"
    for nome, rx in _PATTERN:
        if rx.search(testo):
            return nome
    return None
