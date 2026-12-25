"""`stato.py` (dl-32): CLI finta `tests/finto-colab` (mai quella vera), `systemctl` finto per «unità attiva o no»,
e il file letto da `batch_api._colab` come lo leggerebbe System One."""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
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
for u; do :; done
file="$0.attiva"; [ "$u" = so-batch-finestra ] || file="$0.attiva.$u"
stato=$(cat "$file" 2>/dev/null || echo inactive)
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
             "COLAB_STATO_JSON": str(b.json), "STATO_SYSTEMCTL": str(sistemctl),
             "COLAB_PERMESSO_JSON": str(tmp_path / "permesso.json")}
    b.permesso = tmp_path / "permesso.json"
    b.unita_di = lambda nome, stato: Path(f"{sistemctl}.attiva.{nome}").write_text(stato + "\n")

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


# --- permesso condiviso (`permesso.py`): sessioni di altri lavori sullo stesso account

PERMESSO = RADICE / "services" / "colab-elephant" / "permesso.py"


def voce(sessione, minuti=60, **chi):
    scade = datetime.now(timezone.utc) + timedelta(minutes=minuti)
    return {"sessione": sessione, "scade": scade.isoformat(), **(chi or {"unita": "lavoro.service"})}


def permetti(banco, *voci):
    banco.permesso.write_text(json.dumps({"permessi": list(voci)}))


def rimaste(banco):
    return sorted(json.loads((banco.cartella / "sessioni.json").read_text()))


def stop(banco):
    return [c for c in banco.chiamate() if c.startswith("stop")]


@pytest.mark.parametrize("args", [(), ("--ferma-tutto",)])
@pytest.mark.parametrize("stato_unita", ["active", "activating"])
def test_permesso_valido_non_si_ferma(banco, args, stato_unita):
    banco.apri("lavoro")
    banco.unita_di("lavoro.service", stato_unita)
    permetti(banco, voce("lavoro"))
    r = banco.gira(*args)
    assert r.returncode == 0, r.stderr
    assert stop(banco) == [] and rimaste(banco) == ["lavoro"]
    s = banco.stato()
    assert s["sessions_open"] == 1 and s["orphan_stopped_24h"] == 0 and "open_since" not in s


@pytest.mark.parametrize("args", [(), ("--ferma-tutto",)])
@pytest.mark.parametrize("caso", ["scaduto", "unita ferma", "unita fallita", "file rotto", "forma sbagliata",
                                  "senza fuso", "senza proprietario", "altra sessione"])
def test_permesso_non_valido_e_orfana(banco, args, caso):
    banco.apri("lavoro")
    banco.unita_di("lavoro.service", {"unita ferma": "inactive", "unita fallita": "failed"}.get(caso, "active"))
    v = voce("altro" if caso == "altra sessione" else "lavoro", minuti=-1 if caso == "scaduto" else 60)
    if caso == "senza fuso":
        v["scade"] = "2099-01-01T00:00:00"
    if caso == "senza proprietario":
        del v["unita"]
    permetti(banco, v)
    if caso == "file rotto":
        banco.permesso.write_text('{"permessi": [')
    if caso == "forma sbagliata":
        banco.permesso.write_text(json.dumps([v]))
    r = banco.gira(*args)
    assert r.returncode == 0, r.stderr
    assert rimaste(banco) == []


def test_piu_sessioni_permesse_e_una_no(banco):
    for nome in ("uno", "due", "so-batch"):
        banco.apri(nome)
    banco.unita_di("lavoro.service", "active")
    permetti(banco, voce("uno"), {"sessione": "rotta"}, voce("due", pid=os.getpid()))
    r = banco.gira()
    assert r.returncode == 0, r.stderr
    assert stop(banco) == ["stop -s so-batch"]  # mai `stop --all` con un permesso valido
    assert rimaste(banco) == ["due", "uno"]
    s = banco.stato()
    assert s["sessions_open"] == 2 and s["orphan_stopped_24h"] == 1


def test_permesso_con_pid_morto_e_orfana(banco):
    morto = subprocess.Popen([sys.executable, "-c", "pass"])
    morto.wait()
    banco.apri("render")
    permetti(banco, voce("render", pid=morto.pid))
    banco.gira()
    assert rimaste(banco) == []


def test_orfana_del_server_accanto_a_una_permessa(banco):
    segno = banco.json.with_name("colab-vm-aperta")
    segno.parent.mkdir(parents=True, exist_ok=True)
    segno.touch()
    banco.apri("lavoro")
    banco.apri("persa", locale=False)
    banco.unita_di("lavoro.service", "active")
    permetti(banco, voce("lavoro"))
    assert banco.gira("--ferma-tutto").returncode == 0
    assert stop(banco) == ["stop -s finto-persa"] and rimaste(banco) == ["lavoro"]
    assert not segno.exists()


def test_stop_guasto_accanto_a_una_permessa_esce_20(banco):
    banco.apri("lavoro")
    banco.apri("so-batch")
    banco.unita_di("lavoro.service", "active")
    permetti(banco, voce("lavoro"))
    assert banco.gira("--ferma-tutto", FINTO_COLAB_GUASTO="stop").returncode == 20


def test_permessa_vecchia_non_invecchia_la_finestra(banco):
    """Una sessione permessa aperta da ore non deve far superare `VITA_MAX_S` alla finestra che parte dopo."""
    banco.apri("lavoro")
    banco.unita_di("lavoro.service", "active")
    permetti(banco, voce("lavoro"))
    banco.json.parent.mkdir(parents=True)
    banco.json.write_text(json.dumps({"open_since": time.time() - 4 * 3600}))
    banco.gira()
    banco.apri("so-batch")
    banco.unita.write_text("activating\n")
    banco.gira()
    assert stop(banco) == [] and rimaste(banco) == ["lavoro", "so-batch"]


def test_concedi_e_togli_solo_la_propria_voce(banco):
    def cli(*args):
        return subprocess.run([sys.executable, str(PERMESSO), *args], env=banco.env, capture_output=True, text=True,
                              timeout=60)

    voci = lambda: json.loads(banco.permesso.read_text())["permessi"]  # noqa: E731
    assert cli("concedi", "--sessione", "a", "--minuti", "60", "--unita", "lavoro.service").returncode == 0
    assert cli("concedi", "--sessione", "b", "--minuti", "60", "--pid", str(os.getpid())).returncode == 0
    assert cli("concedi", "--sessione", "a", "--minuti", "90", "--unita", "lavoro.service").returncode == 0
    assert [v["sessione"] for v in voci()] == ["b", "a"]
    assert datetime.fromisoformat(voci()[1]["scade"]).tzinfo
    banco.apri("a")
    banco.apri("b")
    banco.unita_di("lavoro.service", "active")
    banco.gira()
    assert rimaste(banco) == ["a", "b"]
    assert cli("togli", "--sessione", "b").returncode == 0
    assert [v["sessione"] for v in voci()] == ["a"]
    assert cli("concedi", "--sessione", "?", "--minuti", "1", "--pid", "2").returncode == 1
    assert cli("concedi", "--sessione", "c", "--minuti", "1").returncode == 2
    assert not list(banco.permesso.parent.glob("permesso.json.??*[!k]")), "file temporaneo rimasto"


# --- caccia alla finestra: blocco fra processi e Windows


def permesso_mod():
    sys.path.insert(0, str(PERMESSO.parent))
    import permesso
    return permesso


def test_blocco_esclusivo_fra_due_aperture(tmp_path):
    permesso = permesso_mod()
    with permesso.blocco(tmp_path / "x.lock", 0) as primo:
        with permesso.blocco(tmp_path / "x.lock", 0.1) as secondo:
            assert primo and not secondo
    with permesso.blocco(tmp_path / "x.lock", 0) as dopo:
        assert dopo


@pytest.mark.parametrize("handle,codice,errore,vivo", [(7, 259, 0, True), (7, 0, 0, False), (0, 0, 5, True),
                                                       (0, 0, 87, False)])
def test_windows_il_pid_si_sonda_senza_os_kill(monkeypatch, handle, codice, errore, vivo):
    """Su Windows `os.kill(pid, 0)` manda `CTRL_C_EVENT` al gruppo del processo invece di sondarlo."""
    import ctypes
    permesso = permesso_mod()

    class Kernel:
        def OpenProcess(self, *a):
            return handle

        def GetExitCodeProcess(self, h, p):
            p._obj.value = codice
            return 1

        def CloseHandle(self, h):
            return 1

        def GetLastError(self):
            return errore

    monkeypatch.setattr(permesso, "WINDOWS", True)
    monkeypatch.setattr(ctypes, "windll", type("W", (), {"kernel32": Kernel()})(), raising=False)
    monkeypatch.setattr(permesso.os, "kill", lambda *a: pytest.fail("os.kill su Windows"))
    assert permesso._processo_vivo(4242) is vivo


def test_windows_blocco_con_msvcrt(monkeypatch, tmp_path):
    permesso = permesso_mod()
    chiamate = []
    finto = type("M", (), {"LK_NBLCK": 2, "LK_UNLCK": 0,
                           "locking": staticmethod(lambda fd, modo, n: chiamate.append((modo, n)))})
    monkeypatch.setattr(permesso, "WINDOWS", True)
    monkeypatch.setitem(sys.modules, "msvcrt", finto)
    with permesso.blocco(tmp_path / "x.lock", 0) as preso:
        assert preso
    assert chiamate == [(2, 1), (0, 1)]


@pytest.mark.parametrize("contenuto", ["", '{"orphan_stops": [1,', "[1, 2]", "\x00\x00"])
@pytest.mark.parametrize("args", [(), ("--ferma-tutto",)])
def test_stato_precedente_troncato_si_riscrive(banco, contenuto, args):
    banco.json.parent.mkdir(parents=True, exist_ok=True)
    banco.json.write_text(contenuto)
    r = banco.gira(*args)
    assert r.returncode == 0, r.stderr
    assert banco.stato()["auth_ok"] == 1 and banco.stato()["orphan_stops"] == []


@pytest.mark.parametrize("permessa", [False, True])
def test_ferma_tutto_senza_login_non_spegne_il_guardiano(banco, permessa):
    """Col token scaduto la CLI 0.8.1 fallisce `sessions` e `stop --all` prima di toccare il kernel; uno `stop -s` per
    nome invece spegnerebbe il kernel (e il guardiano) e poi fallirebbe: non deve partire, neppure con un permesso."""
    banco.apri("so-batch")
    guardiano = banco.cartella / "vm" / "so-batch" / "kernel" / "GUARDIANO"
    guardiano.parent.mkdir(parents=True)
    guardiano.write_text("75\n")
    if permessa:
        banco.apri("lavoro")
        permetti(banco, voce("lavoro", pid=os.getpid()))
    assert banco.gira("--ferma-tutto", FINTO_COLAB_GUASTO="token").returncode == 0
    assert guardiano.exists() and not [c for c in banco.chiamate() if c.startswith("stop -s")]
