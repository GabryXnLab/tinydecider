"""System One Gateway.

Espone l'interfaccia tipizzata di Jev/TypeSafe (`/v1/systemone`) sopra qualunque
modello servito da llama-swap. Non genera testo: legge le distribuzioni di
probabilità sui token-opzione da llama.cpp e le rinormalizza sull'insieme chiuso
di opzioni, restituendo noul/choice/score.

Semantica e formato wire derivati da:
  - interfaccia pubblica TypeSafe/Jev (docs.typesafe.ai)
  - GitHub30/OpenJev (MIT) e chaoliangUNSW/Jev-Style (Apache-2.0)
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import time
from pathlib import Path
from typing import Any

import logging

import httpx
import livelli
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

LLAMA_SWAP_URL = os.getenv("LLAMA_SWAP_URL", "http://llama-swap:8080").rstrip("/")
ENGINE_URL = os.getenv("DECISION_ENGINE_URL", "http://decision-engine:8080").rstrip("/")
DEFAULT_MODEL = os.getenv("DEFAULT_MODEL", "decider-2b")
CATALOG_JSON = Path(os.getenv("CATALOG_JSON", "/etc/ai-stack/models.json"))
API_KEY = os.getenv("SYSTEM_ONE_API_KEY", "")
REQUEST_TIMEOUT = float(os.getenv("HTTP_TIMEOUT", "600"))
MAX_PARALLEL = int(os.getenv("Q_CONCURRENCY", "8"))
LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
MAX_OPTIONS = len(LETTERS)
CORPO_MAX = 64 * 1024 * 1024   # come il gateway: immagini in base64; un lotto pieno sta di solito sui 15 MB

log = logging.getLogger("uvicorn.error")
app = FastAPI(title="System One Gateway", version="1.2")
_sem = asyncio.Semaphore(MAX_PARALLEL)
_client: httpx.AsyncClient | None = None
_politica: livelli.Politica | None = None
_sincrone = 0  # richieste sincrone in corso: con una sola, `scadenze` non svuota i `local_only`


class BadRequest(ValueError):
    """Richiesta del client non valida (-> 400)."""


class UpstreamError(Exception):
    """Il backend di inferenza ha risposto con un errore (-> 502)."""


class CorpoTroppoGrande(Exception):
    """Corpo della richiesta oltre `CORPO_MAX` (-> 413)."""


async def _leggi_corpo(request: Request) -> bytes:
    """Come `request.body()`, ma smette di leggere al tetto: con il corpo a pezzi non c'è un `Content-Length` da guardare."""
    pezzi, n = [], 0
    async for pezzo in request.stream():
        n += len(pezzo)
        if n > CORPO_MAX:
            raise CorpoTroppoGrande
        pezzi.append(pezzo)
    return b"".join(pezzi)


def _json_stretto(testo: bytes) -> Any:
    """`json.loads` accetta NaN, infiniti e surrogati spaiati, che poi non si possono inoltrare, salvare né restituire."""
    try:
        valore = json.loads(testo)
        json.dumps(valore, ensure_ascii=False, allow_nan=False).encode()
    except (ValueError, RecursionError):
        raise BadRequest("body JSON non valido") from None
    return valore


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=REQUEST_TIMEOUT)
    return _client


def _livelli() -> livelli.Politica:
    global _politica
    if _politica is None:
        _politica = livelli.carica(os.environ.get("LIVELLI_JSON", "/etc/ai-stack/livelli.json"))
    return _politica


def _load_catalog() -> dict[str, dict]:
    """Mappa id e alias -> configurazione del modello (dal catalogo generato)."""
    lookup: dict[str, dict] = {}
    try:
        data = json.loads(CATALOG_JSON.read_text())
    except (OSError, json.JSONDecodeError):
        return lookup
    for m in data.get("models", []):
        entry = {
            "id": m["id"],
            "prompt_mode": m.get("prompt_mode", "chat"),
            "prompt_template": m.get("prompt_template", "jev"),
            "decision_kwargs": m.get("decision_kwargs") or {},
            "decision_temperature": float(m.get("decision_temperature") or 1.0),
            "backend": m.get("backend", "llama-swap"),
            "native": m.get("native") or {},
        }
        lookup[m["id"]] = entry
        for alias in m.get("aliases", []):
            lookup[alias] = entry
    return lookup


def _render_prompt(template: str, state: Any, instructions: str, options: list[tuple[str, str | None]]) -> str:
    if isinstance(state, (dict, list)):
        state_s = json.dumps(state, ensure_ascii=False, indent=2)
    else:
        state_s = str(state)
    if template == "decider":
        lines = ["Context:", state_s, "", f"Question: {instructions}", "Options:"]
        for i, (label, desc) in enumerate(options):
            line = f"({LETTERS[i]}) {label}"
            if desc:
                line += f": {desc}"
            lines.append(line)
        lines.extend(["", "Answer: ("])
        return "\n".join(lines)
    lines = [
        "You are a decision function. Read the state, then answer the question by choosing "
        "exactly one option. Reply with only the option letter, no text.",
        "",
        "[State]",
        state_s,
        "",
        "[Question]",
        str(instructions),
        "",
        "[Options]",
    ]
    for i, (label, desc) in enumerate(options):
        line = f"{LETTERS[i]}. {label}"
        if desc:
            line += f": {desc}"
        lines.append(line)
    lines.extend(["", "Answer:"])
    return "\n".join(lines)


def _letter_logprobs(candidates: list[tuple[str, float]]) -> dict[str, float]:
    """Probabilità per lettera; "A" e " A" sono lo stesso voto, le minuscole no."""
    probs: dict[str, float] = {}
    for token, logprob in candidates:
        tok = str(token).strip()
        if len(tok) == 1 and tok in LETTERS:
            probs[tok] = probs.get(tok, 0.0) + math.exp(float(logprob))
    return probs


def _from_completion(data: dict) -> dict[str, float]:
    entries = data.get("completion_probabilities") or []
    if not entries:
        return {}
    entry = entries[0]
    # Il token campionato compare anche in top_logprobs: contarlo una volta sola.
    if entry.get("top_logprobs"):
        return _letter_logprobs([(p.get("token"), p.get("logprob", -100.0)) for p in entry["top_logprobs"]])
    if entry.get("probs"):  # formato legacy (probabilità, non logprob)
        return _letter_logprobs([(p.get("tok_str"), math.log(max(p.get("prob", 0.0), 1e-30))) for p in entry["probs"]])
    return _letter_logprobs([(entry.get("token"), entry.get("logprob", -100.0))])


def _from_chat(data: dict) -> dict[str, float]:
    try:
        top = data["choices"][0]["logprobs"]["content"][0]["top_logprobs"]
    except (KeyError, IndexError, TypeError):
        return {}
    return _letter_logprobs([(p.get("token"), p.get("logprob", -100.0)) for p in top])


async def _post(path: str, payload: dict) -> dict:
    try:
        r = await _http().post(f"{LLAMA_SWAP_URL}{path}", json=payload)
    except httpx.TimeoutException:
        raise
    except httpx.HTTPError as exc:
        raise UpstreamError(f"backend non raggiungibile: {exc!r}") from exc
    if r.status_code >= 400:
        raise UpstreamError(f"backend {path} -> HTTP {r.status_code}: {r.text[:300]}")
    try:
        return r.json()
    except ValueError:
        raise UpstreamError(f"backend {path}: risposta non JSON") from None


async def _score(model: str, prompt: str, cfg: dict, usage: dict) -> dict[str, float]:
    async with _sem:
        if cfg["prompt_mode"] == "raw":
            payload = {
                "model": model,
                "prompt": prompt,
                "n_predict": 1,
                "temperature": 0.0,
                "n_probs": MAX_OPTIONS + 6,
                "cache_prompt": True,
                "stream": False,
            }
            data = await _post("/completion", payload)
            timings = data.get("timings") or {}
            usage["input_tokens"] += int(timings.get("prompt_n") or data.get("tokens_evaluated") or 0)
            usage["cached_tokens"] += int(timings.get("cache_n") or 0)
            probs = _from_completion(data)
            if probs:
                return probs

        chat: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 1,
            "temperature": 0.0,
            "logprobs": True,
            "top_logprobs": MAX_OPTIONS + 6,
        }
        if cfg.get("decision_kwargs"):
            chat["chat_template_kwargs"] = cfg["decision_kwargs"]
        data = await _post("/v1/chat/completions", chat)
        timings = data.get("timings") or {}
        u = data.get("usage") or {}
        usage["input_tokens"] += int(timings.get("prompt_n") or u.get("prompt_tokens") or 0)
        usage["cached_tokens"] += int(timings.get("cache_n") or 0)
        return _from_chat(data)


def _normalize(probs: dict[str, float], n: int, temperature: float) -> list[float]:
    """Distribuzione sulle n opzioni, con temperature scaling (p^(1/T) = softmax(logit/T))."""
    vec = [max(probs.get(LETTERS[i], 0.0), 0.0) for i in range(n)]
    if sum(vec) <= 0.0:
        return [1.0 / n] * n
    if temperature != 1.0:
        vec = [v ** (1.0 / temperature) for v in vec]
    total = sum(vec)
    return [v / total for v in vec]


def _options(qid: str, q: Any) -> tuple[str, str, list[tuple[str, str | None]]]:
    if not isinstance(q, dict):
        raise BadRequest(f"domanda '{qid}': deve essere un oggetto")
    qtype = q.get("type")
    instructions = q.get("instructions", "")
    crit = q.get("criteria")
    if qtype == "noul":
        crit = crit or {}
        if not isinstance(crit, dict):
            raise BadRequest(f"domanda '{qid}': criteria di noul deve essere {{true, false}}")
        options = [("yes", crit.get("true")), ("no", crit.get("false"))]
    elif qtype == "choice":
        if not isinstance(crit, dict):
            raise BadRequest(f"domanda '{qid}': criteria di choice deve essere una mappa nome -> descrizione")
        options = [(str(k), v if isinstance(v, str) else None) for k, v in crit.items()]
    elif qtype == "score":
        if not isinstance(crit, list):
            raise BadRequest(f"domanda '{qid}': criteria di score deve essere una lista di livelli")
        options = [(str(level), None) for level in crit]
    else:
        raise BadRequest(f"domanda '{qid}': tipo non supportato: {qtype!r}")
    if not options:
        raise BadRequest(f"domanda '{qid}': criteri/opzioni mancanti")
    if len(options) > MAX_OPTIONS:
        raise BadRequest(f"domanda '{qid}': massimo {MAX_OPTIONS} opzioni")
    return qtype, str(instructions), options


def _format(qtype: str, options: list[tuple[str, str | None]], dist: list[float]) -> dict:
    if qtype == "noul":
        return {"type": "noul", "noul": round(dist[0], 6)}
    best = max(range(len(options)), key=lambda i: dist[i])
    if qtype == "choice":
        return {
            "type": "choice",
            "choice": options[best][0],
            "confidence": round(dist[best], 6),
            "probabilities": {options[i][0]: round(dist[i], 6) for i in range(len(options))},
        }
    return {
        "type": "score",
        "score": round(sum(i * dist[i] for i in range(len(options))), 6),
        "confidence": round(dist[best], 6),
        "legend": {str(i): options[i][0] for i in range(len(options))},
        "probabilities": {str(i): round(dist[i], 6) for i in range(len(options))},
    }


async def _native(cfg: dict, state: Any, specs: dict, usage: dict) -> dict[str, dict] | None:
    """Tutte le domande in un solo passaggio sul motore nativo. None = motore non disponibile (fallback)."""
    payload = {
        "state": state,
        "questions": [{"type": t, "instructions": ins, "options": [list(o) for o in opts]} for t, ins, opts in specs.values()],
        "layout": cfg["native"].get("layout"),
        "temperature": float(cfg["native"].get("temperature") or 1.0),
    }
    try:
        r = await _http().post(f"{ENGINE_URL}/score", json=payload)
    except httpx.TimeoutException:
        raise
    except httpx.HTTPError as exc:
        log.warning("motore nativo non raggiungibile (%r): fallback su llama-swap", exc)
        return None
    if r.status_code == 400:
        try:
            messaggio = str(r.json()["error"])
        except (ValueError, KeyError, TypeError):
            messaggio = "richiesta non valida per il motore nativo"
        raise BadRequest(messaggio)
    if r.status_code >= 400:
        log.warning("motore nativo HTTP %s (%s): fallback su llama-swap", r.status_code, r.text[:200])
        return None
    try:
        data = r.json()
        dists = data["probabilities"]
        if [len(d) for d in dists] != [len(spec[2]) for spec in specs.values()]:
            raise ValueError("distribuzioni diverse dalle domande")
        answers = {qid: _format(spec[0], spec[2], dist) for (qid, spec), dist in zip(specs.items(), dists)}
        u = data.get("usage") or {}
        entrati, riusati = int(u.get("input_tokens") or 0), int(u.get("cached_tokens") or 0)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        log.warning("motore nativo: risposta illeggibile (%s): fallback su llama-swap", type(exc).__name__)
        return None
    usage["input_tokens"] += entrati
    usage["cached_tokens"] += riusati
    return answers


async def _answer(model: str, cfg: dict, state: Any, qid: str, spec: tuple, usage: dict) -> tuple[str, dict]:
    qtype, instructions, options = spec
    prompt = _render_prompt(cfg["prompt_template"], state, instructions, options)
    probs = await _score(model, prompt, cfg, usage)
    if sum(probs.get(letter, 0.0) for letter in LETTERS[:len(options)]) <= 0.0:
        log.warning("%s: nessuna lettera delle opzioni nei logprob, distribuzione uniforme", model)
    dist = _normalize(probs, len(options), cfg["decision_temperature"])
    return qid, _format(qtype, options, dist)


async def _serve_local(model: str, cfg: dict, state: Any, specs: dict) -> tuple[dict, dict]:
    """Percorso locale: motore nativo, ripiego su llama-swap. Gli errori salgono al chiamante (400/502/504)."""
    usage = {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}
    answers = None
    # Il motore nativo vuole almeno 2 opzioni per domanda: i casi degeneri passano da llama-swap.
    if cfg["backend"] == "native" and all(len(spec[2]) >= 2 for spec in specs.values()):
        answers = await _native(cfg, state, specs, usage)
    if answers is None:
        usage["backend"] = "llama-swap"
        results = await asyncio.gather(*(_answer(model, cfg, state, qid, spec, usage) for qid, spec in specs.items()))
        return dict(results), usage
    usage["backend"] = "native"
    return answers, usage


def _check_auth(request: Request) -> None:
    if not API_KEY:
        return
    header = request.headers.get("authorization", "")
    if header.removeprefix("Bearer ").strip() != API_KEY:
        raise PermissionError("invalid api key")


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


@app.exception_handler(CorpoTroppoGrande)
async def _corpo_troppo_grande(_request: Request, _exc: CorpoTroppoGrande) -> JSONResponse:
    return _error(413, f"body oltre {CORPO_MAX} byte")


@app.get("/health")
async def health() -> dict:
    # Sempre 200: senza motore nativo il gateway risponde lo stesso (fallback su llama-swap, ~4x più lento),
    # quindi il container resta healthy; "degraded" rende visibile ai sorveglianti quel fallback silenzioso.
    t = time.perf_counter()
    try:
        r = await _http().get(f"{ENGINE_URL}/health", timeout=2)
        engine = {"status": "ok" if r.status_code == 200 else "error", "http_status": r.status_code}
    except httpx.HTTPError as exc:
        engine = {"status": "unreachable", "error": repr(exc)}
    engine["latency_ms"] = round((time.perf_counter() - t) * 1000, 1)
    return {"status": "ok" if engine["status"] == "ok" else "degraded", "engine": engine}


@app.get("/v1/models")
async def models() -> JSONResponse:
    try:
        r = await _http().get(f"{LLAMA_SWAP_URL}/v1/models", timeout=30)
    except httpx.HTTPError as exc:
        return _error(502, f"backend non raggiungibile: {exc!r}")
    try:
        return JSONResponse(r.json(), status_code=r.status_code)
    except ValueError:  # non JSON, o JSON con numeri non finiti che JSONResponse non sa riscrivere
        return _error(502, f"backend /v1/models: risposta non JSON (HTTP {r.status_code})")


@app.post("/v1/systemone")
async def system_one(request: Request) -> JSONResponse:
    try:
        _check_auth(request)
    except PermissionError:
        return _error(401, "unauthorized")

    tier = request.headers.get("x-service-tier", "normal").strip().lower()
    if tier not in ("normal", "urgent"):
        return _error(400, "X-Service-Tier non valido: valori ammessi normal, urgent")

    started = time.perf_counter()
    try:
        body = _json_stretto(await _leggi_corpo(request))
    except BadRequest as exc:
        return _error(400, str(exc))
    if not isinstance(body, dict):
        return _error(400, "il body deve essere un oggetto JSON")
    state = body.get("state")
    questions = body.get("questions") or {}
    model = body.get("model") or DEFAULT_MODEL
    if state is None or not isinstance(questions, dict) or not questions:
        return _error(400, "state e questions sono obbligatori")
    if not isinstance(model, str):
        return _error(400, "model: stringa")
    catalog = _load_catalog()
    cfg = catalog.get(model)
    if cfg is None:
        return _error(400, f"modello sconosciuto: {model!r} (disponibili: {', '.join(sorted(catalog))})")

    try:
        specs = {qid: _options(qid, q) for qid, q in questions.items()}
    except BadRequest as exc:
        return _error(400, str(exc))

    async def locale() -> tuple[dict, dict]:
        return await _serve_local(model, cfg, state, specs)

    global _sincrone
    served_by = None
    _sincrone += 1
    try:
        if tier == "urgent":
            answers, usage, served_by = await _livelli().servi_urgente(state, specs, locale, _http())
        else:
            answers, usage = await locale()
            usage["service_tier"] = "normal"
    except BadRequest as exc:
        return _error(400, str(exc))
    except httpx.TimeoutException:
        return _error(504, f"timeout del backend dopo {REQUEST_TIMEOUT:.0f}s")
    except UpstreamError as exc:
        return _error(502, str(exc))
    finally:
        _sincrone -= 1

    usage["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return JSONResponse({
        "model": served_by or model,
        "answers": answers,
        "usage": usage,
    })


from batch_api import router as _batch_router  # noqa: E402  (importa `app`: va dopo le definizioni)

app.include_router(_batch_router)
