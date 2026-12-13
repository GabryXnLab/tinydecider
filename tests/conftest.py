"""Banco di prova di System One: motore nativo finto, catalogo finto, client dell'app."""
import json
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

RADICE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RADICE / "services" / "system-one"))

import app as so  # noqa: E402


class MotoreFinto:
    """Imita `decision-engine`: `POST /score` e `GET /health`. `guasto` pilota gli errori."""

    def __init__(self):
        self.guasto = None  # None | "irraggiungibile" | "timeout" | "http500" | "http400"
        self.richieste: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.guasto == "timeout":
            raise httpx.ReadTimeout("finto", request=request)
        if self.guasto == "irraggiungibile":
            raise httpx.ConnectError("finto", request=request)
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/score":
            body = json.loads(request.content)
            self.richieste.append(body)
            if self.guasto == "http500":
                return httpx.Response(500, text="boom")
            if self.guasto == "http400":
                return httpx.Response(400, json={"error": "stato oltre il contesto"})
            probs = []
            for q in body["questions"]:
                p = [0.0] * len(q["options"])
                p[0], p[-1] = 0.75, 0.25
                probs.append(p)
            return httpx.Response(200, json={
                "probabilities": probs,
                "usage": {"input_tokens": 42, "cached_tokens": 133},
            })
        return httpx.Response(404)


@pytest.fixture
def motore():
    return MotoreFinto()


@pytest.fixture
def catalogo(tmp_path):
    path = tmp_path / "models.json"
    path.write_text(json.dumps({"models": [{
        "id": "decider-2b",
        "aliases": ["decider"],
        "backend": "native",
        "prompt_template": "decider",
        "native": {"layout": "schema_first", "temperature": 1.0},
    }]}))
    return path


@pytest.fixture
def client(monkeypatch, motore, catalogo):
    monkeypatch.setattr(so, "CATALOG_JSON", catalogo)
    monkeypatch.setattr(so, "API_KEY", "")
    monkeypatch.setattr(so, "_client", httpx.AsyncClient(transport=httpx.MockTransport(motore)))
    with TestClient(so.app) as c:
        yield c
