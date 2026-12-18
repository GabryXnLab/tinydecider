"""Server HTTP finto che imita `POST /v1/systemone` di llama-server nella VM (prove di `svuota.py` e del finto `colab`)."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Elephant:
    """`state` con «ERRORE» → 500; con «VUOTA» → 200 senza `answers`; altrimenti risposte fisse:
    noul 0,9 (sì), choice la prima opzione, score la seconda classe."""

    def __init__(self):
        self.richieste = []
        self.attive = 0
        self.attive_max = 0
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
                time.sleep(0.05)
                with finto._blocco:
                    finto.attive -= 1
                if "ERRORE" in corpo["state"]:
                    self.send_response(500)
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
