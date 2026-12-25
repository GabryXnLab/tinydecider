"""Server HTTP finto che imita `POST /v1/systemone` di llama-server nella VM (prove di `svuota.py` e del finto `colab`)."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Elephant:
    """`state` con «ERRORE» → 500; con «VUOTA» → 200 senza `answers`; altrimenti risposte fisse:
    noul 0,9 (sì), choice la prima opzione, score la seconda classe. Con «LENTA» la prima richiesta di quello stato
    risponde dopo `lentezza` secondi, con «SEMPRE-LENTA» tutte (il timeout di un elemento visto in dl-34)."""

    stato_errore = 500

    def __init__(self):
        self.richieste = []
        self.attive = 0
        self.attive_max = 0
        self.lentezza = 1.0
        self._viste = set()
        self._blocco = threading.Lock()
        finto = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                corpo = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with finto._blocco:
                    finto.richieste.append(corpo)
                    finto.attive += 1
                    finto.attive_max = max(finto.attive_max, finto.attive)
                    stato = json.dumps(corpo["state"], sort_keys=True)  # lo stato può essere un oggetto
                    lenta = "SEMPRE-LENTA" in stato or ("LENTA" in stato and stato not in finto._viste)
                    finto._viste.add(stato)
                time.sleep(finto.lentezza if lenta else 0.05)
                with finto._blocco:
                    finto.attive -= 1
                if lenta:
                    return  # il client è già andato in timeout: niente risposta su un socket chiuso
                if "ERRORE" in corpo["state"]:
                    self.send_response(finto.stato_errore)
                    self.end_headers()
                    self.wfile.write(b"boom")
                    return
                risposta = {"model": "elephant-1", "usage": {"input_tokens": 10, "output_tokens": 0}}
                if "VUOTA" not in corpo["state"]:
                    risposta["answers"] = finto.risposte(corpo)
                dati = json.dumps(risposta).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(dati)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = False  # `chiudi` aspetta le richieste lente ancora in corso
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1/systemone"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def risposte(self, corpo):
        return {q: self.risposta(d) for q, d in corpo["questions"].items()}

    @staticmethod
    def risposta(d):
        if d["type"] == "noul":
            return {"type": "noul", "noul": 0.9}
        if d["type"] == "choice":
            return {"type": "choice", "choice": next(iter(d["criteria"])), "probabilities": {}}
        return {"type": "score", "score": 1.0, "probabilities": {"0": 0.1, "1": 0.8, "2": 0.1}}

    def chiudi(self):
        self.server.shutdown()
        self.server.server_close()


SCHEMA = {"refund": {"type": "noul", "instructions": "?"},
          "team": {"type": "choice", "instructions": "?", "criteria": {"billing": "x", "shipping": None}},
          "urgency": {"type": "score", "instructions": "?", "criteria": ["a", "b", "c"]}}
