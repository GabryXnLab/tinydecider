"""Coda del batch (`coda.Coda`): database temporaneo e orologio passato come parametro, nessun HTTP."""
import json
import sqlite3

import pytest

import coda as c

T0 = 1_800_000_000.0
ORA = 3600
Q = {"refund": {"type": "noul", "instructions": "Does the customer request a refund?"}}


def richieste(n, prefisso="r"):
    return [{"custom_id": f"{prefisso}{i}", "state": {"ticket": f"caso sintetico {i}"}, "questions": Q} for i in range(n)]


def risposta(backend="colab"):
    return {"model": "elephant-1", "answers": {"refund": {"type": "noul", "noul": 0.9}},
            "usage": {"input_tokens": 10, "output_tokens": 0, "backend": backend, "service_tier": "batch"}}


@pytest.fixture
def q(tmp_path):
    coda = c.Coda(str(tmp_path / "coda.sqlite"))
    yield coda
    coda.chiudi()


def lotto(q, n=3, ora=T0, **kw):
    kw.setdefault("expires_in_s", 36 * ORA)
    stato, creato = q.crea_lotto(richieste(n), ora=ora, **kw)
    assert creato
    return stato


def test_crea_e_stato(q):
    s = lotto(q, 3)
    assert s["id"].startswith("sb_")
    assert s["processing_status"] == "in_progress"
    assert s["created_at"] == "2027-01-15T08:00:00Z"
    assert s["ended_at"] is None
    assert s["request_counts"] == {"queued": 3, "succeeded": 0, "errored": 0, "expired": 0, "canceled": 0}
    assert q.stato_lotto(s["id"]) == s
    assert q.stato_lotto("sb_assente") is None


def test_idempotenza_per_key(q):
    s = lotto(q, 3, key="cron-1")
    s2, creato = q.crea_lotto(richieste(5), expires_in_s=36 * ORA, key="cron-1", ora=T0 + 6 * 86400)
    assert not creato and s2["id"] == s["id"] and s2["request_counts"]["queued"] == 3
    s3, creato = q.crea_lotto(richieste(5), expires_in_s=36 * ORA, key="cron-1", ora=T0 + 8 * 86400)
    assert creato and s3["id"] != s["id"]
    assert q.stato_lotto(s["id"]) is not None


def test_key_salvata_prima_della_chiave_per_chiamante(tmp_path):
    percorso = str(tmp_path / "vecchia.sqlite")
    db = sqlite3.connect(percorso)
    db.executescript(c.MIGRAZIONI[0] + "PRAGMA user_version=1;")
    db.executemany("INSERT INTO batch (id, key, caller, created_at, expires_at, fallback, local_only)"
                   " VALUES (?, ?, ?, ?, ?, 'local', 0)",
                   [("sb_con", 'k "è"', "t", T0, T0 + ORA), ("sb_senza", "k2", None, T0, T0 + ORA)])
    db.commit()
    db.close()
    q = c.Coda(percorso)
    try:
        for bid, key, caller in (("sb_con", 'k "è"', "t"), ("sb_senza", "k2", None)):
            stato, creato = q.crea_lotto(richieste(1), expires_in_s=ORA, key=key, caller=caller, ora=T0 + 1)
            assert not creato and stato["id"] == bid
    finally:
        q.chiudi()


def test_tetto_della_coda(q, monkeypatch):
    monkeypatch.setattr(c, "TETTO_CODA", 5)
    lotto(q, 4)
    with pytest.raises(c.CodaPiena):
        q.crea_lotto(richieste(2), expires_in_s=ORA, ora=T0)
    assert q.riassunto(T0)["coda"]["queued"] == 4


def test_lease_e_consegna_cancellano_lo_stato(q, tmp_path):
    s = lotto(q, 2)
    lease_id, items = q.prendi_lease(500, 1800, ora=T0)
    assert lease_id.startswith("w_") and len(items) == 2
    assert items[0]["state"] == {"ticket": "caso sintetico 0"} and items[0]["questions"] == Q
    assert q.stato_lotto(s["id"])["request_counts"]["queued"] == 2
    assert q.prendi_lease(500, 1800, ora=T0)[1] == []

    esito = q.consegna_esiti(lease_id, [{"item_id": items[0]["item_id"], "response": risposta()},
                                        {"item_id": items[1]["item_id"], "error": {"type": "engine_error"}}], ora=T0 + 60)
    assert esito == {"accettati": 2, "ignorati": 0}
    s = q.stato_lotto(s["id"])
    assert s["processing_status"] == "ended" and s["ended_at"] == "2027-01-15T08:01:00Z"
    assert s["request_counts"]["succeeded"] == 1 and s["request_counts"]["errored"] == 1
    righe = {r["custom_id"]: r["result"] for r in q.esiti(s["id"])}
    assert righe["r0"] == {"type": "succeeded", "response": risposta()}
    assert righe["r1"] == {"type": "errored", "error": {"type": "engine_error"}}

    db = sqlite3.connect(tmp_path / "coda.sqlite")
    assert db.execute("SELECT count(*) FROM item WHERE state IS NOT NULL OR questions IS NOT NULL").fetchone()[0] == 0
    assert "caso sintetico" not in json.dumps(db.execute("SELECT * FROM item").fetchall())


def test_doppia_consegna_ignorata(q):
    s = lotto(q, 1)
    lease_id, items = q.prendi_lease(10, 1800, ora=T0)
    iid = items[0]["item_id"]
    assert q.consegna_esiti(lease_id, [{"item_id": iid, "response": risposta()}], ora=T0)["accettati"] == 1
    assert q.consegna_esiti(lease_id, [{"item_id": iid, "response": risposta("native")}], ora=T0) == {"accettati": 0, "ignorati": 1}
    (riga,) = q.esiti(s["id"])
    assert riga["result"]["response"]["usage"]["backend"] == "colab"


def test_lease_scaduto_torna_in_coda(q):
    lotto(q, 2)
    vecchio, items = q.prendi_lease(10, 1800, ora=T0)
    assert q.lease_scaduti(ora=T0 + 1799) == 0
    assert q.lease_scaduti(ora=T0 + 1801) == 2
    r = q.riassunto(T0 + 1801)["coda"]
    assert r["queued"] == 2 and r["leased"] == 0
    # un esito tardivo del vecchio lease, con l'elemento di nuovo in coda, si accetta ancora
    assert q.consegna_esiti(vecchio, [{"item_id": items[0]["item_id"], "response": risposta()}], ora=T0 + 1802)["accettati"] == 1
    nuovo, items2 = q.prendi_lease(10, 1800, ora=T0 + 1803)
    assert [i["item_id"] for i in items2] == [items[1]["item_id"]]
    # ripreso da un altro lease: il vecchio non vale più
    assert q.consegna_esiti(vecchio, [{"item_id": items[1]["item_id"], "response": risposta()}], ora=T0 + 1804)["accettati"] == 0
    assert q.consegna_esiti(nuovo, [{"item_id": items[1]["item_id"], "response": risposta()}], ora=T0 + 1805)["accettati"] == 1


def test_lease_solo_idonei(q):
    lotto(q, 1, local_only=True)
    lotto(q, 1, expires_in_s=ORA)
    lotto(q, 1)
    _, items = q.prendi_lease(10, 1800, ora=T0 + ORA)  # il secondo lotto è scaduto
    assert len(items) == 1
    lease_id, locali = q.prendi_locale(600, ora=T0)
    assert lease_id.startswith("l_") and len(locali) == 1 and locali[0]["fallback"] == "local"


def test_segna_locale_toglie_dal_lease(q):
    lotto(q, 2)
    _, items = q.prendi_lease(10, 1800, ora=T0)
    q.segna_locale([items[0]["item_id"]])
    r = q.riassunto(T0)["coda"]
    assert r["queued"] == 1 and r["leased"] == 1
    lotto(q, 1)
    _, di_nuovo = q.prendi_lease(10, 1800, ora=T0)
    assert items[0]["item_id"] not in [i["item_id"] for i in di_nuovo]
    _, locali = q.prendi_locale(600, ora=T0)
    assert [i["item_id"] for i in locali] == [items[0]["item_id"]]


def test_segnato_locale_non_ripiega_in_cloud(q):
    lotto(q, 1, fallback="cloud", expires_in_s=10 * 60)
    _, items = q.prendi_lease(10, 1800, ora=T0)
    q.segna_locale([items[0]["item_id"]])
    _, dovuti = q.prossimi_al_ripiego(600, ora=T0)
    assert [i["fallback"] for i in dovuti] == ["local"]


def test_local_only_forza_fallback_local(q):
    lotto(q, 1, local_only=True, fallback="none")
    _, items = q.prendi_locale(600, ora=T0)
    assert items[0]["fallback"] == "local"


def test_annulla(q):
    s = lotto(q, 3)
    lease_id, items = q.prendi_lease(1, 1800, ora=T0)
    s = q.annulla(s["id"], ora=T0 + 10)
    assert s["processing_status"] == "canceling"
    assert s["request_counts"] == {"queued": 1, "succeeded": 0, "errored": 0, "expired": 0, "canceled": 2}
    assert q.lease_scaduti(ora=T0 + 1801) == 1
    s = q.stato_lotto(s["id"])
    assert s["processing_status"] == "ended" and s["request_counts"]["canceled"] == 3
    assert {r["result"]["type"] for r in q.esiti(s["id"])} == {"canceled"}
    assert q.annulla("sb_assente") is None


def test_annulla_con_esito_in_volo(q):
    s = lotto(q, 2)
    lease_id, items = q.prendi_lease(1, 1800, ora=T0)
    q.annulla(s["id"], ora=T0 + 1)
    q.consegna_esiti(lease_id, [{"item_id": items[0]["item_id"], "response": risposta()}], ora=T0 + 2)
    s = q.stato_lotto(s["id"])
    assert s["processing_status"] == "ended"
    assert s["request_counts"]["succeeded"] == 1 and s["request_counts"]["canceled"] == 1


def test_ripiego_per_margine(q):
    lotto(q, 1, expires_in_s=10 * 60, fallback="local")
    lotto(q, 1, expires_in_s=36 * ORA, fallback="cloud")
    lotto(q, 1, expires_in_s=5 * 60, fallback="none")
    lease_id, items = q.prossimi_al_ripiego(600, ora=T0)
    assert lease_id.startswith("r_")
    assert [i["fallback"] for i in items] == ["local"]
    assert q.prossimi_al_ripiego(600, ora=T0) == ("", [])
    q.consegna_esiti(lease_id, [{"item_id": items[0]["item_id"], "response": risposta("native")}], ora=T0 + 5)
    assert q.riassunto(T0 + 5)["coda"]["fallback_24h"] == 1


def test_margine_cresce_con_la_coda(q):
    # fra 30 minuti: con 200 elementi l'ultimo ha margine 900 + 199 × 4 s < 1800 s, nessuno è dovuto; con 300 l'ultimo
    # ha margine 900 + 299 × 4 s ≈ 35 min, quindi è dovuto lui e tutti quelli prima di lui in fila
    lotto(q, 200, expires_in_s=30 * 60)
    assert q.prossimi_al_ripiego(600, ora=T0, max_n=1000)[1] == []
    lotto(q, 100, expires_in_s=30 * 60)
    _, items = q.prossimi_al_ripiego(600, ora=T0, max_n=150)
    assert [i["item_id"] for i in items] == list(range(1, 151))
    _, altri = q.prossimi_al_ripiego(600, ora=T0, max_n=1000)
    assert len(altri) == 150


def test_ripiego_in_corso_non_anticipa_chi_non_e_dovuto(q):
    lotto(q, 1, expires_in_s=5 * 60)
    lotto(q, 10, expires_in_s=16 * 60)
    assert len(q.prossimi_al_ripiego(600, ora=T0)[1]) == 1
    assert q.prossimi_al_ripiego(600, ora=T0) == ("", [])


def test_ripiego_dopo_finestra_fallita(q):
    lotto(q, 1, expires_in_s=20 * ORA)
    assert q.prossimi_al_ripiego(600, ora=T0)[1] == []
    _, items = q.prossimi_al_ripiego(600, ora=T0, prossima_finestra=T0 + 24 * ORA)
    assert len(items) == 1


def test_fallback_none_scade(q):
    s = lotto(q, 2, expires_in_s=ORA, fallback="none")
    assert q.scadi_senza_ripiego(ora=T0 + ORA - 1) == 0
    assert q.scadi_senza_ripiego(ora=T0 + ORA) == 2
    s = q.stato_lotto(s["id"])
    assert s["processing_status"] == "ended" and s["request_counts"]["expired"] == 2
    assert q.esiti(s["id"])[0]["result"] == {"type": "expired"}
    assert q.riassunto(T0 + ORA)["coda"]["expired_24h"] == 2
    assert q.riassunto(T0 + ORA + 86401)["coda"]["expired_24h"] == 0


def test_pulisci_dopo_sette_giorni(q):
    s = lotto(q, 1, fallback="none", expires_in_s=ORA)
    q.scadi_senza_ripiego(ora=T0 + ORA)
    assert q.pulisci(ora=T0 + ORA + 7 * 86400 - 1) == 0
    assert q.pulisci(ora=T0 + ORA + 7 * 86400 + 1) == 1
    assert q.stato_lotto(s["id"]) is None and q.esiti(s["id"]) == []


def test_riassunto(q):
    vuoto = q.riassunto(T0)
    assert vuoto["coda"] == {"queued": 0, "leased": 0, "colab_eligible": 0, "oldest_age_s": -1, "next_expiry_s": -1,
                             "expired_24h": 0, "fallback_24h": 0}
    assert vuoto["finestra"]["running"] == 0 and vuoto["finestra"]["last_code"] == -1
    assert vuoto["finestra"]["hours_since_ok"] == -1
    lotto(q, 3, expires_in_s=36 * ORA)
    q.prendi_lease(1, 1800, ora=T0 + 100)
    r = q.riassunto(T0 + 5400)["coda"]
    assert r["queued"] == 2 and r["leased"] == 1
    assert r["oldest_age_s"] == 5400 and r["next_expiry_s"] == 36 * ORA - 5400
    assert r["colab_eligible"] == 2
    lotto(q, 2, local_only=True)
    assert q.riassunto(T0 + 5400)["coda"]["colab_eligible"] == 2
    assert q.riassunto(T0 + 37 * ORA)["coda"]["colab_eligible"] == 0  # scaduti: `_lease` non li darebbe
    assert all(isinstance(v, int) for v in r.values())


def test_finestre(q):
    q.finestra("start", T0)
    assert q.riassunto(T0 + 60)["finestra"]["running"] == 1
    q.finestra("end", T0 + 660, code=0, items=311, cu=0.31, canary_ok=1)
    q.finestra("start", T0 + 86400)
    q.finestra("end", T0 + 86400 + 60, code=13, items=0, cu=0.05, canary_ok=0)
    f = q.riassunto(T0 + 86400 + 2 * ORA)["finestra"]
    assert f["running"] == 0 and f["last_code"] == 13 and f["last_items"] == 0 and f["last_cu"] == 0.05
    assert f["canary_ok"] == 0 and f["hours_since_ok"] == 25
    assert f["last_started_at"] == "2027-01-16T08:00:00Z"


def test_migrazione_riaperta(tmp_path):
    p = str(tmp_path / "coda.sqlite")
    a = c.Coda(p)
    lotto(a, 2)
    a.chiudi()
    b = c.Coda(p)
    assert b.riassunto(T0)["coda"]["queued"] == 2
    assert b._db.execute("PRAGMA user_version").fetchone()[0] == len(c.MIGRAZIONI)
    assert b._db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    b.chiudi()
