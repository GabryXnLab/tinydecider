"""Chiamanti del gateway: chiave dalle quattro posizioni, confronto dello SHA-256 a tempo costante, permessi.

chiamanti.json lo scrive solo llm-ctl; qui lo si rilegge quando cambia mtime (controllato a ogni richiesta).
"""
import hashlib
import hmac
import logging
import os

import config

log = logging.getLogger("llm-gateway")


def estrai_chiave(request):
    """Prima chiave trovata nell'ordine Authorization: Bearer, x-api-key, x-goog-api-key, ?key= (PROGETTO §Contratto)."""
    a = request.headers.get("authorization", "")
    if a[:7].lower() == "bearer " and a[7:].strip():
        return a[7:].strip()
    for h in ("x-api-key", "x-goog-api-key"):
        if request.headers.get(h):
            return request.headers[h]
    return request.query.get("key") or None


def sha256(chiave):
    return hashlib.sha256(chiave.encode(errors="surrogatepass")).hexdigest()


class Chiamanti:
    def __init__(self, percorso):
        self.percorso = percorso
        self._mtime = None
        self._voci = {}
        self.aggiorna()

    def aggiorna(self):
        try:
            mtime = os.stat(self.percorso).st_mtime_ns
        except FileNotFoundError:
            mtime = None
        if mtime == self._mtime:
            return
        try:
            self._voci = config.leggi_chiamanti(self.percorso)
            self._mtime = mtime
        except (config.ErroreConfig, ValueError, OSError) as e:
            # un file rotto non apre le porte: si tiene l'ultimo letto e lo si ritenta alla richiesta dopo
            log.error("chiamanti.json non leggibile, tengo la versione precedente (%s)", type(e).__name__)

    def ricarica(self):
        self._mtime = None
        self.aggiorna()

    def __len__(self):
        return sum(1 for v in self._voci.values() if not v.get("revocato"))

    def autentica(self, chiave):
        """(nome, voce) del chiamante attivo con quella chiave, altrimenti None. Si confrontano tutti gli hash."""
        self.aggiorna()
        if not chiave:
            return None
        h = sha256(chiave)
        trovato = None
        for nome, v in self._voci.items():
            if hmac.compare_digest(h, str(v.get("sha256", ""))) and trovato is None:
                trovato = (nome, v)
        if trovato is None or trovato[1].get("revocato"):
            return None
        return trovato


def permesso(voce, perm):
    return perm in (voce.get("permessi") or ["locale"])
