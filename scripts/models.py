#!/usr/bin/env python3
"""Catalogo modelli: render della config llama-swap, list, pull dei GGUF.

Uso:
    models.py render            # genera config/rendered/llama-swap.yaml + models.json + livelli.json
    models.py list              # elenca i modelli del catalogo
    models.py pull <id>         # scarica i pesi di un modello in models/<id>/
    models.py pull-all          # scarica tutti i modelli
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

import yaml
from jinja2 import Environment, FileSystemLoader

from livelli_config import render_livelli, scrivi_atomico

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "config" / "models.yaml"
TEMPLATES = ROOT / "templates"
OUT_DIR = ROOT / "config" / "rendered"
MODELS_DIR = ROOT / "models"


def load_catalog() -> dict:
    with CATALOG.open() as fh:
        data = yaml.safe_load(fh)
    defaults = data.get("defaults", {})
    runtime = data["runtime"]
    seen_ids: set[str] = set()
    seen_aliases: set[str] = set()
    merged = []
    for m in data["models"]:
        mid = m["id"]
        if mid in seen_ids:
            raise SystemExit(f"id duplicato nel catalogo: {mid}")
        seen_ids.add(mid)
        for key in ("threads", "ctx", "parallel", "ttl", "n_predict", "decision_temperature"):
            m.setdefault(key, defaults[key])
        m.setdefault("aliases", [])
        m.setdefault("resident", False)
        m.setdefault("mmap", True)
        if m["resident"]:
            # Residente = mai scaricato per inattività.
            m["ttl"] = 0
        for alias in m["aliases"]:
            if alias in seen_aliases:
                raise SystemExit(f"alias duplicato nel catalogo: {alias}")
            seen_aliases.add(alias)
        m["cmd"] = _build_cmd(runtime, m)
        merged.append(m)
    return {"runtime": runtime, "models": merged}


def _build_cmd(runtime: dict, m: dict) -> str:
    args = [
        runtime["llama_server"],
        f"--model {runtime['models_dir']}/{m['id']}/{m['hf_file']}",
        f"--alias {m['id']}",
        "--host 127.0.0.1",
        "--port ${PORT}",
        f"--ctx-size {m['ctx']}",
        f"--parallel {m['parallel']}",
        f"--threads {m['threads']}",
        f"--threads-batch {m['threads']}",
        f"--n-predict {m['n_predict']}",
    ]
    if m["kind"] == "chat":
        args.append("--jinja")
    if not m["mmap"]:
        args.append("--load-mode none")
    return "\n".join("      " + arg for arg in args)


def render(catalog: dict) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES)),
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )
    text = env.get_template("llama-swap.yaml.j2").render(**catalog)
    # `-watch-config` interroga mtime e dimensione del percorso (non inotify): vede il file sostituito con rename.
    scrivi_atomico(OUT_DIR / "llama-swap.yaml", text)
    scrivi_atomico(OUT_DIR / "models.json", json.dumps(catalog, indent=2) + "\n")
    print(f"[render] {OUT_DIR/'llama-swap.yaml'} ({len(catalog['models'])} modelli)")


def by_id(catalog: dict, mid: str) -> dict:
    for m in catalog["models"]:
        if m["id"] == mid:
            return m
    raise SystemExit(f"modello '{mid}' non presente nel catalogo")


def _remote_size(url: str, token: str | None) -> int | None:
    req = urllib.request.Request(url, method="HEAD")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            length = resp.headers.get("Content-Length")
            return int(length) if length else None
    except Exception:
        return None


def pull(mid: str) -> None:
    catalog = load_catalog()
    m = by_id(catalog, mid)
    dest_dir = MODELS_DIR / mid
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / m["hf_file"]
    token = os.getenv("HF_TOKEN")
    url = f"https://huggingface.co/{m['hf_repo']}/resolve/main/{m['hf_file']}"
    expected = _remote_size(url, token)
    local = dest.stat().st_size if dest.exists() else 0
    if local > 0 and (expected is None or local == expected):
        print(f"[pull] {mid}: già presente ({dest})")
        return
    print(f"[pull] {mid}: {url}")
    # Il nome finale compare solo a scarico finito: un file a metà non si distingue se la HEAD non risponde.
    # Un `dest` di misura diversa resta al suo posto (può essere in uso) finché quello nuovo non è intero.
    parziale = dest.with_name(dest.name + ".parz")
    if expected is not None and parziale.exists() and parziale.stat().st_size > expected:
        parziale.unlink()   # avanzo di una versione più grande: `-C -` fallirebbe a ogni pull
    if not (parziale.exists() and parziale.stat().st_size == expected):
        cmd = ["curl", "-L", "--fail", "--retry", "3", "--retry-delay", "5", "-C", "-", "-o", str(parziale), url]
        if token:
            cmd += ["-H", "@-"]   # l'intestazione da stdin: fuori da `ps` e dal testo dell'errore
        subprocess.run(cmd, check=True, text=True, input=f"Authorization: Bearer {token}\n" if token else None)
    parziale.replace(dest)
    print(f"[pull] {mid}: completato ({dest})")


def cmd_list() -> None:
    catalog = load_catalog()
    for m in catalog["models"]:
        present = (MODELS_DIR / m["id"] / m["hf_file"]).exists()
        mark = "ok" if present else "--"
        aliases = ",".join(m["aliases"]) or "-"
        print(f"[{mark}] {m['id']:<15} {m['kind']:<9} aliases={aliases:<18} {m['hf_file']}")


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    action = sys.argv[1]
    if action == "render":
        render(load_catalog())
        render_livelli(OUT_DIR)
    elif action == "list":
        cmd_list()
    elif action == "pull":
        if len(sys.argv) != 3:
            raise SystemExit("uso: models.py pull <id>")
        pull(sys.argv[2])
    elif action == "pull-all":
        for m in load_catalog()["models"]:
            pull(m["id"])
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
