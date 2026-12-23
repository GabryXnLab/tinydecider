"""Chiavi dei provider (PROGETTO §Chiavi e rotazione). Le legge solo il processo del gateway; nei log va il percorso
della sorgente e il numero di chiavi, mai un valore.

Rotazione a giro, pause (429: retry-after o pausa_chiave_s; 401/402/403: un'ora), ricarica a SIGHUP e stato/chiavi.json
(per provider: quante chiavi, quali in pausa con gli ultimi 4 hex dello SHA-256 e il «fino»; mai un valore).
"""
import datetime
import email.utils
import hashlib
import json
import logging
import os
import time

log = logging.getLogger("llm-gateway")


def _leggi_file(percorso):
    with open(percorso) as f:
        return [r.strip() for r in f if r.strip() and not r.strip().startswith("#")]


def _leggi_env(percorso, variabile):
    with open(percorso) as f:
        for r in f:
            r = r.strip()
            if r.startswith("export "):
                r = r[7:].lstrip()
            nome, uguale, valore = r.partition("=")
            if uguale and nome.strip() == variabile:
                v = valore.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                return [v] if v else []
    return []


def leggi_sorgente(sorgente):
    """file:<percorso> (una chiave per riga, # commento) o env:<percorso>:<VARIABILE>. Errore → zero chiavi."""
    tipo, _, resto = sorgente.partition(":")
    try:
        if tipo == "file":
            return _leggi_file(os.path.expanduser(resto))
        if tipo == "env":
            percorso, _, var = resto.rpartition(":")
            return _leggi_env(os.path.expanduser(percorso), var)
    except OSError:
        return []
    log.error("sorgente di chiavi non riconosciuta: serve file:… o env:…:VAR")
    return []


PAUSA_MAX_S = 86400
PAUSA_CHIAVE_ROTTA_S = 3600   # 401/402/403 del provider: la chiave non va, riprovarla a breve non serve


def secondi_retry_after(valore):
    """retry-after in secondi (intero o data HTTP) → secondi interi ≥ 1, oppure None se assente o illeggibile."""
    if not valore:
        return None
    v = str(valore).strip()
    if v.isdigit():
        return max(1, int(v))
    try:
        return max(1, int(email.utils.parsedate_to_datetime(v).timestamp() - time.time()))
    except (TypeError, ValueError):
        return None


def _nome_sorgente(sorgente):
    """Ciò che di una sorgente si può scrivere nel log: una chiave messa al posto della sorgente resta fuori."""
    if sorgente.startswith("file:"):
        return sorgente
    if sorgente.startswith("env:"):
        return sorgente.rsplit(":", 1)[0]
    return "una sorgente non riconosciuta"


def _sha(chiave):
    return hashlib.sha256(chiave.encode()).hexdigest()


class Pool:
    """Chiavi di un provider, senza doppioni (stesso SHA-256). senza_chiavi = il provider non autentica (llama-swap)."""

    def __init__(self, provider, sorgenti, pausa_s=60, su_cambio=None):
        self.provider, self.sorgenti, self.pausa_s, self.su_cambio = provider, list(sorgenti), pausa_s, su_cambio
        self.senza_chiavi = not sorgenti
        self.chiavi, self.pause, self.prossima = [], {}, 0   # pause: sha completo → scadenza (epoch)
        self._leggi()

    def _leggi(self):
        self.chiavi, visti = [], set()
        for s in self.sorgenti:
            trovate = leggi_sorgente(s)
            if not trovate:
                log.warning("provider %s: 0 chiavi da %s", self.provider, _nome_sorgente(s))
            for k in trovate:
                if _sha(k) not in visti:
                    visti.add(_sha(k))
                    self.chiavi.append(k)
        self.pause = {h: f for h, f in self.pause.items() if h in visti and f > time.time()}   # le pause delle chiavi che restano si conservano

    def ricarica(self):
        self._leggi()
        self.prossima = 0

    def scegli(self):
        """(indice, chiave) della prossima non in pausa, a giro; None se non ce n'è (nessuna chiave o tutte in pausa)."""
        ora, n = time.time(), len(self.chiavi)
        for passo in range(n):
            i = (self.prossima + passo) % n
            if self.pause.get(_sha(self.chiavi[i]), 0) <= ora:
                self.prossima = (i + 1) % n
                return i, self.chiavi[i]
        return None

    def pausa(self, chiave, stato, retry_after=None):
        """Mette in pausa la chiave: 429 per retry-after (al più un giorno) o pausa_chiave_s; 401/402/403 per un'ora.
        Si passa la chiave e non l'indice: con un SIGHUP a richiesta in volo l'indice indica un'altra chiave."""
        if chiave not in self.chiavi:
            return
        if stato == 429:
            s = min(secondi_retry_after(retry_after) or max(1, int(self.pausa_s)), PAUSA_MAX_S)
        else:
            s = PAUSA_CHIAVE_ROTTA_S
        self.pause[_sha(chiave)] = time.time() + s
        log.warning("provider %s: chiave %d in pausa per %d s (stato %s)", self.provider, self.chiavi.index(chiave), s, stato)
        if self.su_cambio:
            self.su_cambio()

    def attesa_minima(self):
        """Secondi alla prima chiave che torna disponibile (per il retry-after di un 429 del gateway); None senza chiavi."""
        if not self.chiavi:
            return None
        ora = time.time()
        return max(1, int(min(self.pause.get(_sha(k), ora) for k in self.chiavi) - ora + 0.999))

    def stato(self):
        ora = time.time()
        pause = [{"indice": i, "sha": _sha(k)[-4:],
                  "fino": datetime.datetime.fromtimestamp(self.pause[_sha(k)], datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
                 for i, k in enumerate(self.chiavi) if self.pause.get(_sha(k), 0) > ora]
        return {"chiavi": len(self.chiavi), "in_pausa": len(pause), "pause": pause}


def carica(cfg, su_cambio=None):
    return {nome: Pool(nome, p["chiavi"], cfg["pausa_chiave_s"], su_cambio) for nome, p in cfg["provider"].items()}


def scrivi_stato(pools, percorso, contatori=None):
    """stato/chiavi.json (un oggetto per provider, più i contatori numerici del gateway), scrittura atomica 0600."""
    os.makedirs(os.path.dirname(percorso), mode=0o700, exist_ok=True)
    tmp = f"{percorso}.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({**{n: p.stato() for n, p in pools.items()}, **(contatori or {})}, f, indent=1)
        f.write("\n")
    os.replace(tmp, percorso)
