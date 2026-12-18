# Roadmap — cosa si può fare

Lo stack è volutamente generico: le voci sotto sono estensioni incrementali, quasi tutte senza
toccare l'architettura.

## Modelli e capacità

- **Embeddings e rerank**: aggiungere un GGUF di embedding (es. `bge-m3`) con `--embedding --pooling mean`
  e uno di rerank; esporli via `/v1/embeddings` e `/v1/rerank` (già proxati dal router).
- **Modelli decisionali extra**: aggiungere altri specialisti man mano che escono (registry in `docs/MODELS.md`).
- **Fine-tuning LoRA**: specializzare un 2B/4B sui propri dati etichettati e servire l'adapter,
  per una calibrazione migliore sul proprio dominio.
- **Più opzioni (>26)**: passare da lettere a un token per opzione (come decider fino a 255).
- **Vision/multimodale**: llama.cpp con `--mmproj` per decisioni da immagini (es. `decider-2b-vision`).

## Serving e scalabilità

- **Motore nativo per altri modelli**: estendere `decision-engine` (oggi prompt del decider) a
  `jevstyle-2b`/`qwen3.5-*` con i loro template, per avere il passaggio unico anche lì.
- **Micro-batching nel motore nativo**: accorpare richieste concorrenti con lo stesso schema in un
  decode multi-sequenza (guadagno atteso modesto: la CPU è già satura).
- **Più di 26 opzioni** sul motore nativo: il decider supporta fino a 255 etichette a token singolo.
- **Caching semantico**: cache delle decisioni per (state, question) con soglia di similarità.
- **Multi-nodo**: più istanze ai-stack dietro un router/reverse proxy; instradamento per modello.
- **GPU (opzionale)**: passare all'immagine `unified-cuda13`/`vulkan` cambiando solo `image:` nel compose.
- **Autoscaling**: quota per modello (`concurrencyLimit` di llama-swap) + metriche Prometheus.

## Integrazioni

- **Open WebUI / LibreChat**: puntare al router `:11435` come provider OpenAI-compatibile.
- **Automazioni (n8n, Home Assistant, Dify, Flowise)**: usare endpoint OpenAI-compatibile o
  `POST /v1/systemone` come "decision node".
- **Agent/LLM framework** (LangChain, LlamaIndex): provider OpenAI custom + tool di routing su System One.
- **SDK TypeSafe ufficiale**: puntato via `TYPESAFE_BASE_URL` al gateway (già compatibile).
- **Gate/guardrail**: soglie su `confidence` per bloccare o escalare azioni automatiche.

## Qualità e valutazione

- **Suite di eval locale**: fatta (`eval/`, `make eval`); allargarla con i dati reali dei client.
- **Calibrazione per workload**: oggi una temperatura per modello/layout; fittarla per
  (modello, tipo, n. opzioni) sui dati etichettati.
- **A/B di modelli**: confrontare due modelli decisionali sugli stessi stati.

## Livelli di servizio

Fatti (urgente, batch locale, finestra Colab): `docs/LIVELLI.md`. Da fare: spegnere i timer ponte quando Iris
pianifica la finestra; un secondo campione della latenza sincrona durante il ripiego (max 85 s misurato una volta).

## Osservabilità e CI

- **Grafana/Prometheus**: dashboard su `/metrics` (richieste, latenze, modelli attivi).
- **Log strutturati** sul gateway + correlazione con gli id richiesta.
- **CI**: lint Python, `docker compose config`, smoke test su un modello piccolo (0.8B).
- **Health/alerting**: coperto da Iris (vedi «Gestione con Iris» sotto); restano da fare solo le notifiche
  per chi usa ai-stack senza Iris.

## Gestione con Iris (inventario 2026-11-06)

Iris (`~/repos/iris`, fase F11) installa, aggiorna, sorveglia e gestisce il catalogo di ai-stack parlando
solo Compose, HTTP e `config/models.yaml`. Limiti di ai-stack visti da lì:

| Limite | Esito |
|---|---|
| decision-engine senza porta pubblicata | non serve: Iris lo raggiunge all'IP del container nella rete Compose |
| `/health` di system-one sempre `ok`, anche col motore nativo spento (fallback silenzioso su llama-swap) | **fatto**: `/health` riporta `engine` e `status: degraded` (`docs/API.md`) |
| nessun `/metrics` | non serve: latenza dai check di Iris, contatori da `/health` del motore, RAM dalle stats Docker |
| modelli caricati non esposti dal gateway | non serve: `/running` del router; decider-2b è sempre in RAM nel motore |
| nessuna unit systemd, alerting RAM | non serve: `restart: unless-stopped` e avvisi di Iris |

Misura dell'upgrade di `/health` (`make eval`, decider-2b, 88 decisioni ×2, carico della macchina di produzione 24-28 per
build di altri progetti): prima 81/88, Brier 0,0727, p50 0,99 s, p95 1,73 s; dopo 81/88, Brier 0,0727,
p50 0,70 s, p95 1,40 s. Accuratezza identica (il percorso di decisione non cambia); la differenza di latenza
è rumore del carico.

## Packaging

- **Compose profile per GPU/CPU** e varianti `docker-compose.gpu.yml`.
- **Helm chart / systemd unit** per l'avvio automatico.
- **Registry privato** delle immagini buildate per deploy offline.
