"""Guardia al confine: riconosce segreti nello `state` (e nelle domande) prima che escano verso un fornitore cloud o Colab.

Funzione pura (niente log, niente I/O). In dubbio non si esce: un falso positivo costa una
risposta locale, un falso negativo fa uscire un segreto. Restituisce solo il NOME del pattern,
mai il testo trovato.
"""
import json
import re

_SOLO_MASCHERA = r"(?![*•#xX.\-]+(?:[\s\"',;\\@]|$))"  # «password: ********» è un valore oculato, non un segreto
_NON_ALNUM = r"(?<![A-Za-z0-9])"

# Ordine = priorità del nome restituito.
_PATTERN: list[tuple[str, re.Pattern]] = [
    ("pem", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")),
    ("sk", re.compile(_NON_ALNUM + r"sk-[A-Za-z0-9_-]{20,}")),
    ("github", re.compile(
        _NON_ALNUM + r"(?:(?:ghp|gho|ghs|ghu|ghr)_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{22,})")),
    ("aws", re.compile(_NON_ALNUM + r"(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])")),
    ("google", re.compile(_NON_ALNUM + r"AIza[A-Za-z0-9_-]{35}")),
    ("jwt", re.compile(
        r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{5,}\.eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}")),
    ("huggingface", re.compile(_NON_ALNUM + r"hf_[A-Za-z0-9]{30,}")),
    ("telegram", re.compile(r"(?<![0-9])[0-9]{8,10}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])")),
    ("slack", re.compile(_NON_ALNUM + r"xox[abposre]-[A-Za-z0-9-]{10,}")),
    # Credenziali dentro un URL (`schema://utente:password@host`); `:***@` dei log di CI è una maschera.
    ("url", re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]*://[^\s/:@]*:(?![*•#xX.\-]+@)[^\s/@]+@")),
    ("bearer", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}", re.I)),
    # Anche la forma JSON (`"password": "v"`, o con virgolette escapate dentro una stringa).
    ("coppia", re.compile(
        r"(?:password|passwd|token|secret(?:[_-]?(?:access[_-]?)?key)?|api[_-]?key)[\"'\\]*\s*[:=]\s*[\"'\\]*" + _SOLO_MASCHERA
        + r"[^\s\"',;\\]{8,}", re.I)),
]


def controlla(state) -> str | None:
    """Nome del primo pattern di segreto trovato in `state`, o None."""
    testo = state if isinstance(state, str) else json.dumps(state, ensure_ascii=False)
    for nome, rx in _PATTERN:
        if rx.search(testo):
            return nome
    return None
