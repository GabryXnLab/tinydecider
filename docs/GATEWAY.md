# Gateway LLM (`services/llm-gateway/`)

Un solo ingresso su `127.0.0.1:11437` per tutti i client LLM della macchina. È **passante**: inoltra ogni richiesta nel
suo formato a un provider che lo parla, mette lui la chiave, ripiega sul provider dopo, conta i consumi e rifiuta chi ha
finito il budget. Progetto e motivi: `pronoia/docs/p6/PROGETTO.md` (D11 in `pronoia/docs/DECISIONI.md`).

## Uso

| Formato | Rotta | Chiave del chiamante |
| :--- | :--- | :--- |
| OpenAI | `POST /v1/chat/completions` | `Authorization: Bearer <chiave>` |
| Anthropic | `POST /v1/messages` | `x-api-key: <chiave>` (più `anthropic-version`) |
| Gemini nativo | `POST /v1beta/models/<alias>:generateContent` (e `streamGenerateContent?alt=sse`) | `x-goog-api-key: <chiave>` |
| System One / Jev | `POST /v1/systemone` | `Authorization: Bearer <chiave>` |

`model` (o l'alias nella rotta Gemini) è un **alias** di `config/gateway.yaml`: `locale`, `flash`, `pro`, `gemini-flash`,
`decider`, `jev-latest`, `jev-preview`. Più `deepseek-flash` e `deepseek-v4-pro`: i nomi nativi di DeepSeek, catena solo-DeepSeek, per i client che hanno il modello nel codice (Athena, Ludus). Ogni alias è una catena: il gateway prova gli elementi in ordine (solo quelli che
parlano il formato della richiesta; nessuna conversione fra formati). La risposta porta `x-llm-provider`, `x-llm-model`,
`x-llm-ripiego` (0/1). `GET /health` e `GET /v1/models` (alias visibili al chiamante).

## Comandi (`bin/llm-ctl`)

- `su` / `giu`: installa e avvia / ferma `llm-gateway.service` (`systemd --user`, `deploy/llm-gateway.service`; la copia in `~/.config/systemd/user/` solo se diversa). `stato`, `url`, `misura` (RSS e uptime), `ricarica` (SIGHUP).
- **Aggiungere un chiamante**: `llm-ctl chiamante aggiungi <nome> --permessi locale,deepseek [--budget-giorno USD] [--budget-mese USD] [--rpm N]`. La chiave `llmg-…` si stampa **una volta sola**; il file `~/.config/llm-gateway/chiamanti.json` (0600, fuori dal repo) ne tiene lo SHA-256. Permessi: `locale`, `deepseek`, `gemini`, `jev` (predefinito `locale`). `chiamante elenca [--json] [--tutti]` (di norma solo gli attivi), `chiamante revoca <nome>`.
- **Consumi**: `llm-ctl consumi [--chiamante X] [--dal AAAA-MM-GG] [--json]` (registro `~/.local/state/llm-gateway/consumi.jsonl`: token, costo stimato, ripiego, errore; mai testi né chiavi). I prezzi sono una stima di `config/gateway.yaml` (il saldo vero: `ds saldo`, console Gemini).
- **Chiavi dei provider**: `llm-ctl chiavi stato` (quante, quante in pausa). Ruotano da sole; una 429 mette la chiave in pausa.

## Aggiungere un provider, un modello, una chiave

Tutto in `config/gateway.yaml` (percorsi, mai valori): un provider con `permesso`, `formati` (URL base per formato) e
`chiavi` (`file:<percorso>` o `env:<file>:<VARIABILE>`); i suoi modelli in `modelli` con `prezzo` (USD per milione di
token, `fonte` se non nullo); poi un alias. Un campo mancante o un riferimento rotto ferma l'avvio con il nome del campo.
Dopo la modifica: `llm-ctl giu && llm-ctl su`. Una chiave nuova di un provider esistente è una riga in `chiavi`.
Le chiavi le legge solo il processo del gateway.

## Prove

`sonda/e2e.sh` (provider finti, 15 passi, esce 0 senza righe `KO`); `sonda/e2e.sh --dal-vivo` (servizio vivo, chiamate vere
con chiamanti `prova-*` e la domanda «Rispondi solo: ok», ripiego e budget provocati, scrive `pronoia/docs/p6/misure/vivo.json`).
Tetti in `pronoia/docs/p6/tetti.conf`.

## Cosa non fa

Non converte fra formati, non mette in cache le risposte, non ha interfaccia web né vhost pubblico (solo `127.0.0.1`),
non cambia i client (guida: `pronoia/docs/p6/MIGRAZIONE-CLIENT.md`). Provider che non risponde per chiave o quota: errore
nel formato del client, mai il testo del provider. Noto (2026-11-14): `gemini-2.5-flash` risponde 404 «non più disponibile
per nuovi utenti» e una delle due chiavi Gemini è invalida (400): l'alias `gemini-flash` non è oggi servibile.
Aggiornato (2026-11-16, pronoia P9): gli alias `flash` e `gemini-flash` puntano a `gemini-3.5-flash-lite` (0.30/0.03/2.50 USD per milione di token, fonte https://aistudio.google.com/docs/pricing); `gemini-2.5-flash` è in ritiro il 2026-12-01. Nessuna chiamata vera: non provato.
