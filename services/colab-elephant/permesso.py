#!/usr/bin/env python3
"""Permesso condiviso delle sessioni Colab: chi apre una VM sullo stesso account la dichiara qui, e `stato.py` e
`finestra.py` non la fermano. Formato e regole di validità: README, «Permesso delle sessioni». Solo libreria standard.

    permesso.py concedi --sessione NOME --minuti N (--unita NOME.service | --pid PID)
    permesso.py togli --sessione NOME

Il file è `~/.local/state/colab/permesso.json` (per le prove: `COLAB_PERMESSO_JSON`).
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Niente `?` (è il nome che `colab sessions` dà alle assegnazioni note solo al server) né `-` iniziale (opzione).
NOME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
UNITA = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@:\\-]*")


def percorso() -> Path:
    return Path(os.environ.get("COLAB_PERMESSO_JSON") or Path.home() / ".local" / "state" / "colab" / "permesso.json")


def unita_attiva(unita: str) -> bool | None:
    """True se l'unità `--user` gira, False se è ferma, None se systemd non risponde. Non `is-active`: un oneshot resta
    `activating` per tutta la corsa e `deactivating` nell'ExecStopPost, mai `active` (systemd.service(5))."""
    cmd = os.environ.get("STATO_SYSTEMCTL") or "systemctl"
    try:
        r = subprocess.run([cmd, "--user", "show", "-p", "ActiveState", "--value", unita], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    stato = r.stdout.strip()
    if r.returncode != 0 or not stato:
        return None
    return stato not in ("inactive", "failed")


def _voci(p: Path) -> list:
    """Le voci del file così come sono; file assente, illeggibile o di altra forma = nessuna."""
    try:
        voci = json.loads(p.read_text())["permessi"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    return voci if isinstance(voci, list) else []


def _processo_vivo(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False
    return True


def _valida(voce) -> bool:
    try:
        sessione = voce["sessione"]
        if not NOME.fullmatch(sessione):
            return False
        scade = datetime.fromisoformat(voce["scade"])
        if scade.tzinfo is None or scade <= datetime.now(timezone.utc):
            return False
        unita, pid = voce.get("unita"), voce.get("pid")
        if unita is not None:
            # systemd che non risponde non prova che il lavoro sia finito: copre fino a `scade`.
            return bool(UNITA.fullmatch(unita)) and unita_attiva(unita) is not False
        return type(pid) is int and pid > 1 and _processo_vivo(pid)
    except (KeyError, TypeError, ValueError):
        return False


def sessioni_coperte() -> set[str]:
    """Nomi delle sessioni con un permesso valido adesso."""
    return {v["sessione"] for v in _voci(percorso()) if _valida(v)}


@contextlib.contextmanager
def _file_bloccato():
    """Legge-modifica-scrive sotto `flock` su `<file>.lock` (il file stesso viene sostituito, non si può bloccare)."""
    p = percorso()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p.with_name(p.name + ".lock"), "a") as blocco:
        fcntl.flock(blocco, fcntl.LOCK_EX)
        voci = _voci(p)
        yield voci
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=p.name + ".")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump({"permessi": voci}, f, indent=1)
                f.write("\n")
            os.replace(tmp, p)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


def concedi(sessione: str, durata_s: float, *, unita: str | None = None, pid: int | None = None) -> None:
    """Scrive (o rinnova) il permesso di `sessione`. Da chiamare PRIMA di `colab new`."""
    if not NOME.fullmatch(sessione):
        raise ValueError(f"nome di sessione non valido: {sessione!r}")
    if (unita is None) == (pid is None):
        raise ValueError("serve una sola fra unita e pid")
    if unita is not None and not UNITA.fullmatch(unita):
        raise ValueError(f"nome di unità non valido: {unita!r}")
    scade = (datetime.now(timezone.utc) + timedelta(seconds=durata_s)).isoformat(timespec="seconds")
    voce = {"sessione": sessione, "scade": scade, **({"unita": unita} if unita is not None else {"pid": pid})}
    with _file_bloccato() as voci:
        voci[:] = [v for v in voci if not (isinstance(v, dict) and v.get("sessione") == sessione)] + [voce]


def togli(sessione: str) -> None:
    """Toglie la sola voce di `sessione`. Da chiamare dopo che la VM è chiusa."""
    with _file_bloccato() as voci:
        voci[:] = [v for v in voci if not (isinstance(v, dict) and v.get("sessione") == sessione)]


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="permesso.py", description="permesso delle sessioni Colab")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("concedi")
    c.add_argument("--sessione", required=True)
    c.add_argument("--minuti", type=float, required=True)
    chi = c.add_mutually_exclusive_group(required=True)
    chi.add_argument("--unita")
    chi.add_argument("--pid", type=int)
    sub.add_parser("togli").add_argument("--sessione", required=True)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "concedi":
            concedi(a.sessione, a.minuti * 60, unita=a.unita, pid=a.pid)
        else:
            togli(a.sessione)
    except (OSError, ValueError) as e:
        print(f"permesso: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
