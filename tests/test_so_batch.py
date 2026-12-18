"""Client `scripts/so_batch.py` contro un server finto (http.server in un thread): percorsi, intestazioni, errori."""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import so_batch  # noqa: E402

VISTI: list[dict] = []
STATI = iter(["in_progress", "ended"])


class Finto(BaseHTTPRequestHandler):
    def _rispondi(self, codice, corpo, tipo="application/json"):
        dati = corpo if isinstance(corpo, bytes) else json.dumps(corpo).encode()
        self.send_response(codice)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(dati)))
        self.end_headers()
        self.wfile.write(dati)

    def _corpo(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n)) if n else None

    def do_POST(self):
        VISTI.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": self._corpo()})
        if self.path.endswith("/cancel"):
            return self._rispondi(200, {"id": "sb_1", "processing_status": "canceling"})
        self._rispondi(202, {"id": "sb_1", "processing_status": "in_progress"})

    def do_GET(self):
        VISTI.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": None})
        if self.path.endswith("/results"):
            riga = json.dumps({"custom_id": "a", "result": {"type": "expired"}}) + "\n"
            return self._rispondi(200, riga.encode(), "application/x-ndjson")
        if self.path.endswith("/sb_x"):
            return self._rispondi(404, {"error": "lotto sconosciuto"})
        self._rispondi(200, {"id": "sb_1", "processing_status": next(STATI, "ended")})

    def log_message(self, *a):
        pass


@pytest.fixture()
def url(monkeypatch):
    VISTI.clear()
    server = HTTPServer(("127.0.0.1", 0), Finto)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("SYSTEM_ONE_API_KEY", "segreta")
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_invia_manda_opzioni_e_chiave(url):
    r = so_batch.invia([{"custom_id": "a", "state": "x", "questions": {}}], key="k", solo_locale=True,
                       caller="t", url=url)
    assert r["id"] == "sb_1"
    v = VISTI[0]
    assert v["path"] == "/v1/systemone/batch" and v["auth"] == "Bearer segreta"
    assert v["body"]["key"] == "k" and v["body"]["local_only"] is True and v["body"]["fallback"] == "local"
    assert "expires_in_s" not in v["body"]


def test_esiti_attende_la_fine(url, monkeypatch):
    monkeypatch.setattr(so_batch.time, "sleep", lambda s: None)
    righe = so_batch.esiti("sb_1", attendi=True, url=url)
    assert righe == [{"custom_id": "a", "result": {"type": "expired"}}]
    assert [v["path"] for v in VISTI].count("/v1/systemone/batch/sb_1") == 2


def test_annulla_e_errore_http(url, capsys):
    assert so_batch.annulla("sb_1", url=url)["processing_status"] == "canceling"
    assert so_batch.main(["--url", url, "stato", "sb_x"]) == 1
    err = capsys.readouterr().err
    assert "404" in err and "lotto sconosciuto" in err and "segreta" not in err
