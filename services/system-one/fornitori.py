"""Adattatori dei fornitori cloud dell'urgente: Jev e Gemini Decision 1.

Ricevono `state` e `specs` come li prepara `app.py` (qid -> (tipo, istruzioni, opzioni)) e restituiscono
`(answers, usage)` nel nostro formato. Gli errori sono tipizzati; nessun messaggio contiene mai lo stato.
Forme delle risposte fissate dalle chiamate vere in `tests/fixture/` (2026-12-11).
"""
from __future__ import annotations

import json
import math
import os
import re
from typing import Any

import httpx

MAX_OPZIONI = 26
CHIAVE_GEMINI = re.compile(r"[A-Za-z0-9_-]{1,64}")


class Quota(Exception):
    """Quota esaurita (HTTP 429 / RESOURCE_EXHAUSTED): il fornitore va messo in pausa."""


class Timeout(Exception):
    """Il fornitore non ha risposto entro il tempo concesso."""


class NonAdatto(Exception):
    """La richiesta supera i limiti del fornitore: si salta senza chiamarlo."""


class Errore(Exception):
    """Qualunque altro errore del fornitore (rete, HTTP, risposta illeggibile)."""


def configurato(cfg: dict) -> bool:
    return bool(os.environ.get(cfg.get("chiave_env") or ""))


def _chiave(cfg: dict) -> str:
    chiave = os.environ.get(cfg["chiave_env"], "")
    if not chiave:
        raise Errore(f"chiave {cfg['chiave_env']} non impostata")
    return chiave


def _questions(specs: dict) -> dict:
    """Ricostruisce le domande nel formato TypeSafe a partire da specs di `_options`."""
    out: dict[str, dict] = {}
    for qid, (qtype, instructions, options) in specs.items():
        q: dict[str, Any] = {"type": qtype, "instructions": instructions}
        if qtype == "noul":
            crit = {k: d for k, (_, d) in zip(("true", "false"), options) if d}
            if crit:
                q["criteria"] = crit
        elif qtype == "choice":
            q["criteria"] = {label: desc for label, desc in options}
        else:
            q["criteria"] = [label for label, _ in options]
        out[qid] = q
    return out


async def _post(http: httpx.AsyncClient, url: str, headers: dict, body: dict, timeout_s: float) -> dict:
    try:
        r = await http.post(url, json=body, headers=headers, timeout=timeout_s)
    except httpx.TimeoutException as exc:
        raise Timeout(f"nessuna risposta entro {timeout_s:.2f}s") from exc
    except httpx.HTTPError as exc:
        raise Errore(f"rete: {type(exc).__name__}") from exc
    if r.status_code == 429:
        raise Quota("HTTP 429")
    if r.status_code >= 400:
        if "RESOURCE_EXHAUSTED" in r.text[:2000]:
            raise Quota("RESOURCE_EXHAUSTED")
        raise Errore(f"HTTP {r.status_code}")
    try:
        data = r.json()
    except ValueError as exc:
        raise Errore("risposta non JSON") from exc
    if not isinstance(data, dict) or not isinstance(data.get("answers"), dict):
        raise Errore("risposta senza answers")
    return data


def _controlla_limiti(specs: dict) -> None:
    for qid, (_, _, options) in specs.items():
        if len(options) > MAX_OPZIONI:
            raise NonAdatto(f"domanda '{qid}': oltre {MAX_OPZIONI} opzioni")


async def jev(http: httpx.AsyncClient, cfg: dict, modello: str, state: Any, specs: dict, timeout_s: float) -> tuple[dict, dict]:
    """Jev: stesso corpo e stesso formato di System One. Rifiuta i campi sconosciuti (400): solo i tre noti."""
    _controlla_limiti(specs)
    data = await _post(
        http,
        f"{cfg['base'].rstrip('/')}/v1/systemone",
        {"Authorization": f"Bearer {_chiave(cfg)}"},
        {"model": modello, "state": state, "questions": _questions(specs)},
        timeout_s,
    )
    answers = _risposte(specs, data)
    u = data.get("usage") or {}
    usage = {"input_tokens": int(u.get("input_tokens") or 0), "output_tokens": int(u.get("output_tokens") or 0), "cached_tokens": 0}
    return answers, usage


def _numero(x: Any) -> float:
    # NaN e infiniti farebbero fallire la risposta al client (JSONResponse li rifiuta): 500 invece del ripiego.
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x):
        raise ValueError("numero non valido")
    return x


def _probabilita(x: Any) -> float:
    if not 0 <= _numero(x) <= 1:
        raise ValueError("probabilità fuori da 0-1")
    return x


def _risposta(spec: tuple, a: dict) -> dict:
    """Risposta di un fornitore ricostruita nel nostro formato: solo campi noti, numeri finiti, etichette nostre."""
    qtype, _, options = spec
    if qtype == "noul":
        return {"type": "noul", "noul": _probabilita(a["noul"])}
    etichette = [label for label, _ in options]
    probs = {str(k): _probabilita(v) for k, v in a["probabilities"].items()}
    if not probs:
        raise ValueError("distribuzione vuota")
    if qtype == "choice":
        if a["choice"] not in probs or not set(probs) <= set(etichette):
            raise ValueError("scelta fuori dalle opzioni")
        return {"type": "choice", "choice": a["choice"], "confidence": _probabilita(a["confidence"]), "probabilities": probs}
    legend = {str(k): a["legend"][k] for k in sorted(a["legend"], key=int)}
    if not set(probs) <= {str(i) for i in range(len(options))} or not set(legend.values()) <= set(etichette):
        raise ValueError("livello fuori dalle opzioni")
    if not 0 <= _numero(a["score"]) <= len(options) - 1:
        raise ValueError("punteggio fuori scala")
    return {
        "type": "score", "score": a["score"], "confidence": _probabilita(a["confidence"]), "legend": legend,
        "probabilities": {k: probs[k] for k in sorted(probs, key=int)},
    }


def _risposte(specs: dict, data: dict) -> dict:
    """Solo le domande chieste; una mancante o malformata è un errore del fornitore (si ripiega)."""
    try:
        return {qid: _risposta(spec, data["answers"][qid]) for qid, spec in specs.items()}
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise Errore("risposta con forma inattesa") from exc


async def gemini_decision(http: httpx.AsyncClient, cfg: dict, modello: str, state: Any, specs: dict, timeout_s: float) -> tuple[dict, dict]:
    """Gemini Decision 1: involucro `input`, risposta e `usage` convertiti nel nostro formato."""
    _controlla_limiti(specs)
    for qid in specs:
        if not CHIAVE_GEMINI.fullmatch(qid):
            raise NonAdatto("id di domanda fuori da [A-Za-z0-9_-]{1,64}")
    entrata = state if isinstance(state, str) else json.dumps(state, ensure_ascii=False)
    data = await _post(
        http,
        f"{cfg['base'].rstrip('/')}/v1beta/decisions",
        {"x-goog-api-key": _chiave(cfg)},
        {"model": modello, "input": entrata, "questions": _questions(specs)},
        timeout_s,
    )
    answers = _risposte(specs, data)
    u = data.get("usage") or {}
    usage = {"input_tokens": int(u.get("total_input_tokens") or 0), "output_tokens": 0, "cached_tokens": 0}
    return answers, usage


ADATTATORI = {"jev": jev, "gemini_decision": gemini_decision}
