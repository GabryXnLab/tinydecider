# Architettura

## Panoramica

Lo stack è composto da tre container:

| Livello | Componente | Ruolo |
|---|---|---|
| Router/esecutore | `ai-llama-swap` (`:11435`) | OpenAI/Anthropic-compatibile, model-swap on-demand, TTL, web UI |
| Gateway decisionale | `ai-system-one` (`:11436`) | endpoint tipizzato `noul`/`choice`/`score`, sceglie il backend |
| Motore decisionale nativo | `ai-decision-engine` (solo rete interna) | decider-2b sempre residente, tutte le domande in un passaggio |
| Motore di inferenza | `llama-server` (uno per modello, avviato dal router) | CPU inference, logits/logprobs |
| Dati | `./models` (volume) | GGUF scaricati da Hugging Face |
| Config | `config/models.yaml` → `config/rendered/` | catalogo → config generata del router |

La scelta di non scrivere da zero un server di inferenza è deliberata: `llama-swap` è un router Go
senza dipendenze, maturo, che gestisce già swap, TTL, alias, hot-reload e web UI. Tutto ciò che
abbiamo aggiunto è il catalogo come fonte di verità, gli script e il gateway decisionale.

## Perché llama-swap (e non Ollama/LocalAI/vLLM/TGI)

| Candidato | Perché scartato / scelto |
|---|---|
| **llama-swap** ✅ | Multiplexer puro, minimale, trasparente; supporta `cmd` arbitrari, `ttl`, `matrix`, hot-reload; espone i logprob attraverso `llama.cpp`. Zero overhead aggiuntivo. |
| Ollama | Comodo ma black-box; i logprob non sono documentati e servono per leggere le decisioni. |
| LocalAI | Molto più pesante e con più astrazione; meno controllo su `llama-server`. |
| vLLM | Orientato a GPU, build pesante su ARM CPU; spreco per questo caso d'uso. |
| TGI | Orientato a GPU/serving distribuito; non adatto a CPU headless. |

## Flusso di una richiesta decisionale (`POST /v1/systemone`)

1. Il client invia `state` + `questions` (+ `model` opzionale, default `decider-2b`).
2. Il gateway valida le domande e risolve il modello dal catalogo (`/etc/ai-stack/models.json`).
3. **`backend: native`** (decider-2b): una sola chiamata `POST /score` al motore con tutte le domande,
   il layout e la temperatura del catalogo. Il motore restituisce una distribuzione per domanda; il
   gateway la formatta. Se il motore è irraggiungibile o risponde 5xx → passo 4 (fallback).
4. **`backend: llama-swap`**: per ogni domanda un prompt con opzioni `A, B, C…` (template `jev`) o
   `(A) … Answer: (` (template `decider`), inviato **in parallelo** al router:
   - `prompt_mode: chat` → `/v1/chat/completions` con `max_tokens=1` e `top_logprobs`;
   - `prompt_mode: raw` → `/completion` con `n_probs`.
   Ogni domanda riprefilla l'intero stato: con Qwen3.5 llama-server non riusa prefissi comuni (strati
   ricorrenti Gated DeltaNet), quindi N domande costano N volte lo stato.
5. Le probabilità dei token-opzione sono elevate a `1/T` (temperature scaling del modello) e
   normalizzate sulle sole opzioni ammesse:
   - `noul` → P(sì); `choice` → argmax + `confidence` + `probabilities`;
   - `score` → valore atteso + `confidence` + `legend` + `probabilities`.

Nessun token viene generato: si leggono solo i logits alle posizioni di risposta. L'output è sempre
conforme allo schema.

## Motore decisionale nativo (`services/decision-engine`)

- **Build**: immagine multi-stage; llama.cpp allo stesso commit dell'immagine llama-swap (c550d2f60)
  compilato come libreria condivisa con `GGML_NATIVE=ON` (Neoverse-N1: dotprod, niente i8mm/bf16),
  più `dz_shim.c` (derivato da `cosetoenor/decider-2b-GGUF`): caricamento, tokenizzazione col
  vocabolario del GGUF, decode multi-sequenza con logit letti solo agli slot di risposta e ristretti
  ai token-etichetta, fork (`llama_memory_seq_cp`) e snapshot/ripristino dello stato di sequenza.
- **Prompt**: port di `decider/prompt.py` e `decider/systemone.py` (Mapika/decider-2b @4a0e867, v10).
  Verificato che tokenizzazione e id del prompt coincidono con il builder e il tokenizer HF originali
  in tutti i layout (livelli isolati, opzioni >10 con etichette a token singolo).
- **Layout** (`native.layout` nel catalogo):

  | layout | prompt | token decodificati per richiesta | T |
  |---|---|---|---|
  | `schema_first` (default) | domande → `Context:` stato → `Answer k: (` | solo stato + slot (prefisso domande in cache) | 1,18 |
  | `state_first` | `Context:` stato → una sequenza forkata per domanda | stato + tutte le domande | 1,30 |
  | `state_packed` | stato → tutte le domande in una riga | stato + tutte le domande | 1,30 |

  In `schema_first` il prefisso delle domande è decodificato alla prima richiesta con quell'insieme
  di domande; lo stato di sequenza (KV dei 6 strati attention + stati ricorrenti dei 18 strati
  DeltaNet, ~20 MB) è salvato in una LRU (`DECIDER_MAX_SCHEMAS`, default 16) e ripristinato a ogni
  richiesta. È il layout "questions-first" del decider: l'autore riporta −1,5…−5 punti su benchmark
  pubblici; sul nostro set (`eval/`) l'accuratezza è uguale (81/88) e la NLL poco peggiore (0,224 vs
  0,207). Se serve la calibrazione migliore o le domande cambiano a ogni richiesta, usare `state_first`.
- **Costo**: ~80 token/s su questa CPU in ogni layout; la latenza è proporzionale ai token decodificati.
- **Concorrenza**: un contesto llama, una richiesta alla volta (lock + coda FIFO). Il prefill satura
  già i 4 core, quindi accorpare richieste diverse non aumenta il throughput in modo apprezzabile.
- **Memoria**: ~2,9 GB (pesi Q8_0 riorganizzati per dotprod senza mmap, KV 8192 celle condivise,
  16 sequenze ricorrenti, buffer di calcolo ~500 MB, cache degli schemi).

## Flusso di una richiesta chat/completions

Il client parla direttamente con `:11435`. Il router estrae `model`, avvia l'istanza corretta se
non è in RAM, attende `/health`, inoltra la richiesta (streaming incluso) e tiene il modello caldo
finché non scade il `ttl`.

## Ciclo di vita di un modello

```
richiesta model=X
      │
      ├─ X già in RAM?  ── sì ──► inoltra
      │
      └─ no ─► avvia `llama-server ... --port ${PORT}` ─► attende /health (fino a healthCheckTimeout)
                       │
                       ├─ (swap) ferma il modello precedente se non in `matrix`
                       └─ serve; timer ttl parte dopo l'ultima richiesta
                                   │
                                   └─ ttl scaduto ─► SIGTERM all'istanza (unloadTimeout) ─► RAM liberata
```

## Concorrenza e ottimizzazione

- **Un'istanza per modello**: tutte le richieste per lo stesso `model` vanno allo stesso processo.
- **Continuous batching** (percorso llama-swap): `llama-server --parallel N` accorpa fino a N sequenze
  in un forward pass.
- **Per-slot context**: `ctx-size / parallel` è il contesto per singola richiesta; alzare `parallel`
  riduce il contesto per slot (per questo `qwen3.5-4b` usa 16k con `parallel: 4`).
- **Prompt cache**: `cache_prompt: true` sulle chiamate decisionali riusa solo prompt identici
  (Qwen3.5 è ibrido ricorrente: niente riuso di prefissi parziali in llama-server).
- **Overhead**: il router Go e il gateway FastAPI aggiungono pochi ms; il collo di bottiglia è la CPU.
- **Multi-modello contemporaneo**: i modelli con `resident: true` vanno in un gruppo llama-swap
  persistente (precaricato, ttl 0) che gli swap degli altri modelli non toccano; gli altri si
  scambiano tra loro nel gruppo `on-demand`. Il motore nativo è comunque fuori da llama-swap.

## Coda batch e finestra Colab

`POST /v1/systemone/batch` accoda richieste (`data/system-one/`); un task di `system-one` le svuota in locale quando il
motore è libero (mai davanti alle sincrone) e, vicino alla scadenza, le ripiega in locale (`fallback: local`) o le
annulla. Gli elementi non `local_only` possono invece essere svuotati da una **finestra Colab** giornaliera
(`services/colab-elephant/finestra.py`, unità `systemd --user` `so-batch-finestra`): apre una VM T4, esegue un
canarino di 12 casi, svuota la coda con Elephant-1 9B (`usage.backend: colab`), consegna gli esiti e spegne la VM, in
quattro strati indipendenti. Il livello urgente è un'altra strada: la catena Gemini → Jev → locale dentro lo stesso
`POST /v1/systemone`, solo con `X-Service-Tier: urgent`. Politica in `config/livelli.yaml`; scelta del livello e dati
ammessi: `docs/LIVELLI.md`; formato: `docs/API.md`; finestra e misure: `services/colab-elephant/README.md`.

## File e mapping container

| Host | Container llama-swap | Container system-one |
|---|---|---|
| `./models` | `/models` | — |
| `./config/rendered/llama-swap.yaml` | `/etc/llama-swap/llama-swap.yaml` | — |
| `./config/rendered/models.json` | — | `/etc/ai-stack/models.json` |
| `./services/system-one/` | — | build context |

`ai-decision-engine` monta `./models` in sola lettura (`/models`) e ha come build context
`./services/decision-engine/`.

## Scelte progettuali rilevanti

- **Config generata**: `config/models.yaml` è la fonte di verità; la config del router è un artefatto.
  Questo permette `-watch-config` (hot-reload) e rende banale aggiungere modelli.
- **`enable_thinking: false`** solo per le chiamate decisionali: i modelli Qwen3.5 sono reasoning e
  senza disattivarlo il primo token è `Thinking` invece della lettera. L'uso chat normale non è toccato.
- **Template per modello**: `jev` (generico, compatibile con instruct e Jev-Style) e `decider`
  (layout nativo dello specialista). Il catalogo dichiara quale usare.
- **Cap 26 opzioni**: le opzioni sono etichettate con lettere A-Z. Per set più grandi servirebbe
  un token per opzione (come fa decider fino a 255) — vedi roadmap.
