# Sonda del gateway LLM (pronoia P6, p6-03)

Scritta **prima** del gateway; contratto in `~/repos/pronoia/docs/p6/PROGETTO.md`. Solo libreria standard.

| File | Cosa |
|---|---|
| `finti.py` | un processo, tutti i provider finti (`--porta N|0`, `--file-porta F`, stampa `PORTA n`) |
| `sonda.py` | `elenca-passi`, `esegui`, `config-prova`, `porta-libera`, `attendi` |
| `passi.py`, `sonda_lib.py` | i 15 passi `sn-01…sn-15`; client HTTP, contesto, forme d'errore |
| `e2e.sh` | finti + gateway di prova + sonda, tutto in un `mktemp -d`, fermato per PID (`E2E_TENERE=1` non cancella) |
| `prova-finti.sh` | prova i finti da soli (`ok f-NN`) |

## Finti
- **Provider** = prefisso `/p/<provider>/...` (nessun prefisso = provider `-`). Dopo il prefisso la rotta decide il formato:
  `…/chat/completions` openai, `…/v1/messages` anthropic, `…/v1beta/models/<m>:generateContent|streamGenerateContent`
  gemini, `…/v1/systemone` systemone. Stile `usage` openai: DeepSeek (`prompt_cache_hit_tokens`, nell'ultimo pezzo con
  contenuto) se il provider è `deepseek` o il modello comincia per `deepseek`; altrimenti OpenAI (`cached_tokens`, pezzo
  finale `choices: []`). L'`usage` c'è in SSE solo se la richiesta ricevuta ha `stream_options.include_usage`.
- Ogni risposta ha `_finto_ricevuto` (corpo ricevuto; in SSE nel primo evento) e, in JSON, `_finto_extra`; intestazioni
  `x-ratelimit-remaining-requests: 7`, `set-cookie`, `x-request-id`. Gli usage sono costanti in `finti.py` (`ATTESO` dà
  token_in/cache/out per formato). I corpi d'errore contengono `TESTO-DEL-PROVIDER-FINTO` (non deve finire in registro/log).
- `POST /_finto/regola` `{chiave|provider, esito: 400..599|"muto", volte (assente = sempre), retry_after, dorme_s (10)}`;
  `GET /_finto/richieste[?provider=]` → `{"richieste":[{n, percorso, query, provider, formato, chiave, intestazioni, corpo, esito}]}`
  (`chiave` = quella ricevuta dal finto, da Bearer, x-api-key, x-goog-api-key o `?key=`); `POST /_finto/reset` azzera e
  libera i «muti». Eventi SSE a 150 ms l'uno (`--pausa-sse-ms`) per vedere il flusso pezzo per pezzo.

## Interfaccia che il gateway e `llm-ctl` devono offrire (scelte di p6-03)
- `python3 gateway.py --config FILE --host 127.0.0.1 --porta N` con `LLM_GATEWAY_HOME=<d>` (stato in `<d>/stato/`: `consumi.jsonl`,
  `chiavi.json`, `gateway.pid` = PID, anche solo la prima parola della riga). Uscita su stdout/stderr (la sonda la scansiona).
- `llm-ctl chiamante aggiungi <nome> [--permessi a,b] [--budget-giorno USD] [--rpm N]`: la chiave (`llmg-…`) in stdout, in
  qualunque riga (la sonda cerca `llmg-[A-Za-z0-9_-]+`); `chiamante revoca <nome>`; `chiamante elenca --json`.
- `llm-ctl chiavi stato` stampa JSON `{provider: {"chiavi": N, "in_pausa": M, ...}}`; `llm-ctl consumi [--chiamante X] --json`
  stampa JSON dove il totale di un chiamante (o provider) sta in un oggetto sotto la chiave del suo nome oppure con campo
  `chiamante`/`provider`/`nome`, con `richieste, token_in, token_cache, token_out, costo_usd` (`sonda_lib.trova`);
  `llm-ctl misura` stampa `{"rss_mb": …}`. `LLM_GATEWAY_URL` e `LLM_GATEWAY_HOME` puntano `llm-ctl` al gateway di prova.
- Chiavi dei chiamanti: la sonda le crea da sé con `llm-ctl` (nome `prova-<tag>-<preset>`, preset `solo-locale`, `ds`,
  `senza-jev`, `tutto` o con parametri) e le revoca alla fine; `e2e.sh` non passa chiavi.
- Configurazione di prova (`sonda.py config-prova`, unica fonte: `sonda_lib.PROVIDER/ALIAS/PREZZI`): provider locale,
  systemone, deepseek (2 chiavi in file), gemini (file + 2 `env:` uguali → 2 chiavi), jev (`env:`); alias `locale`,
  `locale-ripiego`, `flash` (deepseek→gemini), `gemini-flash`, `decider` (systemone→jev), `jev-latest`; `primo_byte_s: 1`,
  `predefinito_systemone: decider`; chiavi `finta-chiave-1…5`; prezzi non nulli per deepseek, gemini e jev.

## Scelte dove PROGETTO.md non dice
- La rotazione di chiave non è un ripiego: `x-llm-ripiego` resta 0. Dopo il passo `rotazione` deepseek e gemini hanno una
  chiave in pausa per 3600 s (401/402): i passi dopo girano con una chiave sola, come in produzione.
- Il registro si scrive dopo la risposta: la sonda aspetta fino a 3 s le righe attese e 0,5 s prima del 2° colpo del budget.
- Passo `carico`: rss da `/proc/<pid>/status` (`VmRSS`, picco `VmHWM`), altrimenti `llm-ctl misura`; tetti da
  `~/repos/pronoia/docs/p6/tetti.conf` (`--tetti`); latenza = p50 via gateway − p50 diretta al finto, stesse 200 richieste, 20 insieme.
- `--dal-vivo` di `e2e.sh` esce 2 («da fare in p6-08»); senza `gateway.py` o `bin/llm-ctl` `e2e.sh` esce 3 dicendo cosa manca.
- Non provata contro un gateway vero (non esiste ancora): i controlli dei passi sono letti da PROGETTO.md, non rodati.
