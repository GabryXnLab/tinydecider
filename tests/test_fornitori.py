import asyncio
import json
from pathlib import Path

import httpx
import pytest

import fornitori as f
from app import _options

FIXTURE = Path(__file__).parent / "fixture"
CFG_JEV = {"tipo": "jev", "base": "https://api.test", "chiave_env": "K_JEV"}
CFG_GEM = {"tipo": "gemini_decision", "base": "https://gem.test", "chiave_env": "K_GEM"}
QUESTIONS = {
    "refund": {"type": "noul", "instructions": "Does the customer request a refund?"},
    "team": {"type": "choice", "instructions": "Which team?",
             "criteria": {"billing": "Charges", "shipping": "Delivery", "technical": "Bugs", "other": None}},
    "urgency": {"type": "score", "instructions": "How urgent?", "criteria": ["can wait", "within this week", "today"]},
}
SPECS = {qid: _options(qid, q) for qid, q in QUESTIONS.items()}
STATE = {"ticket": "I was charged twice."}


@pytest.fixture(autouse=True)
def chiavi(monkeypatch):
    monkeypatch.setenv("K_JEV", "chiave-jev-finta")
    monkeypatch.setenv("K_GEM", "chiave-gem-finta")


def esegui(coro):
    return asyncio.run(coro)


def client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def risponde(nome, visti):
    corpo = json.loads((FIXTURE / nome).read_text())

    def handler(req: httpx.Request):
        visti.append(req)
        return httpx.Response(200, json=corpo)
    return handler


def test_jev_richiesta_e_risposta():
    visti = []
    answers, usage = esegui(f.jev(client(risponde("jev-riferimento.json", visti)), CFG_JEV, "jev-latest", STATE, SPECS, 1.0))
    req = visti[0]
    assert str(req.url) == "https://api.test/v1/systemone"
    assert req.headers["authorization"] == "Bearer chiave-jev-finta"
    # Jev rifiuta i campi sconosciuti: solo model, state, questions.
    assert set(json.loads(req.content)) == {"model", "state", "questions"}
    assert json.loads(req.content)["questions"] == QUESTIONS | {"team": {**QUESTIONS["team"]}}
    assert set(answers) == {"refund", "team", "urgency"}
    assert answers["urgency"]["legend"] == {"0": "can wait", "1": "within this week", "2": "today"}
    assert usage == {"input_tokens": 423, "output_tokens": 76, "cached_tokens": 0}


def test_gemini_richiesta():
    visti = []
    esegui(f.gemini_decision(client(risponde("gemini-riferimento.json", visti)), CFG_GEM, "gemini-decision-1", STATE, SPECS, 1.0))
    req = visti[0]
    assert str(req.url) == "https://gem.test/v1beta/decisions"
    assert req.headers["x-goog-api-key"] == "chiave-gem-finta"
    corpo = json.loads(req.content)
    assert corpo["model"] == "gemini-decision-1"
    assert json.loads(corpo["input"]) == STATE
    assert set(corpo["questions"]) == set(QUESTIONS)


def test_gemini_formato_nostro():
    answers, usage = esegui(f.gemini_decision(
        client(risponde("gemini-riferimento.json", [])), CFG_GEM, "gemini-decision-1", STATE, SPECS, 1.0))
    assert answers["refund"] == {"type": "noul", "noul": 0.99}  # confidence scartata
    team = answers["team"]
    assert set(team) == {"type", "choice", "confidence", "probabilities"}
    assert team["choice"] == "billing" and set(team["probabilities"]) == {"billing", "shipping", "technical", "other"}
    urg = answers["urgency"]
    assert set(urg) == {"type", "score", "confidence", "legend", "probabilities"}
    assert list(urg["legend"].items()) == [("0", "can wait"), ("1", "within this week"), ("2", "today")]
    assert list(urg["probabilities"]) == ["0", "1", "2"]
    assert all(isinstance(k, str) for k in urg["probabilities"])
    assert usage == {"input_tokens": 243, "output_tokens": 0, "cached_tokens": 0}


@pytest.mark.parametrize("adattatore,cfg", [(f.jev, CFG_JEV), (f.gemini_decision, CFG_GEM)])
def test_429_diventa_quota(adattatore, cfg):
    c = client(lambda req: httpx.Response(429, json={"error": "troppe"}))
    with pytest.raises(f.Quota):
        esegui(adattatore(c, cfg, "m", STATE, SPECS, 1.0))


def test_resource_exhausted_diventa_quota():
    c = client(lambda req: httpx.Response(503, json={"error": {"status": "RESOURCE_EXHAUSTED"}}))
    with pytest.raises(f.Quota):
        esegui(f.gemini_decision(c, CFG_GEM, "m", STATE, SPECS, 1.0))


def test_timeout():
    def handler(req):
        raise httpx.ReadTimeout("lento", request=req)
    with pytest.raises(f.Timeout):
        esegui(f.jev(client(handler), CFG_JEV, "jev-latest", STATE, SPECS, 0.7))


def test_errori_senza_stato_nel_messaggio():
    segreto = {"ticket": "SEGRETISSIMO-12345"}
    for risposta in (httpx.Response(400, json={"detail": "SEGRETISSIMO-12345"}), httpx.Response(500, text="x")):
        with pytest.raises(f.Errore) as e:
            esegui(f.jev(client(lambda req, r=risposta: r), CFG_JEV, "jev-latest", segreto, SPECS, 1.0))
        assert "SEGRETISSIMO" not in str(e.value)


def test_rete_e_json_rotto_sono_errore():
    def rete(req):
        raise httpx.ConnectError("giù", request=req)
    with pytest.raises(f.Errore):
        esegui(f.jev(client(rete), CFG_JEV, "jev-latest", STATE, SPECS, 1.0))
    with pytest.raises(f.Errore):
        esegui(f.jev(client(lambda req: httpx.Response(200, text="non json")), CFG_JEV, "jev-latest", STATE, SPECS, 1.0))
    with pytest.raises(f.Errore):
        esegui(f.gemini_decision(client(lambda req: httpx.Response(200, json={"answers": {}})), CFG_GEM, "m", STATE, SPECS, 1.0))


def test_non_adatto_chiave_gemini():
    specs = {"domanda con spazi": SPECS["refund"]}
    with pytest.raises(f.NonAdatto):
        esegui(f.gemini_decision(client(lambda r: httpx.Response(200)), CFG_GEM, "m", STATE, specs, 1.0))
    specs = {"x" * 65: SPECS["refund"]}
    with pytest.raises(f.NonAdatto):
        esegui(f.gemini_decision(client(lambda r: httpx.Response(200)), CFG_GEM, "m", STATE, specs, 1.0))


def test_non_adatto_troppe_opzioni_jev():
    # `_options` già rifiuta >26: si aggira per provare il controllo dell'adattatore.
    specs = {"q": ("choice", "?", [(f"o{i}", None) for i in range(27)])}
    with pytest.raises(f.NonAdatto):
        esegui(f.jev(client(lambda r: httpx.Response(200)), CFG_JEV, "jev-latest", STATE, specs, 1.0))


def test_senza_chiave_non_configurato(monkeypatch):
    monkeypatch.delenv("K_JEV")
    assert not f.configurato(CFG_JEV) and f.configurato(CFG_GEM)
    with pytest.raises(f.Errore):
        esegui(f.jev(client(lambda r: httpx.Response(200)), CFG_JEV, "jev-latest", STATE, SPECS, 1.0))


def test_jev_risposta_ricostruita_solo_domande_chieste():
    # Il corpo di Jev non passa intatto al client: solo le domande chieste e i campi noti (REVISIONE-F1 R2).
    corpo = json.loads((FIXTURE / "jev-riferimento.json").read_text())
    corpo["answers"]["refund"]["eco"] = "testo del fornitore"
    corpo["answers"]["estranea"] = {"type": "noul", "noul": 0.5}
    answers, _ = esegui(f.jev(client(lambda r: httpx.Response(200, json=corpo)), CFG_JEV, "jev-latest", STATE, SPECS, 1.0))
    assert set(answers) == set(SPECS)
    assert answers["refund"] == {"type": "noul", "noul": 0.99}


def test_jev_domanda_mancante_errore():
    corpo = json.loads((FIXTURE / "jev-riferimento.json").read_text())
    del corpo["answers"]["team"]
    with pytest.raises(f.Errore):
        esegui(f.jev(client(lambda r: httpx.Response(200, json=corpo)), CFG_JEV, "jev-latest", STATE, SPECS, 1.0))


@pytest.mark.parametrize("adattatore,cfg,fixture", [
    (f.jev, CFG_JEV, "jev-riferimento.json"), (f.gemini_decision, CFG_GEM, "gemini-riferimento.json")])
@pytest.mark.parametrize("guasto", ["nan", "choice", "stringa"])
def test_risposta_non_valida_errore(adattatore, cfg, fixture, guasto):
    # NaN/Infinity farebbero rispondere 500 (JSONResponse rifiuta i non finiti); una scelta fuori dalle
    # opzioni o un numero come stringa non sono una risposta del nostro formato (REVISIONE-F1 R2).
    testo = (FIXTURE / fixture).read_text()
    corpo = json.loads(testo)
    if guasto == "nan":
        corpo["answers"]["refund"]["noul"] = float("nan")
    elif guasto == "choice":
        corpo["answers"]["team"]["choice"] = "inventata"
    else:
        corpo["answers"]["urgency"]["score"] = "2"
    risposta = httpx.Response(200, content=json.dumps(corpo).encode(), headers={"content-type": "application/json"})
    with pytest.raises(f.Errore):
        esegui(adattatore(client(lambda r: risposta), cfg, "m", STATE, SPECS, 1.0))


@pytest.mark.parametrize("qid,campo,valore", [
    ("refund", "noul", 87),
    ("refund", "noul", -0.2),
    ("team", "confidence", 99.0),
    ("team", "probabilities", {}),
    ("team", "probabilities", {"billing": 99.0}),
    ("urgency", "probabilities", {}),
    ("urgency", "score", 7.0),
])
def test_risposta_fuori_scala_errore(qid, campo, valore):
    # Un valore in percentuale o una distribuzione vuota passerebbero per buoni invece di far ripiegare.
    corpo = json.loads((FIXTURE / "jev-riferimento.json").read_text())
    corpo["answers"][qid][campo] = valore
    with pytest.raises(f.Errore):
        esegui(f.jev(client(lambda r: httpx.Response(200, json=corpo)), CFG_JEV, "jev-latest", STATE, SPECS, 1.0))
