# Operations

## Deploy su un server nuovo

```bash
# requisiti: Docker Engine + Compose, curl, python3 con PyYAML e Jinja2
git clone <repo> ai-stack && cd ai-stack
cp .env.example .env        # adatta porte/bind/API key
make up                     # build + avvio
make pull-all               # scarica i GGUF del catalogo
make test                   # verifica end-to-end
make eval                   # accuratezza/latenza sul set etichettato
```

La prima `make up` compila llama.cpp per il motore nativo (~3 min su 4 core, `-j3`). L'immagine usa
`-mcpu=native`: costruirla sulla macchina che la esegue.

I pesi **non** sono nel repo: si riscaricano con `make pull-all` (≈6 GB per il catalogo di default).

## Export / import

```bash
make export                 # crea /tmp/ai-stack.tar.gz senza modelli né config generata
```

Sul server di destinazione: estrai, poi `make up && make pull-all`. Il progetto è riducibile a:
`config/models.yaml`, `templates/`, `scripts/`, `services/`, `docker-compose.yml`, `Makefile`.

## Backup

- **Config**: `config/models.yaml` è dentro il repo → basta git.
- **Pesi**: ri-scaricabili; non serve backupparli (a meno di repo gated).
- **Nessuno stato persistente obbligatorio**: i container sono stateless (la web UI di llama-swap
  usa storage interno effimero).

## Upgrade

```bash
docker compose pull llama-swap      # nuova immagine ufficiale (llama.cpp aggiornato)
docker compose up -d                # ricrea i container
```

Il gateway: `docker compose build --pull system-one && docker compose up -d system-one`.

La politica dei livelli d'urgenza (catena dell'urgente, tempi, batch, finestra Colab) sta in
`config/livelli.yaml`. Dopo averla cambiata: `make render` (la convalida e scrive
`config/rendered/livelli.json`, fermandosi con il nome del campo sbagliato), poi `docker compose restart system-one`.

Il motore nativo: aggiornare `LLAMA_CPP_COMMIT` in `services/decision-engine/Dockerfile` (tenerlo
allineato al llama.cpp dell'immagine llama-swap), poi `docker compose up -d --build decision-engine`
e `make eval` per verificare accuratezza e latenza prima di lasciarlo in servizio. Durante il
riavvio (~8 s) il gateway risponde tramite llama-swap (fallback, primo caricamento ~28 s).

## Tuning prestazioni (CPU)

Punti di leva in `config/models.yaml` (poi `make render`):

| Parametro | Effetto |
|---|---|
| `parallel` | richieste accorpate per forward pass; **alzare** per più concorrenza (togli context per slot) |
| `ctx` | contesto totale; tenerlo ≈ `parallel × contesto_desiderato` |
| `threads` | thread CPU; di norma = core disponibili (4) |
| `ttl` | modelli grandi → `ttl` alto (evita reload); piccoli → `ttl` basso (più RAM libera) |
| `n_predict` | `-1` lascia decidere il client |
| quantizzazione | `Q4_K_M` per leggerezza, `Q8_0` per qualità (più lento/RAM) |

Motore nativo (`docker-compose.yml`, servizio `decision-engine`):

| Variabile | Default | Effetto |
|---|---|---|
| `NATIVE_MODEL` (`.env`) | `decider-2b/decider-2b-q8_0.gguf` | GGUF sotto `models/` |
| `NATIVE_THREADS` (`.env`) | `4` | thread CPU; 3 thread misurati ~20% più lenti |
| `DECIDER_CTX` | `8192` | celle KV condivise (stato + domande) |
| `DECIDER_SEQ` | `16` | sequenze per il fork di `state_first` |
| `DECIDER_BATCH` | `512` | token per `llama_decode` (buffer di calcolo ~500 MB) |
| `DECIDER_MMAP` | `0` | pesi caricati senza mmap (una copia, repack dotprod) |
| `DECIDER_MAX_SCHEMAS` | `16` | insiemi di domande tenuti in cache (~20 MB l'uno) |

Riferimento misurato (bench 16 richieste / 8 client, stati diversi): motore nativo 1,08 req/s,
p50 6,8 s; percorso llama-swap 0,26 req/s, p50 26 s. Una richiesta satura già i 4 core: sotto
carico la latenza cresce linearmente con la coda.

## Finestra Colab della coda batch

Unità installate (non abilitate) da `make batch-unit`, orario da `colab.finestra_utc` in `config/livelli.yaml`.
Passi e misure: `services/colab-elephant/README.md`.

- **Avvio a mano**: `systemctl --user start so-batch-finestra` (log: `journalctl --user -u so-batch-finestra`). A coda
  vuota esce 0 senza aprire una VM.
- **Codici d'uscita** (`finestra.py`): 0 riuscita (anche a coda vuota o a tempo finito); 1 System One non
  raggiungibile; 10 token Colab non valido; 11 GPU non disponibile; 12 CU sotto `colab.cu_min`; 13 avvio o canarino
  falliti; 14 ciclo interrotto (gli esiti consegnati restano, i lease tornano in coda); 20 spegnimento non confermato;
  21 VM di un altro lavoro aperta con permesso valido (nessuna VM, nessuno stop: README del servizio, «Permesso delle
  sessioni»); 22 un'altra finestra (o lo spegnimento di `stato.py`) in corso: non fa niente.
  Gli elementi non consegnati passano dal ripiego locale prima della scadenza.
- **Ponte dei timer**: finché l'automazione di Iris non è provata (`dl-40`), `so-batch-finestra.timer` (ogni giorno
  all'orario della finestra) e `so-batch-stato.timer` (ogni 15 minuti, spegne le sessioni orfane, non quelle con permesso) sono abilitati con
  `systemctl --user enable --now …`. Quando Iris subentra: `systemctl --user disable --now so-batch-finestra.timer
  so-batch-stato.timer`.
- **Token scaduto** (codice 10, nessun nuovo tentativo, nessun login automatico): serve il proprietario. Aprire `colab
  sessions` in `tmux`: la CLI stampa l'URL di autorizzazione, da passare al proprietario; a login fatto rilanciare la
  finestra. Nel frattempo il batch resta sul ripiego locale.
- **Ricostruire System One** (immagine nuova): `docker compose up -d --build --no-deps system-one`; non ricrea il
  motore nativo (misurato in `dl-34`), a differenza di `make up`.

## Monitoraggio

```bash
make logs                          # log aggregati
curl -s localhost:11435/running    # modelli in RAM e stato
docker compose exec decision-engine curl -s localhost:8080/health   # motore: richieste, cache schemi, ms
curl -s localhost:11435/metrics    # Prometheus
# Web UI: http://<host>:11435/ui  (playground, statistiche token, log live)
docker stats --no-stream ai-llama-swap ai-system-one ai-decision-engine
```

La web UI permette anche di caricare/scaricare i modelli manualmente.

## Sicurezza

- **Default loopback**: i servizi sono esposti solo su `127.0.0.1`.
- **Esposizione**: imposta `ROUTER_BIND` / `SYSTEMONE_BIND` (`0.0.0.0` o IP Tailscale) nel `.env`.
  Preferisci Tailscale/VPN a Internet pubblico.
- **API key**: `SYSTEM_ONE_API_KEY` protegge il gateway. Il router `llama-swap` supporta le proprie
  API key nella config; per esporlo pubblicamente mettilo dietro reverse proxy con auth.
- **Reverse proxy (nginx)**: disabilita il buffering per lo streaming.
  ```nginx
  location /v1/chat/completions { proxy_pass http://127.0.0.1:11435; proxy_buffering off; }
  location /v1/systemone        { proxy_pass http://127.0.0.1:11436; proxy_buffering off; }
  ```
- Non committare `.env` (è in `.gitignore`) né token HF.

## Troubleshooting

| Sintomo | Causa probabile | Rimedio |
|---|---|---|
| Prima richiesta lentissima | caricamento modello + prefill a freddo | normale; alza `ttl`, fai `warm-up` prima del traffico |
| Prima richiesta con nuove domande ~2 s | il motore decodifica il prefisso delle domande | normale; le successive con le stesse domande usano la cache |
| `usage.backend` = `llama-swap` per decider-2b | motore nativo giù o in riavvio | `docker compose ps`, `docker compose logs decision-engine` |
| Risposte decisione uniformi (1/N) | il modello non emette la lettera (thinking, template errato) | verifica `decision_kwargs: {enable_thinking: false}` e `prompt_template` |
| Modello non carica | GGUF mancante/corrotto o arch non supportata | `make list`, ri-scarica con `make pull MODEL=…`, controlla i log |
| OOM | modello + KV troppo grandi o `parallel`/`ctx` alti | riduci `ctx`/`parallel`, usa quantizzazione più bassa, `make list` per la RAM |
| Latenza alta sotto carico | pochi slot | alza `parallel`, riduci `ctx`, considera modello più piccolo |
| `connection refused` sul gateway | container non pronto | `docker compose ps`, `make health` |
| Porta occupata | conflitto (es. 11434 di Ollama) | cambia `ROUTER_PORT`/`SYSTEMONE_PORT` nel `.env` |
| Cambi config non applicati | watch-config non ha rilevato | `make restart` |

## Manutenzione del catalogo generato

`config/rendered/` è **generato**: non modificarlo a mano. Ogni cambiamento passa da
`config/models.yaml` + `make render`. È gitignorato di proposito.
