#!/usr/bin/env python3
"""Valutazione dell'endpoint System One su un set etichettato (accuratezza, calibrazione, latenza).

Uso:
    eval.py [--models decider-2b,qwen3.5-4b] [--cases eval/decisions.json] [--repeat 1] [--cold] [--verbose]
    eval.py --fornitore jev-latest|gemini-decision-1 [--repeat 2] --json eval/risultati/<nome>.json

Per ogni modello: una chiamata di riscaldamento (esclusa dalle latenze), poi tutti i casi in sequenza,
`--repeat` volte. Riporta accuratezza (totale, per dominio e lingua), log-loss e Brier sulla risposta
corretta, latenza mediana/p95 a caldo. `--cold` scarica prima i modelli da llama-swap e misura il
primo caricamento. `--fornitore` chiama direttamente un fornitore cloud (`fornitori.py`, chiavi dal `.env`,
catalogo in `config/rendered/livelli.json`) senza passare da System One: da lanciare con `.venv/bin/python`.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
import time
import urllib.request
from collections import defaultdict
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parent.parent


def post(url: str, body: dict, timeout: float = 900) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def carica_env() -> None:
    """Variabili del `.env` di ai-stack nell'ambiente (senza stamparle)."""
    env = ROOT / ".env"
    if env.exists():
        for riga in env.read_text().splitlines():
            if "=" in riga and not riga.lstrip().startswith("#"):
                k, v = riga.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip("'\""))


def chiamata_fornitore(nome: str):
    """Restituisce `ask(state, schema) -> {"answers", "usage"}` per un fornitore del catalogo dei livelli."""
    import httpx

    sys.path.insert(0, str(ROOT / "services" / "system-one"))
    import fornitori
    from app import _options

    carica_env()
    cfg = json.loads((ROOT / "config" / "rendered" / "livelli.json").read_text())["fornitori"][nome]
    adattatore = fornitori.ADATTATORI[cfg["tipo"]]
    if not fornitori.configurato(cfg):
        raise SystemExit(f"{nome}: chiave {cfg['chiave_env']} non impostata nel .env")
    loop = asyncio.new_event_loop()
    http = httpx.AsyncClient()

    def ask(state, schema):
        specs = {qid: _options(qid, q) for qid, q in schema.items()}
        answers, usage = loop.run_until_complete(adattatore(http, cfg, nome, state, specs, 30.0))
        return {"model": nome, "answers": answers, "usage": usage}

    return ask


def pct(values: list[float], q: float) -> float:
    s = sorted(values)
    return s[min(len(s) - 1, math.ceil(q * len(s)) - 1)]


def p_correct(answer: dict, expected) -> tuple[bool, float]:
    """(risposta argmax corretta, probabilità assegnata alla risposta attesa)."""
    if answer["type"] == "noul":
        p_yes = answer["noul"]
        p = p_yes if expected else 1 - p_yes
        return (p_yes > 0.5) == expected, p
    if answer["type"] == "choice":
        return answer["choice"] == expected, answer["probabilities"].get(expected, 0.0)
    probs = answer["probabilities"]
    best = max(probs, key=probs.get)
    return int(best) == expected, probs.get(str(expected), 0.0)


def run_model(args, model: str, data: dict) -> dict:
    url = f"{args.base_url}/v1/systemone"
    cases = data["cases"]
    cold = None
    if args.fornitore:
        ask = chiamata_fornitore(model)
    else:
        def ask(state, schema):
            return post(url, {"model": model, "state": state, "questions": schema})
    if args.cold:
        urllib.request.urlopen(urllib.request.Request(f"{args.router_url}/api/models/unload", method="POST"), timeout=60).read()
    first = cases[0]
    t = time.perf_counter()
    ask(first["state"], data["schemas"][first["schema"]])
    cold = time.perf_counter() - t

    lat: list[float] = []
    stats = defaultdict(lambda: [0, 0])
    nll = brier = 0.0
    n = 0
    mistakes = []
    errori = []
    usage_last = None
    for rep in range(args.repeat):
        for i, case in enumerate(cases):
            t = time.perf_counter()
            try:
                out = ask(case["state"], data["schemas"][case["schema"]])
            except Exception as exc:  # un errore del fornitore non ferma la misura: si conta
                errori.append(f"#{i} rep{rep}: {type(exc).__name__} {exc}")
                continue
            lat.append(time.perf_counter() - t)
            usage_last = out.get("usage")
            if rep:
                continue
            for qid, exp in case["expected"].items():
                ok, p = p_correct(out["answers"][qid], exp)
                for key in ("all", case["schema"], case["lang"]):
                    stats[key][0] += ok
                    stats[key][1] += 1
                nll += -math.log(max(p, 1e-6))
                brier += (1 - p) ** 2
                n += 1
                if not ok:
                    mistakes.append(f"#{i} {case['schema']}.{qid}: atteso {exp!r}, risposta {json.dumps(out['answers'][qid], ensure_ascii=False)}")
    return {
        "model": model,
        "cold_s": round(cold, 2) if args.cold else None,
        "first_s": round(cold, 2),
        "acc": {k: f"{v[0]}/{v[1]}" for k, v in stats.items()},
        "acc_all": round(stats["all"][0] / stats["all"][1], 4),
        "nll": round(nll / n, 4),
        "brier": round(brier / n, 4),
        "lat_p50": round(median(lat), 3),
        "lat_p95": round(pct(lat, 0.95), 3),
        "lat_mean": round(sum(lat) / len(lat), 3),
        "usage_example": usage_last,
        "mistakes": mistakes,
        "errori": errori,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default="decider-2b")
    ap.add_argument("--cases", default=str(ROOT / "eval" / "decisions.json"))
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--cold", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--fornitore", help="chiama un fornitore cloud (jev-latest, gemini-decision-1) invece di System One")
    ap.add_argument("--json", help="salva i risultati in questo file")
    ap.add_argument("--base-url", default="http://127.0.0.1:11436")
    ap.add_argument("--router-url", default="http://127.0.0.1:11435")
    args = ap.parse_args()
    data = json.loads(Path(args.cases).read_text())

    results = []
    for model in (args.fornitore or args.models).split(","):
        r = run_model(args, model, data)
        results.append(r)
        cold = f"freddo={r['cold_s']}s " if r["cold_s"] is not None else ""
        print(f"== {model}: acc {r['acc']['all']} ({r['acc_all']:.1%}) nll={r['nll']} brier={r['brier']} "
              f"{cold}p50={r['lat_p50']}s p95={r['lat_p95']}s media={r['lat_mean']}s")
        print("   " + "  ".join(f"{k}={v}" for k, v in sorted(r["acc"].items()) if k != "all"))
        if r["errori"]:
            print(f"   {len(r['errori'])} chiamate fallite (nel json)")
        if args.verbose:
            for m in r["mistakes"]:
                print("   ✗ " + m)
    if args.json:
        Path(args.json).write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
