"""Politica del livello «urgente» di System One (handoff decisioni-a-livelli, ARCHITETTURA §4 e §8).

Una richiesta urgente prova la catena di fornitori cloud entro un budget di tempo e, se nessuno risponde,
ripiega sul percorso locale. Principi: l'urgente non risponde mai con un errore che il normale non darebbe;
nessuno `state` esce se `guardia.controlla` vi riconosce un segreto.

Contratto (lo usano `app.py` e `scadenze.py`):

- `carica(percorso, **opzioni) -> Politica`: legge `livelli.json` (resa di `config/livelli.yaml`). File assente
  o illeggibile → politica con catena vuota e una riga di log, mai un'eccezione: l'urgente è servito in locale
  con `downgrade: non-configurato`. `opzioni` passa a `Politica` (`orologio`, `adattatori`).
- `Politica(cfg, *, orologio=time.monotonic, adattatori=None)`: tiene config e stato (pause, contatori).
  `adattatori=None` vuol dire `fornitori.ADATTATORI`.
- `await politica.servi_urgente(state, specs, locale, http) -> (answers, usage, modello)`:
  - `specs`: `{qid: (tipo, istruzioni, opzioni)}` come da `app._options`;
  - `locale`: funzione asincrona senza argomenti che esegue il percorso locale di oggi e restituisce
    `(answers, usage)` con `usage` completo (`input_tokens`, `output_tokens`, `cached_tokens`, `backend`).
    Le sue eccezioni non si catturano: arrivano al chiamante;
  - `http`: `httpx.AsyncClient` passato agli adattatori;
  - risposta di un fornitore: `modello` = nome dell'elemento di catena, `usage` = i tre contatori
    dell'adattatore + `backend` (`gemini`, `jev`) + `service_tier: "urgent"`;
  - risposta del locale: `modello = None`, `usage` = quello di `locale()` + `service_tier: "normal"` +
    `downgrade` ∈ `timeout`, `quota`, `errore`, `segreto`, `non-configurato`, `non-adatto` (causa dell'ultimo
    fornitore provato o saltato; catena vuota o tutti senza chiave → `non-configurato`).
  `latency_ms` lo aggiunge il chiamante.

Budget: `urgente.budget_ms` in tutto; ogni tentativo ha `min(tentativo_ms, budget rimasto)`, imposto con
`asyncio.wait_for` (il `timeout=` di httpx vale per fase, non in totale). Sotto `BUDGET_MINIMO_MS` rimasti non
si chiama nessun altro fornitore (causa `timeout`): un tentativo così corto non avrebbe il tempo di una risposta.

Stato condiviso fra le richieste di un solo event loop (niente thread, niente lock): pausa di `PAUSA_QUOTA_S`
dopo `Quota`; per i fornitori con `rpm`/`rpd`/`tpm` in config, finestre scorrevoli sull'orologio iniettato
(richieste contate quando partono; token d'ingresso dall'`usage` delle risposte). Le code si potano a ogni
controllo e non superano il limite, che le fa saltare prima.

Log: una riga per richiesta urgente, con esito, fornitori provati/saltati e causa, millisecondi; mai lo stato,
le domande, chiavi, corpi di risposta o testi d'eccezione (dei fornitori solo la causa).
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from pathlib import Path
from typing import Any, Awaitable, Callable

import fornitori
import guardia

# Figlio di `uvicorn.error`: un logger fuori da quella gerarchia non ha handler sotto uvicorn e perde le INFO.
log = logging.getLogger("uvicorn.error.livelli")

PAUSA_QUOTA_S = 60.0
BUDGET_MINIMO_MS = 50.0
MINUTO_S = 60.0
GIORNO_S = 86400.0
BACKEND = {"gemini_decision": "gemini", "jev": "jev"}


class _Contatori:
    """Finestre scorrevoli di un fornitore: richieste nell'ultimo minuto e giorno, token nell'ultimo minuto."""

    def __init__(self, rpm: int | None, rpd: int | None, tpm: int | None):
        self.rpm, self.rpd, self.tpm = rpm, rpd, tpm
        self.minuto: deque[float] = deque()
        self.giorno: deque[float] = deque()
        self.token: deque[tuple[float, int]] = deque()
        self.token_somma = 0

    def _pota(self, adesso: float) -> None:
        while self.minuto and adesso - self.minuto[0] >= MINUTO_S:
            self.minuto.popleft()
        while self.giorno and adesso - self.giorno[0] >= GIORNO_S:
            self.giorno.popleft()
        while self.token and adesso - self.token[0][0] >= MINUTO_S:
            self.token_somma -= self.token.popleft()[1]

    def al_limite(self, adesso: float) -> bool:
        self._pota(adesso)
        return ((self.rpm is not None and len(self.minuto) >= self.rpm)
                or (self.rpd is not None and len(self.giorno) >= self.rpd)
                or (self.tpm is not None and self.token_somma >= self.tpm))

    def parte(self, adesso: float) -> None:
        if self.rpm is not None:
            self.minuto.append(adesso)
        if self.rpd is not None:
            self.giorno.append(adesso)

    def token_usati(self, adesso: float, n: int) -> None:
        if self.tpm is not None and n > 0:
            self.token.append((adesso, n))
            self.token_somma += n


class Politica:
    def __init__(self, cfg: dict | None = None, *, orologio: Callable[[], float] = time.monotonic,
                 adattatori: dict | None = None):
        cfg = cfg or {}
        urgente = cfg.get("urgente") or {}
        self.catena: list[str] = list(urgente.get("catena") or [])
        self.budget_ms = float(urgente.get("budget_ms") or 0)
        self.tentativo_ms = float(urgente.get("tentativo_ms") or 0)
        self.fornitori: dict[str, dict] = cfg.get("fornitori") or {}
        self.batch: dict = cfg.get("batch") or {}
        self.colab: dict = cfg.get("colab") or {}
        self.orologio = orologio
        self.adattatori = fornitori.ADATTATORI if adattatori is None else adattatori
        self._pausa_fino: dict[str, float] = {}
        self._contatori: dict[str, _Contatori] = {}
        for nome, f in self.fornitori.items():
            limiti = [f.get(k) for k in ("rpm", "rpd", "tpm")]
            if any(v is not None for v in limiti):
                self._contatori[nome] = _Contatori(*(int(v) if v is not None else None for v in limiti))

    def _salta(self, nome: str, adesso: float) -> str | None:
        """Causa per cui `nome` si salta senza chiamarlo, o None se si può provare."""
        cfg = self.fornitori.get(nome)
        if not cfg or cfg.get("tipo") not in self.adattatori or not fornitori.configurato(cfg):
            return "non-configurato"
        if adesso < self._pausa_fino.get(nome, float("-inf")):
            return "quota"
        cont = self._contatori.get(nome)
        if cont is not None and cont.al_limite(adesso):
            return "quota"
        return None

    async def _prova(self, nome: str, state: Any, specs: dict, http: Any, tetto_ms: float) -> tuple[str, Any]:
        """Un tentativo: ('ok', (answers, usage)) oppure (causa, None). Nessuna eccezione esce, tranne la cancellazione."""
        cfg = self.fornitori[nome]
        cont = self._contatori.get(nome)
        if cont is not None:
            cont.parte(self.orologio())
        tetto_s = tetto_ms / 1000
        try:
            answers, usage = await asyncio.wait_for(
                self.adattatori[cfg["tipo"]](http, cfg, nome, state, specs, tetto_s), timeout=tetto_s)
        except fornitori.NonAdatto:
            return "non-adatto", None
        except fornitori.Quota:
            self._pausa_fino[nome] = self.orologio() + PAUSA_QUOTA_S
            return "quota", None
        except (fornitori.Timeout, asyncio.TimeoutError):
            return "timeout", None
        except Exception:  # Errore e qualunque bug dell'adattatore: il cloud non fa mai fallire la richiesta
            return "errore", None
        if cont is not None:
            cont.token_usati(self.orologio(), int(usage.get("input_tokens") or 0))
        return "ok", (answers, usage)

    async def servi_urgente(self, state: Any, specs: dict, locale: Callable[[], Awaitable[tuple[dict, dict]]],
                            http: Any) -> tuple[dict, dict, str | None]:
        inizio = self.orologio()
        # Escono anche istruzioni, criteri e id delle domande: la guardia li vede tutti.
        segreto = guardia.controlla(state) or guardia.controlla(specs)
        if segreto is not None:
            log.info("urgente: locale, downgrade=segreto, pattern=%s", segreto)
            return await self._locale(locale, "segreto")

        causa = "non-configurato"
        percorso: list[str] = []
        for nome in self.catena:
            adesso = self.orologio()
            rimasto = self.budget_ms - (adesso - inizio) * 1000
            if rimasto < BUDGET_MINIMO_MS:
                causa = "timeout"
                percorso.append(f"{nome}:budget")
                break
            salto = self._salta(nome, adesso)
            if salto is not None:
                causa = salto
                percorso.append(f"{nome}:saltato-{salto}")
                continue
            esito, risposta = await self._prova(nome, state, specs, http, min(self.tentativo_ms, rimasto))
            percorso.append(f"{nome}:{esito}")
            if esito == "ok":
                answers, u = risposta
                usage = {k: int(u.get(k) or 0) for k in ("input_tokens", "output_tokens", "cached_tokens")}
                tipo = self.fornitori[nome]["tipo"]
                usage |= {"backend": BACKEND.get(tipo, tipo), "service_tier": "urgent"}
                log.info("urgente: %s in %.0f ms (%s)", nome, self._ms(inizio), ", ".join(percorso))
                return answers, usage, nome
            causa = esito

        log.info("urgente: locale, downgrade=%s, cloud %.0f ms (%s)", causa, self._ms(inizio),
                 ", ".join(percorso) or "catena vuota")
        return await self._locale(locale, causa)

    def _ms(self, inizio: float) -> float:
        return (self.orologio() - inizio) * 1000

    @staticmethod
    async def _locale(locale, causa: str) -> tuple[dict, dict, None]:
        answers, usage = await locale()
        return answers, {**usage, "service_tier": "normal", "downgrade": causa}, None


def carica(percorso: str | Path, **opzioni) -> Politica:
    """Politica da `livelli.json`; file assente o illeggibile → catena vuota (urgente servito in locale)."""
    try:
        cfg = json.loads(Path(percorso).read_text())
        if not isinstance(cfg, dict):
            raise ValueError("non è un oggetto")
        return Politica(cfg, **opzioni)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        log.warning("livelli: %s non leggibile (%s), urgente servito in locale", percorso, type(exc).__name__)
        return Politica({}, **opzioni)
