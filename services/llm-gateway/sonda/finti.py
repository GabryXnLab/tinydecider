#!/usr/bin/env python3
"""Provider finti per la sonda del gateway LLM (pronoia P6, p6-03). Solo libreria standard, un processo.

Un solo server imita i quattro formati (openai, anthropic, gemini, systemone) in JSON e SSE. Il provider finto si sceglie
con un prefisso di percorso `/p/<provider>/...` (es. /p/deepseek/chat/completions); senza prefisso il provider è «-».
Ogni risposta riporta il corpo ricevuto in `_finto_ricevuto` (in SSE: nel primo evento), così la sonda vede se è arrivato
intatto, e un campo sconosciuto `_finto_extra`. Controllo: POST /_finto/regola, GET /_finto/richieste, POST /_finto/reset.
"""
import argparse
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

TESTO_ERRORE = "TESTO-DEL-PROVIDER-FINTO"   # compare solo nei corpi d'errore del finto: non deve mai finire in registro o log
TESTO_RISPOSTA = ["ok", " dal", " finto"]

# Usage fissi (stesso valore in ogni risposta: la sonda li confronta al ritorno).
USAGE_DEEPSEEK = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120, "prompt_cache_hit_tokens": 40,
                  "prompt_cache_miss_tokens": 60, "completion_tokens_details": {"reasoning_tokens": 5}}
USAGE_OPENAI = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120,
                "prompt_tokens_details": {"cached_tokens": 40}}
USAGE_ANTHROPIC = {"input_tokens": 60, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 40, "output_tokens": 20}
USAGE_GEMINI = {"promptTokenCount": 100, "cachedContentTokenCount": 40, "candidatesTokenCount": 20,
                "thoughtsTokenCount": 5, "totalTokenCount": 125}
USAGE_SYSTEMONE = {"input_tokens": 60, "output_tokens": 0, "cached_tokens": 40, "backend": "finto", "latency_ms": 1.0}
# (token_in, token_cache, token_out) che il gateway deve scrivere nel registro per ogni formato (PROGETTO §Contratto)
ATTESO = {"openai": (60, 40, 20), "anthropic": (60, 40, 20), "gemini": (60, 40, 25), "systemone": (60, 40, 0)}

STATO = {"lock": threading.Lock(), "regole": [], "richieste": [], "gen": 0, "n": 0, "pausa_sse": 0.15}


def stile_deepseek(provider, modello):
    return provider == "deepseek" or str(modello).startswith("deepseek")


def corpo_errore(formato, stato):
    if formato == "anthropic":
        return {"type": "error", "error": {"type": "finto_errore", "message": TESTO_ERRORE}}
    if formato == "gemini":
        return {"error": {"code": stato, "message": TESTO_ERRORE, "status": "FINTO"}}
    if formato == "systemone":
        return {"error": TESTO_ERRORE}
    return {"error": {"message": TESTO_ERRORE, "type": "finto_errore", "code": stato}}


def risposta_json(formato, provider, modello, ricevuto, stream_opts):
    extra = {"_finto_ricevuto": ricevuto, "_finto_extra": {"campo": [1, {"a": None}]}}
    if formato == "openai":
        usage = USAGE_DEEPSEEK if stile_deepseek(provider, modello) else USAGE_OPENAI
        return {"id": "finto-1", "object": "chat.completion", "created": 1, "model": modello, "usage": usage,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "".join(TESTO_RISPOSTA)},
                             "finish_reason": "stop"}], **extra}
    if formato == "anthropic":
        return {"id": "msg_finto", "type": "message", "role": "assistant", "model": modello, "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "".join(TESTO_RISPOSTA)}], "usage": USAGE_ANTHROPIC, **extra}
    if formato == "gemini":
        return {"candidates": [{"content": {"role": "model", "parts": [{"text": "".join(TESTO_RISPOSTA)}]},
                                "finishReason": "STOP", "index": 0}], "usageMetadata": USAGE_GEMINI,
                "modelVersion": modello, **extra}
    return {"model": modello, "answers": {"q": {"type": "noul", "noul": 0.5}}, "usage": USAGE_SYSTEMONE, **extra}


def eventi_sse(formato, provider, modello, ricevuto, include_usage):
    """Elenco di (nome_evento|None, oggetto|'[DONE]'); `_finto_ricevuto` solo nel primo."""
    extra = {"_finto_ricevuto": ricevuto}
    if formato == "openai":
        def pezzo(delta, fine=None, **kw):
            return {"id": "finto-1", "object": "chat.completion.chunk", "created": 1, "model": modello,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": fine}], **kw}
        ds = stile_deepseek(provider, modello)
        usage = USAGE_DEEPSEEK if ds else USAGE_OPENAI
        ev = [pezzo({"role": "assistant", "content": ""}, **extra)] + [pezzo({"content": t}) for t in TESTO_RISPOSTA]
        ev.append(pezzo({}, "stop", **({"usage": usage} if ds and include_usage else {})))
        if include_usage and not ds:   # stile OpenAI/Gemini compatibile: pezzo a parte con choices vuoto
            ev.append({"id": "finto-1", "object": "chat.completion.chunk", "created": 1, "model": modello,
                       "choices": [], "usage": usage})
        return [(None, e) for e in ev] + [(None, "[DONE]")]
    if formato == "anthropic":
        ev = [("message_start", {"type": "message_start", "message": {
            "id": "msg_finto", "type": "message", "role": "assistant", "model": modello, "content": [],
            "usage": {**USAGE_ANTHROPIC, "output_tokens": 1}}, **extra}),
            ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})]
        ev += [("content_block_delta", {"type": "content_block_delta", "index": 0,
                                        "delta": {"type": "text_delta", "text": t}}) for t in TESTO_RISPOSTA]
        ev += [("content_block_stop", {"type": "content_block_stop", "index": 0}),
               ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                                  "usage": {"output_tokens": USAGE_ANTHROPIC["output_tokens"]}}),
               ("message_stop", {"type": "message_stop"})]
        return ev
    # gemini
    ev = []
    for i, t in enumerate(TESTO_RISPOSTA):
        e = {"candidates": [{"content": {"role": "model", "parts": [{"text": t}]}, "index": 0}], "modelVersion": modello}
        if i == 0:
            e.update(extra)
        if i == len(TESTO_RISPOSTA) - 1:
            e["candidates"][0]["finishReason"] = "STOP"
            e["usageMetadata"] = USAGE_GEMINI
        ev.append((None, e))
    return ev


def trova_regola(provider, chiave):
    with STATO["lock"]:
        for r in STATO["regole"]:
            if r.get("provider") not in (None, provider) or r.get("chiave") not in (None, chiave):
                continue
            if r["volte"] is not None:
                if r["volte"] <= 0:
                    continue
                r["volte"] -= 1
            return dict(r)
    return None


class Gestore(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True   # intestazioni e corpo sono due send(): senza, Nagle + ACK ritardato aggiungono ~40 ms a ogni risposta

    def log_message(self, *a):
        pass

    def invia(self, stato, oggetto, intest=None):
        dati = json.dumps(oggetto).encode()
        self.send_response(stato)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(dati)))
        for k, v in (intest or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(dati)

    def leggi(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def do_GET(self):
        u = urlsplit(self.path)
        if u.path == "/_finto/richieste":
            prov = parse_qs(u.query).get("provider", [None])[0]
            with STATO["lock"]:
                r = [x for x in STATO["richieste"] if prov is None or x["provider"] == prov]
            return self.invia(200, {"richieste": r})
        self.invia(404, {"error": "finto: GET sconosciuto"})

    def do_POST(self):
        u = urlsplit(self.path)
        grezzo = self.leggi()
        if u.path == "/_finto/reset":
            with STATO["lock"]:
                STATO["regole"].clear(); STATO["richieste"].clear(); STATO["gen"] += 1
            return self.invia(200, {"ok": True})
        if u.path == "/_finto/regola":
            try:
                r = json.loads(grezzo)
                assert r.get("chiave") or r.get("provider"), "serve chiave o provider"
                assert r["esito"] == "muto" or (isinstance(r["esito"], int) and 400 <= r["esito"] <= 599), "esito"
            except (ValueError, AssertionError, KeyError) as e:
                return self.invia(400, {"error": f"regola non valida: {e}"})
            with STATO["lock"]:
                STATO["regole"].append({"chiave": r.get("chiave"), "provider": r.get("provider"), "esito": r["esito"],
                                        "volte": r.get("volte"), "retry_after": r.get("retry_after"),
                                        "dorme_s": r.get("dorme_s", 10)})
            return self.invia(200, {"ok": True})
        self.provider_finto(u, grezzo)

    def provider_finto(self, u, grezzo):
        m = re.match(r"^/p/([a-z0-9-]+)(/.*)$", u.path)
        provider, resto = (m.group(1), m.group(2)) if m else ("-", u.path)
        mg = re.search(r"/v1beta/models/([^/:]+):(generateContent|streamGenerateContent)$", resto)
        if mg:
            formato = "gemini"
        elif resto.endswith("/chat/completions"):
            formato = "openai"
        elif resto.endswith("/v1/messages"):
            formato = "anthropic"
        elif resto.endswith("/v1/systemone"):
            formato = "systemone"
        else:
            return self.invia(404, {"error": "finto: percorso sconosciuto"})
        query = parse_qs(u.query)
        intest = {k.lower(): v for k, v in self.headers.items()}
        chiave = None
        if intest.get("authorization", "").lower().startswith("bearer "):
            chiave = intest["authorization"][7:]
        chiave = chiave or intest.get("x-api-key") or intest.get("x-goog-api-key") or (query.get("key") or [None])[0]
        try:
            corpo = json.loads(grezzo) if grezzo else None
        except ValueError:
            corpo = grezzo.decode("utf-8", "replace")
        modello = mg.group(1) if mg else (corpo.get("model") if isinstance(corpo, dict) else None) or "finto"
        regola = trova_regola(provider, chiave)
        with STATO["lock"]:
            STATO["n"] += 1
            gen = STATO["gen"]
            voce = {"n": STATO["n"], "t": time.time(), "metodo": "POST", "percorso": u.path, "query": u.query,
                    "provider": provider, "formato": formato, "chiave": chiave, "intestazioni": intest,
                    "corpo": corpo, "esito": "ok"}
            STATO["richieste"].append(voce)
        if regola and regola["esito"] == "muto":
            voce["esito"] = "muto"
            fine = time.time() + regola["dorme_s"]
            while time.time() < fine and STATO["gen"] == gen:
                time.sleep(0.05)
            self.close_connection = True   # non risponde mai
            return
        if regola:
            voce["esito"] = regola["esito"]
            h = {"x-request-id": f"finto-{voce['n']}"}
            if regola.get("retry_after") is not None:
                h["retry-after"] = str(regola["retry_after"])
            return self.invia(regola["esito"], corpo_errore(formato, regola["esito"]), h)
        stream = (isinstance(corpo, dict) and corpo.get("stream") is True) or \
                 (mg is not None and mg.group(2) == "streamGenerateContent")
        h = {"x-request-id": f"finto-{voce['n']}", "x-ratelimit-remaining-requests": "7", "set-cookie": "finto=1"}
        if not stream:
            if mg and mg.group(2) == "streamGenerateContent" and query.get("alt") != ["sse"]:
                return self.invia(200, [risposta_json("gemini", provider, modello, corpo, None)], h)
            return self.invia(200, risposta_json(formato, provider, modello, corpo, None), h)
        opts = corpo.get("stream_options") if isinstance(corpo, dict) else None
        include_usage = bool(isinstance(opts, dict) and opts.get("include_usage"))
        if mg and query.get("alt") != ["sse"]:
            return self.invia(200, [risposta_json("gemini", provider, modello, corpo, None)], h)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        for k, v in h.items():
            self.send_header(k, v)
        self.end_headers()
        self.close_connection = True
        try:
            for nome, e in eventi_sse(formato, provider, modello, corpo, include_usage):
                testo = e if isinstance(e, str) else json.dumps(e)
                self.wfile.write((f"event: {nome}\n" if nome else "").encode() + f"data: {testo}\n\n".encode())
                self.wfile.flush()
                time.sleep(STATO["pausa_sse"])
        except (BrokenPipeError, ConnectionResetError):
            pass


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--porta", type=int, default=0, help="0 = libera")
    ap.add_argument("--file-porta", help="file dove scrivere la porta scelta")
    ap.add_argument("--pausa-sse-ms", type=int, default=150, help="pausa fra gli eventi SSE")
    a = ap.parse_args()
    STATO["pausa_sse"] = a.pausa_sse_ms / 1000
    ThreadingHTTPServer.request_queue_size = 128   # il passo carico apre 20 connessioni insieme (il predefinito è 5)
    srv = ThreadingHTTPServer((a.host, a.porta), Gestore)
    srv.daemon_threads = True
    porta = srv.server_address[1]
    if a.file_porta:
        with open(a.file_porta, "w") as f:
            f.write(str(porta))
    print(f"PORTA {porta}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
