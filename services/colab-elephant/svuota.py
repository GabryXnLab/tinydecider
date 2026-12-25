"""Gira DENTRO la VM (host o prova locale): svuota un lotto di decisioni contro Elephant-1.

`svuota.py N` legge `lotto-N.jsonl` (una riga `{"item_id", "state", "questions"}` per elemento, il formato di
`_lease`), manda ogni riga a `POST /v1/systemone` con 4 richieste concorrenti e scrive `esiti-N.jsonl`
(`{"item_id", "response"}` oppure `{"item_id", "error"}`, il formato di `_results`). A lotto finito scrive `FATTO-N`
(JSON con i conteggi): l'esito di `colab exec` non è affidabile, lo stato si legge da questo file. Un elemento che
fallisce si ritenta una volta, in serie a fine lotto; se fallisce ancora porta `error` e non ferma il lotto.

`svuota.py --canarino` legge `canarino.jsonl` (come il lotto, più `expected`: risposta attesa per domanda, stesse
convenzioni di `eval/decisions.json`), chiede le stesse risposte e scrive `CANARINO` con `{"giusti", "totale"}`
(un caso è giusto se tutte le sue domande lo sono). Non scrive esiti: sono solo una prova della VM.

Variabili (`colab exec` non ha argomenti: `--env LOTTO=N` o `--env CANARINO=1`): `ELEPHANT_BASE` (cartella dei
file, predefinita `/content/elephant`), `ELEPHANT_URL` (predefinito il server della VM), `CONC` (4).
Solo libreria standard: nella VM non si installa niente.
"""
import json
import os
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = os.environ.get("ELEPHANT_BASE", "/content/elephant")
URL = os.environ.get("ELEPHANT_URL", "http://127.0.0.1:8999/v1/systemone")
CONC = int(os.environ.get("CONC", "4"))
TIMEOUT = float(os.environ.get("ELEPHANT_TIMEOUT", "120"))


def chiedi(riga: dict) -> dict:
    corpo = json.dumps({"state": riga["state"], "questions": riga["questions"]}).encode()
    req = urllib.request.Request(URL, corpo, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        risposta = json.load(r)
    if not isinstance(risposta, dict) or not isinstance(risposta.get("answers"), dict):
        raise ValueError("risposta senza `answers`")
    return risposta


def esito(riga: dict) -> dict:
    """Mai un'eccezione: ogni errore diventa l'`error` di quell'elemento."""
    try:
        return {"item_id": riga["item_id"], "response": chiedi(riga)}
    except urllib.error.HTTPError as exc:
        return {"item_id": riga["item_id"], "error": f"HTTP {exc.code}: {exc.read()[:200].decode('utf-8', 'replace')}"}
    except Exception as exc:
        return {"item_id": riga["item_id"], "error": f"{type(exc).__name__}: {exc}"}


def esiti(righe: list[dict]) -> list[dict]:
    """Un esito per riga, nello stesso ordine: prima `CONC` richieste concorrenti, poi un nuovo tentativo in serie per
    quelle fallite. In dl-34 un elemento su 300 è andato in timeout a 120 s mentre gli altri 299 passavano in 144 s
    (MISURE §Margini, causa non misurata): da solo sul server non aspetta nessuno. Se un nuovo tentativo va anche lui
    in timeout il server non risponde più, e gli altri non si ritentano (sarebbero 120 s ciascuno con la VM accesa)."""
    with ThreadPoolExecutor(CONC) as ex:
        fatti = list(ex.map(esito, righe))
    for i, (riga, e) in enumerate(zip(righe, fatti)):
        if "error" not in e:
            continue
        fatti[i] = esito(riga)
        if fatti[i].get("error", "").startswith("TimeoutError"):
            break
    return fatti


def leggi(percorso: str) -> list[dict]:
    righe = []
    with open(percorso, encoding="utf-8") as f:
        for n, testo in enumerate(f, 1):
            if not testo.strip():
                continue
            try:
                riga = json.loads(testo)
                riga["item_id"], riga["state"], riga["questions"]
            except (ValueError, KeyError, TypeError):
                print(f"riga {n} di {percorso} non valida, saltata", file=sys.stderr)
                continue
            righe.append(riga)
    return righe


def giusta(risposta: dict, atteso) -> bool:
    """Stesso criterio di `scripts/eval.py::p_correct`: noul sopra 0,5, choice uguale, score a probabilità massima."""
    if risposta["type"] == "noul":
        return (risposta["noul"] > 0.5) == atteso
    if risposta["type"] == "choice":
        return risposta["choice"] == atteso
    probs = risposta["probabilities"]
    return int(max(probs, key=probs.get)) == atteso


def segna(nome: str, conti: dict) -> None:
    """Il file compare intero: `finestra.py` lo scarica appena lo vede."""
    tmp = f"{BASE}/{nome}.parz"
    with open(tmp, "w") as f:
        json.dump(conti, f)
    os.rename(tmp, f"{BASE}/{nome}")


def lotto(n: str) -> int:
    righe = leggi(f"{BASE}/lotto-{n}.jsonl")
    fatti = esiti(righe)
    errori = sum("error" in e for e in fatti)
    with open(f"{BASE}/esiti-{n}.jsonl", "w", encoding="utf-8") as out:
        out.writelines(json.dumps(e, ensure_ascii=False) + "\n" for e in fatti)
    conti = {"elementi": len(righe), "errori": errori}
    segna(f"FATTO-{n}", conti)
    print(f"lotto {n}: {conti}", flush=True)
    return 0


def canarino() -> int:
    righe = leggi(f"{BASE}/canarino.jsonl")
    giusti = 0
    for riga, e in zip(righe, esiti(righe)):
        try:
            giusti += all(giusta(e["response"]["answers"][q], exp) for q, exp in riga["expected"].items())
        except (KeyError, TypeError, ValueError):
            pass  # errore o risposta malformata: caso sbagliato
    conti = {"giusti": giusti, "totale": len(righe)}
    segna("CANARINO", conti)
    print(f"canarino: {conti}", flush=True)
    return 0


if __name__ == "__main__":
    # Con `colab exec` questo file gira nel kernel della VM: `sys.argv` è quello del kernel (`-f kernel.json`) e le
    # variabili di un exec restano per i seguenti. Decidono le variabili; gli argomenti valgono solo a mano.
    args = sys.argv[1:]
    prova = os.environ.get("CANARINO") == "1" or args[:1] == ["--canarino"]
    numero = os.environ.get("LOTTO") or (args[0] if args and args[0].isdigit() else "")
    if not prova and not numero:
        sys.exit("uso: svuota.py N | --canarino (oppure LOTTO=N, CANARINO=1)")
    try:
        sys.exit(canarino() if prova else lotto(numero))
    except Exception as exc:
        # Senza `FATTO-N`/`CANARINO` la finestra aspetterebbe il suo tetto con la VM accesa.
        with open(f"{BASE}/ERRORE-{'CANARINO' if prova else numero}", "w") as f:
            f.write(f"{type(exc).__name__}: {exc}\n")
        raise
