"""Gira DENTRO la VM: richiesta di riferimento del README e portata.

La portata usa i corpi di `STATI` (JSONL, un corpo `/v1/systemone` per riga; predefinito
`/content/elephant/stati.jsonl`) con le concorrenze di `CONC` (predefinito `1,4,8`) e scrive
`/content/elephant/portata.json`.
"""
import json, os, time, urllib.request
from concurrent.futures import ThreadPoolExecutor

URL = "http://127.0.0.1:8999/v1/systemone"
STATI = os.environ.get("STATI", "/content/elephant/stati.jsonl")


def chiedi(corpo):
    req = urllib.request.Request(URL, json.dumps(corpo).encode(), {"Content-Type": "application/json"})
    t = time.time()
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r), time.time() - t


rif = {"state": "I was charged twice for my order last week and nobody has replied.",
       "questions": {"route": {"type": "choice", "instructions": "Which team should handle this?",
                               "criteria": {"billing": "payments and refunds", "shipping": None, "technical": None}},
                     "urgency": {"type": "score", "instructions": "How urgent is this?",
                                 "criteria": ["can wait", "this week", "today", "right now"]},
                     "angry": {"type": "noul", "instructions": "Is the customer angry?"}}}
r, dt = chiedi(rif)
print(f"riferimento ({dt:.2f}s):", json.dumps(r)[:700])
_, dt = chiedi(rif)
print(f"seconda volta: {dt:.2f}s")

corpi = [json.loads(riga) for riga in open(STATI)]
esito = {"richieste": len(corpi), "concorrenza": {}}
for conc in map(int, os.environ.get("CONC", "1,4,8").split(",")):
    t = time.time()
    with ThreadPoolExecutor(conc) as ex:
        out = list(ex.map(chiedi, corpi))
    tot = time.time() - t
    lat = sorted(d for _, d in out)
    tok = sorted(r["usage"].get("input_tokens", 0) for r, _ in out)
    esito["concorrenza"][conc] = m = {"s": round(tot, 1), "req_s": round(len(corpi) / tot, 2),
                                      "p50": round(lat[len(lat) // 2], 3), "p95": round(lat[int(len(lat) * .95)], 3),
                                      "token_p50": tok[len(tok) // 2]}
    print(f"concorrenza {conc}: {m}", flush=True)
json.dump(esito, open("/content/elephant/portata.json", "w"), indent=1)
