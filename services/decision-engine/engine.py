"""Motore decisionale nativo per decider-2b (libllama via ctypes).

Invece di una richiesta llama-server per domanda (ognuna riprefilla l'intero stato), legge
tutte le domande di una richiesta con un solo passaggio sul modello:

  state_first   "Context: <stato>" decodificato una volta e forkato (llama_memory_seq_cp) su una
                sequenza per riga-domanda: ogni domanda vede solo lo stato e se stessa, come nel
                percorso di default del decider (independent=True, T=1.30).
  state_packed  stato + tutte le domande in un'unica riga (independent=False): stessi token, ma le
                domande successive vedono il testo delle precedenti.
  schema_first  domande prima, poi stato (layout "questions-first" del decider, T=1.18): il prefisso
                delle domande è decodificato una volta per insieme di domande, lo stato di sequenza è
                salvato e ripristinato a ogni richiesta, che decodifica solo lo stato e gli slot.

Il prompt riproduce decider/prompt.py e decider/systemone.py di Mapika/decider-2b (Apache-2.0,
revisione 4a0e86782adfdb7393e04b8ec9f6b939dca09273), con la tokenizzazione a pezzi separati
dello stesso modello (vocabolario del GGUF).
"""
from __future__ import annotations

import asyncio
import ctypes
import hashlib
import json
import math
import os
import string
import threading
import time
from collections import OrderedDict
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

GGUF = os.environ["DECIDER_GGUF"]
SHIM = os.getenv("DECIDER_SHIM", "/opt/decider/libdz.so")
THREADS = int(os.getenv("DECIDER_THREADS", "4"))
N_CTX = int(os.getenv("DECIDER_CTX", "8192"))
# Un turno decodifica decine/centinaia di token: 512 tiene il buffer di calcolo ~4x più piccolo di 2048.
N_BATCH = int(os.getenv("DECIDER_BATCH", "512"))
N_SEQ = int(os.getenv("DECIDER_SEQ", "16"))
USE_MMAP = os.getenv("DECIDER_MMAP", "0") == "1"
MAX_SCHEMAS = int(os.getenv("DECIDER_MAX_SCHEMAS", "16"))
DEFAULT_LAYOUT = os.getenv("DECIDER_LAYOUT", "state_first")
LAYOUTS = ("state_first", "state_packed", "schema_first")

NARROW = "ABCDEFGHIJ"
MAX_OPTIONS = 255
ISOLATED = "{q}\nProposed answer: {level}\nDoes the proposed answer fit?"
ANNOTATE_MIN = 8

I32P, F32P, U8P = ctypes.POINTER(ctypes.c_int32), ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_uint8)
lib = ctypes.CDLL(SHIM)
lib.dz_load.restype = ctypes.c_void_p
lib.dz_load.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
lib.dz_n_ctx.argtypes = [ctypes.c_void_p]
lib.dz_tokenize.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, I32P, ctypes.c_int]
lib.dz_clear.argtypes = [ctypes.c_void_p]
lib.dz_seq_cp.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
lib.dz_seq_rm.argtypes = [ctypes.c_void_p, ctypes.c_int]
lib.dz_decode.argtypes = [ctypes.c_void_p, I32P, I32P, I32P, ctypes.c_int, I32P, ctypes.c_int, I32P, ctypes.c_int, F32P]
lib.dz_state_size.restype = ctypes.c_size_t
lib.dz_state_size.argtypes = [ctypes.c_void_p, ctypes.c_int]
for _f in ("dz_state_get", "dz_state_set"):
    getattr(lib, _f).restype = ctypes.c_size_t
    getattr(lib, _f).argtypes = [ctypes.c_void_p, ctypes.c_int, U8P, ctypes.c_size_t]

_t0 = time.perf_counter()
H = lib.dz_load(GGUF.encode(), THREADS, N_CTX, N_BATCH, N_SEQ, int(USE_MMAP))
if not H:
    raise SystemExit(f"caricamento del modello fallito: {GGUF}")
LOAD_S = time.perf_counter() - _t0


class TooLong(ValueError):
    pass


def enc(text: str) -> list[int]:
    raw = text.encode()
    cap = len(raw) + 16
    buf = (ctypes.c_int32 * cap)()
    n = lib.dz_tokenize(H, raw, len(raw), buf, cap)
    if n < 0:
        cap = -n
        buf = (ctypes.c_int32 * cap)()
        n = lib.dz_tokenize(H, raw, len(raw), buf, cap)
    return list(buf[:n])


def _label_table() -> tuple[list[int], list[int]]:
    """Id delle etichette-opzione: A..Z poi le coppie di maiuscole che sono un solo token (come prompt.label_table)."""
    names = list(string.ascii_uppercase) + [a + b for a in string.ascii_uppercase for b in string.ascii_uppercase]
    ids = []
    for n in names:
        t = enc(n)
        if len(t) == 1:
            ids.append(t[0])
        if len(ids) == MAX_OPTIONS:
            break
    return ids, enc("\n(")


LABEL_IDS, OPEN_IDS = _label_table()
for _j, _l in enumerate(NARROW):
    assert enc(_l) == [LABEL_IDS[_j]], _l


# ---- rendering (decider/systemone.py) ------------------------------------------------------------

def _annotate(x: Any) -> Any:
    if isinstance(x, list):
        if len(x) >= ANNOTATE_MIN:
            return [({"_index": i, **_annotate(v)} if isinstance(v, dict) else {"_index": i, "value": _annotate(v)})
                    for i, v in enumerate(x)]
        return [_annotate(v) for v in x]
    if isinstance(x, dict):
        return {k: _annotate(v) for k, v in x.items()}
    return x


def render_state(state: Any) -> str:
    if isinstance(state, str):
        return state
    return json.dumps(_annotate(state), ensure_ascii=False)


def plan_rows(questions: list[dict], isolated: bool) -> tuple[list[tuple[str, list[str]]], list[tuple]]:
    """Righe da valutare e come ricomporle. Le opzioni arrivano nell'ordine del gateway:
    noul = [yes, no], choice = [nome, ...], score = [livello0, ...] (ciascuna [nome, descrizione|None])."""
    rows: list[tuple[str, list[str]]] = []
    index: list[tuple] = []
    for q in questions:
        text, qtype, opts = q["instructions"], q["type"], q["options"]
        labelled = [n if d in (None, "") else f"{n}: {d}" for n, d in opts]
        if qtype == "noul":
            index.append(("noul", len(rows), 1))
            rows.append((text, [labelled[1], labelled[0]]))          # il decider è addestrato su [no, yes]
        elif qtype == "score" and isolated:
            index.append(("iso", len(rows), len(opts)))
            rows += [(ISOLATED.format(q=text, level=n), ["no", "yes"]) for n, _ in opts]
        elif qtype == "score":
            index.append(("list", len(rows), 1))
            rows.append((text, [f"{i}: {n}" for i, (n, _) in enumerate(opts)]))
        else:
            index.append(("list", len(rows), 1))
            rows.append((text, labelled))
    return rows, index


def softmax(z: list[float], temperature: float) -> list[float]:
    z = [x / temperature for x in z]
    m = max(z)
    e = [math.exp(x - m) for x in z]
    s = sum(e)
    return [x / s for x in e]


def assemble(index: list[tuple], probs: list[list[float]]) -> list[list[float]]:
    """Distribuzioni per domanda, nell'ordine di opzioni del gateway."""
    out = []
    for kind, s, n in index:
        if kind == "noul":
            p_no, p_yes = probs[s]
            out.append([p_yes, p_no])
        elif kind == "iso":
            fit = [probs[s + j][1] for j in range(n)]
            tot = sum(fit) or 1e-9
            out.append([f / tot for f in fit])
        else:
            out.append(probs[s])
    return out


# ---- tokenizzazione del prompt (decider/prompt.py) -------------------------------------------------

def _options_ids(opts: list[str]) -> list[int]:
    if len(opts) <= len(NARROW):
        return enc("".join(f"\n({NARROW[j]}) {o}" for j, o in enumerate(opts)))
    out: list[int] = []
    for j, o in enumerate(opts):
        out += OPEN_IDS + [LABEL_IDS[j]] + enc(f") {o}")
    return out


def row_piece(k: int, multi: bool, question: str, opts: list[str]) -> list[int]:
    """Blocco state-first di una domanda: "\\n\\nQuestion k: ...\\nOptions:\\n(A) ...\\nAnswer k: (". Lo slot è l'ultimo token."""
    num = f" {k + 1}" if multi else ""
    if len(opts) <= len(NARROW):
        return enc(f"\n\nQuestion{num}: {question}\nOptions:" + "".join(f"\n({NARROW[j]}) {o}" for j, o in enumerate(opts))
                   + f"\nAnswer{num}: (")
    return enc(f"\n\nQuestion{num}: {question}\nOptions:") + _options_ids(opts) + enc(f"\nAnswer{num}: (")


def schema_prefix(rows: list[tuple[str, list[str]]]) -> list[int]:
    multi = len(rows) > 1
    pre: list[int] = []
    for k, (q, opts) in enumerate(rows):
        pre += enc(f"{chr(10) * 2 if k else ''}Question{' ' + str(k + 1) if multi else ''}: {q}\nOptions:") + _options_ids(opts)
    return pre


def schema_suffix(ctx_ids: list[int], n_rows: int) -> tuple[list[int], list[int]]:
    ids = enc("\n\nContext:\n") + ctx_ids
    slots = []
    for k in range(n_rows):
        ids += enc(f"{chr(10) * 2 if k == 0 else chr(10)}Answer{' ' + str(k + 1) if n_rows > 1 else ''}: (")
        slots.append(len(ids) - 1)
    return ids, slots


# ---- esecuzione ------------------------------------------------------------------------------------

def _arr(xs: list[int]):
    return (ctypes.c_int32 * max(1, len(xs)))(*xs)


def decode(toks: list[int], pos: list[int], seq: list[int], want: list[int], width: int) -> list[list[float]]:
    out = (ctypes.c_float * max(1, len(want) * width))()
    rc = lib.dz_decode(H, _arr(toks), _arr(pos), _arr(seq), len(toks), _arr(want), len(want), _arr(LABEL_IDS[:width]), width, out)
    if rc != 0:
        raise RuntimeError(f"llama_decode rc={rc}")
    return [list(out[k * width:(k + 1) * width]) for k in range(len(want))]


lock = threading.Lock()
schemas: OrderedDict[str, tuple[int, bytes]] = OrderedDict()
stats = {"requests": 0, "schema_builds": 0, "schema_hits": 0, "tokens": 0, "busy_ms": 0.0}


def _check_len(n: int) -> None:
    if n > N_CTX:
        raise TooLong(f"prompt di {n} token oltre il contesto del motore ({N_CTX})")


def run_state_first(ctx_ids: list[int], rows, packed: bool) -> tuple[list[list[float]], int, int]:
    lib.dz_clear(H)
    if packed:
        ids = list(ctx_ids)
        slots, widths = [], []
        for k, (q, opts) in enumerate(rows):
            ids += row_piece(k, len(rows) > 1, q, opts)
            slots.append(len(ids) - 1)
            widths.append(len(opts))
        _check_len(len(ids))
        width = max(widths)
        lg = decode(ids, list(range(len(ids))), [0] * len(ids), slots, width)
        return [l[:w] for l, w in zip(lg, widths)], len(ids), 0

    pieces = [row_piece(0, False, q, opts) for q, opts in rows]
    _check_len(len(ctx_ids) + sum(len(p) for p in pieces))
    decode(ctx_ids, list(range(len(ctx_ids))), [0] * len(ctx_ids), [], 1)
    n0 = len(ctx_ids)
    result: list[list[float]] = []
    # Le righe girano a gruppi di N_SEQ-1 sequenze forkate dallo stato (sequenza 0).
    for g in range(0, len(rows), N_SEQ - 1):
        group = list(range(g, min(len(rows), g + N_SEQ - 1)))
        toks, pos, seq, want, widths = [], [], [], [], []
        for s, r in enumerate(group, start=1):
            lib.dz_seq_cp(H, 0, s)
            p = pieces[r]
            toks += p
            pos += range(n0, n0 + len(p))
            seq += [s] * len(p)
            want.append(len(toks) - 1)
            widths.append(len(rows[r][1]))
        width = max(widths)
        lg = decode(toks, pos, seq, want, width)
        result += [l[:w] for l, w in zip(lg, widths)]
        for s in range(1, len(group) + 1):
            lib.dz_seq_rm(H, s)
    return result, n0 + sum(len(p) for p in pieces), 0


def run_schema_first(ctx_ids: list[int], rows) -> tuple[list[list[float]], int, int]:
    key = hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode()).hexdigest()
    built = 0
    if key in schemas:
        schemas.move_to_end(key)
        stats["schema_hits"] += 1
        plen, snap = schemas[key]
    else:
        pre = schema_prefix(rows)
        lib.dz_clear(H)
        decode(pre, list(range(len(pre))), [0] * len(pre), [], 1)
        n = lib.dz_state_size(H, 0)
        buf = (ctypes.c_uint8 * n)()
        if lib.dz_state_get(H, 0, buf, n) != n:
            raise RuntimeError("snapshot dello stato fallito")
        plen, snap = len(pre), bytes(buf)
        schemas[key] = (plen, snap)
        if len(schemas) > MAX_SCHEMAS:
            schemas.popitem(last=False)
        stats["schema_builds"] += 1
        built = plen
    ids, slots = schema_suffix(ctx_ids, len(rows))
    _check_len(plen + len(ids))
    lib.dz_clear(H)
    buf = (ctypes.c_uint8 * len(snap)).from_buffer_copy(snap)
    if lib.dz_state_set(H, 0, buf, len(snap)) == 0:
        raise RuntimeError("ripristino dello stato fallito")
    widths = [len(o) for _, o in rows]
    lg = decode(ids, list(range(plen, plen + len(ids))), [0] * len(ids), slots, max(widths))
    return [l[:w] for l, w in zip(lg, widths)], len(ids) + built, plen - built


def score(body: dict) -> dict:
    layout = body.get("layout") or DEFAULT_LAYOUT
    if layout not in LAYOUTS:
        raise ValueError(f"layout non supportato: {layout!r}")
    temperature = float(body.get("temperature") or 1.0)
    questions = body["questions"]
    for q in questions:
        if not 2 <= len(q["options"]) <= MAX_OPTIONS:
            raise ValueError(f"da 2 a {MAX_OPTIONS} opzioni per domanda")
    isolated = body.get("isolated", layout != "state_packed")
    rows, index = plan_rows(questions, isolated)
    ctx_ids = enc(("" if layout == "schema_first" else "Context:\n") + render_state(body["state"]))
    t_wait = time.perf_counter()
    with lock:
        t = time.perf_counter()
        if layout == "schema_first":
            logits, n_tok, n_cached = run_schema_first(ctx_ids, rows)
        else:
            logits, n_tok, n_cached = run_state_first(ctx_ids, rows, packed=layout == "state_packed")
        busy = (time.perf_counter() - t) * 1000
        stats["requests"] += 1
        stats["tokens"] += n_tok
        stats["busy_ms"] += busy
    probs = assemble(index, [softmax(l, temperature) for l in logits])
    return {
        "probabilities": probs,
        "usage": {"input_tokens": n_tok, "cached_tokens": n_cached, "rows": len(rows),
                  "queue_ms": round((t - t_wait) * 1000, 1), "compute_ms": round(busy, 1)},
        "layout": layout,
    }


app = FastAPI(title="decision-engine")


@app.post("/score")
async def score_endpoint(request: Request) -> JSONResponse:
    body = await request.json()
    try:
        return JSONResponse(await asyncio.to_thread(score, body))
    except (TooLong, ValueError, KeyError, TypeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "model": os.path.basename(GGUF), "load_s": round(LOAD_S, 1), "threads": THREADS,
            "ctx": N_CTX, "seq": N_SEQ, "batch": N_BATCH, "mmap": USE_MMAP, "default_layout": DEFAULT_LAYOUT,
            "schemas": len(schemas), **stats}
