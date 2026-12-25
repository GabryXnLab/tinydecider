# colab-elephant: Elephant-1 9B decisionale su GPU T4 di Colab, a job

Prototipo misurato il 2026-12-11. Gli script girano **dentro la VM Colab** (`colab exec -f`), mai sull'host di produzione.
Colab vieta i servizi web e i proxy sui runtime (FAQ): `llama-server` resta su `127.0.0.1` della VM e il lavoro
si fa a job (apri, elabora il lotto, scarica gli esiti, chiudi). Stato della risorsa: infra-wiki `Google Cloud/COLAB.md`.

- `avvio.py`: llama.cpp `b13171` CUDA 12.8 (binari della release), `mradermacher/elephant-1-GGUF` Q8_0 con i metadati
  decisionali di `waseigo/elephant-1-decision-GGUF` (`openjev`, template `systemone`, attenzione non causale),
  `llama-server -ngl 99 -fa on --jinja --cache-ram 0` su `127.0.0.1:8999`. Usa la copia su Drive
  `MyDrive/colab-elephant/` se l'host l'ha montata. Scrive `PRONTO` o `ERRORE` in `/content/elephant/`; un guardiano
  rilascia la VM dopo `MAX_MIN + 15` minuti (`runtime.unassign()`, provato in `dl-05`).
- `svuota.py`: svuota `lotto-N.jsonl` in `esiti-N.jsonl` (4 richieste concorrenti, `error` per elemento, `FATTO-N` alla fine) o, con `--canarino`, confronta `canarino.jsonl` con le risposte attese e scrive `CANARINO` (`{"giusti", "totale"}`). Prova locale: `tests/test_svuota.py`.
  Un guasto del server della VM (connessione caduta, o nessun elemento riuscito senza che sia un `HTTP 4xx`) non diventa `errored`: `finestra.py` non consegna quegli elementi, che tornano in coda e al loro `fallback`, ed esce con 14.
- `finestra.py` (gira sull'host, non nella VM): la finestra della coda batch (handoff `decisioni-a-livelli`, ARCHITETTURA §6),
  passi 0-7 e codici d'uscita nel docstring; CLI da `COLAB_BIN`. `canarino.jsonl`: 12 casi di `eval/decisions.json` che
  Elephant ha deciso giusti in `dl-05`. Prova con la CLI finta: `tests/test_finestra.py`.
  Una finestra alla volta (blocco su `colab-finestra.lock`, accanto a `colab-stato.json`; la seconda esce 22); finché
  c'è, `stato.py` non ferma la sua sessione come orfana, neppure se è lanciata a mano con l'unità ferma.
- `stato.py` (host): `whoami`/`usage`/`sessions` → `data/system-one/colab-stato.json` (atomico, ogni 15 minuti da `so-batch-stato.timer`); sessioni con l'unità `so-batch-finestra` ferma e senza permesso sono orfane: `stop --all` (o `stop -s` una per una se c'è un permesso valido) e `orphan_stopped_24h`. `--ferma-tutto` è l'`ExecStopPost` dell'unità. Mai un login: token non valido → `auth_ok: 0`, exit 0. Unità e timer in `deploy/`, installati (non abilitati) da `make batch-unit`. Prova: `tests/test_stato_colab.py`.
- `permesso.py` (host): il permesso delle sessioni di altri lavori, sotto.
- `prova.py`: richiesta di riferimento del README del GGUF e portata sui corpi di `stati.jsonl` (concorrenze `CONC`).

## Permesso delle sessioni

L'account Colab è uno solo: `stato.py` e `finestra.py` fermano ogni sessione che non ha un permesso valido. Chi apre
una VM lo scrive **prima** di `colab new` e lo toglie dopo lo stop. File `~/.local/state/colab/permesso.json`
(`COLAB_PERMESSO_JSON` per le prove):

```json
{"permessi": [
  {"sessione": "mio-job", "scade": "2026-01-01T12:00:00+01:00", "unita": "mio-job.service"},
  {"sessione": "render-4242", "scade": "2026-01-01T11:00:00+00:00", "pid": 4242}
]}
```

Una voce vale se: `sessione` è il nome dato a `colab new -s` (lettere, cifre, `_.-`); `scade` è ISO 8601 **con fuso** ed
è futura; e l'unità `systemd --user` `unita` gira (stato diverso da `inactive`/`failed`) oppure, senza `unita`, il
processo `pid` è vivo. Se systemd non risponde una voce con `unita` vale fino a `scade`. Voce non valida, file assente o
illeggibile: la sessione è orfana come sempre. Con almeno un permesso valido non si usa `stop --all`; `finestra.py`, se
una sessione permessa è aperta, esce 21 senza aprire né fermare niente.

Ogni client aggiunge e toglie solo la sua voce, con sostituzione atomica sotto `flock` su `permesso.json.lock`
(su Windows `msvcrt.locking` sul primo byte):

```bash
P=services/colab-elephant/permesso.py
python3 "$P" concedi --sessione mio-job --minuti 180 --unita mio-job.service   # oppure --pid $$
python3 "$P" togli --sessione mio-job
```

Da Python (questa cartella in `sys.path`): `permesso.concedi(sessione, durata_s, unita=None, pid=None)`,
`permesso.togli(sessione)`, `permesso.sessioni_coperte()`. `concedi` su un nome già presente lo rinnova.

CLI fissata alla 0.8.1 (la 1.0.0 obbliga a rifare il login e a creare un progetto GCP, issue #289):
`uv tool install --force google-colab-cli==0.8.1 --with keyrings.alt`.

```bash
colab new -s elephant --gpu T4
colab exec -s elephant --timeout 0 -f services/colab-elephant/avvio.py
colab exec -s elephant --timeout 0 -f services/colab-elephant/prova.py
colab stop -s elephant      # sempre: la T4 consuma ~0,9 CU/h (misurati in dl-34)
```

## Misure (T4 15 GB, 2 vCPU, 12 GB RAM; due VM nuove)

| Fase | Tempo |
| :--- | :--- |
| `colab new --gpu T4` | 5 s |
| binari llama.cpp | ~22 s |
| download Q8_0 9,53 GB da HF (senza token) | ~90-105 s |
| metadati (una riscrittura, 2026-12-12; prima due: ~175-185 s) | 80 s |
| caricamento in GPU (9,0 GB di VRAM) | ~117 s |
| prima richiesta (riscaldamento) | ~46 s |
| richiesta da 2 domande, a regime | p50 0,32 s, p95 0,33 s; 3,1 req/s; 4 client concorrenti non aumentano il throughput |
| stato da ~600 caratteri, 3 domande (773 token) | p50 0,95 s; 1,05 req/s anche a concorrenza 4 (`dl-05`) |

Riferimento del README (qev BF16 → qui Q8_0 CUDA): `route` billing 0,999 → 0,981; `urgency` 1,80 → 1,56; `angry` 0,78 → 0,70.
`colab drivemount` fallisce («mount failed», `dl-05`): la cache su Drive non si usa.

## Finestra: misure (dl-34, 2026-12-18, dati di `eval/decisions.json`)

Unità: `make batch-unit` (non le abilita). Avvio a mano e codici d'uscita: `docs/OPERATIONS.md`.

| Prova | Esito |
| :--- | :--- |
| corsa da 300 elementi | codice 0 in 14 min 36 s; `PRONTO` in 662 s (download Q8_0 ~420 s contro ~90 s di `dl-05`), canarino 12/12 in 54 s, lotto in 144 s (2,1 elementi/s); 299 `succeeded` con `usage.backend: colab`, 1 `errored` (timeout di 120 s, causa non cercata); ~0,22 CU |
| coda vuota | codice 0 in 10 s, nessuna VM |
| `kill -9` a lotto in corso | `colab sessions` vuoto dopo 10 s (`ExecStopPost`); i 150 lease tornano in coda e il ripiego locale li chiude in tempo, ma con 3 minuti di margine |
| sessione orfana, unità ferma | `stato.py` la ferma (`stop --all`) in 8 s |
| prima corsa | fallita, codice 13: l'upload in `/content/elephant` inesistente dà HTTP 500; corretto avviando `avvio.py` prima degli upload |

Non provato dal vivo: token scaduto e GPU non disponibile (solo con la CLI finta), riavvio dell'host a finestra aperta, più
di un lotto per finestra.
