import copy
import json
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import livelli_config as lc  # noqa: E402


@pytest.fixture
def base():
    return yaml.safe_load(lc.SOURCE.read_text())


def scrivi(tmp_path, cfg):
    p = tmp_path / "livelli.yaml"
    p.write_text(yaml.safe_dump(cfg))
    return p


def test_file_vero_e_valido():
    cfg = lc.load_livelli()
    assert cfg["urgente"]["catena"][0] == "gemini-decision-1"


def test_resa_scrive_json(tmp_path):
    dest = lc.render_livelli(tmp_path / "out")
    assert json.loads(dest.read_text())["urgente"]["catena"] == ["gemini-decision-1", "jev-latest"]


def test_manca_catena(tmp_path, base):
    del base["urgente"]["catena"]
    with pytest.raises(SystemExit, match="urgente.catena"):
        lc.load_livelli(scrivi(tmp_path, base))
    base["urgente"]["catena"] = []
    with pytest.raises(SystemExit, match="urgente.catena"):
        lc.load_livelli(scrivi(tmp_path, base))


def test_catena_con_fornitore_sconosciuto(tmp_path, base):
    base["urgente"]["catena"].append("fantasma")
    with pytest.raises(SystemExit, match="fantasma"):
        lc.load_livelli(scrivi(tmp_path, base))


@pytest.mark.parametrize("campo,valore", [
    ("urgente.budget_ms", 5),
    ("batch.scadenza_s", 60),
    ("colab.max_min", 500),
    ("colab.lotto", 0),
    ("batch.carico_max", "otto"),
])
def test_numero_fuori_intervallo(tmp_path, base, campo, valore):
    cfg = copy.deepcopy(base)
    sezione, nome = campo.split(".")
    cfg[sezione][nome] = valore
    with pytest.raises(SystemExit, match=campo.replace(".", r"\.")):
        lc.load_livelli(scrivi(tmp_path, cfg))


def test_numero_mancante(tmp_path, base):
    del base["colab"]["cu_min"]
    with pytest.raises(SystemExit, match=r"colab\.cu_min"):
        lc.load_livelli(scrivi(tmp_path, base))


def test_fornitore_senza_chiave_env(tmp_path, base):
    del base["fornitori"]["jev-latest"]["chiave_env"]
    with pytest.raises(SystemExit, match=r"jev-latest\.chiave_env"):
        lc.load_livelli(scrivi(tmp_path, base))


def test_orario_malformato(tmp_path, base):
    base["colab"]["finestra_utc"] = "4 di mattina"
    with pytest.raises(SystemExit, match="finestra_utc"):
        lc.load_livelli(scrivi(tmp_path, base))
