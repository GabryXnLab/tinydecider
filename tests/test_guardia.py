"""Guardia al confine (`guardia.controlla`): i segreti si riconoscono, il testo normale no.

I file tracciati sono pubblici: nessun letterale ha la forma di un token vero, i segreti
di prova si costruiscono a runtime per concatenazione o ripetizione.
"""
import time
import json
from pathlib import Path

import pytest

import guardia

DECISIONI = Path(__file__).resolve().parent.parent / "eval" / "decisions.json"

_B = "ABCDEFGHIJKLMNOP"
SK = "sk-" + "x" * 40
SK_ANT = "sk-" + "ant-" + "api03-" + "Ab1" * 12
GHP = "ghp_" + "a1B2" * 9
GH_PAT = "github_pat_" + "11AB" * 6 + "_" + "z9" * 10
GHS = "ghs_" + "Q7" * 18
AWS = "AKIA" + _B
GOOGLE = "AI" + "za" + "Sy" + "A" * 33
JWT = ".".join(["ey" + "Jhbgc" + "iOiJI", "ey" + "Jzdwii" + "OiIx", "abc123" * 5])
PEM = "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIE" + "A" * 20 + "\n-----END RSA " + "PRIVATE KEY-----"
PEM_PLAIN = "-----BEGIN " + "PRIVATE KEY-----\nMIIE"
PEM_EC = "-----BEGIN EC " + "PRIVATE KEY-----"
PEM_OPENSSH = "-----BEGIN OPENSSH " + "PRIVATE KEY-----"
BEARER = "Bearer " + "t0k3n" * 6

CODA_LOG = "step 4/9 deploy\nrun: curl -H 'Authorization: {}' https://api.example.test/v1\nexit 0\n"


@pytest.mark.parametrize("state,atteso", [
    (PEM, "pem"),
    (PEM_PLAIN, "pem"),
    (PEM_EC, "pem"),
    (PEM_OPENSSH, "pem"),
    ("chiave: " + SK, "sk"),
    (SK_ANT, "sk"),
    ("OPENAI_KEY " + SK + " fine", "sk"),
    (GHP, "github"),
    ("remote https://" + GHP + "@github.example/o/r.git", "github"),
    (GH_PAT, "github"),
    (GHS, "github"),
    (AWS, "aws"),
    ("id=" + "ASIA" + _B, "aws"),
    (GOOGLE, "google"),
    ("key=" + GOOGLE + "&x=1", "google"),
    (JWT, "jwt"),
    ("cookie " + JWT + "; path=/", "jwt"),
    (BEARER, "bearer"),
    ("authorization: bearer " + "k" * 24, "bearer"),
    ("password=" + "hunter2hunter", "coppia"),
    ("PASSWORD: s3cretvalue", "coppia"),
    ("db passwd = abcdefghij", "coppia"),
    ("api_key: abcd1234efgh", "coppia"),
    ("API-KEY=abcd1234efgh", "coppia"),
    ("apikey=abcd1234efgh", "coppia"),
    ("access_token=abcdef123456", "coppia"),
    ("client_secret: 'abcdefgh1234'", "coppia"),
    ('{"password": "valore-lungo"}', "coppia"),
    ('{"password":"valore-lungo"}', "coppia"),
    ("env: SECRET=abcdefgh", "coppia"),
])
def test_positivi_stringa(state, atteso):
    assert guardia.controlla(state) == atteso


@pytest.mark.parametrize("state,atteso", [
    ({"note": "ok", "cfg": {"chiavi": [{"k": SK}]}}, "sk"),
    ({"a": [1, 2, {"b": {"c": GHP}}]}, "github"),
    ([{"msg": "usa " + AWS}], "aws"),
    ({"utente": {"password": "valore-lungo"}}, "coppia"),
    ({"headers": {"Authorization": BEARER}}, "bearer"),
    ({"key": PEM}, "pem"),
    ({"messages": ["ciao", {"jwt": JWT}]}, "jwt"),
    (["x", GOOGLE], "google"),
])
def test_positivi_json_annidato(state, atteso):
    assert guardia.controlla(state) == atteso


@pytest.mark.parametrize("segreto,atteso", [
    (SK, "sk"), (GHP, "github"), (AWS, "aws"), (GOOGLE, "google"), (JWT, "jwt"),
    ("Bearer " + "t0k3n" * 6, "bearer"), ("password=" + "hunter2hunter", "coppia"),
])
def test_positivi_in_coda_di_log_ci(segreto, atteso):
    log = "$ make deploy\n" + CODA_LOG.format(segreto) + "Error: 401 unauthorized\n##[error]Process completed with exit code 1.\n"
    assert guardia.controlla(log) == atteso


def test_esito_non_contiene_il_segreto():
    for s in (SK, SK_ANT, GHP, GH_PAT, GHS, AWS, GOOGLE, JWT, PEM, BEARER, "password=hunter2hunter"):
        for stato in (s, {"x": s}, "prima " + s + " dopo"):
            nome = guardia.controlla(stato)
            assert nome in {"pem", "sk", "github", "aws", "google", "jwt", "bearer", "coppia"}
            assert s not in nome and not any(pezzo in nome for pezzo in (s[8:16], s[-8:]))


NEGATIVI = [
    "",
    "Il cliente chiede un rimborso per l'ordine 1234.",
    "token scaduto, rifare il login",
    "Ho dimenticato la password, come la reimposto?",
    "il secret santa è fissato per venerdì",
    # voluto: valore oculato (meno di 8 caratteri o solo maschera) non è un segreto
    "password: ****",
    "password: ********",
    "token: xxxxxxxxxx",
    "password = None",
    "token: abc",
    "api_key: ",
    "api key mancante nella configurazione",
    "Bearer token scaduto",
    "Bearer abc",
    "task-123456789012345678901234567890",
    "risk-assessment-for-the-whole-department",
    "disk-usage-report-for-the-main-volume-today",
    "AKIAH è un sigla qualunque",
    "RIMBORSOAKIA" + _B,
    "HAKIA" + _B,
    "ghp_corto",
    "ghp_" + "a" * 10,
    "sk-corto",
    "AIzaCorto",
    "eyJhbGci.eyJzdWIi",
    "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----",
    "-----BEGIN PUBLIC KEY-----",
    "make: *** [build] Error 2\nnpm ERR! code ELIFECYCLE\nexit code 1",
    "##[group]Run actions/checkout@v4\nFetching the repository\n##[endgroup]\nPost job cleanup.",
    "ci: 42 passed, 1 failed in 12.3s; token cache hit 87%",
    "log: secret rotation scheduled; no value shown",
    "Authorization header missing, retrying",
    {"nota": "password dimenticata", "azione": "reset"},
    {"righe": ["token scaduto", "secret santa", "password: ****"]},
    [1, 2.5, None, True, "ok"],
    12345,
    None,
]


@pytest.mark.parametrize("state", NEGATIVI)
def test_negativi(state):
    assert guardia.controlla(state) is None


def test_negativi_ci_log_lungo():
    log = "\n".join(f"[{i:03d}] compile module_{i}.rs ... ok (cache hit)" for i in range(200))
    assert guardia.controlla(log) is None


def test_nessun_falso_positivo_sul_set_di_valutazione():
    casi = json.loads(DECISIONI.read_text())["cases"]
    assert len(casi) >= 20
    trovati = [c.get("id", i) for i, c in enumerate(casi) if guardia.controlla(c["state"]) is not None]
    assert trovati == []


def test_numero_di_casi():
    # Garanzia sul requisito del brief: almeno 20 positivi e 20 negativi.
    assert len(NEGATIVI) + len(json.loads(DECISIONI.read_text())["cases"]) >= 20


# Elusioni realistiche nei dati di questi client (REVISIONE-F1 R5): token di Hugging Face (catalogo dei
# modelli), di bot Telegram, di Slack e credenziali dentro un URL (log di CI, stringhe di connessione).
HF = "hf" + "_" + "AbCd1234" * 4 + "Ef"
TELEGRAM = "1234567" + "89:" + "AA" + "Hk3" * 11
SLACK = "xo" + "xb-" + "1234567890-" + "abcDEF" * 3
URL_CRED = "postgres://" + "app:" + "s3gr3t0lungo" + "@db.example.test:5432/app"


@pytest.mark.parametrize("state,atteso", [
    ("HF_TOKEN set from " + HF, "huggingface"),
    ({"env": {"T": TELEGRAM}}, "telegram"),
    ("curl https://api.telegram.example/bot" + TELEGRAM + "/sendMessage", "telegram"),
    ("SLACK " + SLACK, "slack"),
    ("DATABASE_URL=" + URL_CRED, "url"),
    ("git clone https://" + "utente:" + "abcdef12345" + "@git.example.test/o/r.git", "url"),
])
def test_positivi_altri_formati(state, atteso):
    assert guardia.controlla(state) == atteso


@pytest.mark.parametrize("state", [
    "https://***@github.example/o/r.git",
    "https://x-access-token:***@github.example/o/r.git",
    "visita http://localhost:8080/health",
    "ssh git@github.example:o/r.git",
    "ora 12:34:56, 1234567890 righe",
    "hf_corto",
])
def test_negativi_altri_formati(state):
    assert guardia.controlla(state) is None


# Caccia avversaria 2: forme comuni nei log di CI (l'uso tipico dell'urgente) che passavano il confine.
BASIC = "Basic " + "dXRlbnRl" + "OnNlZ3JldG8x" + "MjM0"
STRIPE = "sk_" + "live_" + "Ab12" * 6
GOOGLE_OAUTH = "ya29." + "a0Ab_-9z" * 6
COOKIE = "session=" + "Zm9vYmFy" * 4


@pytest.mark.parametrize("state,atteso", [
    ("> Authorization: " + BASIC, "basic"),
    ({"headers": {"Authorization": BASIC}}, "basic"),
    ("STRIPE=" + STRIPE, "stripe"),
    ("access " + GOOGLE_OAUTH, "google"),
    ("< Set-Cookie: " + COOKIE + "; HttpOnly", "cookie"),
    ({"headers": {"Cookie": "lang=it; " + COOKIE}}, "cookie"),
])
def test_positivi_log_http(state, atteso):
    assert guardia.controlla(state) == atteso


@pytest.mark.parametrize("state", [
    "Basic authentication is not supported",
    "Authorization: Basic ***",
    "Cookie: consent banner broken on Safari",
    "Set-Cookie: theme=dark; Path=/",
    "sk_live_corto",
    "ya29.corto",
])
def test_negativi_log_http(state):
    assert guardia.controlla(state) is None


# Residui della caccia 2: password corte, `pwd=`, cookie di sessione dal nome qualunque.
OPACO = "a8F3" + "kQ9z" * 4


@pytest.mark.parametrize("state,atteso", [
    ("password=" + "abc1", "coppia"),
    ("DB_PASSWORD=" + "pippo", "coppia"),
    ("password: " + "s3gr3t0", "coppia"),
    ("password: " + "pippo", "coppia"),
    ({"password": "ciao"}, "coppia"),
    ({"nota": "passwd: " + "qwerty" + "\nfine"}, "coppia"),
    ("mysql://x?pwd=" + "abc1&ssl=1", "coppia"),
    ("Server=db;Pwd=" + "hunter2hunter" + ";", "coppia"),
    ("MYSQL_PWD=" + "t0ps3cr", "coppia"),
    ("Cookie: remember_me=" + OPACO, "cookie"),
    ("Cookie: sess" + "_" * 300 + "=" + "abcdefgh" * 3, "cookie"),
    ("Cookie: auth_cookie_token=" + "abcdefgh" * 3, "cookie"),
    ("< Set-Cookie: rmb=" + OPACO + "; Path=/; HttpOnly", "cookie"),
    ({"headers": {"Cookie": "lang=it; uid=" + OPACO}}, "cookie"),
])
def test_positivi_residui(state, atteso):
    assert guardia.controlla(state) == atteso


@pytest.mark.parametrize("state", [
    "PWD=/srv/app/build\nOLDPWD=/srv/app",
    "pwd=$(pwd)",
    "pwd: ~/progetto",
    "docker run -v $(pwd):/app immagine",
    "password=None",
    "password: null",
    '{"password": ""}',
    "password: str, user: str",
    "password = input('nuova? ')",
    "password=$PASS",
    "password: <tua>",
    "password: reset link sent",
    "Password: la trovi nel gestore",
    "password: errata",
    "token: abc1",
    "Set-Cookie: theme=dark; Path=/assets/v2/build-20261224/x1; Domain=cdn01.example.test",
    "Cookie: _ga=GA1.2.1234567890.1766500000; lang=it-IT",
    "Cookie: consent=accepted-all-categories",
    {"cookie": "lang=it", "url": "https://example.test/a?build=20261224abcdef0123"},
])
def test_negativi_residui(state):
    assert guardia.controlla(state) is None


# Testo di terzi arriva fin qui (lotti e urgente): un pattern quadratico bloccherebbe il servizio per minuti.
@pytest.mark.parametrize("state", [
    "cookie" * 10_000,
    "cookie:" + " " * 60_000 + "!",
    "cookie=" + "\t" * 60_000 + "\n!",
    "cookie=" + "sess" * 15_000,
    "cookie=" + "a=" * 30_000,
    "password:" * 7_000 + "(",
    "pwd:" * 15_000 + "(",
    "pwd=" * 15_000 + "(",
    "pwd:" + " " * 60_000 + "(",
    "cookie:" + "é_g" * 20_000,
    "cookie:" + "éutm" * 15_000,
    "a://a:" * 10_000,
    "eyJaaaaa." * 7_000,
])
def test_tempo_lineare(state):
    inizio = time.process_time()
    guardia.controlla(state)
    assert time.process_time() - inizio < 1


@pytest.mark.parametrize("coda", ["", " fine", "(", ")x"])
def test_pwd_oltre_il_tetto_resta_un_segreto(coda):
    assert guardia.controlla("pwd: " + "aB" * 300 + coda) == "coppia"


def test_testo_troppo_lungo_non_esce():
    assert guardia.controlla("a " * (guardia.LUNGHEZZA_MAX // 2)) is None
    assert guardia.controlla("a " * guardia.LUNGHEZZA_MAX) == "dimensione"
