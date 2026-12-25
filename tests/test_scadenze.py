"""Task di fondo del batch (`scadenze.Scadenze`): coda vera su database temporaneo, orologio e percorsi finti."""
import asyncio
import logging

import pytest

import coda as c
import scadenze as sc

T0 = 1_800_000_000.0
ORA = 3600
Q = {"refund": {"type": "noul", "instructions": "Does the customer request a refund?"}}


class Orologio:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


class Servi:
    """Percorso finto: risponde con `backend` secondo la via, o solleva se `guasto`."""

    def __init__(self):
        self.chiamate: list[tuple] = []
        self.guasto = False

    async def __call__(self, state, questions, via):
        self.chiamate.append((state, via))
        if self.guasto:
            raise RuntimeError("motore giù")
        backend = {"local": "native", "cloud": "gemini"}[via]
        return {"model": "decider-2b" if via == "local" else "gemini-decision-1",
                "answers": {"refund": {"type": "noul", "noul": 0.8}},
                "usage": {"input_tokens": 1, "output_tokens": 0, "backend": backend, "service_tier": "batch"}}


@pytest.fixture
def banco(tmp_path):
    q = c.Coda(str(tmp_path / "coda.sqlite"))
    orologio, servi = Orologio(), Servi()
    stato = {"occupato": False, "carico": 0.5, "prossima": None}
    s = sc.Scadenze(q, servi=servi, occupato=lambda: stato["occupato"], prossima_finestra=lambda ora: stato["prossima"],
                    carico=lambda: stato["carico"], orologio=orologio)
    yield s, q, orologio, servi, stato
    q.chiudi()


def lotto(q, n=1, **kw):
    kw.setdefault("expires_in_s", 36 * ORA)
    reqs = [{"custom_id": f"r{i}", "state": {"ticket": f"sintetico {i}"}, "questions": Q} for i in range(n)]
    return q.crea_lotto(reqs, ora=T0, **kw)[0]["id"]


def giro(s):
    return asyncio.run(s.giro())


def test_vicino_alla_scadenza_passa_al_locale(banco):
    s, q, orologio, servi, _ = banco
    bid = lotto(q, expires_in_s=10 * 60)
    lotto(q, expires_in_s=36 * ORA)
    conti = giro(s)
    assert conti["ripiego"] == 1 and servi.chiamate == [({"ticket": "sintetico 0"}, "local")]
    (riga,) = q.esiti(bid)
    assert riga["result"]["response"]["usage"]["backend"] == "native"
    assert q.stato_lotto(bid)["processing_status"] == "ended"


def test_fallback_cloud_usa_l_urgente(banco):
    s, q, _, servi, _ = banco
    bid = lotto(q, expires_in_s=10 * 60, fallback="cloud")
    giro(s)
    assert servi.chiamate[0][1] == "cloud"
    assert q.esiti(bid)[0]["result"]["response"]["usage"]["backend"] == "gemini"


def test_fallback_none_diventa_expired(banco):
    s, q, orologio, servi, _ = banco
    bid = lotto(q, expires_in_s=ORA, fallback="none")
    giro(s)
    assert q.stato_lotto(bid)["request_counts"]["queued"] == 1
    orologio.t = T0 + ORA
    assert giro(s)["scadi"] == 1
    assert servi.chiamate == []
    assert q.stato_lotto(bid)["request_counts"]["expired"] == 1


def test_finestra_fallita_anticipa(banco):
    s, q, orologio, servi, stato = banco
    bid = lotto(q, expires_in_s=20 * ORA)
    stato["prossima"] = T0 + 24 * ORA
    q.finestra("start", T0 - 600)
    q.finestra("end", T0 - 60, code=0)
    giro(s)
    assert servi.chiamate == []  # finestra riuscita: si aspetta la prossima
    q.finestra("start", T0 - 50)
    q.finestra("end", T0 - 10, code=13)
    giro(s)
    assert len(servi.chiamate) == 1
    assert q.stato_lotto(bid)["request_counts"]["succeeded"] == 1


def test_finestra_fallita_non_anticipa_chi_scade_dopo_la_prossima(banco):
    s, q, _, servi, stato = banco
    lotto(q, expires_in_s=30 * ORA)
    stato["prossima"] = T0 + 24 * ORA
    q.finestra("end", T0 - 10, code=11)
    giro(s)
    assert servi.chiamate == []


def test_locali_svuotati_uno_alla_volta(banco):
    s, q, _, servi, _ = banco
    bid = lotto(q, 3, local_only=True)
    assert giro(s)["locali"] == 3
    assert [v for _, v in servi.chiamate] == ["local"] * 3
    assert q.stato_lotto(bid)["request_counts"]["succeeded"] == 3


def test_richiesta_sincrona_sospende_lo_svuotamento(banco):
    s, q, _, servi, stato = banco
    bid = lotto(q, 2, local_only=True)
    stato["occupato"] = True
    assert giro(s)["locali"] == 0
    stato["occupato"] = False
    stato["carico"] = 9
    assert giro(s)["locali"] == 0
    assert servi.chiamate == []
    stato["carico"] = 1
    assert giro(s)["locali"] == 2
    assert q.stato_lotto(bid)["processing_status"] == "ended"


def test_svuotamento_si_ferma_al_budget(banco, monkeypatch):
    s, q, orologio, servi, _ = banco
    lotto(q, 5, local_only=True)

    async def lento(state, questions, via):
        orologio.t += 20
        return await Servi()(state, questions, via)

    s.servi = lento
    assert asyncio.run(s.passo_locali(orologio())) == 3  # 0, 20, 40 s: al quarto il budget di 45 s è passato


def test_errore_del_percorso_diventa_errored(banco):
    s, q, _, servi, _ = banco
    bid = lotto(q, expires_in_s=10 * 60)
    servi.guasto = True
    giro(s)
    assert q.esiti(bid)[0]["result"] == {"type": "errored", "error": {"type": "fallback_error"}}


def test_passo_rotto_non_ferma_il_giro(banco, monkeypatch, caplog):
    s, q, orologio, _, _ = banco
    lotto(q, expires_in_s=ORA, fallback="none")
    orologio.t = T0 + ORA

    def rotto(ora):
        raise ValueError("sintetico 0")

    monkeypatch.setattr(s, "passo_lease", rotto)
    with caplog.at_level(logging.INFO, logger="uvicorn.error.scadenze"):
        conti = giro(s)
    assert conti["lease"] == -1 and conti["scadi"] == 1
    assert "sintetico" not in caplog.text and "ValueError" in caplog.text


def test_lease_scaduto_torna_e_pulizia(banco):
    s, q, orologio, _, _ = banco
    bid = lotto(q, fallback="none", expires_in_s=ORA)
    q.prendi_lease(10, 600, ora=T0)
    orologio.t = T0 + 601
    assert giro(s)["lease"] == 1
    orologio.t = T0 + ORA
    giro(s)
    orologio.t = T0 + ORA + 7 * 86400 + 1
    assert giro(s)["pulizia"] == 1
    assert q.stato_lotto(bid) is None


# --- dl-35 (MISURE §Margini)

@pytest.mark.parametrize("n", [150, 300, 600])
def test_ripiego_finisce_prima_della_scadenza_coi_tempi_misurati(banco, n):
    """Tempi del ripiego locale in dl-34: ~3 min per il primo elemento, poi ~2,3 s l'uno, un giro ogni `GIRO_S` di al
    più `MAX_RIPIEGO`. Con 150 elementi il margine fisso di 900 s era bastato per 3 min; con 300 no."""
    s, q, orologio, servi, _ = banco
    lotto(q, n, expires_in_s=2 * ORA, fallback="local")
    fine = []

    async def lento(state, questions, via):
        orologio.t += 180 if not fine else 2.3
        fine.append(orologio.t)
        return await Servi()(state, questions, via)

    s.servi = lento
    while q.riassunto(orologio.t)["coda"]["queued"] > 0 and orologio.t < T0 + 3 * ORA:
        giro(s)
        orologio.t += sc.GIRO_S
    assert len(fine) == n
    assert max(fine) <= T0 + 2 * ORA


def test_segnato_dalla_guardia_senza_ripiego_non_si_serve_dopo_la_scadenza(banco):
    """`fallback: none`: l'elemento diventato `local_only` si serve in locale entro la scadenza, dopo è `expired`."""
    s, q, orologio, servi, _ = banco
    bid = lotto(q, 2, expires_in_s=ORA, fallback="none")
    _, items = q.prendi_lease(1, 600, ora=T0)
    q.segna_locale([items[0]["item_id"]], ora=T0)
    orologio.t = T0 + ORA
    conti = giro(s)
    assert servi.chiamate == [] and conti["locali"] == 0
    assert q.stato_lotto(bid)["request_counts"]["expired"] == 2


def test_segnato_dalla_guardia_senza_ripiego_entro_la_scadenza_si_serve_in_locale(banco):
    s, q, orologio, servi, _ = banco
    bid = lotto(q, expires_in_s=ORA, fallback="none")
    _, items = q.prendi_lease(1, 600, ora=T0)
    q.segna_locale([items[0]["item_id"]], ora=T0)
    orologio.t = T0 + ORA - 1
    assert giro(s)["locali"] == 1 and [v for _, v in servi.chiamate] == ["local"]
    assert q.stato_lotto(bid)["request_counts"]["succeeded"] == 1
