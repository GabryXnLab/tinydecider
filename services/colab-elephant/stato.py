#!/usr/bin/env python3
"""Stato dell'account Colab per System One (handoff decisioni-a-livelli, ARCHITETTURA §3, §5, §6). Gira sull'host.

Senza argomenti (ogni 15 minuti, da `so-batch-stato.timer`): `whoami` (token valido, minuti alla scadenza), `usage`
(saldo intero), `sessions` (quante) → `colab-stato.json`, scritto in modo atomico. Se ci sono sessioni e l'unità
`so-batch-finestra` è ferma (o sono aperte da oltre `VITA_MAX_S`) sono orfane: `colab stop --all`, più `stop -s` per
endpoint delle assegnazioni note solo al server se c'è `segno_vm()`, e `orphan_stopped_24h` (finestra mobile di 24 ore).
Le sessioni con un permesso valido (`~/.local/state/colab/permesso.json`, `permesso.py`) non sono orfane e non si fermano: finché ce n'è uno, al posto di
`stop --all` uno `stop -s` per ciascuna delle altre.
Mentre una finestra tiene il suo blocco (`finestra.lucchetto`, anche lanciata a mano, senza unità) non si ferma niente,
salvo oltre `VITA_MAX_S`; lo spegnimento tiene a sua volta il blocco, così nessuna finestra parte a metà.
`--ferma-tutto` (ExecStopPost dell'unità): lo stesso spegnimento, verifica con `sessions`, aggiorna il file; exit 20 solo se
una sessione resta aperta.

Mai un login interattivo (la CLI gira con stdin chiuso): se `whoami` fallisce scrive `auth_ok: 0` ed esce 0. Un campo
non misurabile manca dal file, e `GET /v1/systemone/batch` lo mostra come -1.

Variabili: `COLAB_BIN` (predefinito `colab`), `COLAB_STATO_JSON` (predefinito `data/system-one/colab-stato.json`),
`STATO_SYSTEMCTL` (predefinito `systemctl`), `STATO_UNITA` (predefinito `so-batch-finestra`), `COLAB_PERMESSO_JSON`.
Solo libreria standard.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import tempfile
import time
from pathlib import Path

import permesso
from finestra import Colab, lucchetto, segno_vm

QUI = Path(__file__).resolve().parent
RADICE = QUI.parent.parent
FINESTRA_S = 24 * 3600
# Una finestra sotto systemd non vive oltre TimeoutStartSec (130 min) + due TimeoutStopSec (finally ed ExecStopPost,
# 25 min ciascuno): una sessione vista aperta più a lungo è orfana qualunque cosa dica systemd.
VITA_MAX_S = 3 * 3600
STOP = 20
log = logging.getLogger("stato")


def percorso() -> Path:
    return Path(os.environ.get("COLAB_STATO_JSON") or RADICE / "data" / "system-one" / "colab-stato.json")


def leggi(p: Path) -> dict:
    try:
        d = json.loads(p.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def scrivi(p: Path, dati: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=p.name + ".")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(dati, f, indent=1)
            f.write("\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, p)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def minuti_alla_scadenza(testo: str) -> int | None:
    """Da «Expires in:    1h 5m» (o «59m», «30s»)."""
    for riga in testo.splitlines():
        if riga.startswith("Expires in:"):
            parti = re.findall(r"(\d+)\s*([hms])", riga.split(":", 1)[1])
            if parti:
                s = sum(int(n) * {"h": 3600, "m": 60, "s": 1}[u] for n, u in parti)
                return s // 60
    return None


def saldo(testo: str) -> int | None:
    for riga in testo.splitlines():
        if riga.startswith("Current balance:"):
            try:
                return int(float(riga.split(":", 1)[1].split()[0]))
            except (IndexError, ValueError):
                pass
    return None


def unita_attiva() -> bool | None:
    """La finestra (`STATO_UNITA`): vedi `permesso.unita_attiva`."""
    return permesso.unita_attiva(os.environ.get("STATO_UNITA") or "so-batch-finestra")


def misura(colab: Colab) -> dict:
    """Campi interi dell'account; quelli non misurabili mancano."""
    campi: dict = {"auth_ok": 0}
    r = colab("whoami")
    if r.returncode == 0 and "auth/colaboratory" in r.stdout:
        campi["auth_ok"] = 1
        m = minuti_alla_scadenza(r.stdout)
        if m is not None:
            campi["token_expires_min"] = m
        r = colab("usage")
        s = saldo(r.stdout) if r.returncode == 0 else None
        if s is not None:
            campi["cu_balance"] = s
        n = colab.sessioni()
        if n is not None:
            campi["sessions_open"] = n
    return campi


def estranee(colab: Colab, campi: dict) -> int | None:
    """Fra le sessioni misurate quelle senza permesso; None se non misurate."""
    n = campi.get("sessions_open")
    if not n:
        return n
    m = colab.estranee()
    return n if m is None else m


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s stato: %(message)s", stream=sys.stderr)
    p = percorso()
    colab = Colab()
    ora = time.time()
    dati = leggi(p)
    fermate = [t for t in dati.get("orphan_stops", []) if isinstance(t, (int, float)) and ora - t < FINESTRA_S]
    esito = 0

    if "--ferma-tutto" in argv:
        # Nell'ExecStopPost il processo dell'unità è già uscito: un blocco preso è di un'altra finestra, a mano.
        with permesso.blocco(lucchetto(), 0) as libero:
            if libero:
                colab.ferma_tutto(segno_vm().exists())
            else:
                log.warning("ferma-tutto: un'altra finestra è in corso, non si ferma niente")
            campi = misura(colab)
            resto = estranee(colab, campi)
            if libero and resto == 0:
                segno_vm().unlink(missing_ok=True)  # la finestra è finita: niente più di suo da cercare
            if libero and resto and campi["auth_ok"]:
                log.warning("ferma-tutto: sessioni ancora aperte")
                esito = STOP
    else:
        campi = misura(colab)
        resto = estranee(colab, campi)
        if not campi["auth_ok"]:
            log.warning("whoami non valido: auth_ok 0, serve il login del proprietario")
        elif resto:
            attiva = unita_attiva()
            vecchia = ora - dati.get("open_since", ora) > VITA_MAX_S
            if attiva is False or vecchia:
                with permesso.blocco(lucchetto(), 0) as libero:
                    if not libero and not vecchia:
                        log.info("%d sessioni aperte da una finestra in corso: non si toccano", resto)
                    else:
                        log.warning("%d sessioni orfane (unità %s): si fermano", resto,
                                    "ferma" if attiva is False else "aperta da oltre 3 ore")
                        n = colab.ferma_tutto(segno_vm().exists())
                        if n is not None:
                            if n == 0:
                                fermate.append(ora)
                                if attiva is False:
                                    segno_vm().unlink(missing_ok=True)
                            campi["sessions_open"] = colab.totali
                            resto = n
                            if n != 0:
                                log.warning("dopo lo stop le sessioni senza permesso sono ancora %d", n)

    # `open_since` misura solo le sessioni senza permesso: una permessa lunga non deve far sembrare vecchia la finestra.
    if resto:
        campi["open_since"] = dati.get("open_since", ora)
    elif resto is None and "open_since" in dati:
        campi["open_since"] = dati["open_since"]  # non misurato: si tiene
    scrivi(p, {**campi, "orphan_stopped_24h": len(fermate), "orphan_stops": fermate,
               "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ora))})
    return esito


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
