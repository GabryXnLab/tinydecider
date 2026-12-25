#!/usr/bin/env python3
"""Permesso condiviso delle sessioni Colab: chi apre una VM sullo stesso account la dichiara qui, e `stato.py` e
`finestra.py` non la fermano. Formato e regole di validità: README, «Permesso delle sessioni». Solo libreria standard; Linux e Windows.

    permesso.py concedi --sessione NOME --minuti N (--unita NOME.service | --pid PID)
    permesso.py togli --sessione NOME

Il file è `~/.local/state/colab/permesso.json` (per le prove: `COLAB_PERMESSO_JSON`).
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Niente `?` (è il nome che `colab sessions` dà alle assegnazioni note solo al server) né `-` iniziale (opzione).
NOME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
UNITA = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@:\\-]*")
WINDOWS = os.name == "nt"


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


def _processo_vivo_windows(pid: int) -> bool:
    """Su Windows `os.kill(pid, 0)` non sonda: 0 è `CTRL_C_EVENT`, e interrompe il gruppo del processo."""
    import ctypes
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return k.GetLastError() == 5  # ERROR_ACCESS_DENIED: esiste ma non è nostro
    try:
        codice = ctypes.c_ulong()
        return bool(k.GetExitCodeProcess(h, ctypes.byref(codice))) and codice.value == 259  # STILL_ACTIVE
    finally:
        k.CloseHandle(h)


def _processo_vivo(pid: int) -> bool:
    if WINDOWS:
        return _processo_vivo_windows(pid)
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


def _prova_blocco(f) -> bool:
    """Blocco esclusivo, senza attesa, sul file aperto `f`; False se ce l'ha un altro processo."""
    try:
        if WINDOWS:
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        return False
    return True


@contextlib.contextmanager
def blocco(file: Path, attesa_s: float | None = None):
    """Blocco esclusivo fra processi su `file`: dà True se preso entro `attesa_s` (None: aspetta quanto serve). Il
    sistema lo rilascia anche se il processo muore; i figli non lo ereditano."""
    file.parent.mkdir(parents=True, exist_ok=True)
    with open(file, "a") as f:
        fine = None if attesa_s is None else time.monotonic() + attesa_s
        while not (preso := _prova_blocco(f)) and (fine is None or time.monotonic() < fine):
            time.sleep(0.05)
        try:
            yield preso
        finally:
            if preso and WINDOWS:  # su Unix basta la chiusura
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


@contextlib.contextmanager
def _file_bloccato():
    """Legge-modifica-scrive sotto blocco esclusivo su `<file>.lock` (il file stesso viene sostituito, non si può bloccare)."""
    p = percorso()
    with blocco(p.with_name(p.name + ".lock")):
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
