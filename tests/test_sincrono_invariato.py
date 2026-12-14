"""Il formato di POST /v1/systemone è congelato (docs/API.md): senza intestazioni nuove non cambia."""
import app as so

CORPO = {
    "state": {"ticket": "I was charged twice. Refund today."},
    "questions": {
        "refund": {"type": "noul", "instructions": "Does the customer request a refund?"},
        "department": {
            "type": "choice",
            "instructions": "Which team?",
            "criteria": {"billing": "Charges", "shipping": "Delivery", "other": None},
        },
        "urgency": {"type": "score", "instructions": "How urgent?", "criteria": ["can wait", "this week", "today"]},
    },
}


def test_risposta_ha_le_chiavi_di_oggi(client):
    r = client.post("/v1/systemone", json=CORPO)
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"model", "answers", "usage"}
    assert body["model"] == "decider-2b"
    assert set(body["usage"]) == {"input_tokens", "output_tokens", "cached_tokens", "backend", "latency_ms", "service_tier"}
    assert body["usage"]["backend"] == "native"
    assert body["usage"]["service_tier"] == "normal"
    assert body["usage"]["input_tokens"] == 42
    assert body["usage"]["cached_tokens"] == 133
    assert body["usage"]["output_tokens"] == 0


def test_forma_delle_tre_primitive(client):
    a = client.post("/v1/systemone", json=CORPO).json()["answers"]
    assert set(a) == {"refund", "department", "urgency"}
    assert set(a["refund"]) == {"type", "noul"}
    assert a["refund"]["noul"] == 0.75
    assert set(a["department"]) == {"type", "choice", "confidence", "probabilities"}
    assert a["department"]["choice"] == "billing"
    assert set(a["department"]["probabilities"]) == {"billing", "shipping", "other"}
    assert set(a["urgency"]) == {"type", "score", "confidence", "legend", "probabilities"}
    assert a["urgency"]["legend"] == {"0": "can wait", "1": "this week", "2": "today"}
    assert set(a["urgency"]["probabilities"]) == {"0", "1", "2"}


def test_alias_del_modello(client):
    r = client.post("/v1/systemone", json={**CORPO, "model": "decider"})
    assert r.status_code == 200
    assert r.json()["model"] == "decider"


def test_intestazione_estranea_non_cambia_nulla(client):
    r = client.post("/v1/systemone", json=CORPO, headers={"X-Altro": "1"})
    assert r.status_code == 200
    assert set(r.json()) == {"model", "answers", "usage"}


def test_400_body_non_json(client):
    r = client.post("/v1/systemone", content=b"non json", headers={"content-type": "application/json"})
    assert r.status_code == 400
    assert r.json() == {"error": "body JSON non valido"}


def test_400_body_non_oggetto(client):
    r = client.post("/v1/systemone", json=[1, 2])
    assert r.status_code == 400
    assert r.json() == {"error": "il body deve essere un oggetto JSON"}


def test_400_state_o_questions_mancanti(client):
    for corpo in ({"questions": CORPO["questions"]}, {"state": "x"}, {"state": "x", "questions": {}}):
        r = client.post("/v1/systemone", json=corpo)
        assert r.status_code == 400
        assert r.json() == {"error": "state e questions sono obbligatori"}


def test_400_modello_sconosciuto(client):
    r = client.post("/v1/systemone", json={**CORPO, "model": "nope"})
    assert r.status_code == 400
    assert "modello sconosciuto" in r.json()["error"]
    assert "decider-2b" in r.json()["error"]


def test_400_domanda_malformata(client):
    r = client.post("/v1/systemone", json={"state": "x", "questions": {"q": {"type": "strano"}}})
    assert r.status_code == 400
    assert "tipo non supportato" in r.json()["error"]
    r = client.post("/v1/systemone", json={"state": "x", "questions": {"q": {"type": "choice"}}})
    assert r.status_code == 400
    criteri = {f"o{i}": None for i in range(27)}
    r = client.post("/v1/systemone", json={"state": "x", "questions": {"q": {"type": "choice", "criteria": criteri}}})
    assert r.status_code == 400
    assert "massimo 26" in r.json()["error"]


def test_400_dal_motore_nativo(client, motore):
    motore.guasto = "http400"
    r = client.post("/v1/systemone", json=CORPO)
    assert r.status_code == 400
    assert r.json() == {"error": "stato oltre il contesto"}


def test_401_chiave_errata(client, monkeypatch):
    monkeypatch.setattr(so, "API_KEY", "segreta")
    assert client.post("/v1/systemone", json=CORPO).status_code == 401
    r = client.post("/v1/systemone", json=CORPO, headers={"Authorization": "Bearer sbagliata"})
    assert r.status_code == 401
    assert r.json() == {"error": "unauthorized"}
    r = client.post("/v1/systemone", json=CORPO, headers={"Authorization": "Bearer segreta"})
    assert r.status_code == 200


def test_502_backend_irraggiungibile(client, motore):
    # Motore giù -> ripiego su llama-swap, anch'esso giù (stesso trasporto finto): 502.
    motore.guasto = "irraggiungibile"
    r = client.post("/v1/systemone", json=CORPO)
    assert r.status_code == 502
    assert "backend non raggiungibile" in r.json()["error"]


def test_504_timeout_del_backend(client, motore):
    motore.guasto = "timeout"
    r = client.post("/v1/systemone", json=CORPO)
    assert r.status_code == 504
    assert r.json()["error"].startswith("timeout del backend dopo")


def test_health_degraded_senza_motore(client, motore):
    assert client.get("/health").json()["status"] == "ok"
    motore.guasto = "irraggiungibile"
    assert client.get("/health").json()["status"] == "degraded"
