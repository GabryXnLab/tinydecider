"""Revisione F2 (dl-24) della coda batch: un test per reperto (R…) e le verifiche di perdita e doppia risposta.

Solo stati sintetici; il segreto di prova si costruisce a runtime (i file tracciati sono pubblici).
"""
import asyncio
import glob
import json
import random
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

import app as so
import batch_api
import coda as c
import livelli
import scadenze as sc

T0 = 1_800_000_000.0
ORA = 3600
Q = {"q": {"type": "noul", "instructions": "Il cliente chiede un rimborso?"}}
SK = "sk-" + "y" * 40


def richieste(n, prefisso="r"):
    return [{"custom_id": f"{prefisso}{i}", "state": {"ticket": f"sintetico {prefisso}{i}"}, "questions": Q}
            for i in range(n)]


def risposta():
    return {"model": "elephant-1", "answers": {"q": {"type": "noul", "noul": 0.9}},
            "usage": {"input_tokens": 1, "output_tokens": 0, "backend": "native", "service_tier": "normal"}}


@pytest.fixture
def percorso(tmp_path):
    return str(tmp_path / "coda.sqlite")


# ── R1: SQLite e guardia non tengono fermo il ciclo asincrono ────────────────────────────────────────────────

@pytest.fixture
def asgi(monkeypatch, motore, catalogo, tmp_path):
    monkeypatch.setattr(so, "CATALOG_JSON", catalogo)
    monkeypatch.setattr(so, "API_KEY", "")
    monkeypatch.setenv("CODA_DB", str(tmp_path / "coda.sqlite"))
    monkeypatch.setenv("COLAB_STATO_JSON", str(tmp_path / "colab.json"))
    monkeypatch.setattr(batch_api, "_coda", None)
    monkeypatch.setattr(so, "_politica", livelli.Politica({"batch": {"scadenza_s": 7200}}))
    yield
    if batch_api._coda:
        batch_api._coda.chiudi()


async def salto_massimo(lavoro):
    """Esegue `lavoro` mentre un ticker dorme 5 ms alla volta: il salto più lungo dice quanto il ciclo è stato fermo."""
    salti, fermo = [], asyncio.Event()

    async def ticker():
        t = time.perf_counter()
        while not fermo.is_set():
            await asyncio.sleep(0.005)
            n = time.perf_counter()
            salti.append(n - t)
            t = n

    tk = asyncio.create_task(ticker())
    await asyncio.sleep(0.02)
    esito = await lavoro
    fermo.set()
    await tk
    return esito, max(salti)


def lento(funzione, s=0.3):
    def avvolta(*a, **k):
        time.sleep(s)  # imita una query lunga o la guardia su molti stati (misure in REVISIONE-F2 R1)
        return funzione(*a, **k)
    return avvolta


def test_invio_e_lease_non_bloccano_il_ciclo(asgi, monkeypatch):
    monkeypatch.setattr(c.Coda, "crea_lotto", lento(c.Coda.crea_lotto))
    monkeypatch.setattr(batch_api.guardia, "controlla", lento(batch_api.guardia.controlla, 0.15))

    async def prova():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=so.app), base_url="http://t") as cl:
            r, salto_invio = await salto_massimo(cl.post("/v1/systemone/batch", json={"requests": richieste(1)}))
            assert r.status_code == 202
            r, salto_lease = await salto_massimo(cl.post("/v1/systemone/batch/_lease", json={}))
            assert len(r.json()["items"]) == 1
            return salto_invio, salto_lease

    salto_invio, salto_lease = asyncio.run(prova())
    assert salto_invio < 0.15 and salto_lease < 0.15, (salto_invio, salto_lease)


def test_giro_delle_scadenze_non_blocca_il_ciclo(percorso, monkeypatch):
    q = c.Coda(percorso)
    q.crea_lotto(richieste(1), expires_in_s=ORA, ora=T0)
    for nome in ("pulisci", "prossimi_al_ripiego", "riassunto"):
        monkeypatch.setattr(c.Coda, nome, lento(getattr(c.Coda, nome), 0.2))

    async def servi(state, questions, via):
        return risposta()

    s = sc.Scadenze(q, servi=servi, occupato=lambda: True, prossima_finestra=lambda ora: None,
                    carico=lambda: 0.0, orologio=lambda: T0 + ORA)
    conti, salto = asyncio.run(salto_massimo(s.giro()))
    q.chiudi()
    assert conti["ripiego"] == 1 and salto < 0.15, (conti, salto)


# ── R2: un segnato dalla guardia in un lotto annullato intanto non resta in coda ─────────────────────────────

def test_segnato_locale_in_lotto_annullato_diventa_canceled(percorso):
    q = c.Coda(percorso)
    bid = q.crea_lotto(richieste(2), expires_in_s=36 * ORA, ora=T0)[0]["id"]
    lid, items = q.prendi_lease(10, 600, ora=T0)
    q.annulla(bid, ora=T0 + 1)  # tra prendi_lease e segna_locale (possibile ora che il lease gira in un thread)
    q.segna_locale([items[0]["item_id"]], ora=T0 + 2)
    stati = dict(q._db.execute("SELECT id, status FROM item").fetchall())
    assert stati[items[0]["item_id"]] == "canceled" and stati[items[1]["item_id"]] == "leased"
    q.consegna_esiti(lid, [{"item_id": items[1]["item_id"], "response": risposta()}], ora=T0 + 3)
    assert q.stato_lotto(bid)["processing_status"] == "ended"
    q.chiudi()


# ── R3: lo stato cancellato non resta nel file ───────────────────────────────────────────────────────────────

def test_stato_cancellato_non_resta_nel_file(percorso):
    q = c.Coda(percorso)
    marca = "MARCA" + "Q" * 20
    for n in (100, 3000, 9000):  # in pagina e su pagine di overflow
        q.crea_lotto([{"custom_id": f"r{i}", "state": marca + "a" * n, "questions": Q} for i in range(10)],
                     expires_in_s=36 * ORA, ora=T0)
    lid, items = q.prendi_lease(100, 600, ora=T0)
    q.consegna_esiti(lid, [{"item_id": e["item_id"], "response": risposta()} for e in items], ora=T0)
    q._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    q.chiudi()
    trovati = sum(Path(f).read_bytes().count(marca.encode()) for f in glob.glob(percorso + "*"))
    assert trovati == 0


# ── R4: le finestre chiuse senza `start` si puliscono ────────────────────────────────────────────────────────

def test_pulizia_delle_finestre_senza_start(percorso):
    q = c.Coda(percorso)
    for k in range(3):
        q.finestra("end", ora=T0 + k, code=13)  # finestra.py caduto prima di `start`
    q.finestra("start", ora=T0 + 10)
    q.finestra("end", ora=T0 + 11, code=0)
    q.pulisci(ora=T0 + 8 * 86400)
    assert q._db.execute("SELECT count(*) FROM window").fetchone()[0] == 1
    q.chiudi()


# ── R5: il log delle scadenze arriva a un handler sotto uvicorn ──────────────────────────────────────────────

def test_log_delle_scadenze_visibile_sotto_uvicorn():
    codice = ("import logging, logging.config\nfrom uvicorn.config import LOGGING_CONFIG\n"
              "logging.config.dictConfig(LOGGING_CONFIG)\nimport scadenze\n"
              "print(scadenze.log.isEnabledFor(logging.INFO) and scadenze.log.hasHandlers())")
    cartella = Path(__file__).resolve().parent.parent / "services" / "system-one"
    esito = subprocess.run([sys.executable, "-c", codice], cwd=cartella, capture_output=True, text=True, check=True)
    assert esito.stdout.strip() == "True"


# ── R6, R7: `_results` valida la risposta e la normalizza al contratto ───────────────────────────────────────

@pytest.fixture
def api(client, tmp_path, monkeypatch):
    monkeypatch.setenv("CODA_DB", str(tmp_path / "coda.sqlite"))
    monkeypatch.setattr(batch_api, "_coda", None)
    monkeypatch.setattr(so, "_politica", livelli.Politica({"batch": {"scadenza_s": 7200}}))
    yield client
    if batch_api._coda:
        batch_api._coda.chiudi()


def _lease(api, n=2):
    bid = api.post("/v1/systemone/batch", json={"requests": richieste(n)}).json()["id"]
    r = api.post("/v1/systemone/batch/_lease", json={}).json()
    return bid, r["lease_id"], [e["item_id"] for e in r["items"]]


def test_results_usage_non_oggetto_400_e_nessun_esito_perso(api):
    bid, lid, ids = _lease(api)
    corpo = {"lease_id": lid, "results": [{"item_id": ids[0], "response": risposta()},
                                          {"item_id": ids[1], "response": {"answers": {}, "usage": "x"}}]}
    assert api.post("/v1/systemone/batch/_results", json=corpo).status_code == 400
    corpo["results"][1] = {"item_id": ids[1], "response": {"usage": {}}}  # senza answers
    assert api.post("/v1/systemone/batch/_results", json=corpo).status_code == 400
    corpo["results"].pop()
    assert api.post("/v1/systemone/batch/_results", json=corpo).json() == {"accettati": 1, "ignorati": 0}


def test_results_numeri_non_finiti_400(api):
    _, lid, ids = _lease(api, 1)
    testo = '{"lease_id": "%s", "results": [{"item_id": %d, "response": {"answers": {"q": {"noul": NaN}}}}]}' % (
        lid, ids[0])
    r = api.post("/v1/systemone/batch/_results", content=testo, headers={"content-type": "application/json"})
    assert r.status_code == 400


def test_esito_della_finestra_ha_backend_colab_e_tier_batch(api):
    bid, lid, ids = _lease(api, 1)
    api.post("/v1/systemone/batch/_results", json={"lease_id": lid, "results": [{"item_id": ids[0], "response": risposta()}]})
    riga = json.loads(api.get(f"/v1/systemone/batch/{bid}/results").text)
    usage = riga["result"]["response"]["usage"]
    assert usage["backend"] == "colab" and usage["service_tier"] == "batch"


# ── verifiche: riavvii, annullamenti, scadenze (nessun reperto, restano come regressione) ───────────────────

class Servi:
    def __init__(self):
        self.chiamate = []

    async def __call__(self, state, questions, via):
        self.chiamate.append((state["ticket"], via))
        r = risposta()
        r["usage"]["backend"] = {"local": "native", "cloud": "gemini"}[via]
        return r


def scadenze_su(q, ora, servi=None, occupato=False):
    return sc.Scadenze(q, servi=servi or Servi(), occupato=lambda: occupato, prossima_finestra=lambda o: None,
                       carico=lambda: 0.0, orologio=lambda: ora)


def tutto_chiuso(q):
    aperti = q._db.execute("SELECT count(*) FROM item WHERE status IN ('queued', 'leased')").fetchone()[0]
    in_corso = q._db.execute("SELECT count(*) FROM batch WHERE ended_at IS NULL").fetchone()[0]
    con_stato = q._db.execute("SELECT count(*) FROM item WHERE state IS NOT NULL OR questions IS NOT NULL").fetchone()[0]
    return aperti, in_corso, con_stato


@pytest.mark.parametrize("lease", ["finestra", "ripiego", "locale"])
def test_riavvio_a_meta_lease(percorso, lease):
    q = c.Coda(percorso)
    bid = q.crea_lotto(richieste(3), expires_in_s=ORA, local_only=lease == "locale", ora=T0)[0]["id"]
    if lease == "finestra":
        q.prendi_lease(10, 1800, ora=T0)
    elif lease == "ripiego":
        assert len(q.prossimi_al_ripiego(sc.TTL_RIPIEGO_S, ora=T0 + ORA - 60)[1]) == 3
    else:
        q.prendi_locale(sc.TTL_LOCALE_S, ora=T0)
    q.chiudi()  # il container muore col lease in volo
    q = c.Coda(percorso)
    for k in range(1, 6):  # giri dopo il riavvio, oltre il TTL e oltre la scadenza
        asyncio.run(scadenze_su(q, T0 + ORA + k * 1000).giro())
    assert tutto_chiuso(q) == (0, 0, 0)
    assert q.stato_lotto(bid)["request_counts"]["succeeded"] == 3
    q.chiudi()


def test_annullato_con_lease_in_volo_e_riavvio(percorso):
    q = c.Coda(percorso)
    bid = q.crea_lotto(richieste(3), expires_in_s=36 * ORA, ora=T0)[0]["id"]
    lid, items = q.prendi_lease(2, 600, ora=T0)
    q.annulla(bid, ora=T0 + 1)
    assert q.stato_lotto(bid)["processing_status"] == "canceling"
    q.chiudi()
    q = c.Coda(percorso)
    asyncio.run(scadenze_su(q, T0 + 700).giro())
    s = q.stato_lotto(bid)
    assert s["processing_status"] == "ended" and s["request_counts"]["canceled"] == 3
    # un esito tardivo del lease annullato si ignora
    assert q.consegna_esiti(lid, [{"item_id": items[0]["item_id"], "response": risposta()}])["ignorati"] == 1
    q.chiudi()


def test_queued_local_oltre_la_scadenza_ripiega(percorso):
    q = c.Coda(percorso)
    bid = q.crea_lotto(richieste(2), expires_in_s=ORA, ora=T0)[0]["id"]
    asyncio.run(scadenze_su(q, T0 + 3 * ORA, occupato=True).giro())  # macchina spenta oltre la scadenza
    assert q.stato_lotto(bid)["request_counts"]["succeeded"] == 2
    q.chiudi()


@pytest.mark.parametrize("seme", range(8))
def test_macchina_a_stati_casuale(percorso, seme):
    """Sequenze casuali di operazioni (finestra, consegne tardive o doppie, annulli, guardia, riavvii, giri).

    Alla fine: nessun elemento fermo, ogni lotto chiuso, nessuno stato rimasto, un esito accettato per elemento,
    nessun `local_only` in un lease della finestra né sul ripiego `cloud`.
    """
    rnd = random.Random(seme)
    q = c.Coda(percorso)
    servi = Servi()
    accettati = 0
    leases = []  # (lease_id, item_ids) della finestra
    locali = set()  # ticket che non devono uscire
    ora = T0
    originale = c.Coda.consegna_esiti

    def conta(self, *a, **k):
        nonlocal accettati
        r = originale(self, *a, **k)
        accettati += r["accettati"]
        return r

    c.Coda.consegna_esiti = conta
    try:
        for passo in range(120):
            ora += rnd.choice((1, 60, 600, 1800))
            mossa = rnd.random()
            if mossa < 0.15:
                lo = rnd.random() < 0.3
                pref = f"b{passo}_"
                q.crea_lotto(richieste(rnd.randint(1, 6), pref), expires_in_s=rnd.choice((ORA, 2 * ORA, 36 * ORA)),
                             fallback=rnd.choice(c.FALLBACK), local_only=lo, ora=ora)
                if lo:
                    locali.update(f"sintetico {pref}{i}" for i in range(6))
            elif mossa < 0.35:
                lid, items = q.prendi_lease(rnd.randint(1, 8), rnd.choice((60, 1800)), ora=ora)
                for it in items:
                    assert it["state"]["ticket"] not in locali, "local_only nel lease della finestra"
                if items and rnd.random() < 0.3:  # la guardia ne trova uno
                    segnato = items[0]
                    locali.add(segnato["state"]["ticket"])
                    q.segna_locale([segnato["item_id"]], ora=ora)
                    items = items[1:]
                leases.append((lid, [it["item_id"] for it in items]))
            elif mossa < 0.55 and leases:
                lid, ids = rnd.choice(leases)  # anche tardiva, doppia o di un lease già scaduto
                scelti = [i for i in ids if rnd.random() < 0.7]
                q.consegna_esiti(lid, [{"item_id": i, "response": risposta()} if rnd.random() < 0.8
                                       else {"item_id": i, "error": {"type": "x"}} for i in scelti + scelti[:1]],
                                 ora=ora)
            elif mossa < 0.62:
                b = q._db.execute("SELECT id FROM batch ORDER BY random() LIMIT 1").fetchone()
                if b:
                    q.annulla(b[0], ora=ora)
            elif mossa < 0.70:
                q.chiudi()
                q = c.Coda(percorso)
            else:
                asyncio.run(scadenze_su(q, ora, servi, occupato=rnd.random() < 0.5).giro())
        for k in range(10):  # scarico: il tempo passa oltre ogni TTL e scadenza
            ora += 2 * 86400 if k == 0 else 1000
            asyncio.run(scadenze_su(q, ora, servi).giro())
    finally:
        c.Coda.consegna_esiti = originale
    assert tutto_chiuso(q) == (0, 0, 0)
    con_esito = q._db.execute("SELECT count(*) FROM item WHERE status IN ('succeeded', 'errored')").fetchone()[0]
    assert accettati == con_esito
    assert not [t for t, via in servi.chiamate if via == "cloud" and t in locali]
    for (bid,) in q._db.execute("SELECT id FROM batch").fetchall():
        ids = [e["custom_id"] for e in q.esiti(bid)]
        assert len(ids) == len(set(ids)) == sum(q.stato_lotto(bid)["request_counts"].values())
    q.chiudi()
