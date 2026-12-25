"""Difetti del gateway LLM trovati per prova avversaria: provider finto su loopback, stato in cartella temporanea."""
import asyncio
import json
import sys
import time
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "services" / "llm-gateway"))

import chiamanti  # noqa: E402
import chiavi  # noqa: E402
import consumi  # noqa: E402
import formati  # noqa: E402
import gateway  # noqa: E402
import inoltro  # noqa: E402

CHIAVE_CHIAMANTE = "chiave-di-prova"


def configurazione(base, chiavi_provider=()):
    return {"pausa_chiave_s": 60.0, "predefinito_systemone": None,
            "provider": {"p": {"permesso": "locale", "formati": {"openai": base}, "chiavi": list(chiavi_provider),
                               "timeout": {"connessione_s": 2, "primo_byte_s": 5, "totale_s": 10}}},
            "modelli": {"p/m": {"prezzo": {"ingresso": 0.0, "cache": 0.0, "uscita": 0.0}, "picco": None}},
            "alias": {"a": [("p", "m")]}}


def chiamante(tmp_path, **voce):
    percorso = tmp_path / "chiamanti.json"
    percorso.write_text(json.dumps({"versione": 1, "chiamanti": {
        "t": {"sha256": chiamanti.sha256(CHIAVE_CHIAMANTE), "permessi": ["locale"], **voce}}}))
    return str(percorso)


def con_gateway(tmp_path, provider, prova, voce=None):
    """Avvia provider finto e gateway su porte libere di loopback ed esegue `prova(sessione, url_gateway, gateway)`."""
    async def corri():
        finto = web.Application()
        finto.router.add_post("/chat/completions", provider)
        async with TestServer(finto) as ts:
            gw = gateway.Gateway(configurazione(str(ts.make_url("")).rstrip("/")), chiamante(tmp_path, **(voce or {})),
                                 str(tmp_path / "stato" / "chiavi.json"))
            app = gw.app()
            app.on_startup.remove(gw.aggancia_sighup)
            async with TestServer(app) as s, aiohttp.ClientSession(
                    headers={"authorization": f"Bearer {CHIAVE_CHIAMANTE}"}) as sessione:
                return await prova(sessione, str(s.make_url("")).rstrip("/"), gw)

    return asyncio.run(corri())


def registro(tmp_path):
    return [json.loads(r) for r in (tmp_path / "stato" / "consumi.jsonl").read_text().splitlines()]


async def mai_chiamato(_request):
    raise AssertionError("il provider non doveva essere chiamato")


def test_flusso_sse_interrotto_dal_provider_non_arriva_come_completo(tmp_path):
    async def provider(request):
        sr = web.StreamResponse(headers={"content-type": "text/event-stream"})
        await sr.prepare(request)
        await sr.write(b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n')
        await asyncio.sleep(0.05)
        request.transport.close()
        return sr

    async def prova(s, url, _gw):
        async with s.post(f"{url}/v1/chat/completions", json={"model": "a", "stream": True}) as r:
            assert r.status == 200
            with pytest.raises(aiohttp.ClientPayloadError):
                await r.read()

    con_gateway(tmp_path, provider, prova)
    assert registro(tmp_path)[-1]["errore"] == "interrotto"


def test_chiamante_che_chiude_il_flusso_non_e_un_guasto_del_provider():
    class Flusso:
        async def write(self, _dati):
            raise aiohttp.ClientConnectionResetError("Cannot write to closing transport")

        async def prepare(self, _request):
            pass

        async def write_eof(self):
            pass

    class Contenuto:
        async def iter_any(self):
            yield b"data: {}\n\n"

    class Risposta:
        status = 200
        content = Contenuto()

    async def corri(metodo, *args):
        esito = inoltro.Esito("p", "m")
        originale, web.StreamResponse = web.StreamResponse, lambda **_: Flusso()
        try:
            await getattr(inoltro.Inoltro({}, {}), metodo)(None, Risposta(), {}, *args, esito)
        finally:
            web.StreamResponse = originale
        return esito.errore

    assert asyncio.run(corri("_sse", "openai", False)) == "chiamante_chiuso"
    assert asyncio.run(corri("_grezzo")) == "chiamante_chiuso"


def test_rpm_zero_rifiuta_con_429(tmp_path):
    async def prova(s, url, _gw):
        async with s.post(f"{url}/v1/chat/completions", json={"model": "a"}) as r:
            return r.status, r.headers.get("retry-after")

    assert con_gateway(tmp_path, mai_chiamato, prova, voce={"rpm": 0}) == (429, "60")


def test_modello_non_codificabile_o_enorme_resta_un_404_registrato_in_breve(tmp_path):
    async def prova(s, url, _gw):
        stati = []
        for corpo in (b'{"model": "\\ud800"}', json.dumps({"model": "x" * 1_000_000}).encode()):
            async with s.post(f"{url}/v1/chat/completions", data=corpo) as r:
                stati.append(r.status)
        return stati

    assert con_gateway(tmp_path, mai_chiamato, prova) == [404, 404]
    righe = (tmp_path / "stato" / "consumi.jsonl").read_bytes().splitlines()
    assert len(righe) == 2 and all(len(r) < 1000 for r in righe)


def test_chiave_con_byte_non_utf8_e_401(tmp_path):
    async def prova(_s, url, _gw):
        host, porta = url.removeprefix("http://").split(":")
        lettore, scrittore = await asyncio.open_connection(host, int(porta))
        scrittore.write(b"GET /v1/models HTTP/1.1\r\nHost: x\r\nx-api-key: \xff\xfe\r\nConnection: close\r\n\r\n")
        stato = await lettore.readline()
        scrittore.close()
        return stato

    assert b" 401 " in con_gateway(tmp_path, mai_chiamato, prova)


def test_riga_del_registro_interrotta_non_si_mangia_la_successiva(tmp_path):
    cfg = configurazione("http://127.0.0.1:1")
    cfg["modelli"]["p/m"]["prezzo"] = {"ingresso": 1.0, "cache": 0.0, "uscita": 0.0}
    percorso = tmp_path / "consumi.jsonl"
    percorso.write_text('{"ts":"2000-01-01T00:00:00.000Z","chiam')   # processo ucciso a metà riga
    esito = inoltro.Esito("p", "m", usage=(1_000_000, 0, 0))
    consumi.Consumi(cfg, str(percorso)).scrivi("t", "openai", "a", time.time(), 1, 200, None, esito)
    assert consumi.Consumi(cfg, str(percorso)).spesa("t")[1] == pytest.approx(1.0)


def test_pausa_dopo_ricarica_colpisce_la_chiave_usata(tmp_path):
    sorgente = tmp_path / "chiavi"
    sorgente.write_text("prima\nseconda\n")
    pool = chiavi.Pool("p", [f"file:{sorgente}"])
    pool.scegli()
    _, usata = pool.scegli()                    # "seconda", in volo
    sorgente.write_text("seconda\n")            # SIGHUP mentre la richiesta è in volo
    pool.ricarica()
    pool.pausa(usata, 401)
    assert pool.scegli() is None
    pool.pausa("prima", 401)                    # chiave tolta dalla ricarica: nessun errore


def test_retry_after_smisurato_non_rompe_lo_stato(tmp_path):
    sorgente = tmp_path / "chiavi"
    sorgente.write_text("una\n")
    pool = chiavi.Pool("p", [f"file:{sorgente}"])
    pool.pausa("una", 429, "9" * 18)
    assert pool.stato()["in_pausa"] == 1


def test_chiave_scritta_al_posto_della_sorgente_non_finisce_nel_log(caplog):
    segreto = "sk-" + "s" * 40
    chiavi.Pool("p", [segreto, f"{segreto}:coda"])
    assert caplog.records and segreto not in caplog.text


def test_provider_senza_chiavi_che_rifiuta_l_autenticazione_non_ripiega_fuori(tmp_path):
    """Un 401 da System One con `SYSTEM_ONE_API_KEY` attiva è un errore di configurazione: non deve portare ogni
    richiesta al provider esterno successivo, né passare per «chiavi esaurite»."""
    usciti = []

    async def locale(_request):
        return web.json_response({"error": "unauthorized"}, status=401)

    async def esterno(request):
        usciti.append(await request.read())
        return web.json_response({"answers": {}, "usage": {}})

    async def corri():
        finto = web.Application()
        finto.router.add_post("/locale/v1/systemone", locale)
        finto.router.add_post("/esterno/v1/systemone", esterno)
        async with TestServer(finto) as ts:
            base = str(ts.make_url("")).rstrip("/")
            chiave = tmp_path / "chiave-esterna"
            chiave.write_text("chiave-finta\n")
            tempi = {"connessione_s": 2, "primo_byte_s": 5, "totale_s": 10}
            cfg = {"pausa_chiave_s": 60.0, "predefinito_systemone": None,
                   "provider": {"l": {"permesso": "locale", "formati": {"systemone": base + "/locale"}, "chiavi": [],
                                      "timeout": tempi},
                                "e": {"permesso": "jev", "formati": {"systemone": base + "/esterno"},
                                      "chiavi": [f"file:{chiave}"], "timeout": tempi}},
                   "modelli": {"l/m": {"prezzo": {"ingresso": 0.0, "cache": 0.0, "uscita": 0.0}, "picco": None},
                               "e/m": {"prezzo": {"ingresso": 0.0, "cache": 0.0, "uscita": 0.0}, "picco": None}},
                   "alias": {"d": [("l", "m"), ("e", "m")]}}
            gw = gateway.Gateway(cfg, chiamante(tmp_path, permessi=["locale", "jev"]),
                                 str(tmp_path / "stato" / "chiavi.json"))
            app = gw.app()
            app.on_startup.remove(gw.aggancia_sighup)
            async with TestServer(app) as s, aiohttp.ClientSession() as sessione:
                async with sessione.post(f"{s.make_url('/v1/systemone')}", json={"model": "d", "state": "s"},
                                         headers={"authorization": f"Bearer {CHIAVE_CHIAMANTE}"}) as r:
                    return r.status, await r.json()

    stato, corpo = asyncio.run(corri())
    assert usciti == []
    assert stato == 502 and corpo["type"] == "gateway_upstream", (stato, corpo)
    assert registro(tmp_path)[-1]["provider"] == "l"


def livello_visto(tmp_path, permessi, inviato, permesso_provider="locale"):
    """`X-Service-Tier` come arriva al provider di formato systemone (None se non arriva)."""
    visti = []

    async def provider(request):
        visti.append(request.headers.get("x-service-tier"))
        return web.json_response({"answers": {}, "usage": {"input_tokens": 1}})

    async def corri():
        finto = web.Application()
        finto.router.add_post("/v1/systemone", provider)
        async with TestServer(finto) as ts:
            cfg = configurazione(str(ts.make_url("")).rstrip("/"))
            cfg["provider"]["p"] |= {"permesso": permesso_provider,
                                     "formati": {"systemone": cfg["provider"]["p"]["formati"]["openai"]}}
            gw = gateway.Gateway(cfg, chiamante(tmp_path, permessi=permessi), str(tmp_path / "stato" / "chiavi.json"))
            app = gw.app()
            app.on_startup.remove(gw.aggancia_sighup)
            intestazioni = {"authorization": f"Bearer {CHIAVE_CHIAMANTE}"}
            if inviato is not None:
                intestazioni["X-Service-Tier"] = inviato
            async with TestServer(app) as s, aiohttp.ClientSession() as sessione:
                async with sessione.post(f"{s.make_url('/v1/systemone')}", json={"model": "a", "state": "s"},
                                         headers=intestazioni) as r:
                    assert r.status == 200

    asyncio.run(corri())
    return visti[0]


TUTTI = ["locale", "gemini", "jev"]


@pytest.mark.parametrize("inviato", ["urgent", " URGENT", "normal", "boh", None])
def test_il_livello_di_servizio_arriva_a_system_one(tmp_path, inviato):
    """I valori non validi passano: è System One a rispondere 400, come senza gateway."""
    visto = livello_visto(tmp_path, TUTTI, inviato)
    assert visto == (inviato.strip() if inviato else None)


@pytest.mark.parametrize("permessi", [["locale"], ["locale", "gemini"], ["locale", "jev"]])
def test_urgente_senza_permesso_per_uscire_resta_normale(tmp_path, permessi):
    """L'urgente di System One esce verso Gemini e Jev: il gateway non lo apre a chi non può usarli."""
    assert livello_visto(tmp_path, permessi, "Urgent") is None


def test_il_livello_di_servizio_non_va_ai_provider_esterni(tmp_path):
    assert livello_visto(tmp_path, TUTTI, "urgent", permesso_provider="jev") is None


def test_richieste_concorrenti_non_passano_tutte_oltre_il_budget(tmp_path):
    arrivate, via = [], asyncio.Event()

    async def provider(_request):
        arrivate.append(1)
        await via.wait()
        return web.json_response({"usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    async def prova(s, url, gw):
        gw.cfg["modelli"]["p/m"]["prezzo"] = {"ingresso": 0.0, "cache": 0.0, "uscita": 1.0}   # 100 token = 1e-4 USD

        async def chiedi():
            async with s.post(f"{url}/v1/chat/completions", json={"model": "a", "max_tokens": 100}) as r:
                await r.read()
                return r.status, r.headers.get("retry-after")

        prima = asyncio.create_task(chiedi())
        while not arrivate:
            await asyncio.sleep(0.01)
        seconda = await chiedi()
        via.set()
        # A prima finita conta il costo vero (1e-6), non la stima: il budget torna libero.
        return (await prima)[0], seconda, (await chiedi())[0], gw.consumi.prenotate["t"]

    esiti = con_gateway(tmp_path, provider, prova, voce={"budget_giorno_usd": 5e-5})
    assert esiti == (200, (429, str(consumi.RIPROVA_IN_VOLO_S)), 200, [])


def test_uscita_presunta_dal_tetto_del_chiamante():
    assert formati.max_uscita("openai", {"max_completion_tokens": 7, "max_tokens": 9}) == 7
    assert formati.max_uscita("gemini", {"generationConfig": {"maxOutputTokens": 9}}) == 9
    assert formati.max_uscita("anthropic", {"max_tokens": 10**400}) == formati.USCITA_MAX
    assert formati.max_uscita("openai", {"max_tokens": "tanti"}) == formati.USCITA_PRESUNTA
    assert formati.max_uscita("systemone", {"max_tokens": 9}) == 0
