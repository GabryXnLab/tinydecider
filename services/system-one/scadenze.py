"""Task di fondo del livello «batch» (handoff decisioni-a-livelli, ARCHITETTURA §5 «Scadenze»).

Un giro al minuto; ogni passo è un metodo provabile da solo con l'ora passata come parametro:

1. `passo_lease`: lease scaduti → in coda;
2. `passo_ripiego`: gli elementi vicini alla scadenza (margine in `coda.prossimi_al_ripiego`) passano al loro
   `fallback` (`local` → percorso locale, `cloud` → catena dell'urgente); dopo una finestra fallita, anche quelli
   che scadono prima della prossima. Viene prima dello svuotamento perché ha una scadenza;
3. `passo_locali`: gli elementi `local_only` uno alla volta sul percorso locale, solo senza richieste sincrone in
   corso e col carico a 1 minuto sotto `carico_max`; si ferma a `BUDGET_LOCALI_S` per non tenere il giro;
4. `passo_scadi` (`fallback: none` oltre la scadenza → `expired`) e `passo_pulizia` (lotti finiti da 7 giorni).
   La chiusura dei lotti (`ended_at`) la fa la coda a ogni esito.

Le dipendenze arrivano da `app.py`: `servi(state, questions, via) -> response` (via ∈ `local`, `cloud`; la
risposta ha la forma della sincrona), `occupato()` (richieste sincrone in corso), `prossima_finestra(ora)`.
Un'eccezione di `servi` diventa l'esito `errored` dell'elemento (il percorso locale ha già il suo ripiego su
llama-swap: se fallisce anche quello, ritentare a ogni giro non aiuta). Un'eccezione in un passo si registra e
non ferma il giro né il task. Nei log solo conteggi e tipi d'eccezione, mai stati o domande.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable

import coda as coda_mod

log = logging.getLogger("uvicorn.error.scadenze")  # figlio di quello di app.py: sotto uvicorn ha un handler (F2 R5)

GIRO_S = 60
TTL_RIPIEGO_S = 900
MAX_RIPIEGO = 50
TTL_LOCALE_S = 300
BUDGET_LOCALI_S = 45


def carico_1m() -> float:
    with open("/proc/loadavg") as f:
        return float(f.read().split()[0])


class Scadenze:
    def __init__(self, coda: coda_mod.Coda, *, servi: Callable[[Any, dict, str], Awaitable[dict]],
                 occupato: Callable[[], bool], prossima_finestra: Callable[[float], float | None],
                 carico_max: float = 8, carico: Callable[[], float] = carico_1m,
                 orologio: Callable[[], float] = time.time):
        self.coda = coda
        self.servi = servi
        self.occupato = occupato
        self.prossima_finestra = prossima_finestra
        self.carico_max = carico_max
        self.carico = carico
        self.orologio = orologio

    async def _servi_lease(self, lease_id: str, items: list[dict], via: Callable[[dict], str]) -> int:
        for it in items:
            try:
                esito = {"item_id": it["item_id"], "response": await self.servi(it["state"], it["questions"], via(it))}
            except Exception as e:  # noqa: BLE001 — l'errore resta dell'elemento, il giro prosegue
                log.warning("batch: elemento %s in errore sul ripiego (%s)", it["item_id"], type(e).__name__)
                esito = {"item_id": it["item_id"], "error": {"type": "fallback_error"}}
            await asyncio.to_thread(self.coda.consegna_esiti, lease_id, [esito], ora=self.orologio())
        return len(items)

    def passo_lease(self, ora: float) -> int:
        return self.coda.lease_scaduti(ora)

    async def passo_ripiego(self, ora: float) -> int:
        f = (await asyncio.to_thread(self.coda.riassunto, ora))["finestra"]
        fallita = f["running"] == 0 and f["last_code"] not in (0, -1)
        prossima = self.prossima_finestra(ora) if fallita else None
        lease_id, items = await asyncio.to_thread(self.coda.prossimi_al_ripiego, TTL_RIPIEGO_S, ora,
                                                  prossima_finestra=prossima, max_n=MAX_RIPIEGO)
        return await self._servi_lease(lease_id, items, lambda it: it["fallback"])

    async def passo_locali(self, ora: float) -> int:
        fatti = 0
        inizio = self.orologio()
        while self.orologio() - inizio < BUDGET_LOCALI_S:
            if self.occupato() or self.carico() >= self.carico_max:
                break
            lease_id, items = await asyncio.to_thread(self.coda.prendi_locale, TTL_LOCALE_S, self.orologio())
            if not items:
                break
            fatti += await self._servi_lease(lease_id, items, lambda it: "local")
        return fatti

    def passo_scadi(self, ora: float) -> int:
        return self.coda.scadi_senza_ripiego(ora)

    def passo_pulizia(self, ora: float) -> int:
        return self.coda.pulisci(ora)

    async def giro(self) -> dict[str, int]:
        conti: dict[str, int] = {}
        for nome in ("lease", "ripiego", "locali", "scadi", "pulizia"):
            passo = getattr(self, "passo_" + nome)
            try:
                # SQLite è sincrono: i passi sincroni girano in un thread, quelli asincroni ce li mandano da sé.
                # A 50 000 elementi in coda una query costa centinaia di ms (REVISIONE-F2 R1).
                if asyncio.iscoroutinefunction(passo):
                    conti[nome] = await passo(self.orologio())
                else:
                    conti[nome] = await asyncio.to_thread(passo, self.orologio())
            except Exception as e:  # noqa: BLE001 — un passo rotto non ferma gli altri
                log.error("batch: passo %s fallito (%s)", nome, type(e).__name__)
                conti[nome] = -1
        if any(conti.values()):
            log.info("batch: giro %s", conti)
        return conti

    async def gira(self) -> None:
        while True:
            await self.giro()
            await asyncio.sleep(GIRO_S)
