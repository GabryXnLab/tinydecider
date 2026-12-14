"""Politica dell'urgente (`livelli.Politica.servi_urgente`): catena, budget, pause, contatori, ripiego locale.

Fornitori finti e orologio finto: nessuna chiamata di rete, nessuna chiave vera. I segreti di prova si
costruiscono a runtime (i file tracciati sono pubblici).
"""
import asyncio
import json
import logging
import sys
import time
from pathlib import Path

import pytest

import fornitori as f
import livelli

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import livelli_config as lc  # noqa: E402

SPECS = {"refund": ("noul", "Does the customer request a refund?", [("yes", None), ("no", None)])}
STATE = {"ticket": "I was charged twice."}
RISPOSTA = {"refund": {"type": "noul", "noul": 0.9}}
LOCALE_USAGE = {"input_tokens": 10, "output_tokens": 1, "cached_tokens": 5, "backend": "native"}


def cfg(catena=("gem", "jev"), budget_ms=1500, tentativo_ms=700, **limiti_gem):
    return {
        "urgente": {"catena": list(catena), "budget_ms": budget_ms, "tentativo_ms": tentativo_ms},
        "fornitori": {
            "gem": {"tipo": "gemini_decision", "base": "https://gem.test", "chiave_env": "K_GEM", **limiti_gem},
            "jev": {"tipo": "jev", "base": "https://jev.test", "chiave_env": "K_JEV"},
        },
    }


class Orologio:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Fornitore:
    """Adattatore finto: `comportamento(chiamata)` restituisce (answers, usage) o solleva."""

    def __init__(self, comportamento=None, usage=None):
        self.chiamate: list[dict] = []
        self.comportamento = comportamento
        self.usage = usage or {"input_tokens": 7, "output_tokens": 0, "cached_tokens": 0}

    async def __call__(self, http, cfg, modello, state, specs, timeout_s):
        chiamata = {"modello": modello, "timeout_s": timeout_s, "state": state}
        self.chiamate.append(chiamata)
        if self.comportamento is not None:
            esito = self.comportamento(chiamata)
            if asyncio.iscoroutine(esito):
                esito = await esito
            if esito is not None:
                return esito
        return RISPOSTA, dict(self.usage)


def solleva(exc):
    def fn(_):
        raise exc
    return fn


class Locale:
    def __init__(self, exc=None):
        self.chiamate = 0
        self.exc = exc

    async def __call__(self):
        self.chiamate += 1
        if self.exc:
            raise self.exc
        return {"refund": {"type": "noul", "noul": 0.5}}, dict(LOCALE_USAGE)


@pytest.fixture(autouse=True)
def chiavi(monkeypatch):
    monkeypatch.setenv("K_GEM", "chiave-gem-finta")
    monkeypatch.setenv("K_JEV", "chiave-jev-finta")


def politica(config, gem=None, jev=None, orologio=None):
    gem, jev = gem or Fornitore(), jev or Fornitore()
    p = livelli.Politica(config, orologio=orologio or Orologio(),
                         adattatori={"gemini_decision": gem, "jev": jev})
    return p, gem, jev


def servi(p, state=STATE, locale=None):
    return asyncio.run(p.servi_urgente(state, SPECS, locale or Locale(), http=None))


def test_primo_risponde():
    p, gem, jev = politica(cfg())
    answers, usage, modello = servi(p)
    assert (answers, modello) == (RISPOSTA, "gem")
    assert usage == {"input_tokens": 7, "output_tokens": 0, "cached_tokens": 0, "backend": "gemini", "service_tier": "urgent"}
    assert gem.chiamate[0]["modello"] == "gem" and gem.chiamate[0]["timeout_s"] == pytest.approx(0.7)
    assert jev.chiamate == []


def test_primo_lento_risponde_il_secondo():
    async def lento(_):
        await asyncio.sleep(5)  # ignora il proprio timeout: il tetto lo impone wait_for
    p, gem, jev = politica(cfg(tentativo_ms=100), gem=Fornitore(lento), orologio=time.monotonic)
    t0 = time.monotonic()
    answers, usage, modello = servi(p)
    assert time.monotonic() - t0 < 1.0
    assert modello == "jev" and answers == RISPOSTA
    assert usage["backend"] == "jev" and usage["service_tier"] == "urgent"
    assert "downgrade" not in usage and "latency_ms" not in usage
    assert len(gem.chiamate) == 1 and len(jev.chiamate) == 1


def test_tutti_in_errore_ripiega_in_locale():
    p, gem, jev = politica(cfg(), gem=Fornitore(solleva(f.Errore("HTTP 500"))),
                           jev=Fornitore(solleva(f.Errore("rete"))))
    locale = Locale()
    answers, usage, modello = servi(p, locale=locale)
    assert modello is None and locale.chiamate == 1
    assert usage == {**LOCALE_USAGE, "service_tier": "normal", "downgrade": "errore"}


def test_causa_dell_ultimo_fornitore():
    p, _, _ = politica(cfg(), gem=Fornitore(solleva(f.Quota("429"))), jev=Fornitore(solleva(f.Timeout("x"))))
    assert servi(p)[1]["downgrade"] == "timeout"


def test_segreto_nessuna_chiamata(caplog):
    segreto = "sk-" + "x" * 40
    p, gem, jev = politica(cfg())
    with caplog.at_level(logging.INFO, logger="uvicorn.error.livelli"):
        _, usage, modello = servi(p, state={"log": "chiave " + segreto})
    assert gem.chiamate == [] and jev.chiamate == []
    assert usage["downgrade"] == "segreto" and usage["service_tier"] == "normal" and modello is None
    assert len(caplog.records) == 1 and "sk" in caplog.text and segreto not in caplog.text


def test_quota_pausa_poi_ripresa():
    orologio = Orologio()
    p, gem, jev = politica(cfg(), gem=Fornitore(solleva(f.Quota("429"))), orologio=orologio)
    assert servi(p)[2] == "jev"
    assert len(gem.chiamate) == 1
    orologio.t += 30
    assert servi(p)[2] == "jev"
    assert len(gem.chiamate) == 1  # in pausa: saltato senza chiamarlo
    orologio.t += 31
    gem.comportamento = None
    assert servi(p)[2] == "gem"
    assert len(gem.chiamate) == 2


def test_quota_unico_fornitore_in_pausa_downgrade_quota():
    orologio = Orologio()
    p, gem, _ = politica(cfg(catena=["gem"]), gem=Fornitore(solleva(f.Quota("429"))), orologio=orologio)
    assert servi(p)[1]["downgrade"] == "quota"
    orologio.t += 10
    assert servi(p)[1]["downgrade"] == "quota"
    assert len(gem.chiamate) == 1


def test_limite_rpm():
    orologio = Orologio()
    p, gem, jev = politica(cfg(rpm=2), orologio=orologio)
    assert [servi(p)[2] for _ in range(3)] == ["gem", "gem", "jev"]
    orologio.t += 60
    assert servi(p)[2] == "gem"


def test_limite_rpd():
    orologio = Orologio()
    p, gem, _ = politica(cfg(catena=["gem"], rpd=2), orologio=orologio)
    servi(p)
    orologio.t += 3600
    servi(p)
    orologio.t += 3600
    assert servi(p)[1]["downgrade"] == "quota"
    assert len(gem.chiamate) == 2
    orologio.t += 86400 - 7200
    assert servi(p)[2] == "gem"


def test_limite_tpm():
    orologio = Orologio()
    gem = Fornitore(usage={"input_tokens": 60, "output_tokens": 0, "cached_tokens": 0})
    p, gem, _ = politica(cfg(tpm=100), gem=gem, orologio=orologio)
    assert [servi(p)[2] for _ in range(3)] == ["gem", "gem", "jev"]
    orologio.t += 61
    assert servi(p)[2] == "gem"


def test_strutture_dei_contatori_limitate():
    orologio = Orologio()
    p, _, _ = politica(cfg(rpm=5, rpd=100, tpm=10**9), orologio=orologio)
    for _ in range(300):
        servi(p)
        orologio.t += 1
    c = p._contatori["gem"]
    assert len(c.minuto) <= 5 and len(c.giorno) <= 100 and len(c.token) <= 60


def test_non_adatto():
    p, gem, _ = politica(cfg(catena=["gem"]), gem=Fornitore(solleva(f.NonAdatto("opzioni"))))
    assert servi(p)[1]["downgrade"] == "non-adatto"


def test_fornitore_senza_chiave_saltato(monkeypatch):
    monkeypatch.delenv("K_GEM")
    p, gem, jev = politica(cfg())
    assert servi(p)[2] == "jev"
    assert gem.chiamate == []
    monkeypatch.delenv("K_JEV")
    _, usage, modello = servi(p)
    assert modello is None and usage["downgrade"] == "non-configurato"
    assert len(jev.chiamate) == 1


def test_catena_vuota_e_file_assente(tmp_path):
    p, _, _ = politica(cfg(catena=[]))
    assert servi(p)[1]["downgrade"] == "non-configurato"
    assert servi(livelli.carica(tmp_path / "manca.json"))[1]["downgrade"] == "non-configurato"
    rotto = tmp_path / "rotto.json"
    rotto.write_text("{non json")
    assert servi(livelli.carica(rotto))[1]["downgrade"] == "non-configurato"


def test_carica_la_resa_vera(tmp_path):
    p = livelli.carica(lc.render_livelli(tmp_path))
    assert p.catena == ["gemini-decision-1", "jev-latest"]
    assert p.budget_ms == 1500 and p.tentativo_ms == 700
    assert p._contatori["gemini-decision-1"].rpm == 200
    assert "jev-latest" not in p._contatori
    assert p.adattatori is f.ADATTATORI


def test_eccezione_inattesa_non_esce():
    p, _, _ = politica(cfg(catena=["gem"]), gem=Fornitore(solleva(KeyError("answers"))))
    _, usage, modello = servi(p)
    assert modello is None and usage["downgrade"] == "errore"


def test_eccezione_del_locale_si_propaga():
    p, _, _ = politica(cfg(catena=[]))
    with pytest.raises(RuntimeError, match="motore giù"):
        servi(p, locale=Locale(RuntimeError("motore giù")))


def test_budget_esaurito_non_chiama_il_successivo():
    orologio = Orologio()

    def consuma(_):
        orologio.t += 1.48
        raise f.Timeout("lento")
    p, gem, jev = politica(cfg(), gem=Fornitore(consuma), orologio=orologio)
    assert servi(p)[1]["downgrade"] == "timeout"
    assert jev.chiamate == []


def test_tentativo_limitato_dal_budget_rimasto():
    orologio = Orologio()

    def consuma(_):
        orologio.t += 1.2
        raise f.Errore("HTTP 500")
    p, _, jev = politica(cfg(), gem=Fornitore(consuma), orologio=orologio)
    assert servi(p)[2] == "jev"
    assert jev.chiamate[0]["timeout_s"] == pytest.approx(0.3)


def test_log_senza_stato(caplog):
    marca = "STATO-RICONOSCIBILE-4242"
    stato = {"testo": marca}

    def errore_col_testo(chiamata):
        raise f.Errore("risposta: " + json.dumps(chiamata["state"]))

    def bug(chiamata):
        raise ValueError(marca)
    p, _, _ = politica(cfg(), gem=Fornitore(errore_col_testo), jev=Fornitore(bug))
    with caplog.at_level(logging.DEBUG, logger="uvicorn.error.livelli"):
        servi(p, state=stato)
        p2, _, _ = politica(cfg())
        servi(p2, state=stato)
    assert len(caplog.records) == 2  # una riga per richiesta
    assert marca not in caplog.text
    assert "Does the customer" not in caplog.text and "chiave-" not in caplog.text


def test_segreto_nelle_domande_nessuna_chiamata():
    # Anche istruzioni e criteri escono verso il fornitore: la guardia deve vederli (REVISIONE-F1 R1).
    segreto = "ghp_" + "a1B2" * 9
    specs = {"q": ("noul", "Il token " + segreto + " è ancora valido?", [("yes", None), ("no", None)])}
    p, gem, jev = politica(cfg())
    _, usage, _ = asyncio.run(p.servi_urgente(STATE, specs, Locale(), http=None))
    assert gem.chiamate == [] and jev.chiamate == []
    assert usage["downgrade"] == "segreto"


@pytest.mark.parametrize("contenuto", [
    {"urgente": []},
    {"urgente": {"catena": ["gem"], "budget_ms": "molto"}},
    {"urgente": {"catena": ["gem"]}, "fornitori": {"gem": "non una mappa"}},
    {"urgente": {"catena": ["gem"]}, "fornitori": {"gem": {"tipo": "gemini_decision", "rpm": "tanti"}}},
])
def test_config_malformata_urgente_in_locale(tmp_path, contenuto):
    # `carica` promette: mai un'eccezione, l'urgente resta servibile in locale (REVISIONE-F1 R4).
    path = tmp_path / "livelli.json"
    path.write_text(json.dumps(contenuto))
    p = livelli.carica(path)
    assert servi(p)[1]["downgrade"] == "non-configurato"


def test_fornitore_senza_chiave_env_non_configurato():
    config = cfg(catena=["gem"])
    del config["fornitori"]["gem"]["chiave_env"]
    p, gem, _ = politica(config)
    assert servi(p)[1]["downgrade"] == "non-configurato" and gem.chiamate == []


def test_log_visibile_sotto_uvicorn():
    # Le righe INFO di livelli (anche quella del segreto, ARCHITETTURA §4) devono arrivare a un handler
    # con la configurazione di log di uvicorn, non perdersi nel lastResort (solo WARNING). REVISIONE-F1 R3.
    import subprocess
    codice = ("import logging.config\nfrom uvicorn.config import LOGGING_CONFIG\n"
              "logging.config.dictConfig(LOGGING_CONFIG)\nimport livelli\n"
              "print(livelli.log.isEnabledFor(logging.INFO) and livelli.log.hasHandlers())")
    cartella = Path(__file__).resolve().parent.parent / "services" / "system-one"
    esito = subprocess.run([sys.executable, "-c", codice], cwd=cartella, capture_output=True, text=True, check=True)
    assert esito.stdout.strip() == "True"
