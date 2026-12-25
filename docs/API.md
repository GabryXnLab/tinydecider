# API

Due superfici, due porte:

- **Router** `http://<host>:11435` — OpenAI/Anthropic-compatibile (`llama-swap`).
- **System One** `http://<host>:11436` — decisioni tipizzate (`system-one`).

## Autenticazione

- Router: nessuna per default (config `llama-swap`). Esponi solo su rete fidata o aggiungi auth nel router.
- System One: se `SYSTEM_ONE_API_KEY` è impostata, ogni richiesta deve avere
  `Authorization: Bearer <chiave>`.

---

## System One Gateway (`:11436`)

### `POST /v1/systemone`

**Request**

```json
{
  "model": "decider-2b",
  "state": { "ticket": "I was charged twice. Refund today." },
  "questions": {
    "refund_requested": { "type": "noul", "instructions": "Does the customer request a refund?" },
    "department": {
      "type": "choice",
      "instructions": "Which team should handle this?",
      "criteria": { "billing": "Charges, invoices, refunds", "shipping": "Delivery status", "other": null }
    },
    "urgency": {
      "type": "score",
      "instructions": "How urgent is the request?",
      "criteria": ["can wait", "this week", "today"]
    }
  }
}
```

- `state`: stringa, oggetto o array JSON.
- `questions`: mappa id → domanda.
- `model`: opzionale (default `DEFAULT_MODEL` = `decider-2b`, alias accettati). Un modello non in
  catalogo restituisce `400`.

**Primitive**

| type | criteri | risposta |
|---|---|---|
| `noul` | `{true: desc, false: desc}` opzionale | `noul` (P(sì), 0–1) |
| `choice` | `{nome: descrizione \| null}` (max 26) | `choice`, `confidence`, `probabilities` |
| `score` | `[livello0, livello1, …]` (2–10) | `score` (atteso), `confidence`, `legend`, `probabilities` |

**Response**

```json
{
  "model": "decider-2b",
  "answers": {
    "refund_requested": { "type": "noul", "noul": 0.9947 },
    "department": { "type": "choice", "choice": "billing", "confidence": 0.9991,
                    "probabilities": { "billing": 0.9991, "shipping": 0.0003, "other": 0.0007 } },
    "urgency": { "type": "score", "score": 1.993, "confidence": 0.9964,
                 "legend": { "0": "can wait", "1": "this week", "2": "today" },
                 "probabilities": { "0": 0.003, "1": 0.0003, "2": 0.9964 } }
  },
  "usage": { "input_tokens": 42, "output_tokens": 0, "cached_tokens": 133,
             "backend": "native", "latency_ms": 540.0 }
}
```

**`usage`**

| campo | significato |
|---|---|
| `input_tokens` | token effettivamente decodificati dal modello per questa richiesta |
| `output_tokens` | sempre `0` (nessun testo generato) |
| `cached_tokens` | token riusati da una cache (prefisso delle domande sul motore nativo, prompt cache di llama-server) |
| `backend` | `native` (motore decisionale) o `llama-swap` (router, anche come fallback) |
| `latency_ms` | tempo totale nel gateway, attesa in coda inclusa |

`input_tokens`/`output_tokens` sono gli unici campi garantiti dal formato TypeSafe; gli altri sono
aggiunte e i client devono ignorare i campi che non conoscono.

**Errori** (`{"error": "..."}`)

| codice | quando |
|---|---|
| `400` | `X-Service-Tier` con valore non ammesso, body JSON non valido (anche `NaN`, infiniti, surrogati spaiati o annidamento smisurato), `model` non stringa, `state`/`questions` mancanti, domanda malformata (tipo non supportato, criteri mancanti o del tipo sbagliato, >26 opzioni), modello sconosciuto, stato oltre il contesto del motore (8192 token) |
| `401` | API key errata |
| `413` | corpo della richiesta oltre 64 MiB |
| `502` | backend di inferenza irraggiungibile o in errore |
| `504` | timeout del backend (`HTTP_TIMEOUT`, default 600 s) |

**Concorrenza**: con il motore nativo tutte le domande di una richiesta sono lette in un solo
passaggio e le richieste sono servite una alla volta in coda FIFO (la CPU è già satura da una
richiesta). Sul percorso llama-swap le domande vanno in parallelo fino a `Q_CONCURRENCY` chiamate e
le richieste concorrenti sullo stesso modello vengono accorpate da llama-server (`parallel`).

**Semantica sul motore nativo (decider-2b)**: il prompt è quello nativo del decider v10: `noul`
viene presentato come opzioni `no`/`yes`, ogni livello di `score` è valutato isolatamente
("Proposed answer: … Does the proposed answer fit?") e le idoneità sono normalizzate. Il formato
della risposta è identico a quello del percorso llama-swap.

### Livelli (`X-Service-Tier`)

Intestazione opzionale di `POST /v1/systemone`. Senza intestazione, o con `normal`, nulla cambia: la richiesta
è servita in locale. Con `urgent` il gateway prova prima i fornitori cloud configurati, entro un budget di tempo,
e se nessuno risponde serve in locale. Il valore non distingue maiuscole e minuscole e ignora gli spazi ai
bordi; qualunque altro valore dà `400`. Il corpo e i suoi controlli sono identici per i due livelli; un'urgente
non risponde mai con un errore che la normale non darebbe.

| Campo | Valori |
|---|---|
| `X-Service-Tier` (richiesta) | assente o `normal`; `urgent` |
| `usage.service_tier` | sempre presente: il livello che ha servito davvero, `normal` o `urgent` (urgente chiesta e servita in locale = `normal`) |
| `usage.backend` | `native`, `llama-swap`; con l'urgente anche `gemini`, `jev` |
| `usage.downgrade` | solo se il livello servito è diverso dal chiesto: `timeout`, `quota`, `errore`, `segreto`, `non-configurato`, `non-adatto` (domande oltre i limiti di ogni fornitore) |
| `model` | con `urgent` servita da un fornitore, il modello che ha risposto; negli altri casi l'eco della richiesta |

**Dati.** Senza l'intestazione nessuno stato esce dalla macchina. L'urgente invia lo stato a fornitori cloud:
è solo per dati tecnici propri, senza segreti. Una guardia sui segreti riconoscibili (nello stato e nelle
domande) serve la richiesta in locale (`downgrade: segreto`) invece di farla uscire. Le risposte dei fornitori si
ricostruiscono nel formato di sopra (solo le domande chieste, numeri finiti, probabilità fra 0 e 1, punteggio nella scala); una risposta malformata vale `errore`.

### Batch (`/v1/systemone/batch`)

Coda per lavoro non urgente: si invia un lotto, lo si interroga, si leggono gli esiti. Gli elementi sono svuotati
dalla finestra Colab o, alla scadenza, dal ripiego scelto. Stessa autenticazione di `/v1/systemone`. Client pronto:
`scripts/so_batch.py`; guida alla scelta del livello: `docs/LIVELLI.md`.

| Metodo | Path | Descrizione |
|---|---|---|
| POST | `/v1/systemone/batch` | crea un lotto: `202` nuovo, `200` se la stessa `key` dello stesso `caller` esiste già |
| GET | `/v1/systemone/batch` | riassunto della coda per le persone (solo numeri: `coda`, `finestra`, `colab`) |
| GET | `/v1/systemone/batch/{id}` | stato del lotto |
| GET | `/v1/systemone/batch/{id}/results` | esiti in JSONL (`application/x-ndjson`), anche parziali |
| POST | `/v1/systemone/batch/{id}/cancel` | gli elementi in coda diventano `canceled` |

Gli endpoint `/v1/systemone/batch/_lease`, `_results` e `_window` sono riservati alla finestra Colab: non per i client.

**Richiesta** (`POST`)

| campo | significato |
|---|---|
| `requests` | 1-5000 elementi `{"custom_id", "state", "questions"}`; `custom_id` 1-64 caratteri `[A-Za-z0-9_-]`, unico nel lotto; `state` e `questions` come nel sincrono, validati subito (il `400` indica l'indice); stato oltre ~12 000 token stimati: `400` |
| `expires_in_s` | 3600-604800, predefinito 129600 (36 h) |
| `fallback` | `local` (predefinito: il decider locale), `cloud` (catena dell'urgente, poi locale: solo per dati che possono uscire), `none` (a scadenza l'elemento è `expired`) |
| `local_only` | `true`: gli elementi non vanno mai su Colab né in cloud, li svuota il locale a motore libero |
| `caller` | etichetta per i conteggi; separa anche le `key` di chiamanti diversi |
| `key` | idempotenza: la stessa `key` con lo stesso `caller` (o senza) entro 7 giorni restituisce il lotto esistente (`200`); `caller` è dichiarato dal client, non autenticato |

**Stato** (risposta di `POST` e `GET {id}`)

```json
{"id": "sb_01J...", "processing_status": "in_progress", "created_at": "...", "expires_at": "...", "ended_at": null,
 "next_window_at": "2026-12-12T04:00:00Z",
 "request_counts": {"queued": 120, "succeeded": 0, "errored": 0, "expired": 0, "canceled": 0}}
```

`processing_status`: `in_progress` e `canceling` finiscono in `ended` quando ogni elemento ha un esito; `ended` non
vuol dire «tutti riusciti». `next_window_at` può essere `null`.

**Esiti**: una riga per elemento con esito, ordine non garantito. `result.type` è `succeeded` (con `response`, nella
forma esatta della risposta sincrona; `usage.service_tier` è `batch`, `usage.backend` dice chi ha risposto),
`errored`, `expired` o `canceled`. Si conservano 7 giorni dopo `ended_at`; lo `state` si cancella dalla coda appena
l'elemento ha un esito.

```json
{"custom_id": "annuncio-123", "result": {"type": "succeeded", "response": {"model": "elephant-1", "answers": {"fit": {"type": "choice", "choice": "si", "confidence": 0.97, "probabilities": {"si": 0.97, "no": 0.03}}}, "usage": {"input_tokens": 212, "output_tokens": 0, "backend": "colab", "service_tier": "batch"}}}}
{"custom_id": "annuncio-124", "result": {"type": "expired"}}
```

**Errori** (`{"error": "..."}`)

| codice | quando |
|---|---|
| `400` | body non valido, `requests` fuori misura, `custom_id` malformato o duplicato, domanda malformata, `expires_in_s`/`fallback`/`local_only` non ammessi |
| `401` | API key errata |
| `413` | corpo della richiesta oltre 64 MiB |
| `404` | lotto sconosciuto (stato, esiti, annulla) |
| `429` | coda piena (50 000 elementi in coda): riprovare più tardi |

**Esempio** (invio, stato, esiti)

```bash
cat > lotto.jsonl <<'EOT'
{"custom_id": "annuncio-123", "state": "Sviluppatore Rust, remoto, 40k", "questions": {"fit": {"type": "choice", "instructions": "Va bene per me?", "criteria": {"si": "Rust e remoto", "no": null}}}}
EOT
python3 scripts/so_batch.py invia lotto.jsonl --key annunci-2026-12-12 --caller ergon   # -> {"id": "sb_01J...", ...}
python3 scripts/so_batch.py stato sb_01J...                                            # -> processing_status, request_counts
python3 scripts/so_batch.py esiti sb_01J... --attendi                                  # attende "ended", poi JSONL
```

Lo stesso con `curl`:

```bash
curl -s localhost:11436/v1/systemone/batch -H 'Content-Type: application/json' -d '{
  "requests": [{"custom_id": "a1", "state": "testo", "questions": {"q": {"type": "noul", "instructions": "Riguarda i rimborsi?"}}}],
  "key": "esempio-1"}'
curl -s localhost:11436/v1/systemone/batch/sb_01J...
curl -s localhost:11436/v1/systemone/batch/sb_01J.../results
```

### `GET /health`

`{"status":"ok","engine":{"status":"ok","http_status":200,"latency_ms":3.1}}`. Risponde sempre 200 finché il
gateway è vivo; se il motore nativo non risponde entro 2 s `status` diventa `"degraded"` ed `engine.status`
`"unreachable"` (con `error`) o `"error"` (con `http_status`): le richieste vanno ancora a buon fine, ma ricadono
su llama-swap (~3 s invece di ~0,7 s a richiesta).

### `GET /v1/models`

Proxy di `/v1/models` del router (elenco modelli + metadati del catalogo).

### Compatibilità SDK TypeSafe

Il gateway parla il formato wire di TypeSafe. Gli SDK ufficiali possono puntarlo via base URL:

```bash
TYPESAFE_BASE_URL=http://<host>:11436 TYPESAFE_API_KEY=qualsiasi \
python -c "from typesafe_sdk import Noul, TypeSafeClient; ..."
```

---

## Router (`:11435`) — endpoint principali

| Metodo | Path | Descrizione |
|---|---|---|
| POST | `/v1/chat/completions` | chat (streaming incluso) |
| POST | `/v1/completions` | completions |
| POST | `/v1/embeddings` | embeddings (modelli con `--embedding`) |
| POST | `/v1/rerank`, `/reranking` | rerank |
| GET | `/v1/models` | elenco modelli |
| GET | `/running` | modelli attualmente in RAM |
| POST | `/api/models/unload` | scarica tutti i modelli dalla RAM |
| POST | `/api/models/unload/:id` | scarica un modello |
| GET | `/ui` | web UI (playground, statistiche, log) |
| GET | `/health` | salute del router |
| GET | `/metrics` | metriche Prometheus |

Esempio chat:

```bash
curl -s localhost:11435/v1/chat/completions -H 'Content-Type: application/json' -d '{
  "model": "qwen3.5-4b",
  "messages": [{"role": "user", "content": "Riassumi in una frase."}],
  "stream": false
}'
```

Comandi utili:

```bash
curl -s localhost:11435/running | python3 -m json.tool   # cosa è in RAM
curl -s -X POST localhost:11435/api/models/unload        # libera la RAM
curl -Ns  localhost:11435/logs/stream                     # log live
```
