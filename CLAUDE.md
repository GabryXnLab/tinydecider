# CLAUDE.md — ai-stack

## Cos'è
Esecutore di modelli AI containerizzato, headless su CPU aarch64 (la macchina di produzione), che serve più
dispositivi e automazioni insieme. Tiene un catalogo di modelli GGUF (Hugging Face), carica in RAM
solo quello richiesto e lo scarica dopo un TTL di inattività. Espone:
- API OpenAI/Anthropic-compatibili (`llama-swap`, porta 11435) per chat, embeddings, rerank;
- l'endpoint decisionale tipizzato stile Jev/TypeSafe (`noul`/`choice`/`score` con probabilità
  calibrate, `system-one`, porta 11436). Per `decider-2b` (default, v10 Q8_0) le decisioni passano da
  un motore nativo (`decision-engine`, libllama via ctypes, solo rete interna); gli altri modelli e il
  fallback passano dal router;
- il gateway LLM unico (`services/llm-gateway/`, `systemd --user`, porta 11437, solo loopback): formati OpenAI,
  Anthropic, Gemini e System One verso locale/DeepSeek/Gemini/Jev, chiavi, ripiego, budget e consumi per chiamante.
- tre livelli di servizio (batch su coda locale e finestra Colab, normale, urgente su Gemini/Jev): `docs/LIVELLI.md`.

Nato come alternativa open-weight a Jev di TypeSafe AI. Panoramica, misure e quickstart: `README.md`;
dettagli in `docs/` (tabella sotto). I comandi sono nel `Makefile` (`make help`).

## Dove leggere
| Se tocchi… | Leggi |
| :--- | :--- |
| layout nativi (`schema_first`/`state_first`), costo per token, residenza, memoria, thinking, cap 26 opzioni | `docs/ARCHITECTURE.md` |
| catalogo modelli, campi di `config/models.yaml`, quantizzazioni, calibrazione | `docs/MODELS.md` |
| formato di `POST /v1/systemone`, errori, autenticazione | `docs/API.md` |
| scegliere il livello (batch, normale, urgente), dati ammessi per livello | `docs/LIVELLI.md` |
| gateway LLM, chiamanti, consumi, provider | `docs/GATEWAY.md` |
| avvio, tuning (`parallel`, `ctx`, `ttl`), rete, aggiornare llama.cpp, problemi | `docs/OPERATIONS.md` |

## Vincoli
- **I file tracciati sono pubblici** (il repo sarà pubblicato con uno specchio: `.github/public-sync/`). Niente nomi di
  macchine, IP, domini, email, percorsi `/home/…` fuori da `handoff/` e `richieste/` (interni, esclusi dallo specchio):
  i valori della macchina stanno in file locali ignorati (`.env`, `config/gateway.yaml`; modello:
  `config/gateway.example.yaml`). La guardia è `scripts/agent/pubblico.sh`, già in `scripts/agent/verify.sh`.
- **Senza `X-Service-Tier` niente esce dalla macchina**: il normale è sempre locale; urgente e batch su Colab sono scelte
  esplicite del chiamante, e una guardia ferma i segreti al confine (`docs/LIVELLI.md`).
- **`config/models.yaml` è la fonte di verità**; `config/rendered/` è generata (`make render`, che
  llama-swap ricarica a caldo con `-watch-config`) e va rigenerata, non editata: la modifica si perde.
  Un modello nuovo: voce nel catalogo, `make pull`, `make render`.
- **Il formato wire di `POST /v1/systemone` è congelato**: altri progetti ci si integrano. Si aggiunge
  solo in modo retrocompatibile (come `usage.cached_tokens`, `usage.latency_ms`, `usage.backend`).
- **Perché il backend nativo** (`backend: native`): il percorso llama-swap faceva una richiesta per
  domanda, ognuna riprefillando lo stato, e llama-server non riusa i prefissi con Qwen3.5 (ibrido
  attention + Gated DeltaNet). Il motore legge tutte le domande in un passaggio (richiesta da 2-3
  domande ~0,7 s contro ~26 s di p50 sotto concorrenza). Serve una richiesta alla volta (coda FIFO); se
  non risponde, il gateway ripiega su llama-swap e `usage.backend` dice chi ha risposto.
- **Quantizzazione**: su questa CPU (4 core N1, ~80 token/s di prefill) `IQ4_NL` è più lento e meno
  accurato di `Q8_0` (kernel dotprod su pesi riorganizzati): non usarlo per il decider.
- **`GGML_NATIVE=ON` (`-mcpu=native`)**: l'immagine del motore va costruita sulla macchina che la
  esegue. Aggiornando llama.cpp, `LLAMA_CPP_COMMIT` nel Dockerfile resta allineato all'immagine
  llama-swap, e poi si rilancia `make eval`.
- **Il decider è sempre in RAM (~2,9 GB)** nel motore nativo; in llama-swap è solo fallback on-demand
  (`resident: false`) per non duplicare 2,7 GB. Una chat su un altro modello non lo tocca.
- **`enable_thinking: false` via `decision_kwargs`** per i Qwen3.5 (reasoning): senza, il primo token è
  "Thinking" e non la lettera. Vale solo per le chiamate decisionali, non per la chat.
- **Porte 11435/11436** (evitano la 11434 di Ollama). Rete: default `127.0.0.1`; per altri dispositivi
  `ROUTER_BIND`/`SYSTEMONE_BIND` (`0.0.0.0` o IP Tailscale) nel `.env`, e se esposto va attivata
  `SYSTEM_ONE_API_KEY`.

## Convenzioni
Italiano per commenti, documentazione e commit. Commenti di codice solo per il perché non ovvio.
