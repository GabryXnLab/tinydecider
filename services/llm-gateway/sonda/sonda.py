#!/usr/bin/env python3
"""Sonda del gateway LLM (pronoia P6, p6-03). Solo libreria standard.

  sonda.py elenca-passi
  sonda.py esegui --base URL --finti URL [--passi a,b] [--home DIR] [--llm-ctl PATH] [--log-gateway FILE] [--tetti FILE]
  sonda.py config-prova --finti URL --dir DIR --porta N      scrive gateway.yaml e i file di chiavi finte
  sonda.py porta-libera | attendi URL [--secondi N]

Righe «ok sn-NN <passo>: <titolo>» / «KO sn-NN <passo>: <motivo>»; esce 0 solo senza KO.
"""
import argparse
import os
import socket
import sys
import time
import urllib.request

AQUI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, AQUI)
from passi import PASSI  # noqa: E402
from sonda_lib import ALIAS, PREZZI, PROVIDER, Ctx  # noqa: E402

TETTI = os.path.expanduser("~/repos/pronoia/docs/p6/tetti.conf")


def config_prova(finti, dir_, porta):
    """gateway.yaml di prova: provider sui finti (/p/<provider>/...), chiavi finte in file e .env sotto dir_."""
    os.makedirs(dir_, exist_ok=True)
    scrivi = lambda nome, testo: open(os.path.join(dir_, nome), "w").write(testo)
    scrivi("chiavi-deepseek.txt", "# due chiavi finte\nfinta-chiave-1\n\nfinta-chiave-2\n")
    scrivi("chiavi-gemini.txt", "finta-chiave-3\n")
    scrivi("finte.env", 'export GEMINI_API_KEY="finta-chiave-4"\nGOOGLE_API_KEY=finta-chiave-4\nTYPESAFE_API_KEY=finta-chiave-5\n')
    chiavi = {"locale": [], "systemone": [], "deepseek": [f"file:{dir_}/chiavi-deepseek.txt"],
              "gemini": [f"file:{dir_}/chiavi-gemini.txt", f"env:{dir_}/finte.env:GEMINI_API_KEY", f"env:{dir_}/finte.env:GOOGLE_API_KEY"],
              "jev": [f"env:{dir_}/finte.env:TYPESAFE_API_KEY"]}
    y = ["versione: 1", f"ascolto: {{host: 127.0.0.1, porta: {porta}}}",
         "timeout: {connessione_s: 2, primo_byte_s: 1, totale_s: 30}", "pausa_chiave_s: 60", "predefinito_systemone: decider", "", "provider:"]
    for nome, p in PROVIDER.items():
        y += [f"  {nome}:", f"    permesso: {p['permesso']}",
              "    formati: {" + ", ".join(f"{f}: {finti.rstrip('/')}{b}" for f, b in p["formati"].items()) + "}",
              "    chiavi: [" + ", ".join(f'"{s}"' for s in chiavi[nome]) + "]"]
    y += ["", "modelli:"]
    for (prov, mod), (i, ca, o) in PREZZI.items():
        y.append(f"  {prov}/{mod}: {{prezzo: {{ingresso: {i}, cache: {ca}, uscita: {o}}}" + (', fonte: "prezzi del finto"' if i or o else "") + "}")
    y += ["", "alias:"] + [f"  {a}: [{', '.join(f'{p}/{m}' for p, m in cat)}]" for a, cat in ALIAS.items()]
    scrivi("gateway.yaml", "\n".join(y) + "\n")


def attendi(url, secondi):
    fine = time.time() + secondi
    while time.time() < fine:
        try:
            urllib.request.urlopen(url, timeout=1).read()
            return 0
        except Exception:
            time.sleep(0.1)
    return 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("elenca-passi")
    sp.add_parser("porta-libera")
    e = sp.add_parser("esegui")
    e.add_argument("--base", required=True)
    e.add_argument("--finti", required=True)
    e.add_argument("--passi", default="")
    e.add_argument("--home", default=os.environ.get("LLM_GATEWAY_HOME"))
    e.add_argument("--llm-ctl", default=os.path.join(AQUI, "..", "bin", "llm-ctl"))
    e.add_argument("--log-gateway")
    e.add_argument("--tetti", default=TETTI)
    g = sp.add_parser("config-prova")
    g.add_argument("--finti", required=True)
    g.add_argument("--dir", required=True)
    g.add_argument("--porta", type=int, required=True)
    a = sp.add_parser("attendi")
    a.add_argument("url")
    a.add_argument("--secondi", type=float, default=15)
    ar = ap.parse_args()
    if ar.cmd == "elenca-passi":
        print("\n".join(n for n, _ in PASSI))
    elif ar.cmd == "porta-libera":
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        print(s.getsockname()[1])
    elif ar.cmd == "config-prova":
        config_prova(ar.finti, ar.dir, ar.porta)
    elif ar.cmd == "attendi":
        sys.exit(attendi(ar.url, ar.secondi))
    else:
        nomi = [n for n, _ in PASSI]
        scelti = [p for p in ar.passi.split(",") if p] or nomi
        ignoti = [p for p in scelti if p not in nomi]
        if ignoti:
            sys.exit(f"passi sconosciuti: {','.join(ignoti)}")
        c = Ctx(ar.base, ar.finti, ar.home, os.path.abspath(ar.llm_ctl), ar.log_gateway, ar.tetti)
        try:
            for i, (nome, fn) in enumerate(PASSI, 1):
                if nome not in scelti:
                    continue
                c.num, c.nome_passo = i, nome
                try:
                    fn(c)
                except Exception as ex:   # un passo che non riesce a girare è un KO, non un crash della sonda
                    c.verifica(False, "il passo non è arrivato in fondo", f"{type(ex).__name__}: {str(ex)[:160]}")
        finally:
            try:
                c.revoca_tutti()
            except OSError:
                pass
        sys.exit(1 if c.ko else 0)


if __name__ == "__main__":
    main()
