"""Registro dei consumi, costo e budget del gateway (pronoia P6, p6-07; contratto: PROGETTO.md §Budget e consumi).

Una riga JSONL per richiesta autenticata in stato/consumi.jsonl, scritta con un solo os.write in O_APPEND: nel loop di
asyncio non c'è un await fra la costruzione della riga e la scrittura, quindi due righe non si mescolano (e una richiesta
annullata scrive comunque la sua). Mai contenuto, mai chiavi, mai testo dei provider: solo numeri e tipi di errore.
"""
import collections
import datetime
import json
import logging
import math
import os
import time

log = logging.getLogger("llm-gateway")
ALIAS_MAX = 100
RIPROVA_IN_VOLO_S = 5
RIFIUTATE_PRIMA = ("gateway_budget", "gateway_permission", "gateway_model")   # non contano nel minuto
CAMPI = ("ts", "chiamante", "formato", "alias", "provider", "modello", "chiave", "stato", "token_in", "token_cache",
         "token_out", "costo_usd", "ms", "ripiego", "stream", "errore")


def _utc(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc)


def _minuti(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def fuori_picco(picco, t):
    """True se l'istante t (epoch) cade fuori dalle fasce o in un giorno non elencato di `picco` (None = sempre in picco)."""
    if not picco:
        return False
    d = _utc(t)
    if d.isoweekday() not in picco.get("giorni", range(1, 8)):
        return True
    adesso = d.hour * 60 + d.minute
    for fascia in picco.get("fasce", []):
        a, b = (_minuti(x) for x in fascia.split("-"))
        if (a <= adesso < b) if a <= b else (adesso >= a or adesso < b):
            return False
    return True


def costo(cfg, provider, modello, usage, t):
    """USD di una richiesta iniziata all'istante t: (in × ingresso + cache × cache + out × uscita) / 10⁶, × fattore_fuori."""
    m = cfg["modelli"].get(f"{provider}/{modello}")
    if not m or not usage:
        return 0.0
    p = m["prezzo"]
    c = (usage[0] * p["ingresso"] + usage[1] * p["cache"] + usage[2] * p["uscita"]) / 1e6
    if fuori_picco(m["picco"], t):
        c *= float(m["picco"].get("fattore_fuori", 1))
    return c


def stima(cfg, elementi, byte_corpo, uscita, t):
    """USD da prenotare per una richiesta non ancora servita: il più caro elemento della catena, 4 byte per token."""
    return max(costo(cfg, p, m, (byte_corpo // 4, 0, uscita), t) for p, m in elementi)


def riga_json(r):
    return json.dumps({k: r[k] for k in CAMPI}, ensure_ascii=False, separators=(",", ":")) + "\n"


class Consumi:
    def __init__(self, cfg, percorso):
        self.cfg, self.percorso = cfg, percorso
        self.giorni = collections.defaultdict(float)   # (chiamante, "AAAA-MM-GG") → USD
        self.mesi = collections.defaultdict(float)     # (chiamante, "AAAA-MM") → USD
        self.minuto = collections.defaultdict(collections.deque)   # chiamante → istanti delle richieste accettate
        self.prenotate = collections.defaultdict(list)   # chiamante → stime (USD) delle richieste in volo
        self.fd = None
        self.ricostruisci()

    def ricostruisci(self):
        """Spesa del mese corrente e richieste dell'ultimo minuto dal registro (righe rotte o di altri mesi si saltano)."""
        ora = time.time()
        mese = _utc(ora).strftime("%Y-%m")
        try:
            f = open(self.percorso, errors="replace")
        except OSError:
            return
        with f:
            for linea in f:
                if not linea.startswith('{"ts":"' + mese):
                    continue
                try:
                    r = json.loads(linea)
                    ts = datetime.datetime.strptime(r["ts"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=datetime.timezone.utc)
                    self.somma(r["chiamante"], r["ts"][:10], float(r["costo_usd"]))
                    if ora - ts.timestamp() < 60 and r.get("errore") not in RIFIUTATE_PRIMA:
                        self.minuto[r["chiamante"]].append(ts.timestamp())
                except (ValueError, KeyError, TypeError):
                    continue

    def somma(self, chiamante, giorno, usd):
        self.giorni[(chiamante, giorno)] += usd
        self.mesi[(chiamante, giorno[:7])] += usd

    def spesa(self, chiamante, t=None):
        g = _utc(t or time.time()).strftime("%Y-%m-%d")
        return self.giorni[(chiamante, g)], self.mesi[(chiamante, g[:7])]

    def controlla(self, nome, voce, t=None, stima=0.0):
        """None se la richiesta può partire (la conta nel minuto e ne prenota la `stima`, da rendere con `libera`),
        altrimenti (secondi di retry-after) del primo limite superato.

        Il costo vero si sa solo a risposta finita: senza la prenotazione le richieste concorrenti passerebbero tutte."""
        t = t or time.time()
        coda = self.minuto[nome]
        while coda and t - coda[0] >= 60:
            coda.popleft()
        rpm = voce.get("rpm")
        if rpm is not None and len(coda) >= rpm:
            return max(1, math.ceil(coda[0] + 60 - t)) if coda else 60
        g, m = self.spesa(nome, t)
        d = _utc(t)
        if voce.get("budget_giorno_usd") is not None and g >= voce["budget_giorno_usd"]:
            domani = (d + datetime.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            return max(1, math.ceil(domani.timestamp() - t))
        if voce.get("budget_mese_usd") is not None and m >= voce["budget_mese_usd"]:
            primo = (d.replace(day=28) + datetime.timedelta(days=4)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            return max(1, math.ceil(primo.timestamp() - t))
        in_volo = sum(self.prenotate[nome])
        for limite, speso in ((voce.get("budget_giorno_usd"), g), (voce.get("budget_mese_usd"), m)):
            if limite is not None and speso + in_volo >= limite:
                return RIPROVA_IN_VOLO_S   # non è speso: si libera quando le richieste in volo finiscono
        coda.append(t)
        self.prenotate[nome].append(stima)
        return None

    def libera(self, nome, stima):
        """Rende la prenotazione di una richiesta ammessa da `controlla`: da qui conta solo il costo registrato."""
        self.prenotate[nome].remove(stima)

    def scrivi(self, nome, formato, alias, t0, ms, stato, errore, esito=None, ripiego=0):
        """Costruisce la riga, aggiorna i contatori e la appende al registro. Un errore di scrittura si registra nel journal
        (solo il tipo) e non fa fallire la richiesta."""
        if alias is not None:   # viene dal chiamante: lungo a piacere e non sempre codificabile
            alias = alias[:ALIAS_MAX].encode(errors="replace").decode()
        usage = esito.usage if esito and esito.usage else (0, 0, 0)
        usd = costo(self.cfg, esito.provider, esito.modello, usage, t0) if esito else 0.0
        r = {"ts": _utc(t0).strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(t0 * 1000) % 1000:03d}Z", "chiamante": nome,
             "formato": formato, "alias": alias, "provider": esito.provider if esito else None,
             "modello": esito.modello if esito else None, "chiave": esito.chiave if esito else None, "stato": stato,
             "token_in": usage[0], "token_cache": usage[1], "token_out": usage[2], "costo_usd": round(usd, 10),
             "ms": ms, "ripiego": ripiego, "stream": bool(esito.stream) if esito else False, "errore": errore}
        self.somma(nome, r["ts"][:10], usd)
        try:
            if self.fd is None:
                os.makedirs(os.path.dirname(self.percorso), mode=0o700, exist_ok=True)
                self.fd = os.open(self.percorso, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
                fine = os.fstat(self.fd).st_size
                if fine and os.pread(self.fd, 1, fine - 1) != b"\n":   # riga a metà di un processo ucciso: si chiude
                    os.write(self.fd, b"\n")
            os.write(self.fd, riga_json(r).encode())
        except OSError as e:
            log.error("consumi.jsonl non scritto (%s)", type(e).__name__)
