"""I 15 passi della sonda (decisione 13; controlli da docs/p6/PROGETTO.md §Contratto). Ogni passo riceve un Ctx e chiama
c.verifica(cond, titolo, motivo): una riga «ok/KO sn-NN <passo>: <titolo>»."""
import json
import os
import re
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs

import finti
from sonda_lib import (CAMPI_REGISTRO, FORMATI, PREZZI, RE_CHIAVE_FINTA, RE_SEGRETI, TESTO_ERRORE, forma_errore,
                       richiesta, trova)

RE_BEARER_FINTA = re.compile(r"Bearer finta-chiave-\d+")


def upstream(fm, r):
    return r.stato in (502, 504) and forma_errore(fm, r, "gateway_upstream", r.stato)


def registro(c, nome, n, attesa=3.0):
    """Righe del registro di un chiamante; aspetta fino a n righe (la scrittura segue la risposta)."""
    p = os.path.join(c.home, "stato", "consumi.jsonl")
    fine = time.time() + attesa
    while True:
        try:
            righe = [json.loads(x) for x in open(p) if x.strip()]
        except OSError:
            righe = []
        mie = [x for x in righe if x.get("chiamante") == nome]
        if len(mie) >= n or time.time() > fine:
            return mie
        time.sleep(0.1)


# 01 ---------------------------------------------------------------------------------------------------------------
def auth(c):
    c.finti_reset()
    nome, k = c.chiamante("solo-locale")
    for fm in FORMATI:
        r0, r1 = c.f(fm, "locale", None), c.f(fm, "locale", "llmg-sbagliata-" + c.tag)
        c.verifica(forma_errore(fm, r0, "gateway_auth", 401) and forma_errore(fm, r1, "gateway_auth", 401),
                   f"{fm}: senza chiave e con chiave errata, 401 gateway_auth nella forma del formato",
                   f"{r0.stato}/{r1.stato} {r0.testo[:90]}")
    n2, k2 = c.chiamante("revocata", ["locale"])
    c.ctl("chiamante", "revoca", n2)
    rs = {fm: c.f(fm, "locale", k2) for fm in FORMATI}
    c.verifica(all(forma_errore(fm, r, "gateway_auth", 401) for fm, r in rs.items()),
               "chiave revocata: 401 gateway_auth nei quattro formati", str({fm: r.stato for fm, r in rs.items()}))
    r = c.f("openai", "locale", None, intest={"authorization": "Bearer llmg-sbagliata", "x-api-key": k})
    c.verifica(forma_errore("openai", r, "gateway_auth", 401), "con più posizioni vale la prima (Bearer sbagliata + x-api-key giusta: 401)", r.stato)
    r = c.gw("GET", "/v1/models")
    c.verifica(forma_errore("openai", r, "gateway_auth", 401), "GET /v1/models senza chiave: 401 nella forma openai", r.stato)
    r = c.gw("GET", "/health")
    c.verifica(r.stato == 200 and r.json == {"status": "ok"}, "GET /health senza chiave: {\"status\":\"ok\"} e nient'altro", r.testo[:80])
    c.verifica(c.richieste() == [], "nessuna richiesta rifiutata è arrivata ai finti")
    r = c.f("openai", "locale", k)
    c.verifica(r.stato == 200, "con la chiave giusta la stessa richiesta passa", r.stato)


# 02 ---------------------------------------------------------------------------------------------------------------
def modelli(c):
    tutti = {"locale", "locale-ripiego", "flash", "gemini-flash", "decider", "jev-latest"}
    atteso = {"solo-locale": {"locale", "locale-ripiego", "decider"}, "senza-jev": tutti - {"jev-latest"}, "tutto": tutti}
    for preset, ids in atteso.items():
        _, k = c.chiamante(preset)
        r = c.gw("GET", "/v1/models", intest={"authorization": f"Bearer {k}"})
        j = r.json or {}
        voci = j.get("data") or []
        c.verifica(r.stato == 200 and j.get("object") == "list" and {v.get("id") for v in voci} == ids
                   and all(v.get("object") == "model" and v.get("owned_by") == "llm-gateway" for v in voci),
                   f"GET /v1/models di «{preset}»: solo gli alias permessi ({len(ids)})",
                   f"{r.stato} {sorted(v.get('id') for v in voci)}")


# 03 ---------------------------------------------------------------------------------------------------------------
def openai(c):
    c.finti_reset()
    _, k = c.chiamante("ds")
    r = c.f("openai", "flash", k)
    j, rq = r.json or {}, c.richieste("deepseek")
    c.verifica(r.stato == 200 and j.get("choices") and r.h.get("x-llm-provider") == "deepseek"
               and r.h.get("x-llm-model") == "deepseek-flash" and r.h.get("x-llm-ripiego") == "0",
               "alias flash: JSON 200 con x-llm-provider, x-llm-model e x-llm-ripiego 0", f"{r.stato} {r.h}")
    c.verifica(len(rq) == 1 and rq[0]["percorso"] == "/p/deepseek/chat/completions" and rq[0]["corpo"]["model"] == "deepseek-flash"
               and j.get("model") == "deepseek-flash", "model sostituito (alias → modello del provider) e rotta /chat/completions")
    c.verifica(len(rq) == 1 and RE_BEARER_FINTA.fullmatch(rq[0]["intestazioni"].get("authorization", "")),
               "al provider va la chiave del provider in Authorization: Bearer")
    r = c.f("openai", "locale", k)
    rq = c.richieste("locale")
    c.verifica(r.stato == 200 and r.h.get("x-llm-provider") == "locale" and r.h.get("x-llm-model") == "decider-2b"
               and len(rq) == 1 and rq[0]["percorso"] == "/p/locale/v1/chat/completions"
               and "authorization" not in rq[0]["intestazioni"],
               "provider senza chiavi (locale): nessuna intestazione di chiave, base con /v1")
    r = c.f("openai", "non-esiste", k)
    c.verifica(forma_errore("openai", r, "gateway_model", 404), "alias sconosciuto: 404 gateway_model", r.stato)
    r = c.f("openai", "locale", k, grezzo=b"{non json")
    c.verifica(forma_errore("openai", r, "gateway_request", 400), "corpo non JSON: 400 gateway_request", f"{r.stato} {r.testo[:80]}")


# 04 ---------------------------------------------------------------------------------------------------------------
def stream(c):
    c.finti_reset()
    _, k = c.chiamante("tutto")
    r = c.f("openai", "gemini-flash", k, stream=True)
    rq = c.richieste("gemini")
    vuoti = [d for d in r.dati if isinstance(d, dict) and d.get("choices") == []]
    c.verifica(r.stato == 200 and "text/event-stream" in r.h.get("content-type", "") and r.dati and r.dati[-1] == "[DONE]",
               "SSE openai: 200 text/event-stream e [DONE] finale", f"{r.stato} {r.h.get('content-type')}")
    c.verifica(r.t_primo is not None and r.t_primo + 0.25 < r.t_tot, "SSE pezzo per pezzo: il primo evento arriva prima della fine",
               f"primo {r.t_primo} fine {r.t_tot}")
    c.verifica(len(rq) == 1 and rq[0]["corpo"].get("stream_options") == {"include_usage": True},
               "verso il provider stream_options.include_usage è aggiunto", rq[0]["corpo"] if rq else "nessuna richiesta")
    c.verifica(not vuoti and "ok dal finto" == "".join(d["choices"][0]["delta"].get("content", "")
                                                        for d in r.dati if isinstance(d, dict) and d["choices"]),
               "client che non l'aveva chiesto: il pezzo con choices [] è tolto, il testo arriva intero")
    c.finti_reset()
    r = c.f("openai", "gemini-flash", k, stream=True, extra={"stream_options": {"include_usage": True}})
    d = c.diretto("openai", "gemini", "gemini-3.5-flash-lite", c.corpo("openai", "gemini-flash", True, {"stream_options": {"include_usage": True}}), True)
    vuoti = [x for x in r.dati if isinstance(x, dict) and x.get("choices") == []]
    c.verifica(len(vuoti) == 1 and vuoti[0]["usage"]["prompt_tokens_details"]["cached_tokens"] == 40,
               "client che l'aveva chiesto: il pezzo finale choices [] con usage gli arriva")
    c.verifica(r.dati == d.dati, "con include_usage chiesto il flusso è identico a quello del finto chiamato direttamente")
    c.finti_reset()
    r = c.f("openai", "flash", k, stream=True)
    ultimo = [x for x in r.dati if isinstance(x, dict) and x["choices"]][-1:]
    c.verifica(ultimo and ultimo[0].get("usage") == finti.USAGE_DEEPSEEK,
               "stile DeepSeek: usage dentro l'ultimo pezzo con contenuto passa com'è (campi di cache compresi)")


# 05 ---------------------------------------------------------------------------------------------------------------
EXTRA = {"openai": {"thinking": {"type": "enabled", "budget_tokens": 123}, "reasoning_effort": "high", "temperature": 0.2,
                    "campo_sconosciuto": {"a": [1, 2, {"b": None}]},
                    "tools": [{"type": "function", "function": {"name": "f", "strict": True, "parameters": {"type": "object"}}}]},
         "anthropic": {"thinking": {"type": "enabled", "budget_tokens": 1024}, "campo_sconosciuto": {"a": [1, {"b": None}]},
                       "system": [{"type": "text", "text": "s", "cache_control": {"type": "ephemeral"}}]},
         "gemini": {"generationConfig": {"responseMimeType": "application/json", "thinkingConfig": {"thinkingBudget": 0}},
                    "campo_sconosciuto": {"a": [1, {"b": None}]}},
         "systemone": {"campo_sconosciuto": {"a": [1, {"b": None}]}}}
USAGE_CAMPO = {"openai": lambda j: j["usage"] == finti.USAGE_DEEPSEEK, "anthropic": lambda j: j["usage"] == finti.USAGE_ANTHROPIC,
               "gemini": lambda j: j["usageMetadata"] == finti.USAGE_GEMINI, "systemone": lambda j: j["usage"] == finti.USAGE_SYSTEMONE}


def passante(c):
    _, k = c.chiamante("tutto")
    casi = [("openai", "flash", "deepseek", "deepseek-flash"), ("anthropic", "flash", "deepseek", "deepseek-flash"),
            ("gemini", "gemini-flash", "gemini", "gemini-3.5-flash-lite"), ("systemone", "decider", "systemone", "decider-2b")]
    uguali, cache, chiave_c, inoltrate, chiave_p, ritorno = [], [], [], [], [], []
    for fm, alias, prov, mod in casi:
        c.finti_reset()
        r = c.f(fm, alias, k, extra=EXTRA[fm], intest={"cookie": "sessione=segreta", "x-sconosciuta": "1"})
        rq = c.richieste()
        d = c.diretto(fm, prov, mod, c.corpo(fm, alias, False, EXTRA[fm]))
        j = r.json or {}
        if not (r.stato == 200 and j == d.json and j.get("_finto_ricevuto") is not None):
            uguali.append(f"{fm} {r.stato}")
        try:
            if not USAGE_CAMPO[fm](j):
                cache.append(fm)
        except (KeyError, TypeError):
            cache.append(fm)
        if len(rq) != 1 or k in json.dumps(rq):
            chiave_c.append(fm)
        elif "cookie" in rq[0]["intestazioni"] or "x-sconosciuta" in rq[0]["intestazioni"]:
            inoltrate.append(fm)
        if RE_CHIAVE_FINTA.search(r.testo + json.dumps(r.h)) or k in r.testo:
            chiave_p.append(fm)
        if "set-cookie" in r.h or r.h.get("x-ratelimit-remaining-requests") != "7":
            ritorno.append(fm)
    c.verifica(not uguali, "campi sconosciuti, thinking, strict, cache_control, generationConfig arrivano al finto e la risposta torna identica", str(uguali))
    c.verifica(not cache, "i campi di cache di usage tornano identici (prompt_cache_hit_tokens, cache_read_input_tokens, cachedContentTokenCount, cached_tokens)", str(cache))
    c.verifica(not chiave_c, "la chiave del chiamante non arriva mai al finto (intestazioni, query, corpo)", str(chiave_c))
    c.verifica(not inoltrate, "cookie e intestazioni non elencate non sono inoltrate al provider", str(inoltrate))
    c.verifica(not chiave_p, "la chiave del provider non compare in nessuna risposta (corpo o intestazioni)", str(chiave_p))
    c.verifica(not ritorno, "al ritorno: x-ratelimit-* passa, set-cookie no", str(ritorno))


# 06 ---------------------------------------------------------------------------------------------------------------
def anthropic(c):
    c.finti_reset()
    _, k = c.chiamante("ds")
    r = c.f("anthropic", "flash", k, intest={"anthropic-beta": "prova-2026"})
    rq = c.richieste("deepseek")
    c.verifica(r.stato == 200 and (r.json or {}).get("type") == "message" and r.h.get("x-llm-provider") == "deepseek"
               and r.h.get("x-llm-model") == "deepseek-flash" and (r.json or {}).get("usage") == finti.USAGE_ANTHROPIC,
               "POST /v1/messages con x-api-key: JSON 200, intestazioni x-llm-*, usage di cache intatto", f"{r.stato} {r.testo[:100]}")
    i = rq[0]["intestazioni"] if rq else {}
    c.verifica(len(rq) == 1 and rq[0]["percorso"] == "/p/deepseek/anthropic/v1/messages" and RE_CHIAVE_FINTA.fullmatch(i.get("x-api-key", ""))
               and "authorization" not in i and i.get("anthropic-version") == "2023-06-01" and i.get("anthropic-beta") == "prova-2026"
               and rq[0]["corpo"]["model"] == "deepseek-flash",
               "al provider: rotta /anthropic/v1/messages, x-api-key del provider, anthropic-version e -beta inoltrati, model sostituito")
    r = c.f("anthropic", "flash", k, dove="bearer")
    c.verifica(r.stato == 200, "la chiave del chiamante vale anche in Authorization: Bearer", r.stato)
    c.finti_reset()
    r = c.f("anthropic", "flash", k, stream=True)
    d = c.diretto("anthropic", "deepseek", "deepseek-flash", c.corpo("anthropic", "flash", True), True)
    nomi = [n for n, _, _ in r.eventi or []]
    c.verifica(r.stato == 200 and nomi[:1] == ["message_start"] and nomi[-2:] == ["message_delta", "message_stop"],
               "SSE anthropic: eventi con i loro nomi, message_start … message_delta, message_stop", str(nomi))
    c.verifica(r.dati == d.dati and r.t_primo is not None and r.t_primo + 0.25 < r.t_tot,
               "SSE anthropic: identico al finto diretto (usage di message_start e message_delta) e a pezzi")
    r = c.f("anthropic", "locale", k)
    c.verifica(forma_errore("anthropic", r, "gateway_model", 404), "alias senza provider anthropic: 404 gateway_model, nessuna conversione", r.stato)
    r = c.f("anthropic", "non-esiste", k)
    c.verifica(forma_errore("anthropic", r, "gateway_model", 404), "alias sconosciuto: 404 gateway_model nella forma anthropic", r.stato)


# 07 ---------------------------------------------------------------------------------------------------------------
def gemini(c):
    c.finti_reset()
    _, k = c.chiamante("senza-jev")
    r = c.f("gemini", "gemini-flash", k, extra={"generationConfig": {"thinkingConfig": {"thinkingBudget": 0}}})
    rq = c.richieste("gemini")
    c.verifica(r.stato == 200 and r.h.get("x-llm-provider") == "gemini" and r.h.get("x-llm-model") == "gemini-3.5-flash-lite"
               and (r.json or {}).get("usageMetadata") == finti.USAGE_GEMINI,
               "generateContent con x-goog-api-key: JSON 200, x-llm-*, usageMetadata intatto", f"{r.stato} {r.testo[:100]}")
    c.verifica(len(rq) == 1 and rq[0]["percorso"] == "/p/gemini/v1beta/models/gemini-3.5-flash-lite:generateContent"
               and RE_CHIAVE_FINTA.fullmatch(rq[0]["intestazioni"].get("x-goog-api-key", ""))
               and rq[0]["corpo"] == c.corpo("gemini", "x", False, {"generationConfig": {"thinkingConfig": {"thinkingBudget": 0}}}),
               "al provider: modello dal percorso, chiave del provider in x-goog-api-key, corpo intatto")
    c.finti_reset()
    r = c.f("gemini", "gemini-flash", k, dove="query")
    rq = c.richieste("gemini")
    q = parse_qs(rq[0]["query"]) if rq else {"key": ["?"]}
    c.verifica(r.stato == 200 and rq and "key" not in q and k not in json.dumps(rq)
               and RE_CHIAVE_FINTA.fullmatch(rq[0]["intestazioni"].get("x-goog-api-key", "")),
               "?key= del chiamante accettata e tolta dalla query prima di inoltrare", f"{r.stato} {rq[0]['query'] if rq else ''}")
    r = c.f("gemini", "gemini-flash", "llmg-sbagliata", dove="query")
    c.verifica(forma_errore("gemini", r, "gateway_auth", 401), "?key= sbagliata: 401 gateway_auth nella forma gemini", r.stato)
    c.finti_reset()
    r = c.f("gemini", "gemini-flash", k, stream=True, dove="query")
    rq = c.richieste("gemini")
    d = c.diretto("gemini", "gemini", "gemini-3.5-flash-lite", c.corpo("gemini", "x"), True)
    c.verifica(r.stato == 200 and r.dati == d.dati and rq and parse_qs(rq[0]["query"]) == {"alt": ["sse"]}
               and r.t_primo + 0.25 < r.t_tot,
               "streamGenerateContent?alt=sse: eventi identici al finto, a pezzi, query inoltrata solo con alt=sse", f"{r.stato} {rq[0]['query'] if rq else ''}")
    c.finti_reset()
    r = c.gw("POST", "/v1beta/models/gemini-flash:streamGenerateContent", c.corpo("gemini", "x"), {"x-goog-api-key": k})
    c.verifica(r.stato == 200 and isinstance(r.json, list) and len(r.json) == 1, "streamGenerateContent senza alt=sse: l'array JSON passa intatto", r.stato)
    r = c.f("gemini", "locale", k)
    c.verifica(forma_errore("gemini", r, "gateway_model", 404), "alias senza provider gemini: 404 NOT_FOUND con reason gateway_model", r.stato)


# 08 ---------------------------------------------------------------------------------------------------------------
def systemone(c):
    c.finti_reset()
    _, kl = c.chiamante("solo-locale")
    _, kt = c.chiamante("tutto")
    r = c.f("systemone", "decider", kl, intest={"TypeSafe-Danger-Zone-Images": "1"})
    rq = c.richieste()
    c.verifica(r.stato == 200 and r.h.get("x-llm-provider") == "systemone" and r.h.get("x-llm-ripiego") == "0"
               and (r.json or {}).get("usage") == finti.USAGE_SYSTEMONE and [x["provider"] for x in rq] == ["systemone"]
               and rq[0]["percorso"] == "/p/systemone/v1/systemone" and rq[0]["corpo"]["model"] == "decider-2b"
               and rq[0]["intestazioni"].get("typesafe-danger-zone-images") == "1",
               "System One con il solo permesso locale: 200, usage intatto, model decider-2b, intestazione immagini inoltrata, Jev non toccato", f"{r.stato} {r.testo[:100]}")
    c.finti_reset()
    r = c.f("systemone", "decider", kl, grezzo=json.dumps({"state": c.msg, "questions": {"q": {"type": "noul", "instructions": "x"}}}).encode())
    rq = c.richieste("systemone")
    c.verifica(r.stato == 200 and rq and rq[0]["corpo"].get("model") == "decider-2b",
               "senza model nel corpo vale l'alias predefinito_systemone", r.stato)
    c.finti_reset()
    r = c.f("systemone", "jev-latest", kt)
    rq = c.richieste("jev")
    c.verifica(r.stato == 200 and r.h.get("x-llm-provider") == "jev" and len(rq) == 1 and rq[0]["corpo"]["model"] == "jev-latest"
               and RE_BEARER_FINTA.fullmatch(rq[0]["intestazioni"].get("authorization", "")) and kt not in json.dumps(rq),
               "jev-latest con il permesso jev: arriva al finto di Jev con la chiave di Jev, non quella del chiamante", f"{r.stato} {r.testo[:100]}")
    c.finti_reset()
    c.finti_regola(provider="systemone", esito="muto", volte=1)
    r = c.f("systemone", "decider", kt)
    c.verifica(r.stato == 200 and r.h.get("x-llm-provider") == "jev" and r.h.get("x-llm-ripiego") == "1",
               "System One muto, chiamante con permesso jev: ripiego su Jev (x-llm-ripiego 1)", f"{r.stato} {r.h}")
    c.finti_reset()
    c.finti_regola(provider="systemone", esito="muto", volte=1)
    r = c.f("systemone", "decider", kl)
    c.verifica(upstream("systemone", r) and c.richieste("jev") == [], "System One muto, senza permesso jev: 502/504 gateway_upstream e nessuna richiesta al finto di Jev", f"{r.stato} {len(c.richieste('jev'))}")
    c.finti_reset()
    r = c.f("systemone", "jev-latest", kl)
    c.verifica(forma_errore("systemone", r, "gateway_permission", 403) and c.richieste() == [],
               "jev-latest senza il permesso jev: 403 gateway_permission, nessuna richiesta al finto di Jev", r.stato)


# 09 ---------------------------------------------------------------------------------------------------------------
def permessi(c):
    c.finti_reset()
    _, kl = c.chiamante("solo-locale")
    _, kd = c.chiamante("ds")
    r = {fm: c.f(fm, al, kl) for fm, al in [("openai", "flash"), ("anthropic", "flash"), ("gemini", "gemini-flash"), ("systemone", "jev-latest")]}
    c.verifica(all(forma_errore(fm, x, "gateway_permission", 403) for fm, x in r.items()) and c.richieste() == [],
               "solo locale: provider esterni 403 gateway_permission nelle forme dei quattro formati, nessuna richiesta ai finti",
               str({fm: x.stato for fm, x in r.items()}))
    x = c.f("openai", "gemini-flash", kd)
    c.verifica(forma_errore("openai", x, "gateway_permission", 403) and c.richieste("gemini") == [],
               "chiamante senza il permesso gemini: 403 e il finto di Gemini non riceve niente", x.stato)
    c.finti_reset()
    c.finti_regola(provider="locale", esito="muto", volte=1)
    x = c.f("openai", "locale-ripiego", kl)
    c.verifica(upstream("openai", x) and c.richieste("deepseek") == [] and len(c.richieste("locale")) == 1,
               "chiamante solo locale con un locale muto: nemmeno il ripiego esce (nessuna richiesta a DeepSeek)", f"{x.stato} {x.testo[:80]}")
    c.finti_reset()
    c.finti_regola(provider="deepseek", esito="muto", volte=1)
    x = c.f("openai", "flash", kd)
    c.verifica(upstream("openai", x) and c.richieste("gemini") == [],
               "catena flash con deepseek muto: il ripiego su Gemini è saltato se manca il permesso gemini", f"{x.stato} {x.testo[:80]}")


# 10 ---------------------------------------------------------------------------------------------------------------
def stato_chiavi(c):
    p = c.ctl("chiavi", "stato")
    try:
        return p.stdout, json.loads(p.stdout)
    except ValueError:
        return p.stdout, {}


def rotazione(c):
    _, kd = c.chiamante("ds")
    _, kt = c.chiamante("tutto")
    c.finti_reset()
    c.finti_regola(provider="deepseek", esito=429, volte=1, retry_after=3)
    r = c.f("openai", "flash", kd)
    rq = c.richieste("deepseek")
    c.verifica(r.stato == 200 and r.h.get("x-llm-provider") == "deepseek" and r.h.get("x-llm-ripiego") == "0" and TESTO_ERRORE not in r.testo
               and [x["esito"] for x in rq] == [429, "ok"] and len({x["chiave"] for x in rq}) == 2,
               "429 su una chiave: la stessa richiesta riparte con la successiva e il 429 non torna al chiamante", f"{r.stato} {[(x['esito'], x['chiave']) for x in rq]}")
    testo, st = stato_chiavi(c)
    ds = st.get("deepseek", {})
    c.verifica(ds.get("chiavi") == 2 and ds.get("in_pausa") == 1 and not RE_CHIAVE_FINTA.search(testo),
               "llm-ctl chiavi stato: deepseek 2 chiavi, 1 in pausa, nessun valore di chiave", testo[:150])
    c.finti_reset()
    for _ in range(2):
        c.f("openai", "flash", kd)
    usate = {x["chiave"] for x in c.richieste("deepseek")}
    c.verifica(len(usate) == 1, "la chiave in pausa non si usa finché dura la pausa", str(len(usate)))
    time.sleep(3.3)
    c.finti_reset()
    for _ in range(2):
        c.f("openai", "flash", kd)
    c.verifica(len({x["chiave"] for x in c.richieste("deepseek")}) == 2, "finita la pausa la chiave rientra nel giro")
    c.finti_reset()
    c.finti_regola(provider="deepseek", esito=429, volte=2, retry_after=2)
    r = c.f("openai", "flash", kt)
    rq = c.richieste("deepseek")
    c.verifica(r.stato == 200 and r.h.get("x-llm-provider") == "gemini" and r.h.get("x-llm-ripiego") == "1"
               and len({x["chiave"] for x in rq}) == 2 and len(rq) == 2,
               "tutte le chiavi di deepseek in pausa: passa al prossimo della catena (gemini, x-llm-ripiego 1)", f"{r.stato} {r.h}")
    time.sleep(2.3)
    for prov, esito, alias in [("gemini", 401, "gemini-flash"), ("deepseek", 402, "flash")]:
        c.finti_reset()
        c.finti_regola(provider=prov, esito=esito, volte=1)
        r = c.f("openai", alias, kt)
        rq = c.richieste(prov)
        _, st = stato_chiavi(c)
        c.verifica(r.stato == 200 and r.h.get("x-llm-provider") == prov and TESTO_ERRORE not in r.testo
                   and [x["esito"] for x in rq] == [esito, "ok"] and len({x["chiave"] for x in rq}) == 2
                   and st.get(prov, {}).get("in_pausa", 0) >= 1,
                   f"{esito} del provider trattato come problema della chiave: pausa e chiave successiva, non restituito (scostamento 1)",
                   f"{prov} {r.stato} {[(x['esito']) for x in rq]}")


# 11 ---------------------------------------------------------------------------------------------------------------
def ripiego(c):
    _, k = c.chiamante("tutto")
    for esito, titolo in [("muto", "primo provider muto"), (500, "primo provider 500")]:
        c.finti_reset()
        c.finti_regola(provider="deepseek", esito=esito, volte=1)
        r = c.f("openai", "flash", k)
        rq = c.richieste()
        c.verifica(r.stato == 200 and r.h.get("x-llm-provider") == "gemini" and r.h.get("x-llm-model") == "gemini-3.5-flash-lite"
                   and r.h.get("x-llm-ripiego") == "1" and [x["provider"] for x in rq] == ["deepseek", "gemini"] and TESTO_ERRORE not in r.testo,
                   f"{titolo}: risponde il secondo, x-llm-ripiego 1", f"{r.stato} {r.h} {[x['provider'] for x in rq]}")
    c.finti_reset()
    c.finti_regola(provider="deepseek", esito=400, volte=1)
    r = c.f("openai", "flash", k)
    c.verifica(r.stato == 400 and TESTO_ERRORE in r.testo and c.richieste("gemini") == [],
               "400 del provider: torna intatto al chiamante, nessun ripiego", f"{r.stato} {len(c.richieste('gemini'))}")
    c.finti_reset()
    c.finti_regola(provider="deepseek", esito=500, volte=1)
    r = c.f("anthropic", "flash", k)
    c.verifica(upstream("anthropic", r), "formato anthropic (un solo provider in catena) e 500: 502 gateway_upstream nella forma anthropic", f"{r.stato} {r.testo[:80]}")
    c.finti_reset()
    c.finti_regola(provider="gemini", esito=500, volte=1)
    r = c.f("gemini", "gemini-flash", k)
    c.verifica(upstream("gemini", r), "formato gemini e 500 dell'unico provider: 502 gateway_upstream (UNAVAILABLE)", f"{r.stato} {r.testo[:80]}")


# 12 ---------------------------------------------------------------------------------------------------------------
def budget(c):
    c.finti_reset()
    nome, k = c.chiamante("budget-g", ["locale", "deepseek", "gemini"], budget_giorno="0.000001")
    r1 = c.f("openai", "flash", k)
    time.sleep(0.5)
    r2 = c.f("openai", "flash", k)
    ra = r2.h.get("retry-after", "")
    c.verifica(r1.stato == 200 and forma_errore("openai", r2, "gateway_budget", 429) and re.fullmatch(r"\d+(\.\d+)?", ra) and float(ra) > 0
               and len(c.richieste("deepseek")) == 1,
               "budget del giorno finito: 429 gateway_budget con retry-after, la seconda richiesta non arriva al finto", f"{r1.stato}/{r2.stato} {ra}")
    rr = {fm: c.f(fm, al, k) for fm, al in [("anthropic", "flash"), ("gemini", "gemini-flash"), ("systemone", "decider")]}
    c.verifica(all(forma_errore(fm, x, "gateway_budget", 429) for fm, x in rr.items()) and len(c.richieste()) == 1,
               "lo stesso rifiuto nelle forme anthropic, gemini e systemone, ancora nessuna richiesta ai finti", str({fm: x.stato for fm, x in rr.items()}))
    c.finti_reset()
    _, k2 = c.chiamante("budget-rpm", ["locale"], rpm=3)
    s = [c.f("openai", "locale", k2) for _ in range(4)]
    ra = s[3].h.get("retry-after", "")
    c.verifica([x.stato for x in s[:3]] == [200] * 3 and forma_errore("openai", s[3], "gateway_budget", 429)
               and re.fullmatch(r"\d+(\.\d+)?", ra) and 0 < float(ra) <= 60 and len(c.richieste("locale")) == 3,
               "rpm 3: la quarta richiesta del minuto è 429 gateway_budget con retry-after e non arriva al finto", f"{[x.stato for x in s]} {ra}")


# 13 ---------------------------------------------------------------------------------------------------------------
def consumi(c):
    c.finti_reset()
    nome, k = c.chiamante("consumi", ["locale", "deepseek", "gemini"])   # un chiamante solo suo: le righe sono contate una per una
    seq = [("openai", "flash", False), ("openai", "flash", True), ("anthropic", "flash", False),
           ("gemini", "gemini-flash", False), ("systemone", "decider", False), ("systemone", "jev-latest", False)]
    for fm, al, st in seq:
        c.f(fm, al, k, stream=st)
    righe = registro(c, nome, len(seq))
    c.verifica(len(righe) == len(seq) and all(set(x) == CAMPI_REGISTRO for x in righe),
               "una riga di registro per richiesta (anche rifiutata) con i 16 campi del contratto",
               f"{len(righe)} righe, campi {sorted(set(righe[0]) ^ CAMPI_REGISTRO) if righe else ''}")
    problemi = []
    for (fm, al, st), x in zip(seq[:-1], righe):
        prov, mod = {"flash": ("deepseek", "deepseek-flash"), "gemini-flash": ("gemini", "gemini-3.5-flash-lite"), "decider": ("systemone", "decider-2b")}[al]
        tin, tca, tou = finti.ATTESO[fm]
        p = PREZZI[(prov, mod)]
        costo = (tin * p[0] + tca * p[1] + tou * p[2]) / 1e6
        if not (x["formato"] == fm and x["alias"] == al and x["provider"] == prov and x["modello"] == mod and x["stato"] == 200
                and (x["token_in"], x["token_cache"], x["token_out"]) == (tin, tca, tou) and abs(x["costo_usd"] - costo) < 1e-9
                and x["stream"] is st and x["ripiego"] == 0 and x["errore"] is None and isinstance(x["ms"], (int, float))
                and isinstance(x["ts"], str) and x["chiamante"] == nome):
            problemi.append(f"{fm}/{al}: {x}")
    c.verifica(not problemi, "token_in/cache/out e costo_usd = usage × prezzi, formato, alias, provider, modello, stream, ripiego", str(problemi)[:300])
    rif = righe[-1] if righe else {}
    c.verifica(rif.get("stato") == 403 and rif.get("errore") == "gateway_permission" and rif.get("provider") is None
               and rif.get("costo_usd") == 0, "la richiesta rifiutata ha stato 403, errore gateway_permission (tipo), provider null, costo 0", str(rif))
    p = c.ctl("consumi", "--chiamante", nome, "--json")
    try:
        t = trova(json.loads(p.stdout), nome) or {}
    except ValueError:
        t = {}
    somma = lambda campo: sum(x[campo] for x in righe)
    c.verifica(t.get("richieste") == len(righe) and t.get("token_in") == somma("token_in") and t.get("token_cache") == somma("token_cache")
               and t.get("token_out") == somma("token_out") and abs(t.get("costo_usd", -1) - somma("costo_usd")) < 1e-9,
               "llm-ctl consumi --json è coerente con le righe del registro (richieste, token, costo)", f"{p.returncode} {p.stdout[:200]}")


# 14 ---------------------------------------------------------------------------------------------------------------
def segreti(c):
    c.finti_reset()
    _, k = c.chiamante("senza-jev")
    for fm, al in [("openai", "flash"), ("anthropic", "flash"), ("gemini", "gemini-flash"), ("systemone", "decider")]:
        c.f(fm, al, k)
    c.f("openai", "flash", k, stream=True)
    c.finti_regola(provider="locale", esito=500, volte=1)
    r = c.f("openai", "locale", k)
    c.verifica(upstream("openai", r), "errore 500 del provider: il chiamante riceve un errore del gateway, senza il testo del provider", f"{r.stato} {r.testo[:80]}")
    c.finti_regola(provider="deepseek", esito=400, volte=1)
    c.f("openai", "flash", k)
    time.sleep(0.5)
    vietati = list(c.chiavi.values()) + [c.msg, TESTO_ERRORE]
    regex = [RE_CHIAVE_FINTA, RE_SEGRETI, re.compile(r"llmg-[A-Za-z0-9_-]{8,}")]

    def trova_segreto(testo):
        return [v[:6] + "…" for v in vietati if v in testo] + [x.pattern[:12] for x in regex if x.search(testo)]
    nome_stato = "registro e stato (tutti i file sotto --home)"
    gruppi = {nome_stato: ""}
    for d, _, fs in os.walk(c.home):
        for f in fs:
            try:
                gruppi[nome_stato] += open(os.path.join(d, f), errors="replace").read()
            except OSError:
                pass
    if c.log_gateway:
        gruppi["uscita del gateway (stdout/stderr)"] = open(c.log_gateway, errors="replace").read()
    gruppi["uscite di llm-ctl (chiavi stato, consumi, elenca, misura)"] = "".join(
        (lambda p: p.stdout + p.stderr)(c.ctl(*a)) for a in (["chiavi", "stato"], ["consumi", "--json"], ["chiamante", "elenca", "--json"], ["misura"]))
    for nome, testo in gruppi.items():
        t = trova_segreto(testo)
        c.verifica(len(testo) > 0 and not t, f"{nome}: nessuna chiave (finta, del chiamante, sk-…/AIza…) né testo di messaggi o dei provider",
                   str(t) if t else "vuoto: niente da controllare")


# 15 ---------------------------------------------------------------------------------------------------------------
def carica_tetti(percorso):
    t = {}
    for r in open(percorso):
        m = re.match(r"^(TETTO_[A-Z0-9_]+)=([0-9.]+)$", r.strip())
        if m:
            t[m.group(1)] = float(m.group(2))
    return t


def carico(c):
    c.finti_reset()
    try:
        tetti = carica_tetti(c.tetti)
    except OSError:
        c.verifica(False, "tetti letti", f"{c.tetti} non c'è")
        return
    _, k = c.chiamante("carico", ["locale"])
    corpo = c.corpo("openai", "locale")
    h = {"authorization": f"Bearer {k}"}

    def una(base, perc, intest):
        t0 = time.time()
        r = richiesta(base, "POST", perc, dict(corpo, model="decider-2b") if base == c.finti else corpo, intest)
        return r.stato, (time.time() - t0) * 1000

    def giro(base, perc, intest, n=200, par=20):
        with ThreadPoolExecutor(par) as ex:
            return list(ex.map(lambda _: una(base, perc, intest), range(n)))
    for _ in range(5):
        una(c.base, "/v1/chat/completions", h)
    riposo, _ = c.rss_mb()
    dirette = giro(c.finti, "/p/locale/v1/chat/completions", {})
    gw = giro(c.base, "/v1/chat/completions", h)
    _, picco = c.rss_mb()
    p50 = lambda xs: statistics.median(ms for _, ms in xs)
    aggiunta = p50(gw) - p50(dirette)
    sbagliate = sum(1 for s, _ in gw if s != 200)
    c.verifica(sbagliate == 0, f"200 richieste, 20 insieme: tutte 200 (sbagliate {sbagliate})")
    c.verifica(riposo <= tetti["TETTO_RSS_RIPOSO_MB"], f"rss a riposo {riposo:.1f} MB (tetto {tetti['TETTO_RSS_RIPOSO_MB']:.0f})")
    c.verifica(picco <= tetti["TETTO_RSS_PICCO_MB"], f"rss di picco {picco:.1f} MB dopo 200 richieste, 20 insieme (tetto {tetti['TETTO_RSS_PICCO_MB']:.0f})")
    c.verifica(aggiunta <= tetti["TETTO_LATENZA_P50_MS"],
               f"latenza p50 aggiunta {aggiunta:.1f} ms (gateway {p50(gw):.1f}, finto diretto {p50(dirette):.1f}; tetto {tetti['TETTO_LATENZA_P50_MS']:.0f})")


PASSI = [("auth", auth), ("modelli", modelli), ("openai", openai), ("stream", stream), ("passante", passante),
         ("anthropic", anthropic), ("gemini", gemini), ("systemone", systemone), ("permessi", permessi),
         ("rotazione", rotazione), ("ripiego", ripiego), ("budget", budget), ("consumi", consumi),
         ("segreti", segreti), ("carico", carico)]
