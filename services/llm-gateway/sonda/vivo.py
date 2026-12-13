#!/usr/bin/env python3
"""Prova dal vivo del gateway (pronoia P6 p6-08/p6-10, decisione 14): una chiamata vera per provider e formato con la
domanda fissa, un ripiego provocato, un budget superato rifiutato, i consumi riletti da llm-ctl, e docs/p6/misure/vivo.json.

Uso: vivo.py --llm-ctl bin/llm-ctl --carico "<righe del passo carico>" --out vivo.json [--base URL] [--tetti tetti.conf]
Le chiavi dei provider le legge solo il processo del gateway: qui passano soltanto chiavi di chiamanti «prova-*», creati e
revocati da questo script. Di un errore del provider si scrive il tipo (stato, codice del gateway), mai il suo testo.
Esce 0 se ci sono almeno due provider veri ok (uno è il locale), il ripiego e il budget ok e la spesa sta nel tetto.
"""
import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import time

import yaml

AQUI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, AQUI)
from sonda_lib import Ctx, richiesta  # noqa: E402

DOMANDA = "Rispondi solo: ok"
EXTRA = {"openai": {"max_tokens": 16}, "anthropic": {"max_tokens": 16},
         "gemini": {"generationConfig": {"maxOutputTokens": 16, "thinkingConfig": {"thinkingBudget": 0}}},
         "systemone": {}}
# (provider atteso, formato, alias)
CASI = [("locale", "openai", "locale"), ("deepseek", "openai", "flash"), ("deepseek", "anthropic", "flash"),
        ("gemini", "gemini", "gemini-flash"), ("jev", "systemone", "jev-latest")]


def motivo(r):
    """Il tipo dell'errore, nella forma del gateway; mai il testo del provider."""
    j = r.json if isinstance(r.json, dict) else {}
    e = j.get("error")
    codice = j.get("type") if isinstance(e, str) else (e.get("code") or e.get("type") or e.get("reason")) if isinstance(e, dict) else None
    if j.get("type") == "error" and isinstance(e, dict):
        codice = e.get("type")
    return f"http {r.stato}" + (f" {re.sub(r'[^a-z0-9_]', '', str(codice).lower())}" if codice else "")


def chiama(c, chiave, formato, alias):
    c.msg = DOMANDA
    return c.f(formato, alias, chiave, extra=EXTRA[formato], timeout=150)


def ctl_json(c, *args):
    p = c.ctl(*args)
    return json.loads(p.stdout) if p.returncode == 0 and p.stdout.strip() else None


def porta_chiusa():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def ripiego(llm_ctl, config_viva, gateway_py):
    """Seconda istanza su una porta libera con stato proprio: alias di prova con un provider su una porta chiusa in testa."""
    with tempfile.TemporaryDirectory() as t:
        y = yaml.safe_load(open(config_viva))
        y["provider"]["chiuso"] = {"permesso": "locale", "formati": {"openai": f"http://127.0.0.1:{porta_chiusa()}/v1"}, "chiavi": []}
        y["modelli"]["chiuso/x"] = {"prezzo": {"ingresso": 0, "cache": 0, "uscita": 0}}
        y["alias"]["ripiego-prova"] = ["chiuso/x", "locale/decider-2b"]
        gp = porta_chiusa()
        y["ascolto"] = {"host": "127.0.0.1", "porta": gp}
        cfg = os.path.join(t, "gateway.yaml")
        with open(cfg, "w") as f:
            yaml.safe_dump(y, f)
        env = dict(os.environ, LLM_GATEWAY_HOME=os.path.join(t, "home"), LLM_GATEWAY_URL=f"http://127.0.0.1:{gp}")
        proc = subprocess.Popen([sys.executable, gateway_py, "--config", cfg, "--host", "127.0.0.1", "--porta", str(gp)],
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            c = Ctx(f"http://127.0.0.1:{gp}", "http://127.0.0.1:1", os.path.join(t, "home"), llm_ctl, None, None)
            fine = time.time() + 15
            while time.time() < fine:
                try:
                    if richiesta(c.base, "GET", "/health", timeout=2).stato == 200:
                        break
                except OSError:
                    time.sleep(0.3)
            _, k = c.chiamante("ripiego", ["locale"])
            r = chiama(c, k, "openai", "ripiego-prova")
            ok = r.stato == 200 and r.h.get("x-llm-provider") == "locale" and r.h.get("x-llm-ripiego") == "1"
            c.revoca_tutti()
            return {"esito": "ok" if ok else "ko", "provider": r.h.get("x-llm-provider"), "ripiego": r.h.get("x-llm-ripiego"),
                    "stato": r.stato}
        finally:
            proc.terminate()
            proc.wait(10)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--llm-ctl", required=True)
    ap.add_argument("--carico", default="", help="uscita del passo carico (e2e.sh --passi carico)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--tetti", default=os.path.join(AQUI, "..", "..", "..", "..", "pronoia", "docs", "p6", "tetti.conf"))
    ap.add_argument("--config", default=os.path.expanduser("~/repos/ai-stack/config/gateway.yaml"))
    a = ap.parse_args()
    llm_ctl = os.path.abspath(a.llm_ctl)
    gateway_py = os.path.join(os.path.dirname(os.path.dirname(llm_ctl)), "gateway.py")
    base = subprocess.run([llm_ctl, "url"], capture_output=True, text=True).stdout.strip()
    c = Ctx(base, "http://127.0.0.1:1", None, llm_ctl, None, None)
    tetti = {m.group(1): float(m.group(2)) for r in open(a.tetti) if (m := re.match(r"^(TETTO_[A-Z0-9_]+)=([0-9.]+)", r))}
    out = {"data": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    try:
        _, k = c.chiamante("vivo", ["locale", "deepseek", "gemini", "jev"])
        dal_vivo = []
        for prov, fm, alias in CASI:
            t0 = time.time()
            r = chiama(c, k, fm, alias)
            ms = int((time.time() - t0) * 1000)
            ok = r.stato == 200 and r.h.get("x-llm-provider") == prov
            dal_vivo.append({"provider": prov, "formato": fm, "esito": "ok" if ok else "non provato", "ms": ms,
                             "motivo": "" if ok else (motivo(r) if r.stato != 200 else f"servito da {r.h.get('x-llm-provider')}")})
            print(f"{'ok' if ok else 'non provato'} {prov} {fm} {ms} ms {dal_vivo[-1]['motivo']}", flush=True)
        out["dal_vivo"] = dal_vivo
        out["ripiego"] = ripiego(llm_ctl, a.config, gateway_py)
        print("ripiego", out["ripiego"], flush=True)
        # budget: una prima chiamata vera che supera 0,000001 $, la seconda deve essere rifiutata
        _, kb = c.chiamante("budget", ["deepseek", "gemini"], budget_giorno=0.000001)
        r1 = chiama(c, kb, "openai", "flash")
        r2 = chiama(c, kb, "openai", "flash")
        rifiutato = r2.stato == 429 and (r2.json or {}).get("error", {}).get("code") == "gateway_budget"
        out["budget"] = {"esito": "ok" if r1.stato == 200 and rifiutato else "ko", "prima": r1.stato, "seconda": r2.stato}
        print("budget", out["budget"], flush=True)
        cons = ctl_json(c, "consumi", "--json") or {}
        out["spesa_usd"] = round(sum(x["costo_usd"] for n, x in cons.get("chiamanti", {}).items() if n.startswith("prova-")), 6)
        out["consumi"] = {n: {k2: x[k2] for k2 in ("richieste", "costo_usd")} for n, x in cons.get("chiamanti", {}).items() if n.startswith("prova-")}
    finally:
        c.revoca_tutti()
    m_rss = re.search(r"rss di picco ([0-9.]+) MB", a.carico)
    m_lat = re.search(r"latenza p50 aggiunta ([0-9.\-]+) ms", a.carico)
    m_rip = re.search(r"rss a riposo ([0-9.]+) MB", a.carico)
    out["tetti"] = {"rss_riposo_mb": tetti["TETTO_RSS_RIPOSO_MB"], "rss_picco_mb": tetti["TETTO_RSS_PICCO_MB"],
                    "latenza_p50_ms": tetti["TETTO_LATENZA_P50_MS"], "spesa_fase_usd": tetti["TETTO_SPESA_FASE_USD"]}
    out["carico"] = {"richieste": 200, "rss_riposo_mb": float(m_rip.group(1)) if m_rip else None,
                     "rss_picco_mb": float(m_rss.group(1)) if m_rss else None,
                     "latenza_p50_ms": float(m_lat.group(1)) if m_lat else None}
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    with open(a.out, "w") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
        f.write("\n")
    buoni = [x for x in out["dal_vivo"] if x["esito"] == "ok"]
    ok = (len(buoni) >= 2 and any(x["provider"] == "locale" for x in buoni) and out["ripiego"]["esito"] == "ok"
          and out["budget"]["esito"] == "ok" and out["spesa_usd"] <= tetti["TETTO_SPESA_FASE_USD"])
    print(f"vivo: {len(buoni)} chiamate ok, spesa {out['spesa_usd']} USD -> {'ESITO ok' if ok else 'KO'}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
