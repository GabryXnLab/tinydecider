"""`X-Service-Tier` su POST /v1/systemone: motore finto, fornitori finti, nessuna rete e nessuna chiave vera."""
import pytest

import app as so
import fornitori as f
import livelli

from test_sincrono_invariato import CORPO

RISP_FORNITORE = {"refund": {"type": "noul", "noul": 0.9}}
USAGE_FORNITORE = {"input_tokens": 7, "output_tokens": 0, "cached_tokens": 0}


class Fornitore:
    def __init__(self, exc=None):
        self.chiamate = 0
        self.exc = exc

    async def __call__(self, http, cfg, modello, state, specs, timeout_s):
        self.chiamate += 1
        if self.exc:
            raise self.exc
        return RISP_FORNITORE, dict(USAGE_FORNITORE)


@pytest.fixture
def fornitore(monkeypatch):
    monkeypatch.setenv("K_GEM", "chiave-finta")
    return Fornitore()


def politica(monkeypatch, fornitore, catena=("gem",)):
    cfg = {
        "urgente": {"catena": list(catena), "budget_ms": 1500, "tentativo_ms": 700},
        "fornitori": {"gem": {"tipo": "gemini_decision", "base": "https://gem.test", "chiave_env": "K_GEM"}},
    }
    p = livelli.Politica(cfg, adattatori={"gemini_decision": fornitore})
    monkeypatch.setattr(so, "_politica", p)
    return p


URGENTE = {"X-Service-Tier": "urgent"}


def test_urgente_servita_da_un_fornitore(client, monkeypatch, fornitore):
    politica(monkeypatch, fornitore)
    r = client.post("/v1/systemone", json=CORPO, headers=URGENTE)
    assert r.status_code == 200
    b = r.json()
    assert b["model"] == "gem"
    assert b["answers"] == RISP_FORNITORE
    assert b["usage"]["service_tier"] == "urgent"
    assert b["usage"]["backend"] == "gemini"
    assert "downgrade" not in b["usage"]
    assert isinstance(b["usage"]["latency_ms"], float)
    assert fornitore.chiamate == 1


def test_normal_esplicito_come_assenza(client):
    senza = client.post("/v1/systemone", json=CORPO).json()
    con = client.post("/v1/systemone", json=CORPO, headers={"X-Service-Tier": "normal"}).json()
    for b in (senza, con):
        b["usage"].pop("latency_ms")
    assert senza == con
    assert con["usage"]["service_tier"] == "normal"


def test_valore_sconosciuto_400(client):
    for valore in ("urgnet", "", "batch"):
        r = client.post("/v1/systemone", json=CORPO, headers={"X-Service-Tier": valore})
        assert r.status_code == 400
        assert "X-Service-Tier" in r.json()["error"]


def test_maiuscole_e_spazi(client, monkeypatch, fornitore):
    politica(monkeypatch, fornitore)
    r = client.post("/v1/systemone", json=CORPO, headers={"x-service-tier": "  URGENT "})
    assert r.status_code == 200
    assert r.json()["usage"]["service_tier"] == "urgent"
    r = client.post("/v1/systemone", json=CORPO, headers={"X-SERVICE-TIER": "Normal"})
    assert r.json()["usage"]["service_tier"] == "normal"


def test_declassamento_se_i_fornitori_falliscono(client, monkeypatch):
    fornitore = Fornitore(exc=f.Errore("finto"))
    politica(monkeypatch, fornitore)
    monkeypatch.setenv("K_GEM", "chiave-finta")
    r = client.post("/v1/systemone", json=CORPO, headers=URGENTE)
    assert r.status_code == 200
    b = r.json()
    assert b["model"] == "decider-2b"
    assert b["usage"]["service_tier"] == "normal"
    assert b["usage"]["downgrade"] == "errore"
    assert b["usage"]["backend"] == "native"
    assert b["answers"]["refund"]["noul"] == 0.75


def test_catena_vuota_non_configurato(client, monkeypatch, fornitore):
    politica(monkeypatch, fornitore, catena=())
    b = client.post("/v1/systemone", json=CORPO, headers=URGENTE).json()
    assert b["usage"]["service_tier"] == "normal"
    assert b["usage"]["downgrade"] == "non-configurato"
    assert fornitore.chiamate == 0


def test_segreto_resta_in_locale(client, monkeypatch, fornitore):
    politica(monkeypatch, fornitore)
    segreto = "ghp_" + "a1B2" * 9
    corpo = {**CORPO, "state": {"log": f"token={segreto}"}}
    r = client.post("/v1/systemone", json=corpo, headers=URGENTE)
    assert r.status_code == 200
    assert r.json()["usage"]["downgrade"] == "segreto"
    assert r.json()["usage"]["service_tier"] == "normal"
    assert fornitore.chiamate == 0


def test_corpo_non_valido_stesso_400(client, monkeypatch, fornitore):
    politica(monkeypatch, fornitore)
    for kw in ({"content": b"non json", "headers": {"content-type": "application/json", **URGENTE}},
               {"json": {"state": "x"}, "headers": URGENTE},
               {"json": {"state": "x", "questions": {"q": {"type": "strano"}}}, "headers": URGENTE}):
        urgente = client.post("/v1/systemone", **kw)
        kw["headers"] = {k: v for k, v in kw["headers"].items() if k != "X-Service-Tier"}
        normale = client.post("/v1/systemone", **kw)
        assert urgente.status_code == normale.status_code == 400
        assert urgente.json() == normale.json()
    assert fornitore.chiamate == 0


def test_urgente_senza_chiave_401(client, monkeypatch, fornitore):
    politica(monkeypatch, fornitore)
    monkeypatch.setattr(so, "API_KEY", "segreta")
    r = client.post("/v1/systemone", json=CORPO, headers=URGENTE)
    assert r.status_code == 401
    assert r.json() == {"error": "unauthorized"}
    r = client.post("/v1/systemone", json=CORPO, headers={**URGENTE, "X-Service-Tier": "urgnet"})
    assert r.status_code == 401
    assert fornitore.chiamate == 0


@pytest.mark.parametrize("guasto,codice", [("irraggiungibile", 502), ("timeout", 504)])
def test_locale_in_errore_dopo_il_declassamento(client, motore, monkeypatch, fornitore, guasto, codice):
    politica(monkeypatch, Fornitore(exc=RuntimeError("finto")))
    motore.guasto = guasto
    urgente = client.post("/v1/systemone", json=CORPO, headers=URGENTE)
    normale = client.post("/v1/systemone", json=CORPO)
    assert urgente.status_code == normale.status_code == codice
    assert urgente.json() == normale.json()


def test_nan_dal_fornitore_vero_non_fa_500(client, motore, monkeypatch):
    # Adattatore vero, fornitore finto che risponde NaN: senza convalida JSONResponse darebbe 500,
    # un errore che la normale non dà (REVISIONE-F1 R2).
    import httpx
    import json

    def instrada(req):
        if req.url.host == "gem.test":
            corpo = {"answers": {
                "refund": {"type": "noul", "noul": float("nan")},
                "department": {"type": "choice", "choice": "billing", "confidence": 1.0,
                               "probabilities": {"billing": 1.0, "shipping": 0.0, "other": 0.0}},
                "urgency": {"type": "score", "score": 2.0, "confidence": 1.0,
                            "legend": {"0": "can wait", "1": "this week", "2": "today"},
                            "probabilities": {"0": 0.0, "1": 0.0, "2": 1.0}},
            }, "usage": {"total_input_tokens": 3}}
            return httpx.Response(200, content=json.dumps(corpo).encode(), headers={"content-type": "application/json"})
        return motore(req)
    monkeypatch.setattr(so, "_client", httpx.AsyncClient(transport=httpx.MockTransport(instrada)))
    monkeypatch.setenv("K_GEM", "chiave-finta")
    monkeypatch.setattr(so, "_politica", livelli.Politica({
        "urgente": {"catena": ["gem"], "budget_ms": 1500, "tentativo_ms": 700},
        "fornitori": {"gem": {"tipo": "gemini_decision", "base": "https://gem.test", "chiave_env": "K_GEM"}}}))
    r = client.post("/v1/systemone", json=CORPO, headers=URGENTE)
    assert r.status_code == 200
    assert r.json()["usage"]["downgrade"] == "errore"
