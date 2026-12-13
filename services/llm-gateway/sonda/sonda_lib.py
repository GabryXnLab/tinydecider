"""Strumenti della sonda del gateway (p6-03): client HTTP, contesto, forme degli errori, tabelle dei finti. Solo stdlib."""
import http.client
import json
import os
import re
import secrets
import subprocess
import time
from urllib.parse import urlsplit

TESTO_ERRORE = "TESTO-DEL-PROVIDER-FINTO"   # lo stesso di finti.py
RE_CHIAVE_FINTA = re.compile(r"finta-chiave-\d+")
RE_SEGRETI = re.compile(r"sk-[A-Za-z0-9]{24,}|AIza[0-9A-Za-z_-]{35}")

# Percorso base di ogni provider finto per formato (il gateway li vede come «formati» del provider, davanti ci sta l'URL dei finti)
PROVIDER = {
    "locale": {"permesso": "locale", "formati": {"openai": "/p/locale/v1"}},
    "systemone": {"permesso": "locale", "formati": {"systemone": "/p/systemone"}},
    "deepseek": {"permesso": "deepseek", "formati": {"openai": "/p/deepseek", "anthropic": "/p/deepseek/anthropic"}},
    "gemini": {"permesso": "gemini", "formati": {"gemini": "/p/gemini", "openai": "/p/gemini/v1beta/openai"}},
    "jev": {"permesso": "jev", "formati": {"systemone": "/p/jev"}},
}
ALIAS = {
    "locale": [("locale", "decider-2b")],
    "locale-ripiego": [("locale", "decider-2b"), ("deepseek", "deepseek-flash")],
    "flash": [("deepseek", "deepseek-flash"), ("gemini", "gemini-3.5-flash-lite")],
    "gemini-flash": [("gemini", "gemini-3.5-flash-lite")],
    "decider": [("systemone", "decider-2b"), ("jev", "jev-latest")],
    "jev-latest": [("jev", "jev-latest")],
}
PREZZI = {("locale", "decider-2b"): (0, 0, 0), ("systemone", "decider-2b"): (0, 0, 0),
          ("deepseek", "deepseek-flash"): (0.30, 0.006, 1.20), ("gemini", "gemini-3.5-flash-lite"): (0.30, 0.03, 2.50),
          ("jev", "jev-latest"): (0.05, 0.05, 0)}
PRESET = {"solo-locale": ["locale"], "ds": ["locale", "deepseek"], "senza-jev": ["locale", "deepseek", "gemini"],
          "tutto": ["locale", "deepseek", "gemini", "jev"]}
FORMATI = ["openai", "anthropic", "gemini", "systemone"]
STATI_GEMINI = {400: "INVALID_ARGUMENT", 401: "UNAUTHENTICATED", 403: "PERMISSION_DENIED", 404: "NOT_FOUND",
                429: "RESOURCE_EXHAUSTED", 502: "UNAVAILABLE", 504: "DEADLINE_EXCEEDED"}
CAMPI_REGISTRO = {"ts", "chiamante", "formato", "alias", "provider", "modello", "chiave", "stato", "token_in",
                  "token_cache", "token_out", "costo_usd", "ms", "ripiego", "stream", "errore"}


class Risposta:
    def __init__(self, stato, h, raw, eventi=None, t_primo=None, t_tot=None):
        self.stato, self.h, self.raw, self.eventi, self.t_primo, self.t_tot = stato, h, raw, eventi, t_primo, t_tot

    @property
    def json(self):
        try:
            return json.loads(self.raw)
        except ValueError:
            return None

    @property
    def testo(self):
        return self.raw.decode("utf-8", "replace")

    @property
    def dati(self):
        return [d for _, d, _ in (self.eventi or [])]


def _dati(s):
    try:
        return json.loads(s)
    except ValueError:
        return s


def richiesta(base, metodo, percorso, corpo=None, intest=None, grezzo=None, timeout=15):
    u = urlsplit(base)
    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=timeout)
    dati = grezzo if grezzo is not None else (json.dumps(corpo).encode() if corpo is not None else None)
    h = {"content-type": "application/json"} if dati is not None else {}
    h.update(intest or {})
    t0 = time.time()
    try:
        conn.request(metodo, percorso, body=dati, headers=h)
        r = conn.getresponse()
        hr = {k.lower(): v for k, v in r.getheaders()}
        if "text/event-stream" not in hr.get("content-type", ""):
            raw = r.read()
            return Risposta(r.status, hr, raw, t_tot=time.time() - t0)
        ev, nome, dd, raw = [], None, [], b""
        while True:
            linea = r.readline()
            if not linea:
                break
            raw += linea
            s = linea.decode("utf-8", "replace").rstrip("\r\n")
            if s == "":
                if dd:
                    ev.append((nome, _dati("\n".join(dd)), time.time() - t0))
                nome, dd = None, []
            elif s.startswith("event:"):
                nome = s[6:].strip()
            elif s.startswith("data:"):
                dd.append(s[6:] if s.startswith("data: ") else s[5:])
        return Risposta(r.status, hr, raw, ev, ev[0][2] if ev else None, time.time() - t0)
    finally:
        conn.close()


def forma_errore(formato, r, tipo, stato):
    """True se la risposta è un errore del gateway di quel tipo, nella forma del formato (PROGETTO §Contratto)."""
    j = r.json
    if r.stato != stato or not isinstance(j, dict) or TESTO_ERRORE in r.testo:
        return False
    try:
        if formato == "openai":
            return j["error"]["type"] == tipo and j["error"]["code"] == tipo
        if formato == "anthropic":
            return j["type"] == "error" and j["error"]["type"] == tipo
        if formato == "gemini":
            e = j["error"]
            return e["reason"] == tipo and e["code"] == stato and e["status"] == STATI_GEMINI[stato]
        return isinstance(j["error"], str) and j["type"] == tipo
    except (KeyError, TypeError):
        return False


def trova(obj, nome):
    """Cerca in un JSON annidato il dizionario di `nome`: sotto la chiave `nome` o con campo chiamante/provider/nome == nome."""
    if isinstance(obj, dict):
        if isinstance(obj.get(nome), dict):
            return obj[nome]
        if nome in (obj.get("chiamante"), obj.get("provider"), obj.get("nome")) and "richieste" in obj:
            return obj
        for v in obj.values():
            t = trova(v, nome)
            if t is not None:
                return t
    elif isinstance(obj, list):
        for v in obj:
            t = trova(v, nome)
            if t is not None:
                return t
    return None


class Ctx:
    def __init__(self, base, finti, home, llm_ctl, log_gateway, tetti):
        self.base, self.finti, self.home, self.llm_ctl = base.rstrip("/"), finti.rstrip("/"), home, llm_ctl
        self.log_gateway, self.tetti = log_gateway, tetti
        self.tag = secrets.token_hex(3)
        self.msg = f"testo-riservato-{self.tag}"
        self.chiavi, self.nome_passo, self.num, self.ko = {}, "", 0, 0

    # --- esito
    def verifica(self, cond, titolo, motivo=""):
        if cond:
            print(f"ok sn-{self.num:02d} {self.nome_passo}: {titolo}", flush=True)
        else:
            self.ko += 1
            print(f"KO sn-{self.num:02d} {self.nome_passo}: {titolo}" + (f" ({motivo})" if motivo else ""), flush=True)

    # --- finti
    def fi(self, metodo, percorso, corpo=None, **kw):
        return richiesta(self.finti, metodo, percorso, corpo, **kw)

    def finti_reset(self):
        self.fi("POST", "/_finto/reset", {})

    def finti_regola(self, **regola):
        self.fi("POST", "/_finto/regola", regola)

    def richieste(self, provider=None):
        q = f"?provider={provider}" if provider else ""
        return self.fi("GET", "/_finto/richieste" + q).json["richieste"]

    def tutte_le_chiavi_viste(self):
        return json.dumps(self.richieste())

    # --- gateway
    def gw(self, metodo, percorso, corpo=None, intest=None, **kw):
        return richiesta(self.base, metodo, percorso, corpo, intest, **kw)

    def ctl(self, *args):
        env = dict(os.environ, LLM_GATEWAY_URL=self.base)
        if self.home:
            env["LLM_GATEWAY_HOME"] = self.home
        return subprocess.run([self.llm_ctl, *args], capture_output=True, text=True, env=env, timeout=30)

    def chiamante(self, preset, permessi=None, budget_giorno=None, rpm=None):
        """Chiave di un chiamante di prova (creato una volta per preset e parametri con llm-ctl)."""
        nome = f"prova-{self.tag}-{preset}"[:40]
        if nome not in self.chiavi:
            cmd = ["chiamante", "aggiungi", nome, "--permessi", ",".join(permessi or PRESET[preset])]
            if budget_giorno is not None:
                cmd += ["--budget-giorno", str(budget_giorno)]
            if rpm is not None:
                cmd += ["--rpm", str(rpm)]
            p = self.ctl(*cmd)
            m = re.search(r"llmg-[A-Za-z0-9_-]+", p.stdout)
            if p.returncode != 0 or not m:
                raise RuntimeError(f"llm-ctl chiamante aggiungi {nome} esce {p.returncode} senza chiave")
            self.chiavi[nome] = m.group(0)
        return nome, self.chiavi[nome]

    def revoca_tutti(self):
        for nome in self.chiavi:
            self.ctl("chiamante", "revoca", nome)

    # --- richieste nei quattro formati
    def corpo(self, formato, alias, stream=False, extra=None):
        m = [{"role": "user", "content": self.msg}]
        c = {"openai": {"model": alias, "messages": m},
             "anthropic": {"model": alias, "max_tokens": 16, "messages": m},
             "gemini": {"contents": [{"role": "user", "parts": [{"text": self.msg}]}]},
             "systemone": {"model": alias, "state": self.msg, "questions": {"q": {"type": "noul", "instructions": "x"}}}}[formato]
        if stream and formato in ("openai", "anthropic"):
            c["stream"] = True
        c.update(extra or {})
        return c

    @staticmethod
    def percorso(formato, alias, stream=False):
        if formato == "gemini":
            return f"/v1beta/models/{alias}:" + ("streamGenerateContent?alt=sse" if stream else "generateContent")
        return {"openai": "/v1/chat/completions", "anthropic": "/v1/messages", "systemone": "/v1/systemone"}[formato]

    def f(self, formato, alias, chiave, stream=False, extra=None, intest=None, dove="header", grezzo=None, **kw):
        """Richiesta al gateway nel formato dato. dove: header (il suo posto), bearer, query (solo gemini)."""
        p = self.percorso(formato, alias, stream)
        h = dict(intest or {})
        if chiave and dove == "header":
            h.update({"openai": {"authorization": f"Bearer {chiave}"}, "systemone": {"authorization": f"Bearer {chiave}"},
                      "anthropic": {"x-api-key": chiave}, "gemini": {"x-goog-api-key": chiave}}[formato])
        elif chiave and dove == "bearer":
            h["authorization"] = f"Bearer {chiave}"
        elif chiave and dove == "query":
            p += ("&" if "?" in p else "?") + f"key={chiave}"
        if formato == "anthropic":
            h.setdefault("anthropic-version", "2023-06-01")
        return self.gw("POST", p, self.corpo(formato, alias, stream, extra), h, grezzo=grezzo, **kw)

    @staticmethod
    def percorso_finto(formato, provider, modello, stream=False):
        base = PROVIDER[provider]["formati"][formato]
        if formato == "gemini":
            return f"{base}/v1beta/models/{modello}:" + ("streamGenerateContent?alt=sse" if stream else "generateContent")
        return base + {"openai": "/chat/completions", "anthropic": "/v1/messages", "systemone": "/v1/systemone"}[formato]

    def diretto(self, formato, provider, modello, corpo, stream=False, chiave="finta-chiave-0"):
        """La stessa richiesta fatta ai finti senza gateway (corpo con il modello già sostituito)."""
        if formato != "gemini":
            corpo = dict(corpo, model=modello)
        h = {"authorization": f"Bearer {chiave}"}
        return self.fi("POST", self.percorso_finto(formato, provider, modello, stream), corpo, intest=h)

    # --- stato del processo
    def pid(self):
        try:
            return int(open(os.path.join(self.home, "stato", "gateway.pid")).read().split()[0])
        except (OSError, ValueError, TypeError, IndexError):
            return None

    def rss_mb(self):
        """(rss attuale, picco) in MB: da /proc se c'è il PID, altrimenti da llm-ctl misura."""
        pid = self.pid()
        if pid:
            try:
                v = dict(re.findall(r"^(VmRSS|VmHWM):\s+(\d+)", open(f"/proc/{pid}/status").read(), re.M))
                return int(v["VmRSS"]) / 1024, int(v["VmHWM"]) / 1024
            except (OSError, KeyError):
                pass
        j = json.loads(self.ctl("misura").stdout)
        return j["rss_mb"], j["rss_mb"]
