"""Politica dei livelli: lettura e convalida di config/livelli.yaml (la resa in JSON la lancia models.py)."""
from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "config" / "livelli.yaml"
TIPI_FORNITORE = {"gemini_decision", "jev"}

# campo -> (minimo, massimo); i campi sono cercati come "sezione.campo"
INTERVALLI = {
    "urgente.budget_ms": (100, 10_000),
    "urgente.tentativo_ms": (50, 10_000),
    "batch.scadenza_s": (3600, 604_800),
    "batch.esiti_giorni": (1, 30),
    "batch.carico_max": (0.5, 64),
    "colab.max_min": (1, 120),
    "colab.lotto": (1, 5000),
    "colab.cu_min": (0, 1000),
    "colab.cu_avviso": (0, 1000),
}


def _numero(cfg: dict, campo: str):
    sezione, nome = campo.split(".")
    valore = (cfg.get(sezione) or {}).get(nome)
    if valore is None:
        raise SystemExit(f"livelli.yaml: manca {campo}")
    if isinstance(valore, bool) or not isinstance(valore, (int, float)):
        raise SystemExit(f"livelli.yaml: {campo} deve essere un numero (trovato {valore!r})")
    lo, hi = INTERVALLI[campo]
    if not lo <= valore <= hi:
        raise SystemExit(f"livelli.yaml: {campo} = {valore} fuori intervallo [{lo}, {hi}]")
    return valore


def _fornitore(nome: str, f: object) -> None:
    if not isinstance(f, dict):
        raise SystemExit(f"livelli.yaml: fornitori.{nome} deve essere una mappa")
    if f.get("tipo") not in TIPI_FORNITORE:
        raise SystemExit(f"livelli.yaml: fornitori.{nome}.tipo deve essere uno di {sorted(TIPI_FORNITORE)}")
    for campo in ("base", "chiave_env"):
        if not isinstance(f.get(campo), str) or not f[campo]:
            raise SystemExit(f"livelli.yaml: manca fornitori.{nome}.{campo}")
    for campo in ("rpm", "rpd", "tpm"):
        if campo in f and (isinstance(f[campo], bool) or not isinstance(f[campo], int) or f[campo] <= 0):
            raise SystemExit(f"livelli.yaml: fornitori.{nome}.{campo} deve essere un intero positivo")


def load_livelli(path: Path = SOURCE) -> dict:
    cfg = yaml.safe_load(path.read_text())
    if not isinstance(cfg, dict):
        raise SystemExit("livelli.yaml: deve essere una mappa")
    catena = (cfg.get("urgente") or {}).get("catena")
    if not isinstance(catena, list) or not catena:
        raise SystemExit("livelli.yaml: manca urgente.catena (lista non vuota)")
    fornitori = cfg.get("fornitori")
    if not isinstance(fornitori, dict) or not fornitori:
        raise SystemExit("livelli.yaml: manca fornitori")
    for nome, f in fornitori.items():
        _fornitore(nome, f)
    for nome in catena:
        if nome not in fornitori:
            raise SystemExit(f"livelli.yaml: urgente.catena nomina '{nome}', che non è in fornitori")
    for campo in INTERVALLI:
        _numero(cfg, campo)
    if cfg["urgente"]["tentativo_ms"] > cfg["urgente"]["budget_ms"]:
        raise SystemExit("livelli.yaml: urgente.tentativo_ms non può superare urgente.budget_ms")
    if cfg["colab"]["cu_avviso"] < cfg["colab"]["cu_min"]:
        raise SystemExit("livelli.yaml: colab.cu_avviso non può essere sotto colab.cu_min")
    if not isinstance(cfg["batch"].get("modello"), str) or not cfg["batch"]["modello"]:
        raise SystemExit("livelli.yaml: manca batch.modello")
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(cfg["colab"].get("finestra_utc", ""))):
        raise SystemExit("livelli.yaml: colab.finestra_utc deve essere HH:MM")
    return cfg


def scrivi_atomico(percorso: Path, testo: str) -> None:
    """Chi legge (system-one a ogni richiesta, llama-swap a ogni modifica) vede il file vecchio o quello nuovo, mai uno a metà."""
    tmp = percorso.with_name(percorso.name + ".tmp")
    tmp.write_text(testo)
    tmp.replace(percorso)


def render_livelli(out_dir: Path, path: Path = SOURCE) -> Path:
    cfg = load_livelli(path)
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / "livelli.json"
    scrivi_atomico(dest, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
    print(f"[render] {dest} (urgente: {' -> '.join(cfg['urgente']['catena'])})")
    return dest
