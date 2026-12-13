# Modelli

## Il catalogo (`config/models.yaml`)

È la **fonte di verità** dello stack. Da qui `make render` genera la config del router e
`make pull` scarica i pesi.

```yaml
defaults:            # applicati a ogni modello se non ridefiniti
  threads: 4
  ctx: 8192
  parallel: 2
  ttl: 1800
  n_predict: -1
  decision_temperature: 1.0

runtime:
  llama_server: /app/llama-server
  models_dir: /models
  health_check_timeout: 600
  unload_timeout: 15

models:
  - id: qwen3.5-4b                 # ID usato nelle API
    name: "Qwen3.5 4B (Q4_K_M)"    # display name
    description: "..."             # compare in /v1/models
    kind: chat                     # chat | decision (solo metadato)
    hf_repo: bartowski/Qwen_Qwen3.5-4B-GGUF
    hf_file: Qwen_Qwen3.5-4B-Q4_K_M.gguf
    ctx: 16384
    parallel: 4
    ttl: 1800
    aliases: [qwen, default]       # nomi alternativi accettati dalle API
    prompt_mode: chat              # chat -> /v1/chat/completions · raw -> /completion
    prompt_template: jev           # jev | decider
    decision_kwargs: {enable_thinking: false}

  - id: decider-2b                 # estratto: modello decisionale di default
    ...
    resident: false                # true = gruppo llama-swap persistente, precaricato, ttl 0
    mmap: false                    # --load-mode none: una sola copia dei pesi riorganizzati
    prompt_mode: raw
    prompt_template: decider
    decision_temperature: 1.30     # temperature scaling sul percorso llama-swap
    backend: native                # decisioni dal motore nativo, fallback su llama-swap
    native:
      layout: schema_first         # schema_first | state_first | state_packed
      temperature: 1.18            # 1,18 schema_first, 1,30 state_*
```

### Campi

| Campo | Significato |
|---|---|
| `id` | identificatore usato nel campo `model` delle API |
| `kind` | `chat` o `decision`; determina se il router aggiunge `--jinja` |
| `hf_repo` / `hf_file` | repo e file GGUF su Hugging Face |
| `ctx` | `--ctx-size` di llama-server |
| `parallel` | slot di continuous batching; `ctx/parallel` = contesto per richiesta |
| `ttl` | secondi di inattività prima dell'unload (`0` = mai) |
| `n_predict` | `--n-predict` (`-1` = il client decide) |
| `threads` | thread CPU per l'inferenza |
| `aliases` | nomi alternativi (univoci globalmente) |
| `prompt_mode` | `chat` (chat template) o `raw` (`/completion`, layout nativo) |
| `prompt_template` | `jev` (generico) o `decider` (nativo specialista) |
| `decision_kwargs` | kwargs passati al chat template solo per le decisioni (es. `enable_thinking`) |
| `decision_temperature` | temperatura di calibrazione sul percorso llama-swap: le probabilità delle opzioni diventano p^(1/T) prima della normalizzazione (`1.0` = nessuna) |
| `resident` | `true`: il modello resta in RAM in un gruppo llama-swap persistente (precaricato, ttl 0), non scaricato dalle chat su altri modelli |
| `mmap` | `false`: `--load-mode none` (utile con Q8_0 su ARM, riorganizzato per dotprod) |
| `backend` | `llama-swap` (default) o `native` (motore `decision-engine`; oggi supporta solo l'architettura/prompt del decider) |
| `native.layout` / `native.temperature` | layout del motore nativo e relativa temperatura di calibrazione (vedi ARCHITECTURE) |

## Aggiungere un modello

1. Trova un GGUF su Hugging Face (es. `bartowski/Qwen_Qwen3.5-4B-GGUF`).
2. Aggiungi una voce sotto `models:` in `config/models.yaml`.
3. Scarica e applica:

```bash
make pull MODEL=mio-modello
make render          # hot-reload nel router (watch-config)
make list            # verifica presenza
```

4. Prova:

```bash
curl -s localhost:11435/v1/chat/completions -H 'Content-Type: application/json' \
  -d '{"model":"mio-modello","messages":[{"role":"user","content":"ciao"}]}'
```

Per rimuovere un modello: cancella la voce, `make render`, `rm -rf models/<id>`.

## Scegliere il modello giusto

**Quantizzazione** (a parità di modello, su CPU):
- `Q8_0` → qualità quasi-FP16, ~2× più veloce di F16 su ARM, ma ~2× la dimensione di Q4.
- `Q4_K_M` → buon compromesso qualità/dimensione (default consigliato su CPU).
- `IQ4_NL` → più piccolo, più deriva dalle probabilità originali.

**Latenza e accuratezza misurate** (set `eval/decisions.json`, 88 decisioni EN/IT, 4 core N1
condivisi, 2026-09-27; richieste da 2-3 domande a caldo):

| Modello / percorso | Accuratezza | p50 |
|---|---|---|
| `decider-2b` Q8_0, motore nativo `schema_first` (default) | 81/88 | 0,73 s |
| `decider-2b` Q8_0, motore nativo `state_first` | 81/88 | 2,34 s |
| `decider-2b` IQ4_NL, motore nativo `schema_first` | 80/88 | 1,05 s |
| `decider-2b` Q8_0 via llama-swap (una richiesta per domanda) | 80/88 | 3,2 s |

Su un set precedente di 6 ticket via llama-swap: `jevstyle-2b` 16/18 in 5,3 s, `qwen3.5-4b` 16/18
in 14,2 s, `qwen3.5-0.8b` 14/18 in 3,3 s a richiesta.

**IQ4_NL vs Q8_0 su questa CPU**: IQ4_NL occupa 0,8 GB in meno ma è più lento (i kernel dotprod di
Q8_0 riorganizzato sono più efficienti di quelli IQ4_NL su Neoverse-N1) e meno calibrato (NLL 0,255
vs 0,224). Resta Q8_0.

Più grande = più conoscenza e migliore generalizzazione fuori dominio, ma più lento.
I modelli `decider-2b`/`jevstyle-2b` sono addestrati per decisioni in **inglese**; sul nostro set
`decider-2b` risponde bene anche a stati in italiano (39/40) con domande in inglese. Per domande e
opzioni scritte in italiano o per compiti che richiedono conoscenza, valutare `qwen3.5-4b` con
`make eval MODELS=qwen3.5-4b`.

## Modelli decisionali vs generici

- **Specialisti** (`decider-2b`, `jevstyle-2b`): addestrati a restituire distribuzioni su opzioni,
  con calibrazione misurata (ECE bassa). `decider-2b` usa il motore nativo con il prompt originale;
  sul percorso llama-swap i template dedicati (`decider`) o `jev`.
- **Generici** (`qwen3.5-*`): nessun addestramento specifico; funzionano bene con il template `jev`
  e `enable_thinking: false`, ma la calibrazione va verificata sui propri dati.

## Tabella modelli consigliati (open-weight, stile Jev)

| Modello | Dim. | Licenza | Note |
|---|---|---|---|
| `Mapika/decider-2b` | 2B | Apache-2.0 | miglior decisionale a 2B; GGUF `cosetoenor/decider-2b-GGUF` |
| `chaoliangUNSW/Jev-Style-Qwen3.5-2B-Decision-GGUF` | 2B | Apache-2.0 | GGUF nativo, ECE 0.017, pronto all'uso |
| `Qwen/Qwen3.5-4B` | 4B | Apache-2.0 | più conoscenza, multilingua (`bartowski/Qwen_Qwen3.5-4B-GGUF`) |
| `convaiinnovations/laya` | 421M | Apache-2.0 | encoder velocissimo (ONNX); zero-shot debole, richiede fine-tuning |
| `Hanno-Labs/bosun-v3.1-1.7b` | 1.7B | Apache-2.0 | decision model con GGUF; validazione indipendente scarsa |

> Jev di TypeSafe **non** è open-weight: non esiste un "Jev scaricabile".

## Calibrazione

Le `probabilities` sono la softmax dei logit delle opzioni, divisi per la temperatura del modello
(`decision_temperature` / `native.temperature`, dal `decider_config.json` per il decider) e
rinormalizzati sulle opzioni fornite. Senza temperatura il decider dava quasi sempre 1,00. La
`confidence` di `choice` è la probabilità dell'opzione scelta; per `score` è la probabilità del
livello più probabile. Le probabilità dei modelli generici **non** sono automaticamente calibrate:
verificale con dati etichettati prima di usare le soglie per instradare decisioni automatiche.

## Limitazioni note

- Massimo 26 opzioni per domanda (lettere A-Z).
- I modelli piccoli non seguono regole complesse scritte nella domanda: formula la decisione come
  domanda secca con opzioni descritte.
- Set di etichette molto ampi (>20) degradano l'accuratezza.
- Gli stati lunghi aumentano la latenza di prefill (~80 token/s): tieni gli stati sintetici.
- Motore nativo: stato + domande entro 8192 token (oltre → `400`).
