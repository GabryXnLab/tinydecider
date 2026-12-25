"""Coda del livello «batch» di System One (handoff decisioni-a-livelli, ARCHITETTURA §5 «Coda»).

SQLite in WAL, nessun HTTP: lo usano `batch_api.py` (endpoint) e `scadenze.py` (task di fondo). Ogni operazione
prende l'ora come parametro `ora` (secondi epoch; predefinito `time.time()`), così le prove usano un orologio finto.

Stati di un elemento: `queued` → `leased` → `succeeded` | `errored`; `queued` → `expired` | `canceled`; un lease
scaduto torna `queued` (o `canceled`, se il lotto è in annullamento). Ogni lease ha un `lease_id` col prefisso del
suo uso: `w_` finestra Colab (`prendi_lease`), `l_` svuotamento locale (`prendi_locale`), `r_` ripiego
(`prossimi_al_ripiego`). Un esito si accetta solo dal lease che ha preso l'elemento per ultimo e solo se l'elemento
non ne ha già uno: la seconda consegna si ignora. Appena un elemento ha un esito, `state` e `questions` si cancellano.

`local_only` sta anche sull'elemento: lo copia il lotto, e `segna_locale` lo accende per un elemento in cui
`guardia` ha trovato un segreto al lease (non andrà più su Colab né in cloud).
"""
from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

TETTO_CODA = 50_000
GIORNI_ESITI = 7
# Margine del ripiego: MARGINE_MIN_S + posto in fila × SECONDI_PER_ELEMENTO. In dl-34 il ripiego locale ha servito
# ~2,3 s/elemento, più 60 s di pausa fra un giro da 50 e il seguente (`scadenze.GIRO_S`, `MAX_RIPIEGO`: +1,2 s), dopo
# ~3 min per il primo elemento: i 900 s fissi coprono quella coda iniziale (MISURE §Margini).
MARGINE_MIN_S = 900
SECONDI_PER_ELEMENTO = 4

FALLBACK = ("local", "cloud", "none")

MIGRAZIONI = [
    """
    CREATE TABLE batch (
        id TEXT PRIMARY KEY,
        key TEXT UNIQUE,
        caller TEXT,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        fallback TEXT NOT NULL,
        local_only INTEGER NOT NULL,
        ended_at REAL,
        canceling INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE item (
        id INTEGER PRIMARY KEY,
        batch_id TEXT NOT NULL REFERENCES batch(id),
        custom_id TEXT NOT NULL,
        state TEXT,
        questions TEXT,
        status TEXT NOT NULL,
        local_only INTEGER NOT NULL,
        expires_at REAL NOT NULL,
        lease_id TEXT,
        lease_until REAL,
        result TEXT,
        backend TEXT,
        ripiego INTEGER NOT NULL DEFAULT 0,
        done_at REAL
    );
    CREATE INDEX item_status_batch ON item(status, batch_id);
    CREATE INDEX item_status_scadenza ON item(status, expires_at);
    CREATE TABLE window (
        id INTEGER PRIMARY KEY,
        started_at REAL,
        ended_at REAL,
        code INTEGER,
        items INTEGER,
        cu REAL,
        canary_ok INTEGER
    );
    """,
    # L'idempotenza vale per chiamante: `batch.key` passa dalla sola `key` alla coppia (`caller`, `key`).
    "UPDATE batch SET key = json_array(caller, key) WHERE key IS NOT NULL",
]


class CodaPiena(Exception):
    """Il lotto porterebbe la coda oltre `TETTO_CODA` elementi (il chiamante risponde `429`)."""


def _iso(t: float | None) -> str | None:
    if t is None:
        return None
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Coda:
    def __init__(self, percorso: str):
        self._db = sqlite3.connect(percorso, isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        # Senza, lo `state` cancellato a esito avuto resta leggibile nelle pagine libere del file (REVISIONE-F2 R3).
        self._db.execute("PRAGMA secure_delete=ON")
        self._migra()

    def chiudi(self) -> None:
        self._db.close()

    def _migra(self) -> None:
        versione = self._db.execute("PRAGMA user_version").fetchone()[0]
        for n, sql in enumerate(MIGRAZIONI[versione:], start=versione + 1):
            with self._tx() as db:
                for istruzione in filter(str.strip, sql.split(";")):  # executescript farebbe COMMIT da sé
                    db.execute(istruzione)
                db.execute(f"PRAGMA user_version={n}")

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.execute("COMMIT")
            except BaseException:
                # Anche un COMMIT fallito (disco pieno) lascerebbe la transazione aperta, e ogni BEGIN dopo fallirebbe.
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise

    # ── lotti ────────────────────────────────────────────────────────────────

    def crea_lotto(self, requests: list[dict], *, expires_in_s: int, fallback: str = "local",
                   local_only: bool = False, caller: str | None = None, key: str | None = None,
                   ora: float | None = None) -> tuple[dict, bool]:
        """Crea un lotto da `requests` (`custom_id`, `state`, `questions`, già validati).

        Restituisce `(stato_lotto, creato)`: con una `key` già usata dallo stesso `caller` entro `GIORNI_ESITI` giorni il
        lotto esistente e `creato=False`. Solleva `CodaPiena` oltre il tetto.
        """
        ora = time.time() if ora is None else ora
        if local_only:
            fallback = "local"
        with self._tx() as db:
            if key is not None:
                # composta da SQLite come nella migrazione, così le due forme coincidono
                key = db.execute("SELECT json_array(?, ?)", (caller, key)).fetchone()[0]
                vecchio = db.execute("SELECT id, created_at FROM batch WHERE key = ?", (key,)).fetchone()
                if vecchio and vecchio["created_at"] > ora - GIORNI_ESITI * 86400:
                    return self._stato(db, vecchio["id"]), False
                if vecchio:
                    db.execute("UPDATE batch SET key = NULL WHERE id = ?", (vecchio["id"],))
            in_coda = db.execute("SELECT count(*) FROM item WHERE status IN ('queued', 'leased')").fetchone()[0]
            if in_coda + len(requests) > TETTO_CODA:
                raise CodaPiena
            bid = "sb_" + secrets.token_hex(12)
            scade = ora + expires_in_s
            db.execute(
                "INSERT INTO batch (id, key, caller, created_at, expires_at, fallback, local_only) VALUES (?,?,?,?,?,?,?)",
                (bid, key, caller, ora, scade, fallback, int(local_only)))
            db.executemany(
                "INSERT INTO item (batch_id, custom_id, state, questions, status, local_only, expires_at)"
                " VALUES (?, ?, ?, ?, 'queued', ?, ?)",
                [(bid, r["custom_id"], json.dumps(r["state"], ensure_ascii=False),
                  json.dumps(r["questions"], ensure_ascii=False), int(local_only), scade) for r in requests])
            return self._stato(db, bid), True

    def stato_lotto(self, batch_id: str) -> dict | None:
        with self._lock:
            return self._stato(self._db, batch_id)

    def _stato(self, db: sqlite3.Connection, batch_id: str) -> dict | None:
        b = db.execute("SELECT * FROM batch WHERE id = ?", (batch_id,)).fetchone()
        if b is None:
            return None
        conti = {"queued": 0, "succeeded": 0, "errored": 0, "expired": 0, "canceled": 0}
        for status, n in db.execute("SELECT status, count(*) FROM item WHERE batch_id = ? GROUP BY status", (batch_id,)):
            conti["queued" if status == "leased" else status] += n
        if b["ended_at"] is not None:
            processing = "ended"
        else:
            processing = "canceling" if b["canceling"] else "in_progress"
        return {"id": b["id"], "processing_status": processing, "created_at": _iso(b["created_at"]),
                "expires_at": _iso(b["expires_at"]), "ended_at": _iso(b["ended_at"]), "request_counts": conti}

    def esiti(self, batch_id: str) -> list[dict]:
        """Esiti già avuti del lotto, uno per elemento: `{"custom_id", "result"}` (anche a lotto in corso)."""
        with self._lock:
            righe = self._db.execute(
                "SELECT custom_id, result FROM item WHERE batch_id = ? AND result IS NOT NULL ORDER BY id", (batch_id,))
            return [{"custom_id": r["custom_id"], "result": json.loads(r["result"])} for r in righe]

    def annulla(self, batch_id: str, ora: float | None = None) -> dict | None:
        """Gli elementi in coda diventano `canceled`; quelli in lease finiscono il loro giro (esito o `canceled`)."""
        ora = time.time() if ora is None else ora
        with self._tx() as db:
            b = db.execute("SELECT ended_at FROM batch WHERE id = ?", (batch_id,)).fetchone()
            if b is None:
                return None
            if b["ended_at"] is None:
                db.execute("UPDATE batch SET canceling = 1 WHERE id = ?", (batch_id,))
                self._esito_fisso(db, "batch_id = ? AND status = 'queued'", (batch_id,), "canceled", ora)
                self._chiudi_se_finito(db, batch_id, ora)
            return self._stato(db, batch_id)

    # ── lease ────────────────────────────────────────────────────────────────

    def _prendi(self, db: sqlite3.Connection, dove: str, args: tuple, max_n: int, ttl_s: float, ora: float,
                prefisso: str) -> tuple[str, list[dict]]:
        righe = db.execute(
            "SELECT item.id, item.state, item.questions,"
            " CASE WHEN item.local_only THEN 'local' ELSE batch.fallback END AS fallback"
            " FROM item JOIN batch ON batch.id = item.batch_id"
            f" WHERE item.status = 'queued' AND {dove} ORDER BY item.expires_at, item.id LIMIT ?",
            (*args, max_n)).fetchall()
        lease_id = prefisso + secrets.token_hex(8)
        db.executemany("UPDATE item SET status = 'leased', lease_id = ?, lease_until = ? WHERE id = ?",
                       [(lease_id, ora + ttl_s, r["id"]) for r in righe])
        return lease_id, [{"item_id": r["id"], "state": json.loads(r["state"]),
                           "questions": json.loads(r["questions"]), "fallback": r["fallback"]} for r in righe]

    def prendi_lease(self, max_n: int, ttl_s: float, ora: float | None = None) -> tuple[str, list[dict]]:
        """Lease per la finestra Colab: solo elementi in coda, non `local_only`, non scaduti, i più urgenti prima."""
        ora = time.time() if ora is None else ora
        with self._tx() as db:
            return self._prendi(db, "item.local_only = 0 AND item.expires_at > ?", (ora,), max_n, ttl_s, ora, "w_")

    def prendi_locale(self, ttl_s: float, ora: float | None = None) -> tuple[str, list[dict]]:
        """Un elemento `local_only` in coda (il più urgente), per lo svuotamento locale.

        Con `fallback: none` (segnato dalla guardia in un lotto così) solo entro la scadenza: dopo è di `scadi`.
        """
        ora = time.time() if ora is None else ora
        with self._tx() as db:
            return self._prendi(db, "item.local_only = 1 AND (batch.fallback != 'none' OR item.expires_at > ?)",
                                (ora,), 1, ttl_s, ora, "l_")

    def prossimi_al_ripiego(self, ttl_s: float, ora: float | None = None, *, prossima_finestra: float | None = None,
                            max_n: int = 100) -> tuple[str, list[dict]]:
        """Prende in lease gli elementi da passare al loro `fallback` (`local` o `cloud`; `none` non c'entra).

        Un elemento è dovuto quando `expires_at − ora < MARGINE_MIN_S + elementi in fila prima × SECONDI_PER_ELEMENTO`,
        o, con `prossima_finestra` (il chiamante la passa dopo una finestra fallita), se scade prima di quella; con lui
        sono dovuti tutti quelli che scadono prima. Ne prende al più `max_n`, i più urgenti.
        """
        ora = time.time() if ora is None else ora
        with self._tx() as db:
            righe = db.execute(
                "SELECT item.id, item.expires_at FROM item JOIN batch ON batch.id = item.batch_id"
                " WHERE item.status = 'queued' AND batch.fallback != 'none' ORDER BY item.expires_at, item.id").fetchall()
            # in fila contano anche quelli già presi da un ripiego: occupano lo stesso motore locale
            davanti = db.execute("SELECT count(*) FROM item WHERE status = 'leased' AND lease_id LIKE 'r\\_%' ESCAPE '\\'"
                                 ).fetchone()[0]
            ultimo = -1  # chi è dovuto rende dovuti anche quelli prima di lui in fila (scadono prima)
            for posto, r in enumerate(righe, start=davanti):
                margine = MARGINE_MIN_S + posto * SECONDI_PER_ELEMENTO
                if r["expires_at"] - ora < margine or (prossima_finestra is not None and r["expires_at"] < prossima_finestra):
                    ultimo = posto
            dovuti = [r["id"] for r in righe[:max(0, ultimo + 1 - davanti)][:max_n]]
            if not dovuti:
                return "", []
            segnaposto = ",".join("?" * len(dovuti))
            return self._prendi(db, f"item.id IN ({segnaposto})", tuple(dovuti), max_n, ttl_s, ora, "r_")

    def segna_locale(self, item_ids: list[int], ora: float | None = None) -> None:
        """Toglie dal lease gli elementi in cui `guardia` ha trovato un segreto: tornano in coda come `local_only`.

        Se intanto il lotto è stato annullato diventano `canceled` (in coda non li annullerebbe più nessuno).
        """
        if not item_ids:
            return
        ora = time.time() if ora is None else ora
        with self._tx() as db:
            segnaposto = ",".join("?" * len(item_ids))
            lotti = [r[0] for r in db.execute(
                f"SELECT DISTINCT item.batch_id FROM item JOIN batch ON batch.id = item.batch_id"
                f" WHERE item.id IN ({segnaposto}) AND batch.canceling = 1", tuple(item_ids))]
            self._esito_fisso(db, f"id IN ({segnaposto}) AND status = 'leased' AND batch_id IN"
                              " (SELECT id FROM batch WHERE canceling = 1)", tuple(item_ids), "canceled", ora)
            for bid in lotti:
                self._chiudi_se_finito(db, bid, ora)
            db.executemany("UPDATE item SET local_only = 1, status = 'queued', lease_id = NULL, lease_until = NULL"
                           " WHERE id = ? AND status = 'leased'", [(i,) for i in item_ids])

    def consegna_esiti(self, lease_id: str, results: list[dict], ora: float | None = None) -> dict:
        """Registra gli esiti di un lease: `{"item_id", "response"}` o `{"item_id", "error"}`.

        Un esito vale solo se l'elemento è ancora senza esito e l'ultimo lease che l'ha preso è `lease_id` (anche se
        il lease è scaduto nel frattempo e l'elemento è tornato in coda); altrimenti si ignora. Restituisce
        `{"accettati": n, "ignorati": m}`.
        """
        ora = time.time() if ora is None else ora
        ripiego = int(lease_id.startswith("r_"))
        finestra = lease_id.startswith("w_")
        accettati = 0
        with self._tx() as db:
            lotti = set()
            for r in results:
                if "response" in r:
                    # ARCHITETTURA §5: `service_tier` vale sempre `batch`; per la finestra chi ha risposto è `colab`
                    # (la VM non lo sa: il suo System One risponde come un sincrono). REVISIONE-F2 R7.
                    usage = {**(r["response"].get("usage") or {}), "service_tier": "batch"}
                    if finestra:
                        usage["backend"] = "colab"
                    risposta = {**r["response"], "usage": usage}
                    status, esito = "succeeded", {"type": "succeeded", "response": risposta}
                    backend = usage.get("backend")
                else:
                    status, esito, backend = "errored", {"type": "errored", "error": r["error"]}, None
                riga = db.execute(
                    "UPDATE item SET status = ?, result = ?, backend = ?, ripiego = ?, done_at = ?, state = NULL,"
                    " questions = NULL, lease_id = NULL, lease_until = NULL"
                    " WHERE id = ? AND lease_id = ? AND status IN ('queued', 'leased') RETURNING batch_id",
                    (status, json.dumps(esito, ensure_ascii=False), backend, ripiego, ora, r["item_id"], lease_id),
                ).fetchone()
                if riga:
                    accettati += 1
                    lotti.add(riga["batch_id"])
            for bid in lotti:
                self._chiudi_se_finito(db, bid, ora)
        return {"accettati": accettati, "ignorati": len(results) - accettati}

    def lease_scaduti(self, ora: float | None = None) -> int:
        """I lease oltre `lease_until` tornano in coda (`canceled`, se il lotto è in annullamento)."""
        ora = time.time() if ora is None else ora
        with self._tx() as db:
            lotti = [r[0] for r in db.execute(
                "SELECT DISTINCT item.batch_id FROM item JOIN batch ON batch.id = item.batch_id"
                " WHERE item.status = 'leased' AND item.lease_until < ? AND batch.canceling = 1", (ora,))]
            n = self._esito_fisso(db, "status = 'leased' AND lease_until < ? AND batch_id IN"
                                  " (SELECT id FROM batch WHERE canceling = 1)", (ora,), "canceled", ora)
            n += db.execute("UPDATE item SET status = 'queued', lease_until = NULL"
                            " WHERE status = 'leased' AND lease_until < ?", (ora,)).rowcount
            for bid in lotti:
                self._chiudi_se_finito(db, bid, ora)
            return n

    def scadi_senza_ripiego(self, ora: float | None = None) -> int:
        """Gli elementi in coda di lotti con `fallback: none` oltre la scadenza diventano `expired`."""
        ora = time.time() if ora is None else ora
        with self._tx() as db:
            lotti = [r[0] for r in db.execute(
                "SELECT DISTINCT item.batch_id FROM item JOIN batch ON batch.id = item.batch_id"
                " WHERE item.status = 'queued' AND item.expires_at <= ? AND batch.fallback = 'none'", (ora,))]
            n = self._esito_fisso(db, "status = 'queued' AND expires_at <= ? AND batch_id IN"
                                  " (SELECT id FROM batch WHERE fallback = 'none')", (ora,), "expired", ora)
            for bid in lotti:
                self._chiudi_se_finito(db, bid, ora)
            return n

    def _esito_fisso(self, db: sqlite3.Connection, dove: str, args: tuple, status: str, ora: float) -> int:
        return db.execute(
            f"UPDATE item SET status = ?, result = ?, done_at = ?, state = NULL, questions = NULL, lease_id = NULL,"
            f" lease_until = NULL WHERE {dove}", (status, json.dumps({"type": status}), ora, *args)).rowcount

    def _chiudi_se_finito(self, db: sqlite3.Connection, batch_id: str, ora: float) -> None:
        db.execute("UPDATE batch SET ended_at = ? WHERE id = ? AND ended_at IS NULL AND NOT EXISTS"
                   " (SELECT 1 FROM item WHERE batch_id = ? AND status IN ('queued', 'leased'))",
                   (ora, batch_id, batch_id))

    def pulisci(self, ora: float | None = None) -> int:
        """Cancella i lotti finiti da più di `GIORNI_ESITI` giorni, con i loro esiti. Restituisce i lotti tolti."""
        ora = time.time() if ora is None else ora
        limite = ora - GIORNI_ESITI * 86400
        with self._tx() as db:
            db.execute("DELETE FROM item WHERE batch_id IN (SELECT id FROM batch WHERE ended_at < ?)", (limite,))
            n = db.execute("DELETE FROM batch WHERE ended_at < ?", (limite,)).rowcount
            db.execute("DELETE FROM window WHERE coalesce(started_at, ended_at) < ? AND id NOT IN (SELECT max(id) FROM window)"
                       " AND id NOT IN (SELECT max(id) FROM window WHERE code = 0)", (limite,))
            return n

    # ── finestre e riassunto ─────────────────────────────────────────────────

    def finestra(self, evento: str, ora: float | None = None, *, code: int | None = None, items: int | None = None,
                 cu: float | None = None, canary_ok: int | None = None) -> None:
        """Registra `start` o `end` di una finestra Colab (`end` chiude l'ultima aperta, o ne crea una già chiusa)."""
        ora = time.time() if ora is None else ora
        with self._tx() as db:
            if evento == "start":
                db.execute("INSERT INTO window (started_at) VALUES (?)", (ora,))
                return
            aperta = db.execute("SELECT id FROM window WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1").fetchone()
            if aperta is None:
                db.execute("INSERT INTO window (started_at, ended_at, code, items, cu, canary_ok) VALUES (?,?,?,?,?,?)",
                           (None, ora, code, items, cu, canary_ok))
            else:
                db.execute("UPDATE window SET ended_at = ?, code = ?, items = ?, cu = ?, canary_ok = ? WHERE id = ?",
                           (ora, code, items, cu, canary_ok, aperta["id"]))

    def riassunto(self, ora: float | None = None) -> dict[str, Any]:
        """Le sezioni `coda` e `finestra` di `GET /v1/systemone/batch`: solo numeri, -1 dove manca il dato."""
        ora = time.time() if ora is None else ora
        giorno = ora - 86400
        with self._lock:
            db = self._db
            conti = dict(db.execute("SELECT status, count(*) FROM item WHERE status IN ('queued', 'leased')"
                                    " GROUP BY status").fetchall())
            vecchio, scadenza = db.execute(
                "SELECT min(batch.created_at), min(item.expires_at) FROM item JOIN batch ON batch.id = item.batch_id"
                " WHERE item.status = 'queued'").fetchone()
            # Gli elementi che `_lease` darebbe alla finestra: senza, `finestra.py` aprirebbe una VM per dei `local_only`.
            idonei = db.execute("SELECT count(*) FROM item WHERE status = 'queued' AND local_only = 0 AND expires_at > ?",
                                (ora,)).fetchone()[0]
            scaduti = db.execute("SELECT count(*) FROM item WHERE status = 'expired' AND done_at >= ?",
                                 (giorno,)).fetchone()[0]
            ripieghi = db.execute("SELECT count(*) FROM item WHERE ripiego = 1 AND done_at >= ?", (giorno,)).fetchone()[0]
            ultima = db.execute("SELECT * FROM window ORDER BY id DESC LIMIT 1").fetchone()
            ok = db.execute("SELECT max(ended_at) FROM window WHERE code = 0").fetchone()[0]
        coda = {
            "queued": conti.get("queued", 0),
            "leased": conti.get("leased", 0),
            "colab_eligible": idonei,
            "oldest_age_s": -1 if vecchio is None else int(ora - vecchio),
            "next_expiry_s": -1 if scadenza is None else int(scadenza - ora),
            "expired_24h": scaduti,
            "fallback_24h": ripieghi,
        }

        def intero(v):
            return -1 if v is None else int(v)

        finestra = {
            "running": int(ultima is not None and ultima["ended_at"] is None),
            "last_code": intero(ultima["code"]) if ultima else -1,
            "last_started_at": _iso(ultima["started_at"]) if ultima else None,
            "last_ended_at": _iso(ultima["ended_at"]) if ultima else None,
            "last_items": intero(ultima["items"]) if ultima else -1,
            "last_cu": -1 if ultima is None or ultima["cu"] is None else ultima["cu"],
            "hours_since_ok": -1 if ok is None else int((ora - ok) // 3600),
            "canary_ok": intero(ultima["canary_ok"]) if ultima else -1,
        }
        return {"coda": coda, "finestra": finestra}
