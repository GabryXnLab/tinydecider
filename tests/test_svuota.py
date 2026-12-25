"""`svuota.py` (gira nella VM) contro un server HTTP finto che imita llama-server."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from elephant_finto import SCHEMA, Elephant

RADICE = Path(__file__).resolve().parent.parent
SVUOTA = RADICE / "services" / "colab-elephant" / "svuota.py"
sys.path.insert(0, str(RADICE / "services" / "colab-elephant"))
import svuota  # noqa: E402


@pytest.fixture
def server():
    s = Elephant()
    yield s
    s.chiudi()


@pytest.fixture
def base(tmp_path, server, monkeypatch):
    monkeypatch.setattr(svuota, "BASE", str(tmp_path))
    monkeypatch.setattr(svuota, "URL", server.url)
    return tmp_path


def scrivi(percorso, righe):
    Path(percorso).write_text("".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in righe))


def elemento(i, state="testo normale"):
    return {"item_id": f"i{i}", "state": state, "questions": SCHEMA}


def leggi(percorso):
    return [json.loads(r) for r in Path(percorso).read_text().splitlines()]


def test_lotto_scrive_un_esito_per_elemento_e_fatto(base, server):
    scrivi(base / "lotto-3.jsonl", [elemento(i) for i in range(10)])
    assert svuota.lotto("3") == 0
    esiti = leggi(base / "esiti-3.jsonl")
    assert sorted(e["item_id"] for e in esiti) == sorted(f"i{i}" for i in range(10))
    assert all(e["response"]["answers"]["team"]["choice"] == "billing" for e in esiti)
    assert json.loads((base / "FATTO-3").read_text()) == {"elementi": 10, "errori": 0}
    assert not (base / "FATTO-3.parz").exists()


def test_richieste_concorrenti_al_massimo_quattro(base, server):
    scrivi(base / "lotto-1.jsonl", [elemento(i) for i in range(16)])
    svuota.lotto("1")
    assert server.attive_max == 4


def test_errore_per_elemento_non_ferma_il_lotto(base, server):
    scrivi(base / "lotto-1.jsonl", [elemento(0), elemento(1, "ERRORE"), elemento(2, "VUOTA"), elemento(3)])
    svuota.lotto("1")
    per_id = {e["item_id"]: e for e in leggi(base / "esiti-1.jsonl")}
    assert "response" in per_id["i0"] and "response" in per_id["i3"]
    assert per_id["i1"]["error"].startswith("HTTP 500") and "response" not in per_id["i1"]
    assert "answers" in per_id["i2"]["error"]
    assert json.loads((base / "FATTO-1").read_text()) == {"elementi": 4, "errori": 2}


def test_server_irraggiungibile_errore_per_ogni_elemento(base, server, monkeypatch):
    monkeypatch.setattr(svuota, "URL", "http://127.0.0.1:9/v1/systemone")
    scrivi(base / "lotto-1.jsonl", [elemento(0), elemento(1)])
    svuota.lotto("1")
    assert all("error" in e for e in leggi(base / "esiti-1.jsonl"))
    assert (base / "FATTO-1").exists()


def test_riga_non_valida_saltata(base, server):
    scrivi(base / "lotto-1.jsonl", [elemento(0), "non json", {"item_id": "x"}, "", elemento(1)])
    svuota.lotto("1")
    assert len(leggi(base / "esiti-1.jsonl")) == 2


def test_corpo_inviato_senza_item_id(base, server):
    scrivi(base / "lotto-1.jsonl", [elemento(0)])
    svuota.lotto("1")
    assert server.richieste == [{"state": "testo normale", "questions": SCHEMA}]


def caso(i, atteso):
    return {**elemento(i), "expected": atteso}


def test_canarino_conta_i_casi_giusti(base, server):
    scrivi(base / "canarino.jsonl", [
        caso(0, {"refund": True, "team": "billing", "urgency": 1}),
        caso(1, {"refund": False}),                       # sbagliato: il finto dice sì
        caso(2, {"team": "billing"}),
        caso(3, {"team": "shipping"}),                    # sbagliato
        caso(4, {"urgency": 2}),                          # sbagliato
        caso(5, {"refund": True}),
    ])
    assert svuota.canarino() == 0
    assert json.loads((base / "CANARINO").read_text()) == {"giusti": 3, "totale": 6}
    assert not list(base.glob("esiti-*"))


def test_canarino_errore_di_un_caso_e_un_caso_sbagliato(base, server):
    scrivi(base / "canarino.jsonl", [caso(0, {"refund": True}), {**caso(1, {"refund": True}), "state": "ERRORE"}])
    svuota.canarino()
    assert json.loads((base / "CANARINO").read_text()) == {"giusti": 1, "totale": 2}


def test_da_riga_di_comando_con_variabili_come_colab_exec(tmp_path, server):
    scrivi(tmp_path / "lotto-7.jsonl", [elemento(0), elemento(1)])
    env = {**os.environ, "ELEPHANT_BASE": str(tmp_path), "ELEPHANT_URL": server.url}
    r = subprocess.run([sys.executable, str(SVUOTA), "7"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "FATTO-7").exists()
    scrivi(tmp_path / "canarino.jsonl", [caso(0, {"refund": True})])
    r = subprocess.run([sys.executable, str(SVUOTA)], env={**env, "CANARINO": "1"}, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert json.loads((tmp_path / "CANARINO").read_text()) == {"giusti": 1, "totale": 1}
    r = subprocess.run([sys.executable, str(SVUOTA)], env=env, capture_output=True, text=True)
    assert r.returncode != 0 and "uso:" in r.stderr


# --- dl-33 (REVISIONE-F3)

def test_nel_kernel_decidono_le_variabili(tmp_path, server):
    """R4: `colab exec` fa girare il file nel kernel della VM: `sys.argv` è quello del kernel e le `--env` di un exec
    restano per i seguenti. `finestra.py` passa sempre `CANARINO` e `LOTTO`."""
    scrivi(tmp_path / "lotto-2.jsonl", [elemento(0)])
    kernel = [sys.executable, str(SVUOTA), "-f", "/root/.local/share/jupyter/runtime/kernel-x.json"]
    env = {**os.environ, "ELEPHANT_BASE": str(tmp_path), "ELEPHANT_URL": server.url, "CANARINO": "0", "LOTTO": "2"}
    r = subprocess.run(kernel, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "FATTO-2").exists() and not (tmp_path / "CANARINO").exists()


def test_lotto_che_fallisce_scrive_errore(tmp_path, server):
    """R5: un lotto che solleva scrive `ERRORE-N` (la finestra non aspetta il tetto per niente)."""
    env = {**os.environ, "ELEPHANT_BASE": str(tmp_path), "ELEPHANT_URL": server.url, "CANARINO": "0", "LOTTO": "9"}
    r = subprocess.run([sys.executable, str(SVUOTA)], env=env, capture_output=True, text=True)
    assert r.returncode != 0
    assert (tmp_path / "ERRORE-9").read_text().startswith("FileNotFoundError")
    assert not (tmp_path / "FATTO-9").exists()


# --- dl-35 (MISURE §Margini)

def test_elemento_in_timeout_ritentato_una_volta(base, server, monkeypatch):
    """Il terzo elemento del lotto va in timeout al primo tentativo (come in dl-34) e riesce al secondo."""
    monkeypatch.setattr(svuota, "TIMEOUT", 0.3)
    scrivi(base / "lotto-1.jsonl", [elemento(0), elemento(1), elemento(2, "LENTA"), elemento(3), elemento(4)])
    svuota.lotto("1")
    esiti = leggi(base / "esiti-1.jsonl")
    assert all("response" in e for e in esiti) and len(esiti) == 5
    assert json.loads((base / "FATTO-1").read_text()) == {"elementi": 5, "errori": 0}
    assert sum(r["state"] == "LENTA" for r in server.richieste) == 2


def test_secondo_timeout_ferma_i_nuovi_tentativi(base, server, monkeypatch):
    """Server che non risponde più: un solo nuovo tentativo in timeout, gli altri falliti restano `error` subito."""
    monkeypatch.setattr(svuota, "TIMEOUT", 0.3)
    scrivi(base / "lotto-1.jsonl", [elemento(0, "SEMPRE-LENTA a"), elemento(1, "SEMPRE-LENTA b"), elemento(2)])
    svuota.lotto("1")
    per_id = {e["item_id"]: e for e in leggi(base / "esiti-1.jsonl")}
    assert per_id["i0"]["error"].startswith("TimeoutError") and per_id["i1"]["error"].startswith("TimeoutError")
    assert "response" in per_id["i2"]
    assert [r["state"] for r in server.richieste].count("SEMPRE-LENTA a") == 2
    assert [r["state"] for r in server.richieste].count("SEMPRE-LENTA b") == 1


# --- caccia alla finestra


def test_canarino_compare_solo_intero(base, server, monkeypatch):
    """Morte (o lettura della finestra) a metà scrittura: `CANARINO` non deve esistere a metà."""
    scrivi(base / "canarino.jsonl", [{**elemento(0), "expected": {"refund": True}}])

    def a_meta(obj, f, **kw):
        f.write('{"giu')
        raise OSError("disco pieno")

    monkeypatch.setattr(svuota.json, "dump", a_meta)
    with pytest.raises(OSError):
        svuota.canarino()
    assert not (base / "CANARINO").exists()
