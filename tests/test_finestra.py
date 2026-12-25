"""`finestra.py` (dl-31): l'app System One vera in processo dietro un proxy HTTP, `tests/finto-colab` al posto della
CLI (mai quella vera: aprirebbe VM e consumerebbe CU), un Elephant finto che risponde giusto ai casi del canarino."""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest

import app as so
import batch_api
import livelli
from elephant_finto import Elephant

RADICE = Path(__file__).resolve().parent.parent
FINESTRA = RADICE / "services" / "colab-elephant" / "finestra.py"
CANARINO = RADICE / "services" / "colab-elephant" / "canarino.jsonl"
FINTO = RADICE / "tests" / "finto-colab"
CHIAVE = "chiave-di-prova"
DOMANDE = {"q": {"type": "noul", "instructions": "Is it ok?"}}


class Oracolo(Elephant):
    """Ai casi del canarino dà la risposta attesa; agli altri quella fissa di `Elephant`."""

    def __init__(self):
        self.attese = {}
        for riga in CANARINO.read_text().splitlines():
            c = json.loads(riga)
            self.attese[json.dumps(c["state"], sort_keys=True)] = (c["questions"], c["expected"])
        super().__init__()

    def risposte(self, corpo):
        chiave = json.dumps(corpo["state"], sort_keys=True)
        if chiave not in self.attese:
            return super().risposte(corpo)
        domande, attese = self.attese[chiave]
        out = {}
        for q, exp in attese.items():
            tipo = domande[q]["type"]
            if tipo == "noul":
                out[q] = {"type": "noul", "noul": 0.9 if exp else 0.1}
            elif tipo == "choice":
                out[q] = {"type": "choice", "choice": exp, "probabilities": {}}
            else:
                probs = {str(k): (0.8 if k == exp else 0.05) for k in range(len(domande[q]["criteria"]))}
                out[q] = {"type": "score", "score": float(exp), "probabilities": probs}
        return out


def proxy(client):
    """HTTP vero davanti al `TestClient`: `finestra.py` è un processo a parte e parla in HTTP."""

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _inoltra(self):
            corpo = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            intest = {k: v for k, v in self.headers.items() if k.lower() in ("authorization", "content-type")}
            r = client.request(self.command, self.path, content=corpo or None, headers=intest)
            self.send_response(r.status_code)
            self.send_header("Content-Type", r.headers.get("content-type", "application/json"))
            self.send_header("Content-Length", str(len(r.content)))
            self.end_headers()
            self.wfile.write(r.content)

        do_GET = do_POST = _inoltra

    server = HTTPServer(("127.0.0.1", 0), H)
    Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def banco(client, tmp_path, monkeypatch):
    monkeypatch.setenv("CODA_DB", str(tmp_path / "coda.sqlite"))
    monkeypatch.setenv("COLAB_STATO_JSON", str(tmp_path / "colab-stato.json"))
    monkeypatch.setattr(batch_api, "_coda", None)
    monkeypatch.setattr(so, "API_KEY", CHIAVE)
    monkeypatch.setattr(so, "_politica", livelli.Politica({"batch": {"scadenza_s": 7200}}))
    server = proxy(client)
    elephant = Oracolo()
    pol = tmp_path / "livelli.json"
    pol.write_text(json.dumps({"colab": {"max_min": 5, "lotto": 3, "cu_min": 5}}))
    stato = tmp_path / "colab"
    env = {**os.environ, "COLAB_BIN": str(FINTO), "FINTO_COLAB_STATO": str(stato), "FINTO_COLAB_GUASTO": "",
           "SYSTEM_ONE_URL": f"http://127.0.0.1:{server.server_port}", "SYSTEM_ONE_API_KEY": CHIAVE,
           "ELEPHANT_URL": elephant.url, "LIVELLI_JSON": str(pol), "FINESTRA_SONDA_S": "0.05",
           "FINESTRA_NEW_ATTESA_S": "0", "FINESTRA_PRONTO_S": "10",
           "COLAB_PERMESSO_JSON": str(tmp_path / "permesso.json")}

    class Banco:
        pass

    b = Banco()
    b.client, b.env, b.stato, b.elephant = client, env, stato, elephant
    b.auth = {"Authorization": f"Bearer {CHIAVE}"}

    def accoda(n, **extra):
        body = {"requests": [{"custom_id": f"e{i}", "state": f"stato sintetico {i}", "questions": DOMANDE}
                             for i in range(n)], **extra}
        r = client.post("/v1/systemone/batch", json=body, headers=b.auth)
        assert r.status_code == 202
        return r.json()["id"]

    def gira(**env_extra):
        return subprocess.run([sys.executable, str(FINESTRA)], env={**env, **env_extra}, capture_output=True,
                              text=True, timeout=120)

    def chiamate():
        f = stato / "chiamate.log"
        return f.read_text().splitlines() if f.exists() else []

    def riassunto():
        return client.get("/v1/systemone/batch", headers=b.auth).json()

    def esiti(bid):
        r = client.get(f"/v1/systemone/batch/{bid}/results", headers=b.auth)
        return [json.loads(x) for x in r.text.splitlines()]

    figli = []

    def lancia(env_finestra, **kw):
        # Un assert fallito a metà prova non deve lasciare una finestra viva dopo la suite (vista in dl-34: un
        # `finestra.py` col finto orfano da minuti, scambiato da `pgrep` per una finestra vera).
        p = subprocess.Popen([sys.executable, str(FINESTRA)], env=env_finestra, **kw)
        figli.append(p)
        return p

    b.accoda, b.gira, b.chiamate, b.riassunto, b.esiti = accoda, gira, chiamate, riassunto, esiti
    b.lancia = lancia
    yield b
    for p in figli:
        if p.poll() is None:
            p.kill()
            p.wait()
    elephant.chiudi()
    server.shutdown()
    server.server_close()
    if batch_api._coda:
        batch_api._coda.chiudi()


def spento(b):
    """L'ultima chiamata è uno `stop` seguito da `sessions`."""
    c = b.chiamate()
    return len(c) >= 2 and c[-2].startswith("stop") and c[-1] == "sessions"


def segno(b):
    return Path(b.env["COLAB_STATO_JSON"]).with_name("colab-vm-aperta")


def sessioni_aperte(b):
    f = b.stato / "sessioni.json"
    return json.loads(f.read_text()) if f.exists() else {}


@pytest.mark.parametrize("solo_locale", [False, True])
def test_coda_vuota_nessuna_vm(banco, solo_locale):
    if solo_locale:
        banco.accoda(2, local_only=True)  # in coda ma non per Colab: nessuna VM
    r = banco.gira()
    assert r.returncode == 0, r.stderr
    assert banco.chiamate() == []  # niente `new`, e neppure `whoami`
    f = banco.riassunto()["finestra"]
    assert (f["running"], f["last_code"], f["last_items"]) == (0, 0, 0)


def test_giro_completo_su_due_lotti(banco):
    bid = banco.accoda(5)
    r = banco.gira()
    assert r.returncode == 0, r.stderr
    c = banco.chiamate()
    assert c.count("new -s so-batch --gpu T4") == 1
    assert any("LOTTO=1" in x for x in c) and any("LOTTO=2" in x for x in c) and not any("LOTTO=3" in x for x in c)
    assert any("CANARINO=1" in x for x in c)
    assert not any("drive" in x.lower() for x in c)  # nessun lotto né esito su Drive
    assert all(x.split()[-1].startswith("/content/elephant/") for x in c if x.startswith("upload "))
    assert spento(banco) and sessioni_aperte(banco) == {}
    assert not segno(banco).exists()  # spegnimento confermato: niente da cercare per gli strati dopo
    esiti = banco.esiti(bid)
    assert len(esiti) == 5 and {e["custom_id"] for e in esiti} == {f"e{i}" for i in range(5)}
    for e in esiti:
        assert e["result"]["type"] == "succeeded"
        assert e["result"]["response"]["usage"]["backend"] == "colab"
        assert e["result"]["response"]["usage"]["service_tier"] == "batch"
    s = banco.riassunto()
    assert s["coda"]["queued"] == 0 and s["coda"]["leased"] == 0
    f = s["finestra"]
    assert (f["running"], f["last_code"], f["last_items"], f["canary_ok"]) == (0, 0, 5, 1)
    assert "stato sintetico" not in r.stderr  # il log non porta contenuti
    assert len(r.stderr.splitlines()) < 30


@pytest.mark.parametrize("guasto,codice", [("token", 10), ("gpu", 11), ("cu", 12), ("caduta", 0), ("stop", 20)])
def test_guasti(banco, guasto, codice):
    bid = banco.accoda(4)
    r = banco.gira(FINTO_COLAB_GUASTO=guasto)
    assert r.returncode == codice, r.stderr
    assert spento(banco) or guasto == "token"
    c = banco.chiamate()
    f = banco.riassunto()["finestra"]
    assert (f["running"], f["last_code"]) == (0, codice)
    if guasto in ("token", "cu"):
        assert not any(x.startswith("new") for x in c)
    if guasto == "token":
        assert c[0] == "whoami" and "usage" not in c  # nessun nuovo tentativo
        assert not any(x.startswith("stop") for x in c)  # niente aperto, niente da fermare
    if guasto == "gpu":
        assert sum(x.startswith("new") for x in c) == 3
    if guasto in ("token", "gpu", "cu"):
        assert banco.riassunto()["coda"]["queued"] == 4  # nessun lease preso prima della VM pronta
    if guasto == "caduta":  # `exec` dice «Connection was lost», i file della VM dicono che è andata
        assert [e["result"]["type"] for e in banco.esiti(bid)] == ["succeeded"] * 4
    if guasto == "stop":
        assert c[-7:-2] == ["whoami", "stop -s so-batch", "sessions", "stop --all", "sessions"]
        assert c[-2].startswith("stop -s finto-") and c[-1] == "sessions"  # la VM è sua: anche per endpoint
        assert list(sessioni_aperte(banco)) == ["so-batch"]
    else:
        assert sessioni_aperte(banco) == {}


def test_canarino_sbagliato_codice_13(banco):
    banco.accoda(2)
    banco.elephant.attese = {}  # risponde sempre la risposta fissa: il canarino fallisce
    r = banco.gira()
    assert r.returncode == 13, r.stderr
    assert spento(banco) and sessioni_aperte(banco) == {}
    assert not any(re.search(r"LOTTO=\d", x) for x in banco.chiamate())
    f = banco.riassunto()["finestra"]
    assert (f["last_code"], f["canary_ok"], f["last_items"]) == (13, 0, 0)
    assert banco.riassunto()["coda"]["queued"] == 2


def test_pronto_in_ritardo_codice_13(banco):
    banco.accoda(1)
    r = banco.gira(FINTO_COLAB_AVVIO_S="3", FINESTRA_PRONTO_S="0.3")
    assert r.returncode == 13, r.stderr
    assert spento(banco) and sessioni_aperte(banco) == {}


def test_sigterm_a_meta_spegne(banco):
    banco.accoda(2)
    p = banco.lancia({**banco.env, "FINTO_COLAB_AVVIO_S": "30"},
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        fine = time.monotonic() + 30
        while not any(x.startswith("ls ") for x in banco.chiamate()):  # attende PRONTO: avvio in corso
            assert time.monotonic() < fine and p.poll() is None
            time.sleep(0.05)
        assert list(sessioni_aperte(banco)) == ["so-batch"]
        t = time.monotonic()
        p.send_signal(signal.SIGTERM)
        _, err = p.communicate(timeout=30)
    finally:
        if p.poll() is None:
            p.kill()
    assert p.returncode == 14, err
    assert time.monotonic() - t < 15  # l'`exec` di avvio in fondo (30 s) non trattiene la chiusura
    assert "SIGTERM" in err
    assert spento(banco) and sessioni_aperte(banco) == {}
    f = banco.riassunto()["finestra"]
    assert (f["running"], f["last_code"]) == (0, 14)
    assert banco.riassunto()["coda"]["queued"] == 2


def avviata(b, **env):
    """Finestra in un processo a parte, ferma all'attesa di `PRONTO` (avvio in corso sulla VM)."""
    p = b.lancia({**b.env, **env}, stdout=subprocess.DEVNULL,
                         stderr=subprocess.PIPE, text=True)
    fine = time.monotonic() + 30
    while not any(x.startswith("ls ") for x in b.chiamate()):
        assert time.monotonic() < fine and p.poll() is None
        time.sleep(0.05)
    return p


# --- dl-33 (REVISIONE-F3)

def test_orfane_del_solo_server_fermate(banco):
    """R2: `new` interrotto dopo l'assegnazione lascia una VM che solo il server conosce (`[?]` in `sessions`):
    `stop --all` non la vede; la finestra la ferma per endpoint, anche fra un tentativo e l'altro."""
    banco.accoda(1)
    r = banco.gira(FINTO_COLAB_GUASTO="orfana")
    assert r.returncode == 11, r.stderr
    assert sessioni_aperte(banco) == {}
    assert sum(x.startswith("stop -s finto-") for x in banco.chiamate()) == 3


def test_token_scaduto_a_meta_non_spegne_il_guardiano(banco):
    """R6: col login scaduto `stop -s` spegne il kernel (e il guardiano dentro) e poi fallisce `unassign`: la VM
    resterebbe accesa senza più nessuno strato che la spenga. La finestra non lo chiama ed esce 20."""
    banco.accoda(1)
    p = avviata(banco, FINTO_COLAB_AVVIO_S="3", FINESTRA_PRONTO_S="2")
    guardiano = banco.stato / "vm" / "so-batch" / "kernel" / "GUARDIANO"
    fine = time.monotonic() + 10
    while not guardiano.exists():  # il guardiano è armato: ora scade il login
        assert time.monotonic() < fine
        time.sleep(0.02)
    (banco.stato / "guasti").write_text("token")
    _, err = p.communicate(timeout=60)
    assert p.returncode == 20, err
    assert guardiano.read_text().strip() == "20"  # max_min 5 + 15
    assert list(sessioni_aperte(banco)) == ["so-batch"]
    assert not any(x.startswith("stop") for x in banco.chiamate())


def test_canarino_che_fallisce_non_aspetta_il_tetto(banco):
    """R5: `svuota.py` che solleva scrive `ERRORE-…`: codice 13 subito, non dopo 10 minuti di VM."""
    banco.accoda(1)
    t = time.monotonic()
    r = banco.gira(CONC="0")  # ThreadPoolExecutor(0): ValueError nella VM
    assert r.returncode == 13, r.stderr
    assert time.monotonic() - t < 60
    assert spento(banco) and sessioni_aperte(banco) == {}


def test_kill_9_a_meta_lascia_la_vm_a_exec_stop_post(banco):
    """`kill -9` salta il `finally`: la sessione resta aperta finché `stato.py --ferma-tutto` (ExecStopPost) non la
    chiude; `_window` resta `running` (F2 R11) fino alla finestra dopo."""
    banco.accoda(1)
    p = avviata(banco, FINTO_COLAB_AVVIO_S="30")
    p.kill()
    p.communicate(timeout=30)
    assert list(sessioni_aperte(banco)) == ["so-batch"] and segno(banco).exists()
    stato = RADICE / "services" / "colab-elephant" / "stato.py"
    r = subprocess.run([sys.executable, str(stato), "--ferma-tutto"], env=banco.env, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0, r.stderr
    assert sessioni_aperte(banco) == {} and not segno(banco).exists()
    assert banco.riassunto()["finestra"]["running"] == 1


def test_kill_9_durante_new_lascia_un_orfana_che_exec_stop_post_ferma(banco, tmp_path):
    """`new` ucciso dopo l'assegnazione (qui il guasto `orfana` col processo ucciso subito dopo): resta un `[?]` che
    `stop --all` non vede; il segno scritto prima di `new` fa fermare a `--ferma-tutto` anche quello."""
    banco.accoda(1)
    lento = tmp_path / "colab-lento"
    lento.write_text(f"#!/bin/sh\ncase \"$1\" in new) {FINTO} \"$@\"; sleep 30;; *) exec {FINTO} \"$@\";; esac\n")
    lento.chmod(0o755)
    p = banco.lancia({**banco.env, "COLAB_BIN": str(lento),
                         "FINTO_COLAB_GUASTO": "orfana"}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    fine = time.monotonic() + 30
    while not any(v.get("locale") is False for v in sessioni_aperte(banco).values()):
        assert time.monotonic() < fine and p.poll() is None
        time.sleep(0.05)
    p.kill()
    p.communicate(timeout=30)
    assert len(sessioni_aperte(banco)) == 1 and segno(banco).exists()
    stato = RADICE / "services" / "colab-elephant" / "stato.py"
    r = subprocess.run([sys.executable, str(stato), "--ferma-tutto"], env=banco.env, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0, r.stderr
    assert sessioni_aperte(banco) == {} and not segno(banco).exists()


def test_rete_giu_a_finestra_aperta(banco, tmp_path):
    """Rete dell'host giù col guardiano armato: nessuno stop riesce, codice 20, la VM resta al guardiano
    (`MAX_MIN + 15`); tornata la rete, il giro di `stato.py` con l'unità ferma la spegne."""
    banco.accoda(1)
    p = avviata(banco, FINTO_COLAB_AVVIO_S="3", FINESTRA_PRONTO_S="2")
    guardiano = banco.stato / "vm" / "so-batch" / "kernel" / "GUARDIANO"
    fine = time.monotonic() + 10
    while not guardiano.exists():
        assert time.monotonic() < fine
        time.sleep(0.02)
    (banco.stato / "guasti").write_text("rete")
    _, err = p.communicate(timeout=60)
    assert p.returncode == 20, err
    assert list(sessioni_aperte(banco)) == ["so-batch"] and guardiano.read_text().strip() == "20"
    (banco.stato / "guasti").unlink()
    ferma = tmp_path / "systemctl"
    ferma.write_text("#!/bin/sh\necho inactive\n")
    ferma.chmod(0o755)
    stato = RADICE / "services" / "colab-elephant" / "stato.py"
    r = subprocess.run([sys.executable, str(stato)], env={**banco.env, "STATO_SYSTEMCTL": str(ferma)},
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert sessioni_aperte(banco) == {}


def test_unita_e_timer(tmp_path):
    """R8: tempi dell'unità coerenti col tetto della finestra e con lo spegnimento nel `finally` (whoami 120 s, stop
    300 s, sessions 120 s, stop --all 300 s, sessions 120 s, stop -s 300 s, sessions 120 s, `_window end` 120 s) che
    deve finire prima del SIGKILL; il predefinito di
    TimeoutStopSec è 90 s. Il timer del ponte (`dl-34`) resta, inerte: `make batch-unit` non abilita niente, e
    l'unità oneshot attivata dal timer mentre gira non riparte (un solo job di start per unità)."""
    deploy = RADICE / "services" / "colab-elephant" / "deploy"
    unita = dict(r.split("=", 1) for r in (deploy / "so-batch-finestra.service").read_text().splitlines()
                 if "=" in r and not r.startswith("#"))
    minuti = lambda v: int(v.removesuffix("min"))  # noqa: E731
    assert unita["Type"] == "oneshot"
    assert minuti(unita["TimeoutStartSec"]) > 120
    assert minuti(unita["TimeoutStopSec"]) * 60 >= 120 + 300 + 120 + 300 + 120 + 300 + 120 + 120
    assert unita["ExecStopPost"].endswith("stato.py --ferma-tutto")
    # R10: alla finestra non serve nessuna chiave del `.env` (oggi solo chiavi di terzi): nessun EnvironmentFile.
    assert "EnvironmentFile" not in unita
    timer = (deploy / "so-batch-finestra.timer").read_text()
    assert "Persistent=false" in timer  # dopo un riavvio dell'host non recupera la finestra persa
    ricetta = (RADICE / "Makefile").read_text().split("\nbatch-unit:", 1)[1].split("\n\n", 1)[0]
    assert "enable" not in ricetta and "start" not in ricetta
    if shutil.which("systemd-analyze"):
        for f in deploy.iterdir():
            (tmp_path / f.name).write_text(f.read_text().replace("@FINESTRA_UTC@", "03:00"))
        r = subprocess.run(["systemd-analyze", "--user", "verify", *sorted(str(x) for x in tmp_path.iterdir())],
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr


def test_canarino_dodici_casi_giusti_per_elephant():
    """12 casi di `eval/decisions.json` fra quelli che Elephant ha deciso giusti in dl-05 (errori: #6, #11, #13, #16)."""
    dati = json.loads((RADICE / "eval" / "decisions.json").read_text())
    righe = [json.loads(x) for x in CANARINO.read_text().splitlines()]
    assert len(righe) == 12
    for r in righe:
        i = int(r["item_id"][1:])
        caso = dati["cases"][i]
        assert i not in (6, 11, 13, 16)
        assert r["state"] == caso["state"] and r["expected"] == caso["expected"]
        assert r["questions"] == dati["schemas"][caso["schema"]]


# --- dl-35 (MISURE §Margini)

def finestra_mod():
    sys.path.insert(0, str(FINESTRA.parent))
    import finestra
    return finestra


def test_tetto_del_pronto_regge_un_download_lento_il_doppio():
    """dl-34: `PRONTO` a 662 s dall'inizio del passo 4, di cui ~420 s di download da Hugging Face (dl-05: 90 s).
    Il tetto deve reggere lo stesso avvio con il download lento il doppio."""
    assert finestra_mod().PRONTO_S >= 662 + 420


def test_stima_cu_vicina_al_saldo_misurato():
    """dl-34, risoluzione di `colab usage` 0,01: 867 s di VM → 0,22 CU (corsa da 300), 407 s → 0,11 (`kill -9`)."""
    ora = finestra_mod().CU_ORA_T4
    assert abs(867 / 3600 * ora - 0.22) <= 0.01
    assert abs(407 / 3600 * ora - 0.11) <= 0.01


# --- permesso condiviso: la sessione di un altro lavoro (qui provata col `pid` di pytest) non si tocca


def altra_sessione(banco, nome="lavoro", permessa=True):
    banco.stato.mkdir(parents=True, exist_ok=True)
    f = banco.stato / "sessioni.json"
    s = json.loads(f.read_text()) if f.exists() else {}
    s[nome] = {"gpu": "T4", "endpoint": f"finto-{nome}"}
    f.write_text(json.dumps(s))
    if permessa:
        p = Path(banco.env["COLAB_PERMESSO_JSON"])
        scade = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        p.write_text(json.dumps({"permessi": [{"sessione": nome, "scade": scade, "pid": os.getpid()}]}))


def test_sessione_permessa_codice_21_senza_stop(banco):
    banco.accoda(2)
    altra_sessione(banco)
    altra_sessione(banco, "orfana", permessa=False)
    r = banco.gira()
    assert r.returncode == 21, r.stderr
    assert not any(x.startswith(("stop", "new")) for x in banco.chiamate())
    assert sorted(sessioni_aperte(banco)) == ["lavoro", "orfana"]
    assert not segno(banco).exists()


@pytest.mark.parametrize("guasto,codice", [("gpu", 11), ("cu", 12)])
def test_chiusura_non_ferma_la_permessa(banco, guasto, codice):
    """Permesso scritto prima del `new`, sessione comparsa dopo il passo 2 (o uscita prima): le chiusure la lasciano."""
    banco.accoda(2)
    if guasto == "cu":
        altra_sessione(banco)
        r = banco.gira(FINTO_COLAB_GUASTO=guasto)
    else:
        altra_sessione(banco)
        (banco.stato / "sessioni.json").write_text("{}")  # non ancora aperta: compare durante i tentativi di `new`
        finto = banco.stato.parent / "colab-con-arrivo"
        finto.write_text(f"""#!/bin/sh
[ "$1" = new ] && printf '%s' '{{"lavoro": {{"gpu": "T4", "endpoint": "finto-lavoro"}}}}' > "{banco.stato}/sessioni.json"
exec {sys.executable} {FINTO} "$@"
""")
        finto.chmod(0o755)
        r = banco.gira(FINTO_COLAB_GUASTO=guasto, COLAB_BIN=str(finto))
    assert r.returncode == codice, r.stderr
    assert "stop --all" not in banco.chiamate() and "stop -s lavoro" not in banco.chiamate()
    assert "stop -s finto-lavoro" not in banco.chiamate()
    assert list(sessioni_aperte(banco)) == ["lavoro"]


def test_sessione_non_permessa_con_permesso_di_altri_si_ferma(banco):
    """Il permesso c'è ma la sua sessione non è aperta: l'orfana si ferma per nome e la finestra gira."""
    banco.accoda(2)
    altra_sessione(banco)
    (banco.stato / "sessioni.json").write_text(json.dumps({"vecchia": {"gpu": "T4", "endpoint": "finto-vecchia"}}))
    r = banco.gira()
    assert r.returncode == 0, r.stderr
    assert "stop -s vecchia" in banco.chiamate() and "stop --all" not in banco.chiamate()
    assert sessioni_aperte(banco) == {}


# --- caccia avversaria 2

def test_server_vm_rotto_non_brucia_la_coda(banco, monkeypatch):
    """Un guasto della VM non è un esito dell'elemento: resta in coda (e al `fallback`), non diventa `errored`."""
    bid = banco.accoda(5, fallback="local")
    r = banco.client.get(f"/v1/systemone/batch/{bid}", headers=banco.auth).json()
    assert r["request_counts"]["queued"] == 5
    # `svuota.py` risponde a questi stati con HTTP 500 (vedi `Elephant`)
    batch_api._coda._db.execute("UPDATE item SET state = json_quote('ERRORE ' || id)")
    esito = banco.gira()
    assert esito.returncode == 14, esito.stderr
    conti = banco.client.get(f"/v1/systemone/batch/{bid}", headers=banco.auth).json()["request_counts"]
    assert conti["errored"] == 0 and conti["queued"] == 5, conti
    assert sum("LOTTO=2" in c for c in banco.chiamate()) == 0


def test_elementi_rifiutati_per_input_restano_errored(banco):
    """Controprova: un `HTTP 400` è l'esito dell'elemento, anche se tocca tutto il lotto."""
    banco.elephant.stato_errore = 400
    bid = banco.accoda(2)
    banco.client.get(f"/v1/systemone/batch/{bid}", headers=banco.auth)
    batch_api._coda._db.execute("UPDATE item SET state = json_quote('ERRORE ' || id)")
    esito = banco.gira()
    assert esito.returncode == 0, esito.stderr
    assert banco.client.get(f"/v1/systemone/batch/{bid}", headers=banco.auth).json()["request_counts"]["errored"] == 2


# --- caccia alla finestra: due giri insieme


def gira_stato(banco, tmp_path, *args):
    """`stato.py` con l'unità ferma, come quando la finestra è lanciata a mano."""
    ferma = tmp_path / "systemctl-ferma"
    ferma.write_text("#!/bin/sh\necho inactive\n")
    ferma.chmod(0o755)
    stato = RADICE / "services" / "colab-elephant" / "stato.py"
    return subprocess.run([sys.executable, str(stato), *args], env={**banco.env, "STATO_SYSTEMCTL": str(ferma)},
                          capture_output=True, text=True, timeout=60)


def test_seconda_finestra_non_tocca_la_vm_della_prima(banco):
    banco.accoda(1)
    p = avviata(banco, FINTO_COLAB_AVVIO_S="3")
    r = banco.gira(FINESTRA_BLOCCO_S="0")
    assert r.returncode == 22, r.stderr
    assert list(sessioni_aperte(banco)) == ["so-batch"]
    _, err = p.communicate(timeout=60)
    assert p.returncode == 0, err  # la prima finisce, col suo `_window end`
    assert sum(x.startswith("new") for x in banco.chiamate()) == 1
    assert sum(x.startswith("stop") for x in banco.chiamate()) == 1
    f = banco.riassunto()["finestra"]
    assert (f["last_code"], f["last_items"]) == (0, 1)


@pytest.mark.parametrize("args", [(), ("--ferma-tutto",)])
def test_stato_non_ferma_la_finestra_lanciata_a_mano(banco, tmp_path, args):
    banco.accoda(1)
    p = avviata(banco, FINTO_COLAB_AVVIO_S="3")
    r = gira_stato(banco, tmp_path, *args)
    assert r.returncode == 0, r.stderr
    assert list(sessioni_aperte(banco)) == ["so-batch"] and segno(banco).exists()
    _, err = p.communicate(timeout=60)
    assert p.returncode == 0, err


# --- caccia alla finestra: permessi, budget di tempo, consegna degli esiti


def test_permesso_scritto_mentre_si_ferma_vale(banco, monkeypatch):
    """Un altro lavoro scrive il permesso e apre la VM dopo che `ferma_tutto` ha già guardato i permessi."""
    mod = finestra_mod()
    monkeypatch.setenv("COLAB_PERMESSO_JSON", banco.env["COLAB_PERMESSO_JSON"])
    altra_sessione(banco, "primo")  # un permesso c'è già: si ferma una sessione alla volta
    fermate = []

    class Finto(mod.Colab):
        def __call__(self, *args, timeout=120):
            fermate.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        def elenco(self):
            mod.permesso.concedi("nuovo", 600, pid=os.getpid())  # arriva adesso: permesso, poi `new`
            return [("nuovo", "finto-nuovo"), ("primo", "finto-primo")]

    Finto().ferma_tutto(True)
    assert fermate == []


@pytest.mark.parametrize("trascorsi_min,attesa_max_s", [(0, 1500), (59, 960), (74, 60)])
def test_attesa_del_lotto_non_oltre_la_vita_della_vm(monkeypatch, trascorsi_min, attesa_max_s):
    """Il guardiano rilascia la VM a `max_min` + 15 dall'avvio: un lotto non si aspetta oltre."""
    mod = finestra_mod()
    f = mod.Finestra()
    f.pol = {"max_min": 60, "lotto": 500, "cu_min": 5}
    f.inizio = f.avvio_da = time.monotonic() - trascorsi_min * 60
    attese = []
    lease = iter([{"lease_id": "w_1", "items": [{"item_id": 1}]}, {"items": []}])
    monkeypatch.setattr(mod, "chiama", lambda *a, **k: next(lease))
    monkeypatch.setattr(f, "lotto", lambda n, lid, elementi, attesa: attese.append(attesa))
    f.ciclo()
    shutil.rmtree(f.tmp)
    if trascorsi_min >= 60:
        assert attese == []  # oltre `max_min` non si prende più niente
    else:
        assert attese[0] == pytest.approx(attesa_max_s, abs=5)


@pytest.mark.parametrize("guasti,riesce", [(2, True), (3, False)])
def test_results_si_ritenta(monkeypatch, guasti, riesce):
    mod = finestra_mod()
    monkeypatch.setenv("FINESTRA_RISULTATI_ATTESA_S", "0")
    chiamate = []

    def finta(*a, **k):
        chiamate.append(a)
        if len(chiamate) <= guasti:
            raise mod.ErroreSO("finto")
        return {"accettati": 1}

    monkeypatch.setattr(mod, "chiama", finta)
    if riesce:
        assert mod.consegna("w_1", []) == {"accettati": 1}
    else:
        with pytest.raises(mod.Esito) as e:
            mod.consegna("w_1", [])
        assert e.value.codice == 14
    assert len(chiamate) == 3


def test_risposta_troncata_e_errore_di_system_one(monkeypatch):
    mod = finestra_mod()

    def tronca(*a, **k):
        raise mod.http.client.IncompleteRead(b"{")

    monkeypatch.setattr(mod.urllib.request, "urlopen", tronca)
    with pytest.raises(mod.ErroreSO):
        mod.chiama("GET", "/v1/systemone/batch")


def test_esito_con_separatore_unicode_non_si_perde(monkeypatch):
    """`svuota.py` scrive con `ensure_ascii=False`: U+2028 dentro una stringa non è la fine della riga."""
    mod = finestra_mod()
    f = mod.Finestra()
    consegnati = []
    esiti = f.tmp / "esiti-1.jsonl"
    esiti.write_text(json.dumps({"item_id": 1, "error": "HTTP 400: a\u2028b"}, ensure_ascii=False) + "\n",
                     encoding="utf-8")
    ok = subprocess.CompletedProcess((), 0, "", "")

    class Finto:
        def __call__(self, *a, **k):
            return ok

        def in_fondo(self, *a):
            pass

        def termina_figli(self):
            pass

        def attendi(self, nomi, tetto):
            return "FATTO-1"

        def scarica(self, nome, cartella):
            return esiti

    f.colab = Finto()
    monkeypatch.setattr(mod, "consegna", lambda lid, r: consegnati.extend(r) or {"accettati": len(r)})
    f.lotto(1, "w_1", [{"item_id": 1, "state": "x", "questions": {}}], 10)
    shutil.rmtree(f.tmp)
    assert [r["item_id"] for r in consegnati] == [1]
