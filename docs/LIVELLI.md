# Livelli di servizio: quale scegliere

System One serve la stessa decisione (`state` + `questions`, stessa forma di risposta) a tre livelli. Sceglie il
chiamante, che risponde anche della classe dei suoi dati: va scritto nella sua documentazione.

| Livello | Come | Quando | Dove va lo stato |
|---|---|---|---|
| **batch** | `POST /v1/systemone/batch` | il risultato serve fra ore, non ora: classificare molti elementi, rielaborazioni notturne | coda locale, poi finestra Colab o ripiego |
| **normale** | `POST /v1/systemone` | risposta in secondi, nessun dato fuori dalla macchina | sempre locale |
| **urgente** | `POST /v1/systemone` con `X-Service-Tier: urgent` | risposta più rapida del locale, dati tecnici propri | prima i fornitori cloud della catena (budget di tempo), poi locale |

L'urgente di oggi (`docs/API.md`, «Livelli»): prova Gemini e Jev entro un budget e, se nessuno risponde, serve in
locale; non risponde mai con un errore che la normale non darebbe. `usage.service_tier` dice il livello servito,
`usage.downgrade` perché è scesa (`timeout`, `quota`, `errore`, `segreto`, `non-configurato`, `non-adatto`).

## Dati: cosa può andare dove

| Classe | Esempi | Locale | Batch su Colab | Urgente (cloud) |
| :--- | :--- | :---: | :---: | :---: |
| Segreti | chiavi, token, password, cookie, file `.env` | meglio nessuna AI | **mai** | **mai** |
| Personali o privati di terzi | messaggi, email, contatti, movimenti bancari, backup | sì | **no** (`local_only`) | **mai** |
| Pubblici di terzi | annunci di lavoro, pagine web pubbliche, issue pubbliche | sì | sì | no, salvo decisione del proprietario |
| Tecnici propri | log di CI senza segreti, descrizioni di compiti, metriche, esiti di test | sì | sì | sì |
| Infrastruttura | configurazioni, contenuto della wiki | sì | solo se serve | solo se serve |

Una guardia ferma al confine i testi oltre 512 KiB (troppo lunghi da esaminare) e i segreti riconoscibili (chiavi, token, `Bearer …`, `Authorization: Basic …`, cookie di sessione o con valore opaco, coppie `password=` e `pwd=`), ma non i dati
personali: quelli li esclude il chiamante, con `--solo-locale` / `"local_only": true` nel batch o restando sul normale.

**Chi resta sul normale.** ci-bot, Iris e TelegramIngest non passano né dall'urgente né dal batch: i loro stati
contengono messaggi, contatti o contenuti privati (classe «personali o privati di terzi», mai fuori dalla macchina),
oppure nessuno aspetta la risposta e il locale basta.

## Esempi

**Normale**

```bash
curl -s localhost:11436/v1/systemone -H 'Content-Type: application/json' -d '{
  "state": "Addebitato due volte.",
  "questions": {"rimborso": {"type": "noul", "instructions": "Chiede un rimborso?"}}}'
```

**Urgente** (solo dati tecnici propri)

```bash
curl -s localhost:11436/v1/systemone -H 'Content-Type: application/json' -H 'X-Service-Tier: urgent' -d '{
  "state": "Build fallita: test_x timeout.",
  "questions": {"flaky": {"type": "noul", "instructions": "È un test instabile?"}}}'
```

**Batch** (`scripts/so_batch.py`; dati personali: aggiungere `--solo-locale`)

```bash
python3 scripts/so_batch.py invia lotto.jsonl --key annunci-2026-12-12 --caller ergon
python3 scripts/so_batch.py esiti sb_01J... --attendi > esiti.jsonl
```

Da Python: `so_batch.invia(richieste, key=..., fallback="local")`, `stato(id)`, `esiti(id, attendi=True)`, `annulla(id)`.
Contratto completo: `docs/API.md`, «Batch».

## Esiti del batch

Il lotto finisce (`ended`) quando ogni elemento ha un esito, non quando tutti sono riusciti. Per ogni riga:

- `succeeded`: `response` ha la forma della risposta sincrona; `usage.service_tier` è `batch` anche se ha risposto
  il ripiego, `usage.backend` dice chi (`colab`, `native`, `gemini`, `jev`).
- `expired`: nessun esito entro la scadenza e `fallback: none`. Si reinvia (con un'altra `key`: la stessa
  restituirebbe il lotto vecchio) solo gli `custom_id` scaduti, magari con `fallback: local` o scadenza più lunga.
- `errored`: l'elemento ha fallito (campo `error` nell'esito). Un errore ripetuto sullo stesso elemento indica un
  difetto dell'input: correggerlo, non rilanciare in ciclo.
- `canceled`: annullato da `annulla`; non serve altro.

Gli esiti restano 7 giorni dopo la fine del lotto: scaricarli prima. `custom_id` è l'unico legame con l'input (lo
`state` non viene conservato): usare id che permettano di ritrovare l'elemento.
