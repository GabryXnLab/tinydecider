# colab-elephant: Elephant-1 9B decisionale su GPU T4 di Colab, a job

Prototipo misurato il 2026-12-11. Gli script girano **dentro la VM Colab** (`colab exec -f`), mai sull'host di produzione.
Colab vieta i servizi web e i proxy sui runtime (FAQ): `llama-server` resta su `127.0.0.1` della VM e il lavoro
si fa a job (apri, elabora il lotto, scarica gli esiti, chiudi). Stato della risorsa: infra-wiki `Google Cloud/COLAB.md`.

- `avvio.py`: llama.cpp `b13171` CUDA 12.8 (binari della release), `mradermacher/elephant-1-GGUF` Q8_0 con i metadati
  decisionali di `waseigo/elephant-1-decision-GGUF` (`openjev`, template `systemone`, attenzione non causale),
  `llama-server -ngl 99 -fa on --jinja --cache-ram 0` su `127.0.0.1:8999`. Usa la copia su Drive
  `MyDrive/colab-elephant/` se l'host l'ha montata. Scrive `PRONTO` o `ERRORE` in `/content/elephant/`; un guardiano
  rilascia la VM dopo `MAX_MIN + 15` minuti (`runtime.unassign()`, provato in `dl-05`).
- `prova.py`: richiesta di riferimento del README del GGUF e portata sui corpi di `stati.jsonl` (concorrenze `CONC`).

```bash
colab new -s elephant --gpu T4
colab exec -s elephant --timeout 0 -f services/colab-elephant/avvio.py
colab exec -s elephant --timeout 0 -f services/colab-elephant/prova.py
colab stop -s elephant      # sempre: la T4 consuma 1,32 CU/h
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
Da fare: `colab drivemount` fallisce («mount failed», `dl-05`), quindi oggi la cache su Drive non si usa. Coda batch: handoff `decisioni-a-livelli`.
