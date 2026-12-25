#!/usr/bin/env python3
"""Finestra Colab della coda batch di System One (handoff decisioni-a-livelli, ARCHITETTURA §6). Gira sull'host.

Passi: 0 coda idonea (`colab_eligible` di `GET /v1/systemone/batch`; zero → esce 0 senza toccare Colab), 1 `whoami`
e `usage`, 2 nessuna sessione aperta (una con permesso valido, `permesso.py`, → esce 21 senza fermare niente), 3 `new` (3 tentativi), 4 upload e avvio fino a `PRONTO`, 5 canarino, 6 ciclo
`_lease` → `lotto-N.jsonl` → `svuota.py` → `FATTO-N` → `esiti-N.jsonl` → `_results`, 7 (`finally`) `stop`, verifica
con `sessions`, `stop --all` se serve, `_window end`.

Codici d'uscita: 0 riuscita (anche a coda vuota o a tempo finito), 1 System One non raggiungibile all'inizio,
10 token (nessun nuovo tentativo: serve il proprietario), 11 GPU non disponibile, 12 CU sotto `colab.cu_min`,
13 avvio o canarino falliti, 14 ciclo interrotto (gli esiti consegnati restano, i lease tornano in coda), 20 stop non
confermato, 21 sessione di un altro lavoro con permesso valido, 22 un'altra finestra (o lo spegnimento di `stato.py`)
in corso. Nessuna chiusura ferma sessioni con permesso valido. Una finestra alla volta: tiene il blocco su
`colab-finestra.lock` finché non ha spento, e senza blocco esce senza chiamare né Colab né System One.

Lo stato della VM si legge dai suoi file (`PRONTO`, `ERRORE`, `CANARINO`, `FATTO-N`), mai dall'esito di `colab exec`
(issue #220: «Connection was lost» con la VM che lavora). SIGTERM e SIGINT diventano un'eccezione che passa dal
`finally`. Il log ha una riga per passo, mai stati, domande o esiti.

Variabili: `COLAB_BIN` (predefinito `colab`), `SYSTEM_ONE_URL` (`http://127.0.0.1:11436`), `SYSTEM_ONE_API_KEY`
(mai stampata), `LIVELLI_JSON` (predefinito `config/rendered/livelli.json`: `colab.max_min`, `lotto`, `cu_min`).
Tempi, per le prove: `FINESTRA_BLOCCO_S` (60, attesa del blocco), `FINESTRA_SONDA_S` (10), `FINESTRA_NEW_ATTESA_S` (300), `FINESTRA_PRONTO_S` (`PRONTO_S`),
`FINESTRA_RISULTATI_ATTESA_S` (10).
Solo libreria standard.
"""
from __future__ import annotations

import http.client
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import permesso

QUI = Path(__file__).resolve().parent
RADICE = QUI.parent.parent
SESSIONE = "so-batch"
VM = "/content/elephant"
TETTO_MIN = 120          # tetto rigido della finestra, qualunque sia `colab.max_min`
CANARINO_MIN = 10        # giusti su 12
GUARDIANO_MARGINE_MIN = 15  # `avvio.py`: il guardiano rilascia la VM dopo `MAX_MIN + 15` dal suo avvio
# Inizio dell'`error` di `svuota.py` quando il server della VM non c'è più.
ERRORI_DI_RETE = ("URLError:", "ConnectionRefusedError:", "ConnectionResetError:", "RemoteDisconnected:")
CU_ORA_T4 = 0.93         # consumo della T4 misurato col saldo in dl-34 (0,33 CU in 21,2 min di VM): `cu` di `_window end`
                         # è una stima sul tempo di VM; `usage` dice 1,32/h, ma il saldo scende meno
PRONTO_S = 1200          # tetto del passo 4: `PRONTO` è arrivato a 309-662 s, quasi tutto download (90-420 s) (MISURE §Margini)
OK, ERRORE_SO, TOKEN, GPU, CU, AVVIO, PARZIALE, STOP = 0, 1, 10, 11, 12, 13, 14, 20
PERMESSA = 21
OCCUPATA = 22
CODICE_DEL_PASSO = {0: ERRORE_SO, 1: TOKEN, 2: STOP, 3: GPU, 4: AVVIO, 5: AVVIO, 6: PARZIALE}

log = logging.getLogger("finestra")


def segno_vm() -> Path:
    """C'è da prima di `new` finché lo spegnimento non è confermato. Solo allora un'assegnazione che la CLI locale non
    conosce (`[?]` in `sessions`) è di una finestra e si ferma per endpoint; senza, può essere un notebook del
    proprietario aperto dal browser sullo stesso account, e non si tocca."""
    stato = os.environ.get("COLAB_STATO_JSON")
    return (Path(stato) if stato else RADICE / "data" / "system-one" / "colab-stato.json").with_name("colab-vm-aperta")


def lucchetto() -> Path:
    """Il blocco di chi sta usando la sessione `so-batch`: la finestra mentre gira, `stato.py` mentre spegne."""
    return segno_vm().with_name("colab-finestra.lock")


class Esito(Exception):
    def __init__(self, codice: int, motivo: str):
        super().__init__(motivo)
        self.codice = codice


class Interrotta(BaseException):
    """Da SIGTERM/SIGINT: BaseException, così nessun `except Exception` la ferma prima del `finally`."""


def _interrompi(signum, _frame):
    raise Interrotta(signal.Signals(signum).name)


def _gia_in_chiusura(signum, _frame):
    # Non SIG_IGN: un segnale ignorato si eredita nei figli (`colab stop`); un gestore no.
    log.info("%s durante la chiusura: si completa lo spegnimento", signal.Signals(signum).name)


def _secondi(nome: str, predefinito: float) -> float:
    return float(os.environ.get(nome, predefinito))


def politica() -> dict:
    percorso = Path(os.environ.get("LIVELLI_JSON") or RADICE / "config" / "rendered" / "livelli.json")
    try:
        colab = json.loads(percorso.read_text()).get("colab") or {}
    except (OSError, ValueError, AttributeError):
        colab = {}
    return {"max_min": min(float(colab.get("max_min", 60)), TETTO_MIN),
            "lotto": int(colab.get("lotto", 500)), "cu_min": float(colab.get("cu_min", 5))}


class ErroreSO(Exception):
    pass


def chiama(metodo: str, percorso: str, corpo: dict | None = None, timeout: float = 120) -> dict:
    base = (os.environ.get("SYSTEM_ONE_URL") or "http://127.0.0.1:11436").rstrip("/")
    intestazioni = {"Accept": "application/json"}
    dati = None
    if corpo is not None:
        dati = json.dumps(corpo, ensure_ascii=False).encode()
        intestazioni["Content-Type"] = "application/json"
    if os.environ.get("SYSTEM_ONE_API_KEY"):
        intestazioni["Authorization"] = f"Bearer {os.environ['SYSTEM_ONE_API_KEY']}"
    richiesta = urllib.request.Request(base + percorso, data=dati, headers=intestazioni, method=metodo)
    try:
        with urllib.request.urlopen(richiesta, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise ErroreSO(f"{percorso}: HTTP {e.code}") from None
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
        raise ErroreSO(f"{percorso}: {type(e).__name__}") from None


def consegna(lease_id: str, risultati: list[dict]) -> dict:
    """`_results`, con tre tentativi: gli esiti sono già pagati sulla VM, e ripeterlo è innocuo (un elemento con
    l'esito ignora il secondo)."""
    for tentativo in (1, 2, 3):
        try:
            return chiama("POST", "/v1/systemone/batch/_results", {"lease_id": lease_id, "results": risultati})
        except ErroreSO as e:
            if tentativo == 3:
                raise Esito(PARZIALE, f"_results: {e}") from None
            log.info("passo 6: _results non riuscito al tentativo %d", tentativo)
            time.sleep(_secondi("FINESTRA_RISULTATI_ATTESA_S", 10))


class Colab:
    """La CLI `colab` (0.8.1). Mai l'uscita nel log: solo comando ed exit code."""

    def __init__(self):
        self.bin = os.environ.get("COLAB_BIN") or "colab"
        self.figli: list[subprocess.Popen] = []
        self.totali: int | None = None  # sessioni rimaste dopo l'ultimo `ferma_tutto`, permesse comprese

    def __call__(self, *args: str, timeout: float = 120) -> subprocess.CompletedProcess:
        try:
            return subprocess.run([self.bin, *args], capture_output=True, text=True, timeout=timeout,
                                  stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(args, -1, "", "timeout")
        except OSError as e:  # CLI assente o non eseguibile
            return subprocess.CompletedProcess(args, -1, "", type(e).__name__)

    def in_fondo(self, *args: str) -> subprocess.Popen:
        p = subprocess.Popen([self.bin, *args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        self.figli.append(p)
        return p

    def termina_figli(self) -> None:
        for p in self.figli:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(10)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
        self.figli.clear()

    def elenco(self) -> list[tuple[str, str]] | None:
        """(nome, endpoint) delle assegnazioni aperte sul server (righe `[nome] endpoint | …`; nome `?` se la CLI locale
        non la conosce), o None se `sessions` non risponde."""
        r = self("sessions")
        if r.returncode != 0:
            return None
        return [(riga[1:].split("] ", 1)[0], riga.split("] ", 1)[1].split(" | ", 1)[0]) for riga in r.stdout.splitlines()
                if riga.startswith("[") and not riga.startswith("[colab]") and "] " in riga]

    def sessioni(self) -> int | None:
        """Sessioni aperte, o None se `sessions` non risponde."""
        aperte = self.elenco()
        return None if aperte is None else len(aperte)

    def senza_permesso(self) -> list[tuple[str, str]] | None:
        """Le sessioni aperte senza un permesso valido, o None se `sessions` non risponde. Prima l'elenco e poi i
        permessi: chi apre scrive il suo prima di `new`, quindi ogni sessione elencata lo ha già."""
        aperte = self.elenco()
        if aperte is None:
            return None
        coperte = permesso.sessioni_coperte()
        return [(nome, endpoint) for nome, endpoint in aperte if nome not in coperte]

    def estranee(self) -> int | None:
        """Quante sono le `senza_permesso`."""
        aperte = self.senza_permesso()
        return None if aperte is None else len(aperte)

    def autenticata(self) -> bool:
        r = self("whoami")
        return r.returncode == 0 and "auth/colaboratory" in r.stdout

    def ferma_tutto(self, anche_del_server: bool) -> int | None:
        """Ferma le sessioni senza permesso e restituisce quante ne restano (None se non si sa). `stop --all` solo se
        nessun permesso è valido: scorre le sessioni dello stato locale della CLI, anche quelle permesse. Un'assegnazione
        che conosce solo il server (`[?]`: `new` ucciso fra l'assegnazione e il salvataggio, o uscito per `ReadTimeout`
        con la VM già assegnata) si ferma per endpoint con `stop -s`, se `anche_del_server` (vedi `segno_vm`)."""
        if not permesso.sessioni_coperte():
            self("stop", "--all", timeout=300)
        else:
            for nome, _ in self.senza_permesso() or []:
                if nome != "?":
                    self("stop", "-s", nome, timeout=300)
        if anche_del_server:
            for _, endpoint in self.senza_permesso() or []:
                self("stop", "-s", endpoint, timeout=300)
        rimaste = self.elenco()
        if rimaste is None:
            self.totali = None
            return None
        self.totali = len(rimaste)
        coperte = permesso.sessioni_coperte()
        return sum(nome not in coperte for nome, _ in rimaste)

    def file_vm(self) -> set[str]:
        r = self("ls", "-s", SESSIONE, VM)
        return {riga.strip().rstrip("/") for riga in r.stdout.splitlines()} if r.returncode == 0 else set()

    def attendi(self, nomi: set[str], tetto_s: float) -> str | None:
        """Il primo dei `nomi` che compare sulla VM entro `tetto_s`, o None."""
        fine = time.monotonic() + tetto_s
        sonda = _secondi("FINESTRA_SONDA_S", 10)
        while True:
            trovati = nomi & self.file_vm()
            if trovati:
                return sorted(trovati)[0]
            if time.monotonic() >= fine:
                return None
            time.sleep(sonda)

    def scarica(self, nome: str, cartella: Path) -> Path:
        dest = cartella / nome
        r = self("download", "-s", SESSIONE, f"{VM}/{nome}", str(dest), timeout=600)
        if r.returncode != 0 or not dest.is_file():
            raise Esito(PARZIALE, f"download di {nome} non riuscito (exit {r.returncode})")
        return dest


class Finestra:
    def __init__(self):
        self.pol = politica()
        self.colab = Colab()
        self.inizio = time.monotonic()
        self.avvio_da = self.inizio  # quando parte `avvio.py`, e con lui il guardiano
        self.passo = 0
        self.toccata = False     # Colab chiamato: il `finally` deve spegnere e verificare
        self.aperta = False      # `new` tentato: una VM può esistere
        self.vm_da: float | None = None
        self.canarino: int | None = None
        self.elementi = 0
        self.tmp = Path(tempfile.mkdtemp(prefix="finestra-"))

    def segna(self, passo: int, msg: str, *a) -> None:
        self.passo = passo
        log.info(f"passo {passo}: {msg}", *a)

    def esegui(self) -> int:
        self.segna(0, "coda")
        try:
            chiama("POST", "/v1/systemone/batch/_window", {"event": "start"})
            coda = chiama("GET", "/v1/systemone/batch")["coda"]
        except ErroreSO as e:
            raise Esito(ERRORE_SO, f"System One: {e}") from None
        idonei = coda.get("colab_eligible", coda.get("queued", 0))
        if not idonei:
            self.segna(0, "nessun elemento idoneo: nessuna VM")
            return OK
        self.segna(0, "%d elementi idonei", idonei)
        self.verifica_account()
        self.svuota_sessioni()
        self.apri()
        self.avvia()
        self.prova_canarino()
        return self.ciclo()

    def verifica_account(self) -> None:
        self.segna(1, "whoami e usage")
        self.toccata = True
        r = self.colab("whoami")
        if r.returncode != 0 or "auth/colaboratory" not in r.stdout:
            raise Esito(TOKEN, f"whoami non valido (exit {r.returncode}): serve il login del proprietario")
        r = self.colab("usage")
        if r.returncode != 0:
            raise Esito(TOKEN, f"usage non riuscito (exit {r.returncode}): serve il login del proprietario")
        saldo = None
        for riga in r.stdout.splitlines():
            if riga.startswith("Current balance:"):
                try:
                    saldo = float(riga.split(":", 1)[1].split()[0])
                except (IndexError, ValueError):
                    pass
        if saldo is None or saldo < self.pol["cu_min"]:
            raise Esito(CU, f"saldo CU {saldo} sotto {self.pol['cu_min']:g}")

    def svuota_sessioni(self) -> None:
        self.segna(2, "sessioni")
        aperte = self.colab.elenco()
        coperte = permesso.sessioni_coperte()
        if any(nome in coperte for nome, _ in aperte or []):
            self.toccata = False  # niente di suo aperto: la chiusura non deve toccare Colab
            raise Esito(PERMESSA, "sessione di un altro lavoro con permesso valido: nessuna VM, nessuno stop")
        n = None if aperte is None else len(aperte)
        if n:
            log.info("passo 2: %d sessioni già aperte, si fermano", n)
            n = self.colab.ferma_tutto(segno_vm().exists())
        if n != 0:
            raise Esito(STOP, f"sessioni non svuotate ({n})")

    def apri(self) -> None:
        self.segna(3, "new")
        segno_vm().parent.mkdir(parents=True, exist_ok=True)
        segno_vm().touch()
        for tentativo in range(1, 4):
            self.aperta = True
            r = self.colab("new", "-s", SESSIONE, "--gpu", "T4", timeout=900)
            if r.returncode == 0:
                self.vm_da = time.monotonic()
                self.segna(3, "VM aperta al tentativo %d", tentativo)
                return
            log.info("passo 3: new non riuscito al tentativo %d (exit %d)", tentativo, r.returncode)
            if self.colab.estranee():  # un `new` fallito può aver assegnato lo stesso una VM
                self.colab.ferma_tutto(True)
            if tentativo < 3:
                time.sleep(_secondi("FINESTRA_NEW_ATTESA_S", 300))
        raise Esito(GPU, "GPU non disponibile dopo 3 tentativi")

    def avvia(self) -> None:
        self.segna(4, "avvio e upload")
        # Prima l'avvio: `avvio.py` crea `VM` e scrive `avvio.log` per prima cosa (arma il guardiano). Un upload in una
        # cartella che non esiste fallisce (HTTP 500 dal kernel, misurato in dl-34) e la CLI non ha un mkdir.
        self.avvio_da = time.monotonic()
        self.colab.in_fondo("exec", "-s", SESSIONE, "--timeout", "0", "--env", f"MAX_MIN={self.pol['max_min']:g}",
                            "-f", str(QUI / "avvio.py"))
        tetto = time.monotonic() + _secondi("FINESTRA_PRONTO_S", PRONTO_S)  # un solo tetto per cartella e PRONTO
        if self.colab.attendi({"avvio.log", "PRONTO", "ERRORE"}, _secondi("FINESTRA_PRONTO_S", PRONTO_S)) is None:
            raise Esito(AVVIO, f"{VM} non creata in tempo")
        for nome in ("avvio.py", "svuota.py", "canarino.jsonl"):
            r = self.colab("upload", "-s", SESSIONE, str(QUI / nome), f"{VM}/{nome}", timeout=300)
            if r.returncode != 0:
                raise Esito(AVVIO, f"upload di {nome} non riuscito (exit {r.returncode})")
        trovato = self.colab.attendi({"PRONTO", "ERRORE"}, max(0.0, tetto - time.monotonic()))
        self.colab.termina_figli()
        if trovato != "PRONTO":
            raise Esito(AVVIO, "avvio fallito (ERRORE sulla VM)" if trovato else "PRONTO non arrivato in tempo")
        self.segna(4, "PRONTO")

    def prova_canarino(self) -> None:
        self.segna(5, "canarino")
        self.canarino = 0
        # `colab exec` fa girare il file nel kernel della VM (CLI 0.8.1, `commands/execution.py`): le `--env` restano
        # per gli exec seguenti e `sys.argv` è quello del kernel, quindi a `svuota.py` si passano sempre tutte e due.
        self.colab.in_fondo("exec", "-s", SESSIONE, "--timeout", "0", "--env", "CANARINO=1",
                            "--env", "LOTTO=", "-f", str(QUI / "svuota.py"))
        trovato = self.colab.attendi({"CANARINO", "ERRORE-CANARINO"}, 600)
        self.colab.termina_figli()
        if trovato is None:
            raise Esito(AVVIO, "CANARINO non arrivato in tempo")
        if trovato != "CANARINO":
            raise Esito(AVVIO, "svuota.py fallito sulla VM (ERRORE-CANARINO)")
        try:
            conti = json.loads(self.colab.scarica("CANARINO", self.tmp).read_text())
            giusti, totale = int(conti["giusti"]), int(conti["totale"])
        except Esito:
            raise Esito(AVVIO, "CANARINO non scaricato") from None
        except (ValueError, KeyError, TypeError):
            raise Esito(AVVIO, "CANARINO illeggibile") from None
        if giusti < CANARINO_MIN:
            raise Esito(AVVIO, f"canarino {giusti}/{totale}, servono {CANARINO_MIN}")
        self.canarino = 1
        self.segna(5, "canarino %d/%d", giusti, totale)

    def ciclo(self) -> int:
        self.segna(6, "ciclo")
        scadenza = self.inizio + self.pol["max_min"] * 60
        tetto = self.inizio + TETTO_MIN * 60
        attesa_lotto = max(600, 3 * self.pol["lotto"])
        # Un lotto preso entro `max_min` si aspetta anche oltre, ma non oltre il rilascio della VM.
        fine_vm = min(tetto, self.avvio_da + (self.pol["max_min"] + GUARDIANO_MARGINE_MIN) * 60)
        n = 0
        while time.monotonic() < scadenza:
            try:
                lease = chiama("POST", "/v1/systemone/batch/_lease",
                               {"max": self.pol["lotto"], "ttl_s": int(attesa_lotto + 600)})
            except ErroreSO as e:
                raise Esito(PARZIALE, f"_lease: {e}") from None
            elementi = lease.get("items") or []
            if not elementi:
                self.segna(6, "coda vuota dopo %d lotti", n)
                return OK
            n += 1
            self.lotto(n, lease["lease_id"], elementi, min(attesa_lotto, fine_vm - time.monotonic()))
        self.segna(6, "max_min raggiunto dopo %d lotti", n)
        return OK

    def lotto(self, n: int, lease_id: str, elementi: list[dict], attesa_s: float) -> None:
        nome = f"lotto-{n}.jsonl"
        locale = self.tmp / nome
        with open(locale, "w", encoding="utf-8") as f:
            for e in elementi:
                f.write(json.dumps({"item_id": e["item_id"], "state": e["state"], "questions": e["questions"]},
                                   ensure_ascii=False) + "\n")
        r = self.colab("upload", "-s", SESSIONE, str(locale), f"{VM}/{nome}", timeout=600)
        locale.unlink()
        if r.returncode != 0:
            raise Esito(PARZIALE, f"upload di {nome} non riuscito (exit {r.returncode})")
        self.colab.in_fondo("exec", "-s", SESSIONE, "--timeout", "0", "--env", "CANARINO=0",
                            "--env", f"LOTTO={n}", "-f", str(QUI / "svuota.py"))
        trovato = self.colab.attendi({f"FATTO-{n}", f"ERRORE-{n}"}, attesa_s)
        self.colab.termina_figli()
        if trovato is None:
            raise Esito(PARZIALE, f"FATTO-{n} non arrivato in tempo")
        if trovato != f"FATTO-{n}":
            raise Esito(PARZIALE, f"svuota.py fallito sulla VM (ERRORE-{n})")
        esiti = self.colab.scarica(f"esiti-{n}.jsonl", self.tmp)
        attesi = {e["item_id"] for e in elementi}
        risultati = []
        # Solo `\n`: `splitlines` spezza anche a U+2028, che in JSON può stare dentro una stringa.
        for riga in esiti.read_text(encoding="utf-8").split("\n"):
            try:
                e = json.loads(riga)
            except ValueError:
                continue
            if isinstance(e, dict) and e.get("item_id") in attesi and ("response" in e or "error" in e):
                risultati.append({"item_id": e["item_id"], **({"response": e["response"]} if "response" in e
                                                               else {"error": str(e["error"])})})
        esiti.unlink()
        # Un guasto della VM non dice niente dell'elemento: non si consegna, il lease scade e l'elemento torna in coda
        # (e al suo `fallback`). `HTTP 4xx` è invece il rifiuto dell'input, e resta il suo esito.
        nessuno = len(risultati) > 1 and not any("response" in r for r in risultati)
        guasti = [r for r in risultati if "error" in r and (
            r["error"].startswith(ERRORI_DI_RETE) or (nessuno and not r["error"].startswith("HTTP 4")))]
        risultati = [r for r in risultati if r not in guasti]
        conti = consegna(lease_id, risultati)
        self.elementi += int(conti.get("accettati", 0))
        self.segna(6, "lotto %d: %d elementi, %d esiti, %d accettati", n, len(elementi), len(risultati),
                   conti.get("accettati", 0))
        if guasti:
            raise Esito(PARZIALE, f"la VM non risponde: {len(guasti)} elementi del lotto {n} restano in coda")

    def chiudi(self, codice: int) -> int:
        """Passo 7: spegne e verifica. Restituisce il codice finale (20 se lo stop non è confermato)."""
        self.colab.termina_figli()
        shutil.rmtree(self.tmp, ignore_errors=True)
        if not self.toccata:
            return codice
        self.passo = 7
        if not self.colab.autenticata():
            # Col login scaduto `stop -s` spegne il kernel della VM (e il guardiano che ci gira) e poi fallisce
            # `unassign`: la VM resterebbe accesa senza guardiano. Meglio lasciarla al guardiano.
            if not self.aperta:
                log.info("passo 7: login non valido, nessuna VM aperta da questa finestra")
                return codice
            log.warning("passo 7: login non valido: nessuno stop, la VM la rilascia il guardiano")
            return STOP
        self.colab("stop", "-s", SESSIONE, timeout=300)
        n = self.colab.estranee()
        if n != 0:
            log.info("passo 7: dopo stop -s le sessioni sono %s, si fermano", n)
            n = self.colab.ferma_tutto(self.aperta or segno_vm().exists())
        if n == 0:
            segno_vm().unlink(missing_ok=True)
            log.info("passo 7: nessuna sessione aperta senza permesso")
            return codice
        if n is None and not self.aperta:
            # Token scaduto prima di `new`: `sessions` non risponde, ma questa finestra non ha aperto niente.
            log.info("passo 7: sessioni non verificabili, nessuna VM aperta da questa finestra")
            return codice
        log.warning("passo 7: stop non confermato (sessioni: %s)", n)
        return STOP

    def fine(self, codice: int) -> None:
        cu = 0.0 if self.vm_da is None else round((time.monotonic() - self.vm_da) / 3600 * CU_ORA_T4, 3)
        corpo = {"event": "end", "code": codice, "items": self.elementi, "cu": cu, "canary_ok": self.canarino}
        try:
            chiama("POST", "/v1/systemone/batch/_window", corpo)
        except ErroreSO as e:
            log.warning("_window end non registrato: %s", e)
        log.info("fine: codice %d, %d elementi, ~%.3f CU", codice, self.elementi, cu)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s finestra: %(message)s", stream=sys.stderr)
    with permesso.blocco(lucchetto(), _secondi("FINESTRA_BLOCCO_S", 60)) as libero:
        if not libero:
            log.warning("un'altra finestra o lo spegnimento di stato.py è in corso → codice %d", OCCUPATA)
            return OCCUPATA
        return corsa()


def corsa() -> int:
    signal.signal(signal.SIGTERM, _interrompi)
    signal.signal(signal.SIGINT, _interrompi)
    f = None
    codice = PARZIALE
    try:
        f = Finestra()
        codice = f.esegui()
    except Esito as e:
        codice = e.codice
        log.warning("passo %d: %s → codice %d", f.passo if f else 0, e, codice)
    except Interrotta as e:
        codice = PARZIALE
        log.warning("passo %d: interrotta da %s → codice %d", f.passo if f else 0, e, codice)
    except Exception as e:  # noqa: BLE001 — imprevisto: il codice del passo in corso, e comunque lo spegnimento
        codice = CODICE_DEL_PASSO.get(f.passo if f else 0, PARZIALE)
        log.warning("passo %d: errore imprevisto %s → codice %d", f.passo if f else 0, type(e).__name__, codice)
    finally:
        signal.signal(signal.SIGTERM, _gia_in_chiusura)
        signal.signal(signal.SIGINT, _gia_in_chiusura)
        if f is not None:
            codice = f.chiudi(codice)
            f.fine(codice)
    return codice


if __name__ == "__main__":
    sys.exit(main())
