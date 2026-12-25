"""Inoltro di una richiesta a un elemento della catena (PROGETTO §Contratto e §Ripiego).

Una sola ClientSession per processo. Nessun byte al chiamante prima che il provider abbia dato stato e intestazioni:
fino ad allora ogni esito recuperabile solleva Recuperabile e chi chiama decide (ripiego: Gateway.percorri). SSE inoltrato evento
per evento: si tiene solo l'evento in corso, per leggere usage e togliere il pezzo di solo usage non chiesto.
"""
import asyncio
import json
import time
from dataclasses import dataclass, field

import aiohttp
from aiohttp import web

import formati

DA_INOLTRARE = ("content-type", "accept", "anthropic-version", "anthropic-beta", "user-agent", "typesafe-danger-zone-images")
DA_RESTITUIRE = ("content-type", "retry-after", "x-request-id")
PREFISSI_RESTITUITI = ("x-ratelimit-", "anthropic-ratelimit-")
STATI_CHIAVE = (401, 402, 403, 429)   # problemi della chiave del gateway, non del chiamante (scostamento 1)


class Recuperabile(Exception):
    """Esito prima del primo byte al chiamante: tipo rete | tempo | 5xx | chiave (con stato e retry-after del provider)."""

    def __init__(self, tipo, stato=None, retry_after=None, chiave=None):
        super().__init__(tipo)
        self.tipo, self.stato, self.retry_after, self.chiave = tipo, stato, retry_after, chiave
        self.esito = None   # l'Esito del tentativo, per la riga del registro


@dataclass
class Esito:
    """Ciò che serve alla riga del registro (p6-07). Mai contenuto, mai chiavi."""
    provider: str
    modello: str
    chiave: int | None = None
    stato: int | None = None
    usage: tuple | None = None
    stream: bool = False
    errore: str | None = None
    ripiego: int = 0
    t0: float = field(default_factory=time.monotonic)


def _intestazioni_restituite(h):
    return {k: v for k, v in h.items() if k.lower() in DA_RESTITUIRE or k.lower().startswith(PREFISSI_RESTITUITI)}


class Inoltro:
    def __init__(self, cfg, chiavi):
        self.cfg, self.chiavi = cfg, chiavi
        self.sessione = None

    async def apri(self, _app=None):
        # auto_decompress: la risposta al chiamante è in chiaro, quindi content-encoding/length non si inoltrano
        self.sessione = aiohttp.ClientSession(auto_decompress=True, timeout=aiohttp.ClientTimeout(total=None))

    async def chiudi(self, _app=None):
        if self.sessione:
            await self.sessione.close()

    async def tenta(self, request, formato, provider, modello, grezzo, obj, metodo=None, ripiego=0, livello=None):
        """Una richiesta a provider/modello. Restituisce (risposta già pronta o già inviata, Esito); solleva Recuperabile
        (con l'Esito del tentativo in .esito)."""
        esito = Esito(provider, modello, ripiego=ripiego)
        try:
            return await self._tenta(esito, request, formato, provider, modello, grezzo, obj, metodo, ripiego, livello)
        except Recuperabile as r:
            r.esito = esito
            raise

    async def _tenta(self, esito, request, formato, provider, modello, grezzo, obj, metodo, ripiego, livello):
        p = self.cfg["provider"][provider]
        t = p["timeout"]
        corpo, togli = formati.corpo_provider(formato, grezzo, obj, modello)
        esito.stream = bool(obj.get("stream") is True) if isinstance(obj, dict) else False
        h = {k: request.headers[k] for k in DA_INOLTRARE if k in request.headers}
        # Solo a System One (provider `locale`): è lui a decidere se uscire. Permessi già controllati dal gateway.
        if formato == "systemone" and p["permesso"] == "locale" and livello is not None:
            h["x-service-tier"] = livello
        pool = self.chiavi[provider]
        if not pool.senza_chiavi:
            scelta = pool.scegli()
            if scelta is None:
                raise Recuperabile("chiave", retry_after=pool.attesa_minima())
            esito.chiave, chiave = scelta
            h.update(formati.intestazione_chiave(formato, chiave))
        url = formati.url_provider(formato, p["formati"][formato], modello, metodo)
        params = [(k, v) for k, v in request.query.items() if k != "key"] if formato == "gemini" else None
        if formato == "gemini":
            esito.stream = metodo == "streamGenerateContent"
        timeout = aiohttp.ClientTimeout(total=t["totale_s"], sock_connect=t["connessione_s"])
        try:
            resp = await asyncio.wait_for(
                self.sessione.request("POST", url, data=corpo, headers=h, params=params, timeout=timeout,
                                      allow_redirects=False), t["primo_byte_s"])
        except aiohttp.ClientError:
            raise Recuperabile("rete", chiave=esito.chiave)
        except asyncio.TimeoutError:
            raise Recuperabile("tempo", chiave=esito.chiave)
        try:
            esito.stato = resp.status
            if resp.status >= 500:
                raise Recuperabile("5xx", resp.status, chiave=esito.chiave)
            if resp.status in STATI_CHIAVE:
                if esito.chiave is not None:
                    pool.pausa(chiave, resp.status, resp.headers.get("retry-after"))
                raise Recuperabile("chiave", resp.status, resp.headers.get("retry-after"), esito.chiave)
            hr = _intestazioni_restituite(resp.headers)
            hr.update({"x-llm-provider": provider, "x-llm-model": modello, "x-llm-ripiego": str(ripiego)})
            if resp.status >= 400:
                esito.errore = "provider_4xx"
            if "text/event-stream" in resp.headers.get("content-type", ""):
                return await self._sse(request, resp, hr, formato, togli, esito), esito
            if esito.stream and formato == "gemini":   # streamGenerateContent senza alt=sse: array JSON, non analizzato
                if resp.status < 400:
                    esito.errore = "usage_mancante"
                return await self._grezzo(request, resp, hr, esito), esito
            try:
                corpo_r = await resp.read()
            except (aiohttp.ClientError, asyncio.TimeoutError):
                raise Recuperabile("rete", chiave=esito.chiave)
            if resp.status < 400:
                try:
                    esito.usage = formati.usage_json(formato, json.loads(corpo_r))
                except ValueError:
                    pass
            return web.Response(status=resp.status, body=corpo_r, headers=hr), esito
        finally:
            resp.release()

    @staticmethod
    def _tronca(request, sr, esito):
        """Flusso del provider interrotto: si chiude la connessione senza il terminatore, altrimenti aiohttp
        completerebbe la risposta e il chiamante la prenderebbe per intera."""
        esito.errore = "interrotto"
        if request.transport is not None:
            request.transport.close()
        return sr

    async def _grezzo(self, request, resp, hr, esito):
        sr = web.StreamResponse(status=resp.status, headers=hr)
        await sr.prepare(request)
        try:
            async for pezzo in resp.content.iter_any():
                await sr.write(pezzo)
        except ConnectionResetError:   # prima di ClientError: la ClientConnectionResetError di aiohttp è entrambe
            esito.errore = "chiamante_chiuso"
            return sr
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return self._tronca(request, sr, esito)
        await sr.write_eof()
        return sr

    async def _sse(self, request, resp, hr, formato, togli, esito):
        sr = web.StreamResponse(status=resp.status, headers=hr)
        await sr.prepare(request)
        resto, evento, dati = b"", b"", []
        try:
            async for pezzo in resp.content.iter_any():
                resto += pezzo
                while True:
                    i = resto.find(b"\n")
                    if i < 0:
                        break
                    riga, resto = resto[:i + 1], resto[i + 1:]
                    evento += riga
                    s = riga.rstrip(b"\r\n")
                    if s.startswith(b"data:"):
                        dati.append(s[6:] if s.startswith(b"data: ") else s[5:])
                    elif not s:   # fine dell'evento
                        await self._evento(sr, evento, dati, formato, togli, esito)
                        evento, dati = b"", []
            if evento + resto:
                await self._evento(sr, evento + resto, dati, formato, togli, esito)
        except ConnectionResetError:   # prima di ClientError: la ClientConnectionResetError di aiohttp è entrambe
            esito.errore = "chiamante_chiuso"
            return sr
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return self._tronca(request, sr, esito)
        await sr.write_eof()
        return sr

    @staticmethod
    async def _evento(sr, evento, dati, formato, togli, esito):
        obj = None
        if dati and dati != [b"[DONE]"]:
            try:
                obj = json.loads(b"\n".join(dati))
            except ValueError:
                obj = None
            esito.usage = formati.usage_evento(formato, obj, esito.usage)
        if not formati.pezzo_da_togliere(formato, obj, togli):
            await sr.write(evento)
