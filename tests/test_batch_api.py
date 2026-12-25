"""Endpoint batch (dl-21): coda su file temporaneo, motore finto, solo stati sintetici."""
import json

import pytest

import app as so
import batch_api
import coda
import livelli

DOMANDE = {"q": {"type": "noul", "instructions": "Is it ok?"}}
SK = "sk-" + "x" * 40  # segreto di prova costruito a runtime: i file tracciati sono pubblici


def richiesta(cid="a", state="stato sintetico", domande=None):
    return {"custom_id": cid, "state": state, "questions": domande or DOMANDE}


def lotto(*cid, **extra):
    return {"requests": [richiesta(c) for c in cid], **extra}


@pytest.fixture
def api(client, tmp_path, monkeypatch):
    monkeypatch.setenv("CODA_DB", str(tmp_path / "coda.sqlite"))
    monkeypatch.setenv("COLAB_STATO_JSON", str(tmp_path / "colab-stato.json"))
    monkeypatch.setattr(batch_api, "_coda", None)
    monkeypatch.setattr(so, "_politica", livelli.Politica({"batch": {"scadenza_s": 7200}, "colab": {"finestra_utc": "04:00"}}))
    yield client
    if batch_api._coda:
        batch_api._coda.chiudi()


def invia(api, body, **kw):
    return api.post("/v1/systemone/batch", json=body, **kw)


def test_invio_valido_e_idempotente(api):
    r = invia(api, lotto("a", "b", key="k1", caller="t"))
    assert r.status_code == 202
    b = r.json()
    assert b["id"].startswith("sb_") and b["processing_status"] == "in_progress"
    assert b["request_counts"]["queued"] == 2
    assert b["next_window_at"].endswith("T04:00:00Z")
    r2 = invia(api, lotto("a", "b", key="k1", caller="t"))
    assert r2.status_code == 200 and r2.json()["id"] == b["id"]


@pytest.mark.parametrize("altro", [{"caller": "u"}, {}], ids=["altro", "anonimo"])
def test_stessa_key_di_un_altro_chiamante_e_un_altro_lotto(api, altro):
    mio = invia(api, lotto("a", key="k1", caller="t")).json()
    r = invia(api, lotto("b", key="k1", **altro))
    assert r.status_code == 202 and r.json()["id"] != mio["id"]


def test_scadenza_predefinita_dalla_politica(api):
    b = invia(api, lotto("a")).json()
    from datetime import datetime
    t = lambda s: datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ")
    assert 7190 <= (t(b["expires_at"]) - t(b["created_at"])).total_seconds() <= 7210


def test_next_window_assente(api, monkeypatch):
    monkeypatch.setattr(so, "_politica", livelli.Politica({}))
    assert invia(api, lotto("a")).json()["next_window_at"] is None


def test_400_domanda_invalida_con_indice(api):
    body = {"requests": [richiesta("a"), richiesta("b", domande={"q": {"type": "boh"}})]}
    r = invia(api, body)
    assert r.status_code == 400 and "requests[1]" in r.json()["error"]


@pytest.mark.parametrize("cid", ["", "a b", "x" * 65, 5, None])
def test_400_custom_id_invalido(api, cid):
    r = invia(api, {"requests": [{**richiesta(), "custom_id": cid}]})
    assert r.status_code == 400 and "custom_id" in r.json()["error"]


def test_400_custom_id_doppio(api):
    r = invia(api, lotto("a", "a"))
    assert r.status_code == 400 and "requests[1]" in r.json()["error"]


def test_400_troppi_elementi_e_vuoto(api, monkeypatch):
    monkeypatch.setattr(batch_api, "MAX_RICHIESTE", 2)
    assert invia(api, lotto("a", "b", "c")).status_code == 400
    assert invia(api, {"requests": []}).status_code == 400


def test_400_stato_troppo_grande(api):
    r = invia(api, {"requests": [richiesta(state="a" * (3 * batch_api.MAX_TOKEN_STATO + 3))]})
    assert r.status_code == 400 and "requests[0]" in r.json()["error"]


@pytest.mark.parametrize("extra", [{"expires_in_s": 10}, {"expires_in_s": 10**7}, {"fallback": "boh"}, {"local_only": "si"}])
def test_400_opzioni(api, extra):
    assert invia(api, lotto("a", **extra)).status_code == 400


def test_429_oltre_il_tetto(api, monkeypatch):
    monkeypatch.setattr(coda, "TETTO_CODA", 2)
    assert invia(api, lotto("a", "b")).status_code == 202
    assert invia(api, lotto("c")).status_code == 429


def test_stato_risultati_e_404(api):
    bid = invia(api, lotto("a")).json()["id"]
    assert api.get(f"/v1/systemone/batch/{bid}").json()["id"] == bid
    r = api.get(f"/v1/systemone/batch/{bid}/results")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-ndjson") and r.text == ""
    for m, u in (("get", ""), ("get", "/results"), ("post", "/cancel")):
        assert getattr(api, m)(f"/v1/systemone/batch/sb_nope{u}").status_code == 404


def test_cancel(api):
    bid = invia(api, lotto("a", "b")).json()["id"]
    b = api.post(f"/v1/systemone/batch/{bid}/cancel").json()
    assert b["processing_status"] == "ended" and b["request_counts"]["canceled"] == 2
    assert len(api.get(f"/v1/systemone/batch/{bid}/results").text.splitlines()) == 2


def test_auth(api, monkeypatch):
    monkeypatch.setattr(so, "API_KEY", "segreto-finto")
    for m, u in (("post", ""), ("get", ""), ("get", "/sb_x"), ("get", "/sb_x/results"), ("post", "/sb_x/cancel"),
                 ("post", "/_lease"), ("post", "/_results"), ("post", "/_window")):
        assert getattr(api, m)("/v1/systemone/batch" + u).status_code == 401, u
    ok = {"Authorization": "Bearer segreto-finto"}
    assert invia(api, lotto("a"), headers=ok).status_code == 202


def test_lease_risultati_esiti_visibili(api):
    bid = invia(api, lotto("a", "b")).json()["id"]
    r = api.post("/v1/systemone/batch/_lease", json={"max": 500, "ttl_s": 1800})
    assert r.status_code == 200
    lid, items = r.json()["lease_id"], r.json()["items"]
    assert len(items) == 2 and set(items[0]) == {"item_id", "state", "questions"}
    esito = {"model": "elephant-1", "answers": {"q": {"type": "noul", "noul": 0.5}}, "usage": {"backend": "colab"}}
    r = api.post("/v1/systemone/batch/_results", json={"lease_id": lid, "results": [
        {"item_id": items[0]["item_id"], "response": esito}, {"item_id": items[1]["item_id"], "error": "boom"}]})
    assert r.json() == {"accettati": 2, "ignorati": 0}
    righe = [json.loads(x) for x in api.get(f"/v1/systemone/batch/{bid}/results").text.splitlines()]
    assert {x["custom_id"]: x["result"]["type"] for x in righe} == {"a": "succeeded", "b": "errored"}
    assert api.get(f"/v1/systemone/batch/{bid}").json()["processing_status"] == "ended"
    # una seconda consegna si ignora
    assert api.post("/v1/systemone/batch/_results", json={"lease_id": lid, "results": [
        {"item_id": items[0]["item_id"], "response": esito}]}).json()["ignorati"] == 1


def test_results_e_lease_400(api):
    assert api.post("/v1/systemone/batch/_results", json={"lease_id": "x", "results": [{"item_id": 1}]}).status_code == 400
    assert api.post("/v1/systemone/batch/_lease", json={"max": 0}).status_code == 400
    assert api.post("/v1/systemone/batch/_window", json={"event": "boh"}).status_code == 400


@pytest.mark.parametrize("dove", ["state", "domanda"])
def test_guardia_al_lease(api, dove):
    pulita = richiesta("pulita")
    sporca = richiesta("sporca", state=f"chiave {SK}") if dove == "state" else richiesta(
        "sporca", domande={"q": {"type": "noul", "instructions": f"usa {SK}"}})
    bid = invia(api, {"requests": [pulita, sporca]}).json()["id"]
    r = api.post("/v1/systemone/batch/_lease", json={}).json()
    assert len(r["items"]) == 1 and SK not in json.dumps(r) and "fallback" not in r["items"][0]
    # l'elemento sporco è tornato in coda come local_only: un secondo lease non lo vede
    assert api.post("/v1/systemone/batch/_lease", json={}).json()["items"] == []
    assert api.get(f"/v1/systemone/batch/{bid}").json()["request_counts"]["queued"] == 2
    assert batch_api._la_coda().prendi_locale(60)[1][0]["state"] is not None


def test_riassunto_con_e_senza_colab(api, tmp_path):
    invia(api, lotto("a"))
    b = api.get("/v1/systemone/batch").json()
    assert b["coda"]["queued"] == 1
    assert b["colab"] == {"auth_ok": -1, "token_expires_min": -1, "cu_balance": -1, "sessions_open": -1,
                          "orphan_stopped_24h": -1, "checked_at": None}
    (tmp_path / "colab-stato.json").write_text(json.dumps(
        {"auth_ok": 1, "token_expires_min": 59, "cu_balance": 399, "sessions_open": 0, "checked_at": "2026-12-18T00:00:00Z"}))
    c = api.get("/v1/systemone/batch").json()["colab"]
    assert c["cu_balance"] == 399 and c["orphan_stopped_24h"] == -1 and c["checked_at"] == "2026-12-18T00:00:00Z"
    (tmp_path / "colab-stato.json").write_text("{rotto")
    assert api.get("/v1/systemone/batch").json()["colab"]["auth_ok"] == -1


def test_window_riflessa_nel_riassunto(api):
    assert api.get("/v1/systemone/batch").json()["finestra"]["running"] == 0
    api.post("/v1/systemone/batch/_window", json={"event": "start"})
    assert api.get("/v1/systemone/batch").json()["finestra"]["running"] == 1
    api.post("/v1/systemone/batch/_window", json={"event": "end", "code": 0, "items": 311, "cu": 0.31, "canary_ok": 1})
    f = api.get("/v1/systemone/batch").json()["finestra"]
    assert (f["running"], f["last_code"], f["last_items"], f["last_cu"], f["canary_ok"], f["hours_since_ok"]) == (0, 0, 311, 0.31, 1, 0)


def test_servi_del_ripiego_ha_la_forma_sincrona(api):
    import asyncio
    r = asyncio.run(batch_api._servi("stato sintetico", DOMANDE, "local"))
    assert r["model"] == "decider-2b"
    assert r["usage"]["backend"] == "native" and r["usage"]["service_tier"] == "batch"
    assert set(r["answers"]) == {"q"}


def test_contatore_delle_sincrone(api, monkeypatch):
    visti = []
    originale = so._serve_local

    async def spia(*a):
        visti.append(so._sincrone)
        return await originale(*a)

    monkeypatch.setattr(so, "_serve_local", spia)
    assert api.post("/v1/systemone", json={"state": "x", "questions": DOMANDE}).status_code == 200
    assert visti == [1] and so._sincrone == 0


def test_il_task_delle_scadenze_parte_con_l_app(api):
    import asyncio
    assert any(not t.done() and "_gira_scadenze" in repr(t.get_coro()) for t in api.portal.call(asyncio.all_tasks))
