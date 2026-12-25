#!/usr/bin/env python3
"""Gateway LLM passante dell'host di produzione (pronoia P6; contratto: pronoia docs/p6/PROGETTO.md).

  gateway.py [--config F] [--host H] [--porta N] [--anche-fuori-loopback]

Configurazione: --config, LLM_GATEWAY_CONFIG o config/gateway.yaml di ai-stack. Ascolto: riga di comando, poi
LLM_GATEWAY_HOST/LLM_GATEWAY_PORTA, poi `ascolto` della configurazione. Stato sotto LLM_GATEWAY_HOME/stato o
~/.local/state/llm-gateway. Nel journal: versioni, porta, numeri; mai chiavi né contenuto.
"""
import argparse
import asyncio
import json
import logging
import os
import signal
import sys
import time

import aiohttp
import yaml
from aiohttp import web

import chiamanti
import chiavi
import config
import consumi
import formati
from inoltro import Inoltro, Recuperabile

log = logging.getLogger("llm-gateway")
LOOPBACK = ("127.0.0.1", "::1")
CORPO_MAX = 64 * 1024 * 1024   # immagini in base64 nelle richieste
USCITE_URGENTE = ("gemini", "jev")   # dove può mandare lo stato l'urgente di System One (config/livelli.yaml)


class ErroreGateway(Exception):
    def __init__(self, tipo, stato, messaggio, retry_after=None):
        super().__init__(messaggio)
        self.tipo, self.stato, self.messaggio, self.retry_after = tipo, stato, messaggio, retry_after
        self.esito, self.errore = None, tipo   # Esito dell'ultimo tentativo e tipo d'errore per il registro


def risposta_errore(formato, e):
    h = {"retry-after": str(e.retry_after)} if e.retry_after is not None else None
    return web.json_response(formati.errore(formato, e.tipo, e.stato, e.messaggio), status=e.stato, headers=h)


class Gateway:
    def __init__(self, cfg, percorso_chiamanti, percorso_chiavi):
        self.cfg = cfg
        self.percorso_chiavi = percorso_chiavi
        self.chiamanti = chiamanti.Chiamanti(percorso_chiamanti)
        self.chiavi = chiavi.carica(cfg, self.salva_chiavi)
        self.inoltro = Inoltro(cfg, self.chiavi)
        self.consumi = consumi.Consumi(cfg, os.path.join(os.path.dirname(percorso_chiavi), "consumi.jsonl"))
        self.rifiutate_auth, self._salvato = 0, 0.0
        self.salva_chiavi()

    def salva_chiavi(self):
        try:
            chiavi.scrivi_stato(self.chiavi, self.percorso_chiavi, {"rifiutate_auth": self.rifiutate_auth})
            self._salvato = time.monotonic()
        except OSError as e:
            log.error("stato/chiavi.json non scritto (%s)", type(e).__name__)

    def ricarica(self, *_):
        """SIGHUP: rilegge le sorgenti di chiavi (le pause delle chiavi che restano si conservano) e chiamanti.json."""
        for pool in self.chiavi.values():
            pool.ricarica()
        self.chiamanti.ricarica()
        self.salva_chiavi()
        log.info("ricarica: %d chiamanti attivi, chiavi %s", len(self.chiamanti),
                 ", ".join(f"{n} {len(p.chiavi)}" for n, p in self.chiavi.items()))

    # --- instradamento
    def permesso_provider(self, voce, provider):
        return chiamanti.permesso(voce, self.cfg["provider"][provider]["permesso"])

    def elementi(self, alias, formato, voce):
        """Elementi della catena dell'alias che parlano il formato e che il chiamante può usare, in ordine."""
        catena = self.cfg["alias"].get(alias)
        if catena is None:
            raise ErroreGateway("gateway_model", 404, f"alias sconosciuto: {alias}"[:120])
        nel_formato = [(p, m) for p, m in catena if formato in self.cfg["provider"][p]["formati"]]
        if not nel_formato:
            raise ErroreGateway("gateway_model", 404, f"l'alias {alias} non ha provider per il formato {formato}")
        permessi = [(p, m) for p, m in nel_formato if self.permesso_provider(voce, p)]
        if not permessi:
            raise ErroreGateway("gateway_permission", 403, f"nessun provider dell'alias {alias} è permesso a questo chiamante")
        return permessi

    def autentica(self, request):
        trovato = self.chiamanti.autentica(chiamanti.estrai_chiave(request))
        if trovato is None:
            self.rifiutate_auth += 1   # solo un contatore: chi bussa senza chiave non riempie il registro
            if time.monotonic() - self._salvato > 5:
                self.salva_chiavi()
            raise ErroreGateway("gateway_auth", 401, "chiave del gateway assente, sconosciuta o revocata")
        return trovato

    # --- rotte
    async def health(self, request):
        return web.json_response({"status": "ok"})

    async def models(self, request):
        try:
            _, voce = self.autentica(request)
        except ErroreGateway as e:
            return risposta_errore("openai", e)
        ids = [a for a, catena in self.cfg["alias"].items() if any(self.permesso_provider(voce, p) for p, _ in catena)]
        return web.json_response({"object": "list", "data": [{"id": a, "object": "model", "owned_by": "llm-gateway"} for a in ids]})

    async def openai(self, request):
        return await self.servi(request, "openai")

    async def anthropic(self, request):
        return await self.servi(request, "anthropic")

    async def systemone(self, request):
        return await self.servi(request, "systemone")

    async def gemini(self, request):
        alias, _, metodo = request.match_info["resto"].rpartition(":")
        if metodo not in ("generateContent", "streamGenerateContent"):
            return risposta_errore("gemini", ErroreGateway("gateway_model", 404, "metodo non supportato"))
        return await self.servi(request, "gemini", alias, metodo)

    async def servi(self, request, formato, alias=None, metodo=None):
        t0, m0 = time.time(), time.monotonic()
        try:
            nome, voce = self.autentica(request)
        except ErroreGateway as e:
            return risposta_errore(formato, e)
        livello = request.headers.get("x-service-tier")
        if (livello is not None and livello.strip().lower() == "urgent"
                and not all(chiamanti.permesso(voce, p) for p in USCITE_URGENTE)):
            log.info("chiamante %s: urgente non inoltrato, mancano i permessi %s", nome, "+".join(USCITE_URGENTE))
            livello = None
        esito = stato = errore = prenotata = None
        try:
            grezzo = await request.read()
            try:
                obj = json.loads(grezzo)
            except ValueError:
                obj = None
            if not isinstance(obj, dict):
                raise ErroreGateway("gateway_request", 400, "il corpo deve essere un oggetto JSON")
            if formato != "gemini":
                alias = obj.get("model") or (self.cfg["predefinito_systemone"] if formato == "systemone" else None)
                if not isinstance(alias, str) or not alias:
                    raise ErroreGateway("gateway_request", 400, "manca model")
            elementi = self.elementi(alias, formato, voce)
            stima = consumi.stima(self.cfg, elementi, len(grezzo), formati.max_uscita(formato, obj), t0)
            attesa = self.consumi.controlla(nome, voce, stima=stima)
            if attesa is not None:
                raise ErroreGateway("gateway_budget", 429, "budget o richieste al minuto del chiamante esauriti", attesa)
            prenotata = stima
            risposta, esito = await self.percorri(request, formato, elementi, grezzo, obj, metodo, livello)
            stato, errore = risposta.status, esito.errore
            if errore is None and stato < 400 and esito.usage is None:
                errore = "usage_mancante"
            return risposta
        except ErroreGateway as e:
            stato, errore, esito = e.stato, e.errore, e.esito
            return risposta_errore(formato, e)
        except asyncio.CancelledError:
            errore = "chiamante_chiuso"
            raise
        except Exception:
            stato, errore = 500, "gateway_internal"
            raise
        finally:
            if prenotata is not None:   # nessun await fino a `scrivi`: nessuno vede il budget senza l'una né l'altro
                self.consumi.libera(nome, prenotata)
            self.consumi.scrivi(nome, formato, alias if isinstance(alias, str) else None, t0,
                                int((time.monotonic() - m0) * 1000), stato, errore, esito, esito.ripiego if esito else 0)

    async def percorri(self, request, formato, elementi, grezzo, obj, metodo, livello=None):
        """Catena dell'alias (PROGETTO §Ripiego): su un esito recuperabile prima del primo byte si prova il prossimo elemento;
        su un problema di chiave la stessa richiesta riparte con la chiave successiva dello stesso provider."""
        ultimo = None
        for k, (provider, modello) in enumerate(elementi):
            for _ in range(len(self.chiavi[provider].chiavi) + 1):
                try:
                    return await self.inoltro.tenta(request, formato, provider, modello, grezzo, obj, metodo, ripiego=k,
                                                    livello=livello)
                except Recuperabile as r:
                    ultimo = r
                    if r.tipo == "chiave" and r.chiave is None and r.stato in (401, 402, 403):
                        # Provider senza chiavi che chiede di autenticarsi: errore di configurazione, non un guasto.
                        # Ripiegare manderebbe fuori, per sempre e in silenzio, ciò che doveva restare qui.
                        log.error("provider %s senza chiavi risponde %d: aggiungere la sorgente in gateway.yaml",
                                  provider, r.stato)
                        e = ErroreGateway("gateway_upstream", 502, "il provider rifiuta l'autenticazione del gateway")
                        e.esito = r.esito
                        raise e
                    if r.tipo != "chiave" or r.chiave is None:   # chiave None: provider senza chiavi o tutte in pausa
                        break
        e = self.da_recuperabile(ultimo)
        e.esito = ultimo.esito
        e.errore = ultimo.tipo if ultimo.tipo in ("rete", "tempo") else "gateway_upstream"
        raise e

    def da_recuperabile(self, r):
        if r.tipo == "tempo":
            return ErroreGateway("gateway_upstream", 504, "il provider non ha risposto in tempo")
        if r.tipo == "chiave":
            ra = r.retry_after if r.retry_after and str(r.retry_after).isdigit() else int(self.cfg["pausa_chiave_s"])
            return ErroreGateway("gateway_upstream", 429, "chiavi del provider esaurite o in pausa", ra)
        return ErroreGateway("gateway_upstream", 502, "provider in errore o irraggiungibile")

    async def aggancia_sighup(self, _app):
        asyncio.get_running_loop().add_signal_handler(signal.SIGHUP, self.ricarica)

    def app(self):
        a = web.Application(client_max_size=CORPO_MAX)
        a.router.add_get("/health", self.health)
        a.router.add_get("/v1/models", self.models)
        a.router.add_post("/v1/chat/completions", self.openai)
        a.router.add_post("/v1/messages", self.anthropic)
        a.router.add_post("/v1/systemone", self.systemone)
        a.router.add_post("/v1beta/models/{resto}", self.gemini)
        a.on_startup.append(self.aggancia_sighup)
        a.on_startup.append(self.inoltro.apri)
        a.on_cleanup.append(self.inoltro.chiudi)
        return a


def scrivi_pid(stato):
    os.makedirs(stato, mode=0o700, exist_ok=True)
    p = os.path.join(stato, "gateway.pid")
    with open(p, "w") as f:
        f.write(f"{os.getpid()}\n")
    return p


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default=os.environ.get("LLM_GATEWAY_CONFIG", config.CONFIG_PREDEFINITA))
    ap.add_argument("--host", default=os.environ.get("LLM_GATEWAY_HOST"))
    ap.add_argument("--porta", type=int, default=os.environ.get("LLM_GATEWAY_PORTA"))
    ap.add_argument("--anche-fuori-loopback", action="store_true", help="permette un host diverso da 127.0.0.1 e ::1")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    try:
        cfg = config.carica(a.config)
    except config.ErroreConfig as e:
        sys.exit(f"llm-gateway: configurazione: {e}")
    host = a.host or cfg["ascolto"]["host"]
    porta = int(a.porta or cfg["ascolto"]["porta"])
    if host not in LOOPBACK and not a.anche_fuori_loopback:
        sys.exit(f"llm-gateway: host {host} fuori dal loopback: serve --anche-fuori-loopback")
    log.info("avvio: python %s aiohttp %s yaml %s", sys.version.split()[0], aiohttp.__version__, yaml.__version__)
    percorso_chiamanti, stato = config.percorsi()
    gw = Gateway(cfg, percorso_chiamanti, os.path.join(stato, "chiavi.json"))
    log.info("ascolto %s:%d, %d chiamanti attivi", host, porta, len(gw.chiamanti))
    for nome, pool in gw.chiavi.items():
        log.info("provider %s: %s", nome, "senza chiavi (non autentica)" if pool.senza_chiavi else f"{len(pool.chiavi)} chiavi")
    pid = scrivi_pid(stato)
    try:
        web.run_app(gw.app(), host=host, port=porta, access_log=None, print=None)   # niente access log: ?key= è un segreto
    finally:
        try:
            os.unlink(pid)
        except OSError:
            pass


if __name__ == "__main__":
    main()
