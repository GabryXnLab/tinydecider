#!/usr/bin/env bash
# Prova i finti da soli (senza gateway): righe «ok f-NN: …» / «KO f-NN: …», esce 0 solo senza KO.
# Uso: prova-finti.sh
AQUI=$(cd "$(dirname "$0")" && pwd)
T=$(mktemp -d); FPID=
trap '[ -n "$FPID" ] && kill "$FPID" 2>/dev/null; rm -rf "$T"' EXIT
python3 "$AQUI/finti.py" --porta 0 --file-porta "$T/porta" >"$T/finti.out" 2>&1 &
FPID=$!
for _ in $(seq 50); do [ -s "$T/porta" ] && break; sleep 0.1; done
[ -s "$T/porta" ] || { echo "KO f-00: i finti non partono"; exit 1; }
python3 -I - "http://127.0.0.1:$(cat "$T/porta")" <<'PY'
import json, sys, time, urllib.error, urllib.request
B = sys.argv[1]
KO = 0

def chiama(percorso, corpo=None, intest=None, metodo=None, timeout=5):
    req = urllib.request.Request(B + percorso, method=metodo or ("POST" if corpo is not None else "GET"),
                                 data=None if corpo is None else json.dumps(corpo).encode(),
                                 headers={"content-type": "application/json", **(intest or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()

def js(percorso, corpo=None, intest=None):
    s, h, d = chiama(percorso, corpo, intest)
    return s, h, json.loads(d)

def sse(percorso, corpo, intest=None):
    s, h, d = chiama(percorso, corpo, intest)
    ev = []
    for blocco in d.decode().split("\n\n"):
        nome, dati = None, None
        for r in blocco.splitlines():
            if r.startswith("event: "): nome = r[7:]
            if r.startswith("data: "): dati = r[6:]
        if dati is not None:
            ev.append((nome, dati if dati == "[DONE]" else json.loads(dati)))
    return s, h, ev

def prova(n, titolo, cond, dettaglio=""):
    global KO
    if cond:
        print(f"ok f-{n:02d}: {titolo}")
    else:
        KO += 1
        print(f"KO f-{n:02d}: {titolo} {dettaglio}")

reset = lambda: chiama("/_finto/reset", {})
msg = {"model": "m-x", "messages": [{"role": "user", "content": "ciao"}], "thinking": {"type": "enabled"}, "ignoto": [1, {"a": None}]}

s, h, r = js("/p/deepseek/chat/completions", msg)
prova(1, "openai JSON (stile DeepSeek): usage con cache, corpo riportato, campi di prova",
      s == 200 and r["usage"]["prompt_cache_hit_tokens"] == 40 and r["_finto_ricevuto"] == msg and r["model"] == "m-x"
      and r["_finto_extra"] and h.get("x-ratelimit-remaining-requests") == "7" and "set-cookie" in h, str(r)[:200])
s, h, r = js("/p/gemini/v1beta/openai/chat/completions", {"model": "g", "messages": []})
prova(2, "openai JSON (stile OpenAI) su un altro provider e con base /v1beta/openai",
      s == 200 and r["usage"]["prompt_tokens_details"]["cached_tokens"] == 40 and "prompt_cache_hit_tokens" not in r["usage"])
s, h, ev = sse("/p/deepseek/chat/completions", {**msg, "stream": True, "stream_options": {"include_usage": True}})
dati = [e for _, e in ev]
prova(3, "openai SSE (DeepSeek): usage nell'ultimo pezzo con contenuto, poi [DONE]",
      s == 200 and "text/event-stream" in h["content-type"] and dati[-1] == "[DONE]" and dati[-2]["choices"]
      and dati[-2]["usage"]["prompt_cache_hit_tokens"] == 40 and dati[0]["_finto_ricevuto"]["stream_options"]["include_usage"]
      and "".join(d["choices"][0]["delta"].get("content", "") for d in dati[:-1] if d["choices"]) == "ok dal finto")
s, h, ev = sse("/p/locale/v1/chat/completions", {"model": "l", "stream": True, "stream_options": {"include_usage": True}})
dati = [e for _, e in ev]
prova(4, "openai SSE (OpenAI) con include_usage: pezzo finale choices [] con usage",
      dati[-1] == "[DONE]" and dati[-2]["choices"] == [] and dati[-2]["usage"]["prompt_tokens_details"]["cached_tokens"] == 40)
s, h, ev = sse("/p/locale/v1/chat/completions", {"model": "l", "stream": True})
prova(5, "openai SSE (OpenAI) senza include_usage: nessun usage",
      all(e == "[DONE]" or "usage" not in e for _, e in ev))
s, h, r = js("/p/deepseek/anthropic/v1/messages", {"model": "a", "max_tokens": 5, "thinking": {"type": "enabled"}},
             {"x-api-key": "k1", "anthropic-version": "2023-06-01"})
prova(6, "anthropic JSON: usage con cache_read_input_tokens, corpo riportato",
      s == 200 and r["type"] == "message" and r["usage"]["cache_read_input_tokens"] == 40
      and r["_finto_ricevuto"]["thinking"] == {"type": "enabled"})
s, h, ev = sse("/p/deepseek/anthropic/v1/messages", {"model": "a", "stream": True})
nomi = [n for n, _ in ev]
prova(7, "anthropic SSE: message_start e message_delta con usage",
      nomi[0] == "message_start" and nomi[-2:] == ["message_delta", "message_stop"]
      and ev[0][1]["message"]["usage"]["cache_read_input_tokens"] == 40 and ev[-2][1]["usage"]["output_tokens"] == 20)
c = {"contents": [{"parts": [{"text": "x"}]}], "generationConfig": {"thinkingConfig": {"thinkingBudget": 0}}}
s, h, r = js("/p/gemini/v1beta/models/gemini-3.5-flash-lite:generateContent", c)
prova(8, "gemini generateContent: usageMetadata con cache, corpo riportato, modello dal percorso",
      s == 200 and r["usageMetadata"]["cachedContentTokenCount"] == 40 and r["_finto_ricevuto"] == c
      and r["modelVersion"] == "gemini-3.5-flash-lite")
s, h, ev = sse("/p/gemini/v1beta/models/gemini-3.5-flash-lite:streamGenerateContent?alt=sse", c)
prova(9, "gemini streamGenerateContent alt=sse: usageMetadata solo nell'ultimo evento",
      len(ev) == 3 and "usageMetadata" in ev[-1][1] and "usageMetadata" not in ev[0][1])
s, h, r = js("/p/systemone/v1/systemone", {"model": "decider-2b", "state": "s", "questions": {}}, {"authorization": "Bearer k2"})
prova(10, "systemone: usage con cached_tokens, corpo riportato",
      s == 200 and r["usage"]["cached_tokens"] == 40 and r["_finto_ricevuto"]["model"] == "decider-2b")
reset()
chiama("/_finto/regola", {"provider": "deepseek", "esito": 429, "volte": 1, "retry_after": 30})
s1, h1, d1 = chiama("/p/deepseek/chat/completions", msg)
s2, _, _ = chiama("/p/deepseek/chat/completions", msg)
s3, _, _ = chiama("/p/gemini/chat/completions", msg)
prova(11, "regola 429 per provider: una volta con retry-after, poi 200; altro provider intatto",
      (s1, s2, s3) == (429, 200, 200) and h1.get("retry-after") == "30" and b"TESTO-DEL-PROVIDER-FINTO" in d1, (s1, s2, s3))
reset()
chiama("/_finto/regola", {"chiave": "finta-chiave-2", "esito": 401})
sa, _, _ = chiama("/p/deepseek/chat/completions", msg, {"authorization": "Bearer finta-chiave-1"})
sb, _, _ = chiama("/p/deepseek/chat/completions", msg, {"authorization": "Bearer finta-chiave-2"})
sc, _, _ = chiama("/p/gemini/v1beta/models/m:generateContent", c, {"x-goog-api-key": "finta-chiave-2"})
prova(12, "regola per chiave (sempre): 401 solo con quella chiave, in qualunque intestazione", (sa, sb, sc) == (200, 401, 401), (sa, sb, sc))
reset()
chiama("/p/deepseek/chat/completions", msg, {"authorization": "Bearer finta-chiave-1", "x-altro": "1"})
chiama("/p/gemini/v1beta/models/m:generateContent?key=finta-chiave-3&alt=sse", c)
s, _, r = js("/_finto/richieste")
q = r["richieste"]
prova(13, "GET /_finto/richieste: percorso, provider, chiave, intestazioni, corpo, query",
      len(q) == 2 and q[0]["percorso"] == "/p/deepseek/chat/completions" and q[0]["provider"] == "deepseek"
      and q[0]["chiave"] == "finta-chiave-1" and q[0]["intestazioni"]["x-altro"] == "1" and q[0]["corpo"] == msg
      and q[1]["chiave"] == "finta-chiave-3" and "alt=sse" in q[1]["query"] and q[1]["formato"] == "gemini")
s, _, r = js("/_finto/richieste?provider=gemini")
prova(14, "GET /_finto/richieste?provider= filtra", len(r["richieste"]) == 1 and r["richieste"][0]["provider"] == "gemini")
reset()
chiama("/_finto/regola", {"provider": "deepseek", "esito": "muto", "volte": 1, "dorme_s": 10})
t0 = time.time()
try:
    chiama("/p/deepseek/chat/completions", msg, timeout=0.5)
    muto = False
except Exception:
    muto = time.time() - t0 < 2
s2, _, _ = chiama("/p/deepseek/chat/completions", msg)
prova(15, "regola muto: non risponde entro il timeout; poi risponde", muto and s2 == 200)
reset()
s, _, r = js("/_finto/richieste")
chiama("/_finto/regola", {"provider": "deepseek", "esito": 500})
reset()
s2, _, _ = chiama("/p/deepseek/chat/completions", msg)
prova(16, "reset: richieste e regole azzerate", r["richieste"] == [] and s2 == 200)
reset()
t0 = time.time()
req = urllib.request.Request(B + "/p/deepseek/chat/completions", method="POST",
                             data=json.dumps({**msg, "stream": True}).encode(), headers={"content-type": "application/json"})
with urllib.request.urlopen(req, timeout=5) as resp:
    resp.readline(); t_primo = time.time() - t0
    resp.read(); t_tot = time.time() - t0
prova(17, "SSE a pezzi: il primo evento arriva molto prima della fine", t_primo + 0.3 < t_tot, (t_primo, t_tot))
s, _, r = js("/p/x/altro", {})
prova(18, "percorso sconosciuto: 404", s == 404)
sys.exit(1 if KO else 0)
PY
