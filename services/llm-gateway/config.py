"""Configurazione del gateway: percorsi, gateway.yaml e chiamanti.json (contratto: pronoia docs/p6/PROGETTO.md §Configurazione).

Un campo mancante o un riferimento rotto solleva ErroreConfig con il nome del campo: il gateway non parte.
"""
import json
import os

import yaml

FORMATI = ("openai", "anthropic", "gemini", "systemone")
PERMESSI = ("locale", "deepseek", "gemini", "jev")
QUI = os.path.dirname(os.path.abspath(__file__))
CONFIG_PREDEFINITA = os.path.normpath(os.path.join(QUI, "..", "..", "config", "gateway.yaml"))
TIMEOUT_PREDEFINITI = {"connessione_s": 5, "primo_byte_s": 60, "totale_s": 600}


class ErroreConfig(Exception):
    pass


def percorsi():
    """chiamanti.json e cartella di stato; con LLM_GATEWAY_HOME=<d> tutto sta sotto <d> (prove)."""
    home = os.environ.get("LLM_GATEWAY_HOME")
    if home:
        return os.path.join(home, "chiamanti.json"), os.path.join(home, "stato")
    return (os.path.expanduser("~/.config/llm-gateway/chiamanti.json"),
            os.path.expanduser("~/.local/state/llm-gateway"))


def _campo(d, nome, dove, tipo=None):
    if not isinstance(d, dict) or nome not in d or d[nome] is None:
        raise ErroreConfig(f"{dove}: manca il campo «{nome}»")
    if tipo and not isinstance(d[nome], tipo):
        raise ErroreConfig(f"{dove}.{nome}: tipo sbagliato (atteso {tipo.__name__ if isinstance(tipo, type) else tipo})")
    return d[nome]


def _timeout(t, dove, base):
    t = t or {}
    if not isinstance(t, dict):
        raise ErroreConfig(f"{dove}: deve essere una mappa")
    ignoti = set(t) - set(TIMEOUT_PREDEFINITI)
    if ignoti:
        raise ErroreConfig(f"{dove}: campi sconosciuti {sorted(ignoti)}")
    return {k: float(t.get(k, base[k])) for k in TIMEOUT_PREDEFINITI}


def carica(percorso):
    """Legge e controlla gateway.yaml. Restituisce un dict normalizzato:
    provider[nome] = {permesso, formati{formato: base}, chiavi[sorgenti], timeout{...}};
    modelli["prov/mod"] = {prezzo{ingresso,cache,uscita}, picco|None}; alias[nome] = [(prov, mod), ...]."""
    try:
        with open(percorso) as f:
            y = yaml.safe_load(f)
    except OSError as e:
        raise ErroreConfig(f"{percorso}: non leggibile ({e.strerror})")
    except yaml.YAMLError as e:
        raise ErroreConfig(f"{percorso}: YAML non valido ({e})")
    if not isinstance(y, dict):
        raise ErroreConfig(f"{percorso}: non è una mappa")
    if _campo(y, "versione", "gateway.yaml") != 1:
        raise ErroreConfig("gateway.yaml.versione: solo 1 è supportata")
    ascolto = _campo(y, "ascolto", "gateway.yaml", dict)
    timeout = _timeout(y.get("timeout"), "gateway.yaml.timeout", TIMEOUT_PREDEFINITI)
    c = {"ascolto": {"host": str(_campo(ascolto, "host", "ascolto")), "porta": int(_campo(ascolto, "porta", "ascolto"))},
         "timeout": timeout, "pausa_chiave_s": float(y.get("pausa_chiave_s", 60)),
         "predefinito_systemone": y.get("predefinito_systemone"), "provider": {}, "modelli": {}, "alias": {}}
    for nome, p in _campo(y, "provider", "gateway.yaml", dict).items():
        dove = f"provider.{nome}"
        permesso = _campo(p, "permesso", dove, str)
        if permesso not in PERMESSI:
            raise ErroreConfig(f"{dove}.permesso: «{permesso}» non è uno di {list(PERMESSI)}")
        formati = _campo(p, "formati", dove, dict)
        if not formati or set(formati) - set(FORMATI):
            raise ErroreConfig(f"{dove}.formati: servono uno o più di {list(FORMATI)}")
        chiavi = p.get("chiavi") or []
        if not isinstance(chiavi, list) or not all(isinstance(s, str) for s in chiavi):
            raise ErroreConfig(f"{dove}.chiavi: deve essere un elenco di sorgenti (file:… o env:…:VAR)")
        c["provider"][nome] = {"permesso": permesso, "formati": {f: str(b).rstrip("/") for f, b in formati.items()},
                               "chiavi": chiavi, "timeout": _timeout(p.get("timeout"), f"{dove}.timeout", timeout)}
    for nome, m in _campo(y, "modelli", "gateway.yaml", dict).items():
        dove = f"modelli.{nome}"
        prov = nome.split("/", 1)[0]
        if "/" not in nome or prov not in c["provider"]:
            raise ErroreConfig(f"{dove}: il provider «{prov}» non è in provider")
        prezzo = _campo(m, "prezzo", dove, dict)
        prezzo = {k: float(_campo(prezzo, k, f"{dove}.prezzo")) for k in ("ingresso", "cache", "uscita")}
        if any(prezzo.values()) and not m.get("fonte"):
            raise ErroreConfig(f"{dove}: un prezzo non nullo vuole il campo «fonte»")
        c["modelli"][nome] = {"prezzo": prezzo, "picco": m.get("picco")}
    for nome, catena in _campo(y, "alias", "gateway.yaml", dict).items():
        if not isinstance(catena, list) or not catena:
            raise ErroreConfig(f"alias.{nome}: deve essere un elenco non vuoto provider/modello")
        for el in catena:
            if el not in c["modelli"]:
                raise ErroreConfig(f"alias.{nome}: «{el}» non è in modelli")
        c["alias"][nome] = [tuple(el.split("/", 1)) for el in catena]
    if c["predefinito_systemone"] is not None and c["predefinito_systemone"] not in c["alias"]:
        raise ErroreConfig(f"predefinito_systemone: l'alias «{c['predefinito_systemone']}» non è in alias")
    return c


def leggi_chiamanti(percorso):
    """chiamanti.json → dict nome → voce. File assente = nessun chiamante."""
    try:
        with open(percorso) as f:
            d = json.load(f)
    except FileNotFoundError:
        return {}
    if not isinstance(d, dict) or d.get("versione") != 1 or not isinstance(d.get("chiamanti"), dict):
        raise ErroreConfig(f"{percorso}: serve {{\"versione\": 1, \"chiamanti\": {{…}}}}")
    for nome, v in d["chiamanti"].items():
        for campo in ("sha256", "permessi"):
            _campo(v, campo, f"chiamanti.{nome}")
    return d["chiamanti"]


def scrivi_chiamanti(percorso, chiamanti):
    """Scrittura atomica (tmp + rename) con permessi 0600."""
    os.makedirs(os.path.dirname(percorso), mode=0o700, exist_ok=True)
    tmp = f"{percorso}.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"versione": 1, "chiamanti": chiamanti}, f, ensure_ascii=False, indent=1)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, percorso)
