"""Difetti di System One trovati per prova avversaria: motore finto, coda su file temporaneo, solo stati sintetici."""
import json
import sqlite3

import httpx
import pytest

import app as so
import batch_api
import coda
import guardia
import livelli

DOMANDE = {"q": {"type": "noul", "instructions": "Is it ok?"}}
SK = "sk-" + "x" * 40   # segreto di prova costruito a runtime: i file tracciati sono pubblici


@pytest.fixture
def api(client, tmp_path, monkeypatch):
    monkeypatch.setenv("CODA_DB", str(tmp_path / "coda.sqlite"))   # ermetico: percorso temporaneo della prova
    monkeypatch.setattr(batch_api, "_coda", None)
    monkeypatch.setattr(so, "_politica", livelli.Politica({}))
    yield client
    if batch_api._coda:
        batch_api._coda.chiudi()


def grezzo(api, percorso, corpo: str):
    return api.post(percorso, content=corpo.encode(), headers={"content-type": "application/json"})


# Corpi che `json.loads` accetta ma che non si possono inoltrare né salvare (o nemmeno leggere).
OSTILI = [
    '{"state": NaN, "questions": {"q": {"type": "noul"}}}',
    '{"state": {"x": Infinity}, "questions": {"q": {"type": "noul"}}}',
    '{"state": "\\ud800", "questions": {"q": {"type": "noul"}}}',
    '{"state": "s", "questions": {"q": {"type": "choice", "criteria": {"\\ud800": null, "b": null}}}}',
    '{"state": ' + "[" * 100_000 + "]" * 100_000 + ', "questions": {"q": {"type": "noul"}}}',
]


@pytest.mark.parametrize("corpo", OSTILI + ['{"state": "s", "model": ["x"], "questions": {"q": {"type": "noul"}}}'],
                         ids=["nan", "infinito", "surrogato", "etichetta", "annidato", "modello-lista"])
def test_sincrona_input_ostile_e_400(api, corpo):
    assert grezzo(api, "/v1/systemone", corpo).status_code == 400


@pytest.mark.parametrize("corpo", OSTILI, ids=["nan", "infinito", "surrogato", "etichetta", "annidato"])
def test_lotto_con_un_elemento_ostile_e_400_e_il_lease_resta_servibile(api, corpo):
    elemento = '{"custom_id": "a", ' + corpo[1:]
    assert grezzo(api, "/v1/systemone/batch", '{"requests": [' + elemento + "]}").status_code == 400
    assert api.post("/v1/systemone/batch/_lease", json={}).json()["items"] == []


def test_lease_salta_i_segreti_e_non_dichiara_vuota_una_coda_che_non_lo_e(api):
    richieste = [{"custom_id": "a", "state": SK, "questions": DOMANDE},
                 {"custom_id": "b", "state": "pulito", "questions": DOMANDE}]
    assert api.post("/v1/systemone/batch", json={"requests": richieste}).status_code == 202
    r = api.post("/v1/systemone/batch/_lease", json={"max": 1}).json()
    assert [e["state"] for e in r["items"]] == ["pulito"]


def test_cu_non_finito_rifiutato_e_riassunto_leggibile(api):
    assert grezzo(api, "/v1/systemone/batch/_window", '{"event": "end", "cu": Infinity}').status_code == 400
    assert api.get("/v1/systemone/batch").status_code == 200


class CommitRotto:
    """Connessione vera il cui primo COMMIT fallisce (disco pieno): la transazione resta aperta."""

    def __init__(self, db):
        self.db, self.guasto = db, True

    def __getattr__(self, nome):
        return getattr(self.db, nome)

    def execute(self, sql, *args):
        if sql == "COMMIT" and self.guasto:
            self.guasto = False
            raise sqlite3.OperationalError("database or disk is full")
        return self.db.execute(sql, *args)


def test_commit_fallito_non_blocca_la_coda(tmp_path):
    q = coda.Coda(str(tmp_path / "coda.sqlite"))
    q._db = CommitRotto(q._db)
    richieste = [{"custom_id": "a", "state": "s", "questions": DOMANDE}]
    with pytest.raises(sqlite3.OperationalError, match="full"):
        q.crea_lotto(richieste, expires_in_s=3600)
    _, creato = q.crea_lotto(richieste, expires_in_s=3600)
    assert creato
    assert q.riassunto()["coda"]["queued"] == 1
    q.chiudi()


@pytest.mark.parametrize("stato_http, corpo", [
    (200, '{"probabilities": [[0.7'),                  # risposta spezzata
    (200, "{}"),
    (200, '{"probabilities": []}'),                    # meno distribuzioni che domande
    (200, '{"probabilities": [[0.5]]}'),               # meno probabilità che opzioni
    (400, "<html>proxy</html>"),
])
def test_motore_nativo_che_risponde_male_ripiega_su_llama_swap(client, monkeypatch, stato_http, corpo):
    def finto(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/score":
            return httpx.Response(stato_http, text=corpo)
        return httpx.Response(200, json={"choices": [{"logprobs": {"content": [{"top_logprobs": [
            {"token": "A", "logprob": -0.1}]}]}}]})

    monkeypatch.setattr(so, "_client", httpx.AsyncClient(transport=httpx.MockTransport(finto)))
    r = client.post("/v1/systemone", json={"state": "s", "questions": DOMANDE})
    if stato_http == 400:
        assert r.status_code == 400
    else:
        assert r.status_code == 200
        assert r.json()["usage"]["backend"] == "llama-swap" and "q" in r.json()["answers"]


def test_llama_swap_che_risponde_non_json_e_502(client, monkeypatch):
    monkeypatch.setattr(so, "_client", httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, text="<html>"))))
    assert client.post("/v1/systemone", json={"state": "s", "questions": DOMANDE}).status_code == 502


@pytest.mark.parametrize("testo, nome", [
    ("redis://:" + "abcdef12345" + "@cache.example.test:6379/0", "url"),
    ("aws_secret_access_key = " + "wJalrXUtnFEMI" + "K7MDENGbPxRfiCY", "coppia"),
    ({"SECRET_KEY": "django-" + "abcdef12345"}, "coppia"),
])
def test_guardia_forme_comuni_di_segreto(testo, nome):
    assert guardia.controlla(testo) == nome


@pytest.mark.parametrize("testo", ["redis://:***@cache.example.test:6379/0", "http://host:8080/percorso@v2",
                                   "secret_key: ********"])
def test_guardia_non_scambia_maschere_e_porte_per_segreti(testo):
    assert guardia.controlla(testo) is None


def test_nessuna_lettera_nei_logprob_lascia_traccia_nel_log(client, monkeypatch, caplog):
    """La risposta uniforme è scelta di formato, ma non deve restare muta: il modello non ha deciso niente."""
    def handler(req: httpx.Request):
        if req.url.path == "/score":
            raise httpx.ConnectError("finto", request=req)
        return httpx.Response(200, json={"choices": [{"logprobs": {"content": [
            {"top_logprobs": [{"token": "Thinking", "logprob": -0.1}]}]}}]})

    monkeypatch.setattr(so, "_client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    r = client.post("/v1/systemone", json={"state": "STATO-SINTETICO", "questions": DOMANDE})
    assert r.status_code == 200 and r.json()["answers"]["q"]["noul"] == 0.5
    assert "nessuna lettera" in caplog.text and "STATO-SINTETICO" not in caplog.text


@pytest.mark.parametrize("percorso", ["/v1/systemone", "/v1/systemone/batch", "/v1/systemone/batch/_results"])
@pytest.mark.parametrize("a_pezzi", [False, True], ids=["intero", "a-pezzi"])
def test_corpo_oltre_il_tetto_e_413(api, monkeypatch, percorso, a_pezzi):
    monkeypatch.setattr(so, "CORPO_MAX", 100)
    corpo = b'{"state": "' + b"x" * 200 + b'"}'
    contenuto = iter([corpo[:60], corpo[60:]]) if a_pezzi else corpo
    assert api.post(percorso, content=contenuto).status_code == 413


@pytest.mark.parametrize("corpo", ["<html>errore</html>", '{"data": NaN}'], ids=["html", "nan"])
def test_modelli_con_risposta_non_json_e_502(api, monkeypatch, corpo):
    finto = httpx.MockTransport(lambda _r: httpx.Response(200, text=corpo))
    monkeypatch.setattr(so, "_client", httpx.AsyncClient(transport=finto))
    assert api.get("/v1/models").status_code == 502
