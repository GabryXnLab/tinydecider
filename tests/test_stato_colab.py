"""`stato.py` (dl-32): CLI finta `tests/finto-colab` (mai quella vera), `systemctl` finto per «unità attiva o no»,
e il file letto da `batch_api._colab` come lo leggerebbe System One."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import batch_api

RADICE = Path(__file__).resolve().parent.parent
STATO = RADICE / "services" / "colab-elephant" / "stato.py"
FINTO = RADICE / "tests" / "finto-colab"


@pytest.fixture
def banco(tmp_path):
    sistemctl = tmp_path / "systemctl"
    # Come systemd 255: un oneshot resta `activating` per tutta la corsa (mai `active`), `is-active` dà 0 solo per
    # `active`; senza bus utente exit 1 e niente su stdout. Lo stato dell'unità sta nel file `<systemctl>.attiva`.
    sistemctl.write_text("""#!/bin/sh
[ -e "$0.guasto" ] && { echo "Failed to connect to bus: No medium found" >&2; exit 1; }
stato=$(cat "$0.attiva" 2>/dev/null || echo inactive)
case "$*" in
  *is-active*) case "$*" in *--quiet*) ;; *) echo "$stato";; esac; [ "$stato" = active ] && exit 0 || exit 3;;
  *show*) echo "$stato";;
esac
""")
    sistemctl.chmod(0o755)

    class B:
        pass

    b = B()
    b.json = tmp_path / "out" / "colab-stato.json"
    b.cartella = tmp_path / "colab"
    b.unita = Path(str(sistemctl) + ".attiva")
    b.bus_giu = Path(str(sistemctl) + ".guasto")
    b.env = {**os.environ, "COLAB_BIN": str(FINTO), "FINTO_COLAB_STATO": str(b.cartella), "FINTO_COLAB_GUASTO": "",
             "COLAB_STATO_JSON": str(b.json), "STATO_SYSTEMCTL": str(sistemctl)}

    def gira(*args, **env):
        return subprocess.run([sys.executable, str(STATO), *args], env={**b.env, **env}, capture_output=True,
                              text=True, timeout=60, stdin=subprocess.DEVNULL)

    def apri(nome="so-batch", locale=True):
        sessioni = b.cartella / "sessioni.json"
        b.cartella.mkdir(parents=True, exist_ok=True)
        s = json.loads(sessioni.read_text()) if sessioni.exists() else {}
        s[nome] = {"gpu": "T4", "endpoint": f"finto-{nome}", "locale": locale}
        sessioni.write_text(json.dumps(s))

    def chiamate():
        f = b.cartella / "chiamate.log"
        return f.read_text().splitlines() if f.exists() else []

    b.gira, b.apri, b.chiamate = gira, apri, chiamate
    b.stato = lambda: json.loads(b.json.read_text())
    return b


def test_stato_sano(banco):
    r = banco.gira()
    assert r.returncode == 0, r.stderr
    s = banco.stato()
    assert (s["auth_ok"], s["token_expires_min"], s["cu_balance"], s["sessions_open"], s["orphan_stopped_24h"]) == \
        (1, 59, 399, 0, 0)
    assert s["checked_at"].endswith("Z")
    assert not [c for c in banco.chiamate() if c.startswith("stop")]
    assert not list(banco.json.parent.glob("*.*.*")), "file temporaneo rimasto"


def test_letto_da_system_one(banco, monkeypatch):
    banco.gira()
    monkeypatch.setenv("COLAB_STATO_JSON", str(banco.json))
    c = batch_api._colab()
    assert c["auth_ok"] == 1 and c["cu_balance"] == 399 and c["sessions_open"] == 0 and c["checked_at"]


def test_token_scaduto_scrive_auth_zero_ed_esce_zero(banco):
    r = banco.gira(FINTO_COLAB_GUASTO="token")
    assert r.returncode == 0
    s = banco.stato()
    assert s["auth_ok"] == 0 and "cu_balance" not in s
    assert not any(c.startswith("stop") for c in banco.chiamate())


def test_orfana_con_unita_ferma_viene_fermata(banco):
    banco.apri()
    r = banco.gira()
    assert r.returncode == 0, r.stderr
    s = banco.stato()
    assert s["sessions_open"] == 0 and s["orphan_stopped_24h"] == 1
    assert json.loads((banco.cartella / "sessioni.json").read_text()) == {}


def test_sessione_con_unita_attiva_non_si_tocca(banco):
    banco.apri()
    banco.unita.write_text("active\n")
    banco.gira()
    s = banco.stato()
    assert s["sessions_open"] == 1 and s["orphan_stopped_24h"] == 0
    assert not any(c.startswith("stop") for c in banco.chiamate())


def test_contatore_orfane_su_24_ore(banco):
    banco.json.parent.mkdir(parents=True)
    ora = time.time()
    banco.json.write_text(json.dumps({"orphan_stops": [ora - 3600, ora - 90000]}))
    banco.gira()
    assert banco.stato()["orphan_stopped_24h"] == 1  # la seconda è fuori dalle 24 ore
    banco.apri()
    banco.gira()
    assert banco.stato()["orphan_stopped_24h"] == 2


def test_orfana_con_stop_guasto_non_conta(banco):
    banco.apri()
    banco.gira(FINTO_COLAB_GUASTO="stop")
    s = banco.stato()
    assert s["sessions_open"] == 1 and s["orphan_stopped_24h"] == 0


def test_ferma_tutto(banco):
    banco.apri("a")
    banco.apri("b")
    banco.unita.write_text("deactivating\n")  # nell'ExecStopPost l'unità è `deactivating`: ferma comunque
    r = banco.gira("--ferma-tutto")
    assert r.returncode == 0, r.stderr
    assert banco.stato()["sessions_open"] == 0
    assert json.loads((banco.cartella / "sessioni.json").read_text()) == {}


def test_ferma_tutto_stop_guasto_esce_20(banco):
    banco.apri()
    assert banco.gira("--ferma-tutto", FINTO_COLAB_GUASTO="stop").returncode == 20


def test_ferma_tutto_senza_login_esce_zero(banco):
    banco.apri()
    assert banco.gira("--ferma-tutto", FINTO_COLAB_GUASTO="token").returncode == 0
    assert banco.stato()["auth_ok"] == 0


# --- dl-33 (REVISIONE-F3)

def test_finestra_in_corso_activating_non_si_ferma(banco):
    """R1: un oneshot che gira è `activating`, non `active`: non è un'orfana."""
    banco.apri()
    banco.unita.write_text("activating\n")
    banco.gira()
    s = banco.stato()
    assert s["sessions_open"] == 1 and s["orphan_stopped_24h"] == 0
    assert not any(c.startswith("stop") for c in banco.chiamate())


def test_systemd_irraggiungibile_non_ferma_fino_al_tetto_di_vita(banco):
    """R3: senza bus utente (exit 1) lo stato dell'unità non si sa: non si ferma, finché la sessione non è aperta da
    più di quanto una finestra possa durare."""
    banco.apri()
    banco.bus_giu.touch()
    banco.gira()
    s = banco.stato()
    assert s["sessions_open"] == 1 and not any(c.startswith("stop") for c in banco.chiamate())
    s["open_since"] = time.time() - 4 * 3600
    banco.json.write_text(json.dumps(s))
    banco.gira()
    s = banco.stato()
    assert s["sessions_open"] == 0 and s["orphan_stopped_24h"] == 1 and "open_since" not in s


def test_orfana_del_solo_server_fermata_per_endpoint(banco):
    """R2: un'assegnazione che la CLI locale non conosce (`[?]` in `sessions`) non la ferma `stop --all`: con il segno
    di una finestra (`new` tentato, spegnimento non confermato) si ferma per endpoint, e il segno si toglie."""
    segno = banco.json.with_name("colab-vm-aperta")
    segno.parent.mkdir(parents=True, exist_ok=True)
    segno.touch()
    banco.apri("finto-x", locale=False)
    banco.gira()
    assert banco.stato()["sessions_open"] == 0
    assert "stop -s finto-finto-x" in banco.chiamate()
    assert not segno.exists()
    segno.touch()
    banco.apri("finto-y", locale=False)
    assert banco.gira("--ferma-tutto").returncode == 0
    assert json.loads((banco.cartella / "sessioni.json").read_text()) == {}
    assert not segno.exists()


def test_assegnazione_senza_segno_non_si_tocca(banco):
    """R9: senza il segno un `[?]` può essere un notebook del proprietario aperto dal browser: né il giro né
    `--ferma-tutto` lo fermano (si vede in `sessions_open`)."""
    banco.apri("browser", locale=False)
    banco.gira()
    banco.gira("--ferma-tutto")
    assert not any(c.startswith("stop -s") for c in banco.chiamate())
    assert banco.stato()["sessions_open"] == 1


def test_kill_9_della_finestra_coperto_da_exec_stop_post_e_da_stato(banco):
    """Una finestra uccisa con SIGKILL lascia la sessione locale aperta: la chiudono `--ferma-tutto` (ExecStopPost)
    e, senza unità, il giro periodico con l'unità `failed`."""
    for args in (("--ferma-tutto",), ()):
        banco.apri()
        banco.unita.write_text("failed\n")
        banco.gira(*args)
        assert banco.stato()["sessions_open"] == 0
