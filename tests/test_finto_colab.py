"""`tests/finto-colab`: forme d'uscita della CLI 0.8.1 e guasti comandati."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from elephant_finto import SCHEMA, Elephant

RADICE = Path(__file__).resolve().parent.parent
FINTO = RADICE / "tests" / "finto-colab"
SVUOTA = RADICE / "services" / "colab-elephant" / "svuota.py"
AVVIO = RADICE / "services" / "colab-elephant" / "avvio.py"


@pytest.fixture
def colab(tmp_path):
    stato = tmp_path / "stato"

    def run(*args, guasto="", **env):
        e = {**os.environ, "FINTO_COLAB_STATO": str(stato), "FINTO_COLAB_GUASTO": guasto, **env}
        return subprocess.run([str(FINTO), *args], env=e, capture_output=True, text=True, timeout=60)

    run.stato = stato
    return run


def aperta(colab, nome="so-batch"):
    assert colab("new", "-s", nome, "--gpu", "T4").returncode == 0


def test_whoami(colab):
    r = colab("whoami")
    assert r.returncode == 0
    assert r.stdout.splitlines()[:4] == [
        "Auth provider: oauth2", "Email:         utente@example.com",
        "Audience:      finto.apps.googleusercontent.com", "Expires in:    59m"]
    assert "  - https://www.googleapis.com/auth/colaboratory" in r.stdout


def test_usage_e_sessioni_vuote(colab):
    assert colab("usage").stdout == "Current balance: 399.41 compute units\nUsage rate: 0.00/hr\nActive assignments: 0\n"
    assert colab("sessions").stdout == "[colab] No active sessions found on server.\n"


def test_new_sessions_usage_stop(colab):
    r = colab("new", "-s", "so-batch", "--gpu", "T4")
    assert r.stdout == "[colab] Creating session 'so-batch'...\n[colab] Session READY.\n"
    riga = colab("sessions").stdout.strip()
    assert riga.startswith("[so-batch] ") and riga.endswith("| Hardware: T4 | Shape: Standard | Variant: GPU")
    assert colab("usage").stdout.splitlines()[1:] == ["Usage rate: 1.32/hr", "Active assignments: 1"]
    r = colab("stop", "-s", "so-batch")
    assert r.stdout == "[colab] Stopping session 'so-batch'...\n[colab] Session terminated.\n"
    assert colab("sessions").stdout == "[colab] No active sessions found on server.\n"
    r = colab("stop", "-s", "so-batch")
    assert r.returncode == 1 and r.stderr == "[colab] Session 'so-batch' not found.\n"


def test_stop_all(colab):
    assert colab("stop", "--all").stdout == "[colab] No active sessions.\n"
    aperta(colab, "a")
    aperta(colab, "b")
    assert colab("stop", "--all").stdout.endswith("[colab] Stopped 2 session(s).\n")
    assert colab("sessions").stdout.startswith("[colab] No active")
    assert colab("stop", "--all", "-s", "a").returncode == 2


def test_senza_sessione_errori_della_cli(colab):
    r = colab("ls")
    assert r.returncode == 1 and "No active sessions found. Create one with 'colab new'." in r.stdout
    aperta(colab, "a")
    aperta(colab, "b")
    assert "Multiple active sessions found. Specify one with -s: a, b" in colab("ls").stdout


def test_upload_ls_download(colab, tmp_path):
    aperta(colab)
    f = tmp_path / "lotto-1.jsonl"
    f.write_text("riga\n")
    r = colab("upload", "-s", "so-batch", str(f), "/content/elephant/lotto-1.jsonl")
    assert r.returncode == 1 and r.stdout.startswith("[colab] Upload failed: 500")  # dl-34: cartella che non c'è
    (colab.stato / "vm" / "so-batch" / "content" / "elephant").mkdir()  # sulla VM la crea `avvio.py`
    r = colab("upload", "-s", "so-batch", str(f), "/content/elephant/lotto-1.jsonl")
    assert r.stdout == f"[colab] Uploaded '{f}' to '/content/elephant/lotto-1.jsonl'\n"
    assert colab("ls", "-s", "so-batch", "/content/elephant").stdout == "lotto-1.jsonl\n"
    assert colab("ls", "-s", "so-batch").stdout == "elephant/\n"
    dest = tmp_path / "giu" / "x.jsonl"
    r = colab("download", "-s", "so-batch", "/content/elephant/lotto-1.jsonl", str(dest))
    assert r.returncode == 0 and dest.read_text() == "riga\n"
    assert colab("download", "-s", "so-batch", "/content/elephant/manca", str(dest)).returncode == 1
    r = colab("upload", "-s", "so-batch", str(tmp_path / "nonce"), "/content/x")
    assert r.returncode == 1 and r.stdout.startswith("[colab] Local file ")
    assert colab("ls", "-s", "so-batch", "/content/nonce").returncode == 1


def test_exec_avvio_scrive_pronto(colab):
    aperta(colab)
    assert "PRONTO" not in colab("ls", "-s", "so-batch", "/content/elephant").stdout
    assert colab("exec", "-s", "so-batch", "--timeout", "0", "-f", str(AVVIO)).returncode == 0
    assert "PRONTO" in colab("ls", "-s", "so-batch", "/content/elephant").stdout


def test_exec_svuota_in_pipeline_completa(colab, tmp_path):
    server = Elephant()
    try:
        aperta(colab)
        lotto = tmp_path / "lotto-1.jsonl"
        lotto.write_text("".join(json.dumps({"item_id": f"i{i}", "state": "x", "questions": SCHEMA}) + "\n" for i in range(5)))
        (colab.stato / "vm" / "so-batch" / "content" / "elephant").mkdir()  # sulla VM la crea `avvio.py`
        colab("upload", "-s", "so-batch", str(lotto), "/content/elephant/lotto-1.jsonl")
        r = colab("exec", "-s", "so-batch", "--env", "LOTTO=1", "-f", str(SVUOTA), ELEPHANT_URL=server.url)
        assert r.returncode == 0, r.stderr
        assert "FATTO-1" in colab("ls", "-s", "so-batch", "/content/elephant").stdout
        dest = tmp_path / "esiti.jsonl"
        colab("download", "-s", "so-batch", "/content/elephant/esiti-1.jsonl", str(dest))
        assert len(dest.read_text().splitlines()) == 5
    finally:
        server.chiudi()


def test_guasto_token(colab):
    r = colab("whoami", guasto="token")
    assert r.returncode == 1 and r.stderr.startswith("[colab] whoami: tokeninfo returned HTTP 400")
    r = colab("usage", guasto="token")
    assert r.returncode == 1 and "To authorize colab-cli" in r.stderr and r.stdout == ""


def test_guasto_gpu(colab):
    r = colab("new", "-s", "so-batch", "--gpu", "T4", guasto="gpu")
    assert r.returncode == 1 and "HTTP 503 while allocating T4" in r.stderr
    assert colab("sessions").stdout.startswith("[colab] No active")


def test_guasto_cu(colab):
    r = colab("usage", guasto="cu")
    assert r.returncode == 0 and r.stdout.startswith("Current balance: 0.00 compute units")


def test_guasto_caduta_exec_perde_la_connessione_ma_la_vm_lavora(colab):
    aperta(colab)
    r = colab("exec", "-s", "so-batch", "-f", str(AVVIO), guasto="caduta")
    assert r.returncode == 1 and r.stderr.rstrip().endswith("RuntimeError: Connection was lost.")
    assert "PRONTO" in colab("ls", "-s", "so-batch", "/content/elephant").stdout


def test_guasto_stop_lascia_la_sessione(colab):
    aperta(colab)
    r = colab("stop", "-s", "so-batch", guasto="stop")
    assert r.returncode == 1
    assert colab("sessions").stdout.startswith("[so-batch] ")
    assert colab("stop", "--all", guasto="stop").returncode == 1
    assert colab("stop", "--all").returncode == 0  # senza guasto si chiude


def test_chiamate_registrate(colab):
    colab("whoami")
    colab("usage")
    assert (colab.stato / "chiamate.log").read_text().splitlines() == ["whoami", "usage"]


def test_sessioni_mai_a_metà(colab):
    """Chi ha il file aperto mentre la CLI scrive legge lo stato di prima, intero: riscriverlo sul posto lo svuotava."""
    aperta(colab)
    with open(colab.stato / "sessioni.json", encoding="utf-8") as f:
        assert colab("stop", "-s", "so-batch").returncode == 0
        assert "so-batch" in json.load(f)
    assert json.loads((colab.stato / "sessioni.json").read_text()) == {}
