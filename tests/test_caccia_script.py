"""Difetti degli script trovati per prova avversaria: finti `curl` in cartella temporanea, nessuna rete."""
import json
import shutil
import subprocess
import sys
import traceback
from pathlib import Path

import pytest

RADICE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RADICE / "scripts"))

import models  # noqa: E402

CATALOGO = {"models": [{"id": "m", "hf_repo": "r/x", "hf_file": "m.gguf"}]}


@pytest.fixture
def pesi(tmp_path, monkeypatch):
    monkeypatch.setattr(models, "MODELS_DIR", tmp_path / "models")
    monkeypatch.setattr(models, "load_catalog", lambda: CATALOGO)
    monkeypatch.setattr(models, "_remote_size", lambda *_: None)   # HEAD fallita: dimensione ignota
    monkeypatch.delenv("HF_TOKEN", raising=False)
    return tmp_path / "models" / "m" / "m.gguf"


def curl_finto(tmp_path, monkeypatch, *, esce: int, scrive: str = "meta", remoto: int = 10**9):
    """Sostituisce `curl`: scrive nel file di `-o` (in coda, come `-C -`) e le intestazioni ricevute, poi esce.
    Se il file di `-o` è più lungo del file remoto (`remoto` byte) la ripresa è rifiutata, come un 416."""
    script = tmp_path / "curl"
    script.write_text(f"""#!{sys.executable}
import os, sys
a = sys.argv[1:]
o = a[a.index("-o") + 1]
if os.path.exists(o) and os.path.getsize(o) > {remoto}:
    sys.exit(22)
with open(a[a.index("-o") + 1], "a") as f:
    f.write({scrive!r})
if "@-" in a:
    open({str(tmp_path / "intestazioni")!r}, "w").write(sys.stdin.read())
sys.exit({esce})
""")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))   # ermetico: l'unico curl raggiungibile è il finto


def test_scarico_interrotto_non_lascia_un_modello_a_meta(tmp_path, monkeypatch, pesi):
    curl_finto(tmp_path, monkeypatch, esce=18)
    with pytest.raises(subprocess.CalledProcessError):
        models.pull("m")
    assert not pesi.exists()
    curl_finto(tmp_path, monkeypatch, esce=0, scrive="+resto")
    models.pull("m")                      # riprende da dove si era fermato
    assert pesi.read_text() == "meta+resto"


def test_file_di_misura_diversa_viene_sostituito_scaricando_a_parte(tmp_path, monkeypatch, pesi):
    pesi.parent.mkdir(parents=True)
    pesi.write_text("meta")
    monkeypatch.setattr(models, "_remote_size", lambda *_: 6)
    curl_finto(tmp_path, monkeypatch, esce=0, scrive="intero", remoto=6)
    models.pull("m")
    assert pesi.read_text() == "intero"


def test_scarico_fallito_non_toglie_il_modello_in_uso(tmp_path, monkeypatch, pesi):
    """File remoto ripubblicato più piccolo e rete che cade: il modello di prima resta dov'è."""
    pesi.parent.mkdir(parents=True)
    pesi.write_text("modello in uso")
    monkeypatch.setattr(models, "_remote_size", lambda *_: 6)
    curl_finto(tmp_path, monkeypatch, esce=18, remoto=6)
    with pytest.raises(subprocess.CalledProcessError):
        models.pull("m")
    assert pesi.read_text() == "modello in uso"


def test_parziale_piu_lungo_del_file_remoto_non_blocca_i_pull(tmp_path, monkeypatch, pesi):
    pesi.parent.mkdir(parents=True)
    pesi.with_name("m.gguf.parz").write_text("avanzo di una versione più grande")
    monkeypatch.setattr(models, "_remote_size", lambda *_: 6)
    curl_finto(tmp_path, monkeypatch, esce=0, scrive="intero", remoto=6)
    models.pull("m")
    assert pesi.read_text() == "intero"


def test_token_hugging_face_fuori_da_argomenti_ed_errore(tmp_path, monkeypatch, pesi):
    token = "hf_" + "t" * 34
    monkeypatch.setenv("HF_TOKEN", token)   # ermetico: token finto costruito dalla prova
    curl_finto(tmp_path, monkeypatch, esce=22)
    with pytest.raises(subprocess.CalledProcessError) as errore:
        models.pull("m")
    assert token not in "".join(traceback.format_exception(errore.value))
    assert token in (tmp_path / "intestazioni").read_text()


@pytest.mark.parametrize("nome", ["llama-swap.yaml", "models.json"])
def test_render_interrotto_lascia_il_catalogo_precedente(tmp_path, monkeypatch, nome):
    monkeypatch.setattr(models, "OUT_DIR", tmp_path)
    catalogo = models.load_catalog()
    models.render(catalogo)
    prima = (tmp_path / nome).read_text()
    scrivi = Path.write_text

    def disco_pieno(percorso, testo, *a, **kw):
        if percorso.name.startswith(nome):
            scrivi(percorso, testo[:20])
            raise OSError(28, "No space left on device")
        return scrivi(percorso, testo, *a, **kw)

    monkeypatch.setattr(Path, "write_text", disco_pieno)
    with pytest.raises(OSError):
        models.render(catalogo)
    assert (tmp_path / nome).read_text() == prima


def test_guardia_pubblico_non_passa_se_non_puo_leggere_i_file(tmp_path):
    """Fuori da un repo git (il tarball di `make export`) non controlla niente: non deve dire «ok»."""
    (tmp_path / "scripts" / "agent").mkdir(parents=True)
    shutil.copy(RADICE / "scripts" / "agent" / "pubblico.sh", tmp_path / "scripts" / "agent")
    r = subprocess.run(["bash", str(tmp_path / "scripts" / "agent" / "pubblico.sh")], capture_output=True, text=True,
                       timeout=60)
    assert r.returncode != 0 and "ok" not in r.stdout.split()
