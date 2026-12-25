"""Endpoint batch di System One (handoff decisioni-a-livelli, ARCHITETTURA §5): pubblici e interni (`_lease`, `_results`, `_window`).

Autenticazione, validazione delle domande e politica vengono da `app` (importato a metà: si usano solo a richiesta
servita). La `Coda` si apre alla prima richiesta, dal percorso in `CODA_DB`, così l'app parte anche senza `/data`.
Mai uno `state` in log o negli errori.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import app as so
import coda
import guardia
import scadenze
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

router = APIRouter()

MAX_RICHIESTE = 5000
MAX_TOKEN_STATO = 12_000
SCADENZA_PREDEFINITA_S = 129_600
SCADENZA_MIN_S, SCADENZA_MAX_S = 3600, 604_800
_CUSTOM_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_CAMPI_COLAB = ("auth_ok", "token_expires_min", "cu_balance", "sessions_open", "orphan_stopped_24h")

_coda: coda.Coda | None = None
_apertura = threading.Lock()


def _la_coda() -> coda.Coda:
    global _coda
    with _apertura:
        if _coda is None:
            _coda = coda.Coda(os.environ.get("CODA_DB", "/data/coda.sqlite"))
        return _coda


def _intero(v, minimo: int, massimo: int, nome: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not minimo <= v <= massimo:
        raise so.BadRequest(f"{nome}: intero fra {minimo} e {massimo}")
    return v


def _prossima_finestra_ts(ora: float) -> float | None:
    """Prossima occorrenza di `colab.finestra_utc` dopo `ora` (epoch), o None senza orario in politica."""
    orario = so._livelli().colab.get("finestra_utc")
    try:
        ore, minuti = (int(x) for x in str(orario).split(":"))
        adesso = datetime.fromtimestamp(ora, timezone.utc)
        prossima = adesso.replace(hour=ore, minute=minuti, second=0, microsecond=0)
    except (TypeError, ValueError):
        return None
    if prossima <= adesso:
        prossima += timedelta(days=1)
    return prossima.timestamp()


def _prossima_finestra() -> str | None:
    ts = _prossima_finestra_ts(time.time())
    return None if ts is None else coda._iso(ts)


def _con_finestra(stato: dict) -> dict:
    return {**stato, "next_window_at": _prossima_finestra()}


def _valida_lotto(body: dict) -> tuple[list[dict], dict]:
    richieste = body.get("requests")
    if not isinstance(richieste, list) or not 1 <= len(richieste) <= MAX_RICHIESTE:
        raise so.BadRequest(f"requests: lista di 1-{MAX_RICHIESTE} elementi")
    visti: set[str] = set()
    for i, r in enumerate(richieste):
        if not isinstance(r, dict):
            raise so.BadRequest(f"requests[{i}]: deve essere un oggetto")
        cid = r.get("custom_id")
        if not isinstance(cid, str) or not _CUSTOM_ID.fullmatch(cid):
            raise so.BadRequest(f"requests[{i}]: custom_id di 1-64 caratteri [A-Za-z0-9_-]")
        if cid in visti:
            raise so.BadRequest(f"requests[{i}]: custom_id duplicato")
        visti.add(cid)
        stato, domande = r.get("state"), r.get("questions")
        if stato is None or not isinstance(domande, dict) or not domande:
            raise so.BadRequest(f"requests[{i}]: state e questions sono obbligatori")
        testo = stato if isinstance(stato, str) else json.dumps(stato, ensure_ascii=False)
        if len(testo) / 3 > MAX_TOKEN_STATO:
            raise so.BadRequest(f"requests[{i}]: state oltre i {MAX_TOKEN_STATO} token stimati")
        try:
            for qid, q in domande.items():
                so._options(qid, q)
        except so.BadRequest as exc:
            raise so.BadRequest(f"requests[{i}]: {exc}") from exc
    predefinita = int(so._livelli().batch.get("scadenza_s") or SCADENZA_PREDEFINITA_S)
    scadenza = _intero(body.get("expires_in_s", predefinita), SCADENZA_MIN_S, SCADENZA_MAX_S, "expires_in_s")
    fallback = body.get("fallback", "local")
    if fallback not in coda.FALLBACK:
        raise so.BadRequest("fallback: local, cloud o none")
    local_only = body.get("local_only", False)
    if not isinstance(local_only, bool):
        raise so.BadRequest("local_only: booleano")
    caller, key = body.get("caller"), body.get("key")
    for nome, v in (("caller", caller), ("key", key)):
        if v is not None and not isinstance(v, str):
            raise so.BadRequest(f"{nome}: stringa")
    return richieste, {"expires_in_s": scadenza, "fallback": fallback, "local_only": local_only,
                       "caller": caller, "key": key}


def _oggetto(testo: bytes) -> dict:
    body = so._json_stretto(testo)
    if not isinstance(body, dict):
        raise so.BadRequest("il body deve essere un oggetto JSON")
    return body


async def _corpo(request: Request) -> dict:
    return _oggetto(await so._leggi_corpo(request))


def _non_autorizzato(request: Request) -> JSONResponse | None:
    try:
        so._check_auth(request)
    except PermissionError:
        return so._error(401, "unauthorized")
    return None


def _colab() -> dict:
    percorso = Path(os.environ.get("COLAB_STATO_JSON", "/data/colab-stato.json"))
    try:
        dati = json.loads(percorso.read_text())
        if not isinstance(dati, dict):
            raise ValueError
    except (OSError, ValueError):
        dati = {}
    out = {}
    for campo in _CAMPI_COLAB:
        try:
            out[campo] = int(dati[campo])
        except (KeyError, TypeError, ValueError):
            out[campo] = -1
    controllo = dati.get("checked_at")
    out["checked_at"] = controllo if isinstance(controllo, str) else None
    return out


async def _servi(state, questions: dict, via: str) -> dict:
    """Percorso del ripiego e dello svuotamento locale per `scadenze`: risposta con la forma della sincrona."""
    modello = so.DEFAULT_MODEL
    cfg = so._load_catalog()[modello]
    specs = {qid: so._options(qid, q) for qid, q in questions.items()}

    async def locale() -> tuple[dict, dict]:
        return await so._serve_local(modello, cfg, state, specs)

    servito = None
    if via == "cloud":
        answers, usage, servito = await so._livelli().servi_urgente(state, specs, locale, so._http())
    else:
        answers, usage = await locale()
    usage["service_tier"] = "batch"
    return {"model": servito or modello, "answers": answers, "usage": usage}


async def _gira_scadenze() -> None:
    await asyncio.sleep(scadenze.GIRO_S)  # il primo giro dopo un minuto: l'avvio resta rapido
    while True:
        try:
            s = scadenze.Scadenze(_la_coda(), servi=_servi, occupato=lambda: so._sincrone > 0,
                                  prossima_finestra=_prossima_finestra_ts,
                                  carico_max=float(so._livelli().batch.get("carico_max") or 8))
        except Exception as e:  # noqa: BLE001 — coda non apribile (es. senza volume): si riprova al prossimo giro
            so.log.warning("batch: coda non disponibile (%s)", type(e).__name__)
            await asyncio.sleep(scadenze.GIRO_S)
            continue
        await s.gira()


@asynccontextmanager
async def _vita(_app):
    task = asyncio.create_task(_gira_scadenze())
    try:
        yield
    finally:
        task.cancel()


router.lifespan_context = _vita


# Le rotte `_lease`/`_results`/`_window` stanno prima di `/{id}`: nessuna cattura.

@router.post("/v1/systemone/batch/_lease")
async def lease(request: Request) -> JSONResponse:
    errore = _non_autorizzato(request)
    if errore:
        return errore
    try:
        body = await _corpo(request)
        massimo = _intero(body.get("max", 500), 1, MAX_RICHIESTE, "max")
        ttl = _intero(body.get("ttl_s", 1800), 1, 86_400, "ttl_s")
    except so.BadRequest as exc:
        return so._error(400, str(exc))
    return JSONResponse(await asyncio.to_thread(_lease_pulito, massimo, ttl))


def _lease_pulito(massimo: int, ttl: int) -> dict:
    # In un thread: guardia su 500 stati da ~3 KB tiene ~0,45 s di CPU (REVISIONE-F2 R1).
    while True:
        lease_id, elementi = _la_coda().prendi_lease(massimo, ttl)
        # Escono verso Colab sia lo stato sia domande, istruzioni e criteri: la guardia li vede tutti (reperto R1).
        sporchi = [e["item_id"] for e in elementi if guardia.controlla(e["state"]) or guardia.controlla(e["questions"])]
        if sporchi:
            _la_coda().segna_locale(sporchi)
            so.log.info("batch: %d elementi con segreto riconosciuto tornano in coda come local_only", len(sporchi))
        scartati = set(sporchi)
        puliti = [{"item_id": e["item_id"], "state": e["state"], "questions": e["questions"]}
                  for e in elementi if e["item_id"] not in scartati]
        # Una presa tutta di segreti non è una coda vuota: la finestra si fermerebbe lasciando indietro gli altri.
        if puliti or not elementi:
            return {"lease_id": lease_id, "items": puliti}


@router.post("/v1/systemone/batch/_results")
async def risultati(request: Request) -> JSONResponse:
    errore = _non_autorizzato(request)
    if errore:
        return errore
    try:
        body = await _corpo(request)
        lease_id, esiti = body.get("lease_id"), body.get("results")
        if not isinstance(lease_id, str) or not isinstance(esiti, list):
            raise so.BadRequest("lease_id (stringa) e results (lista) sono obbligatori")
        for i, e in enumerate(esiti):
            if not (isinstance(e, dict) and isinstance(e.get("item_id"), int) and not isinstance(e["item_id"], bool)
                    and (isinstance(e.get("response"), dict) or "error" in e)):
                raise so.BadRequest(f"results[{i}]: serve item_id e response (oggetto) oppure error")
            # La risposta torna al client così com'è: forma della sincrona e JSON stretto (REVISIONE-F2 R6).
            risposta = e.get("response")
            if risposta is not None and not (isinstance(risposta.get("answers"), dict)
                                             and isinstance(risposta.get("usage", {}), dict)):
                raise so.BadRequest(f"results[{i}]: response senza answers (oggetto) o con usage non oggetto")
            try:
                json.dumps(e, allow_nan=False)
            except ValueError:
                raise so.BadRequest(f"results[{i}]: numeri non finiti") from None
    except so.BadRequest as exc:
        return so._error(400, str(exc))
    return JSONResponse(await asyncio.to_thread(_la_coda().consegna_esiti, lease_id, esiti))


@router.post("/v1/systemone/batch/_window")
async def finestra(request: Request) -> JSONResponse:
    errore = _non_autorizzato(request)
    if errore:
        return errore
    try:
        body = await _corpo(request)
        evento = body.get("event")
        if evento not in ("start", "end"):
            raise so.BadRequest("event: start o end")
        campi = {}
        for nome in ("code", "items", "canary_ok"):
            if body.get(nome) is not None:
                campi[nome] = _intero(body[nome], -1, 10**9, nome)
        if body.get("cu") is not None:
            if isinstance(body["cu"], bool) or not isinstance(body["cu"], (int, float)):
                raise so.BadRequest("cu: numero")
            campi["cu"] = float(body["cu"])
    except so.BadRequest as exc:
        return so._error(400, str(exc))
    await asyncio.to_thread(_la_coda().finestra, evento, **campi)
    return JSONResponse({"ok": True})


@router.post("/v1/systemone/batch")
async def invia(request: Request) -> JSONResponse:
    errore = _non_autorizzato(request)
    if errore:
        return errore
    try:
        # Un invio da 5000 elementi è ~15 MB: lettura del JSON e convalida in un thread (REVISIONE-F2 R1).
        testo = await so._leggi_corpo(request)
        richieste, opzioni = await asyncio.to_thread(lambda: _valida_lotto(_oggetto(testo)))
    except so.BadRequest as exc:
        return so._error(400, str(exc))
    try:
        stato, creato = await asyncio.to_thread(_la_coda().crea_lotto, richieste, **opzioni)
    except coda.CodaPiena:
        return so._error(429, "coda piena: riprovare più tardi")
    return JSONResponse(_con_finestra(stato), status_code=202 if creato else 200)


@router.get("/v1/systemone/batch")
async def riassunto(request: Request) -> JSONResponse:
    errore = _non_autorizzato(request)
    if errore:
        return errore
    return JSONResponse({**await asyncio.to_thread(_la_coda().riassunto), "colab": _colab()})


@router.get("/v1/systemone/batch/{batch_id}")
async def stato(batch_id: str, request: Request) -> JSONResponse:
    errore = _non_autorizzato(request)
    if errore:
        return errore
    s = await asyncio.to_thread(_la_coda().stato_lotto, batch_id)
    return so._error(404, "lotto sconosciuto") if s is None else JSONResponse(_con_finestra(s))


@router.get("/v1/systemone/batch/{batch_id}/results")
async def esiti(batch_id: str, request: Request) -> Response:
    errore = _non_autorizzato(request)
    if errore:
        return errore
    if await asyncio.to_thread(_la_coda().stato_lotto, batch_id) is None:
        return so._error(404, "lotto sconosciuto")
    righe = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in await asyncio.to_thread(_la_coda().esiti, batch_id))
    return Response(righe, media_type="application/x-ndjson")


@router.post("/v1/systemone/batch/{batch_id}/cancel")
async def annulla(batch_id: str, request: Request) -> JSONResponse:
    errore = _non_autorizzato(request)
    if errore:
        return errore
    s = await asyncio.to_thread(_la_coda().annulla, batch_id)
    return so._error(404, "lotto sconosciuto") if s is None else JSONResponse(_con_finestra(s))
