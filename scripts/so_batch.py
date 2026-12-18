#!/usr/bin/env python3
"""Client della coda batch di System One (`/v1/systemone/batch`): invia, stato, esiti, annulla.

Solo libreria standard. Usabile da riga di comando o come modulo (`invia`, `stato`, `esiti`, `annulla`
restituiscono dati Python). URL da `--url`/`SYSTEM_ONE_URL`, chiave da `SYSTEM_ONE_API_KEY` (mai stampata).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

URL_PREDEFINITO = "http://127.0.0.1:11436"
BASE = "/v1/systemone/batch"


class ErroreBatch(Exception):
    """Errore HTTP o di rete: il messaggio è quello del server, quando c'è."""

    def __init__(self, messaggio: str, codice: int | None = None):
        super().__init__(messaggio)
        self.codice = codice


def _chiama(metodo: str, percorso: str, corpo: dict | None = None, url: str | None = None) -> bytes:
    base = (url or os.environ.get("SYSTEM_ONE_URL") or URL_PREDEFINITO).rstrip("/")
    intestazioni = {"Accept": "application/json"}
    dati = None
    if corpo is not None:
        dati = json.dumps(corpo, ensure_ascii=False).encode()
        intestazioni["Content-Type"] = "application/json"
    chiave = os.environ.get("SYSTEM_ONE_API_KEY")
    if chiave:
        intestazioni["Authorization"] = f"Bearer {chiave}"
    richiesta = urllib.request.Request(base + percorso, data=dati, headers=intestazioni, method=metodo)
    try:
        with urllib.request.urlopen(richiesta, timeout=60) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error") or e.reason
        except (ValueError, AttributeError):
            msg = e.reason
        raise ErroreBatch(f"HTTP {e.code}: {msg}", e.code) from None
    except urllib.error.URLError as e:
        raise ErroreBatch(f"server non raggiungibile: {e.reason}") from None


def invia(richieste: list[dict], key: str | None = None, scadenza_s: int | None = None,
          fallback: str = "local", solo_locale: bool = False, caller: str | None = None,
          url: str | None = None) -> dict:
    """Crea un lotto. Ogni richiesta è `{"custom_id", "state", "questions"}`. Con la stessa `key` restituisce il lotto esistente."""
    corpo: dict = {"requests": richieste, "fallback": fallback, "local_only": solo_locale}
    for nome, valore in (("expires_in_s", scadenza_s), ("caller", caller), ("key", key)):
        if valore is not None:
            corpo[nome] = valore
    return json.loads(_chiama("POST", BASE, corpo, url))


def stato(batch_id: str, url: str | None = None) -> dict:
    return json.loads(_chiama("GET", f"{BASE}/{batch_id}", url=url))


def esiti(batch_id: str, attendi: bool = False, intervallo_s: float = 10, url: str | None = None) -> list[dict]:
    """Righe `{"custom_id", "result"}`. Con `attendi` aspetta `processing_status == "ended"`; senza, restituisce gli esiti parziali."""
    while attendi and stato(batch_id, url)["processing_status"] != "ended":
        time.sleep(intervallo_s)
    testo = _chiama("GET", f"{BASE}/{batch_id}/results", url=url).decode()
    return [json.loads(riga) for riga in testo.splitlines() if riga.strip()]


def annulla(batch_id: str, url: str | None = None) -> dict:
    return json.loads(_chiama("POST", f"{BASE}/{batch_id}/cancel", {}, url))


def _leggi_jsonl(percorso: str) -> list[dict]:
    with open(percorso, encoding="utf-8") as f:
        return [json.loads(r) for r in f if r.strip()]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Client della coda batch di System One.")
    p.add_argument("--url", help=f"base di System One (SYSTEM_ONE_URL; predefinito {URL_PREDEFINITO})")
    sub = p.add_subparsers(dest="comando", required=True)
    i = sub.add_parser("invia", help="crea un lotto da un file JSONL")
    i.add_argument("file", help='una riga per richiesta: {"custom_id","state","questions"}')
    i.add_argument("--key", help="chiave di idempotenza (7 giorni)")
    i.add_argument("--scadenza-s", type=int, help="secondi alla scadenza (3600-604800)")
    i.add_argument("--fallback", choices=["local", "cloud", "none"], default="local")
    i.add_argument("--solo-locale", action="store_true", help="gli elementi non escono mai dalla macchina")
    i.add_argument("--caller", help="etichetta per i conteggi")
    s = sub.add_parser("stato", help="stato di un lotto")
    s.add_argument("id")
    e = sub.add_parser("esiti", help="esiti del lotto, in JSONL")
    e.add_argument("id")
    e.add_argument("--attendi", action="store_true", help="aspetta la fine del lotto")
    e.add_argument("--intervallo-s", type=float, default=10)
    a = sub.add_parser("annulla", help="annulla gli elementi ancora in coda")
    a.add_argument("id")
    args = p.parse_args(argv)
    try:
        if args.comando == "invia":
            print(json.dumps(invia(_leggi_jsonl(args.file), args.key, args.scadenza_s, args.fallback,
                                   args.solo_locale, args.caller, args.url), ensure_ascii=False))
        elif args.comando == "stato":
            print(json.dumps(stato(args.id, args.url), ensure_ascii=False))
        elif args.comando == "esiti":
            for riga in esiti(args.id, args.attendi, args.intervallo_s, args.url):
                print(json.dumps(riga, ensure_ascii=False))
        else:
            print(json.dumps(annulla(args.id, args.url), ensure_ascii=False))
    except (ErroreBatch, OSError, ValueError) as exc:
        print(f"errore: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
