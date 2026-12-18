# ai-stack

**8 clients: 1.08 req/s against 0.26 on 4 ARM cores without a GPU, 81/88 decisions correct.** Same model, same
machine: the native decision engine against the llama-swap path (one request per question). Command:
`make bench MODEL=decider-2b N=16 C=8`; accuracy: `make eval MODELS=decider-2b`. Both need the running stack, so
they were not re-run for this README: declared in [`docs/OPERATIONS.md`](docs/OPERATIONS.md) and the table below,
not re-verified.

**Read this first.** The evaluation set has 88 decisions (40 cases) written by the author. 81/88 against 80/88 is
not a distinguishable difference (95 % Wilson interval for 81/88: about 0.84-0.96). The numbers come from one
machine, aarch64 with 4 cores, which was shared with other workloads. No calibration metric (ECE) is published for
the default model: the repository reports NLL and Brier score, so this README does not claim calibration.

A containerized model runner for small CPU-only machines (aarch64), plus a **typed decision endpoint**:
instead of generating text, a small model answers yes/no, multiple-choice and score questions and returns
**probabilities** (temperature-scaled softmax over the options). A native engine reads all the questions of a
request in one pass.

It downloads GGUF models from Hugging Face, keeps a catalog, loads only the requested model into RAM and
unloads it after a TTL. Two surfaces, plus a gateway:

1. **OpenAI/Anthropic-compatible API** (`:11435`, [llama-swap](https://github.com/mostlygeek/llama-swap)): chat,
   completions, embeddings, rerank.
2. **Typed decision endpoint** (`:11436`, `POST /v1/systemone`): `noul` (P(yes)), `choice` (pick + distribution),
   `score` (expected value + distribution). No free text, no parsing. The default model (`decider-2b`) runs
   on a native engine built on libllama.
3. **LLM gateway** (`services/llm-gateway/`, loopback only): one entry point that forwards OpenAI, Anthropic,
   Gemini and System One requests to local or cloud providers, with keys, fallback chains, budgets and per-caller
   usage. Optional; see [`docs/GATEWAY.md`](docs/GATEWAY.md) (Italian).

Why it exists: an open-weight alternative to a closed typed-decision API (the interface follows the public
TypeSafe/Jev one; this project is independent and not affiliated with TypeSafe AI). The goal is automation
that needs a decision, not a paragraph, on hardware you already own.

**How it was built.** Built by directing AI coding agents; every claim below is backed by a test or a
measurement in this repo. Project documentation for the agents (`CLAUDE.md`, `docs/`) is in Italian. The method and its tools: [turncost](https://github.com/GabryXnLab/turncost).

**Development model.** Developed in a private repository; this mirror receives one commit per sync.

## Measured performance

Hardware: Neoverse-N1, 4 cores, CPU only, **a shared machine** (other workloads running, so latencies are noisy).
Labelled set: [`eval/decisions.json`](eval/decisions.json), 40 cases (EN/IT), 88 decisions, written by the
project author. Measurements of 2026-09-27; median and p95 warm, requests of 2-3 questions.
Reproduce with `make eval MODELS=decider-2b` (needs the running stack and the model).

| Configuration | Accuracy | NLL | p50 | p95 |
|---|---|---|---|---|
| `decider-2b` via llama-swap (one request per question), before fixes | 80/88 | 0.206 | 5.1 s | 16.7 s |
| `decider-2b` via llama-swap, corrected probabilities + T=1.30 | 80/88 | 0.196 | 3.2 s | 8.9 s |
| `decider-2b` native `state_first` (state forked per question) | 81/88 | 0.207 | 2.34 s | 3.45 s |
| `decider-2b` native `state_packed` | 80/88 | 0.214 | 1.82 s | 2.37 s |
| **`decider-2b` native `schema_first` (default)** | **81/88** | 0.224 | **0.73 s** | **1.40 s** |
| `decider-2b` IQ4_NL native `schema_first` | 80/88 | 0.255 | 1.05 s | 1.82 s |

| Scenario | Result |
|---|---|
| 16 requests / 8 clients, different states: llama-swap | 0.26 req/s, p50 26 s |
| 16 requests / 8 clients, different states: native engine | **1.08 req/s, p50 6.8 s** (`make bench MODEL=decider-2b N=16 C=8`) |
| Single request (3 questions, short state): llama-swap / native | 2.9 s / 0.86 s |
| First use of a new question set (prefix to decode) | ~2-2.5 s |
| Cold start: decider in llama-swap / native engine ready | ~28 s / ~8 s |
| Prefill throughput, decider Q8_0 | ~80 tokens/s (4 threads) |
| RAM of the native engine (Q8_0, 16 sequences, ctx 8192) | ~2.9 GB |

A later re-run after a `/health` change (88 decisions x2, machine loaded at 24-28) gave 81/88, Brier 0.0727,
p50 0.70 s, p95 1.40 s ([`docs/ROADMAP.md`](docs/ROADMAP.md)). Per-model results are in
[`eval/risultati/`](eval/risultati/).

Re-measured on 2026-12-13 after the sender and service labels in the evaluation set were made generic (answers
unchanged): 81/88, NLL 0.2232, Brier 0.0723 (`make eval MODELS=decider-2b`, 88 decisions x2, commit f80fff5,
Neoverse-N1 4 cores). Measured on a separate instance with the same model file and settings, on a machine under
load: its latencies (p50 5.3 s) are not comparable and the table above is unchanged
([`eval/risultati/decider-2b-set-generico.json`](eval/risultati/decider-2b-set-generico.json)).

Why the native engine: the llama-swap path sends one request per question, each re-prefilling the state, and
llama-server does not reuse prefixes with Qwen3.5 (hybrid attention + Gated DeltaNet). The engine reads all
questions in one pass. It serves one request at a time (FIFO queue); if it is down, the gateway falls back to
llama-swap and `usage.backend` says who answered.

## Limits and negative results

- **The evaluation set is small and written by the author** (88 decisions, 40 cases). 81/88 is a sanity check,
  not a benchmark; do not read it as a general accuracy figure. Extending it to 300+ decisions from real data
  is the obvious next step and has not been done.
- `IQ4_NL` is slower **and** less accurate than `Q8_0` on this CPU (1.05 s vs 0.73 s, 80/88 vs 81/88): not
  recommended for the decider.
- The decider is trained in English; it handled Italian states well on the test set (39/40) but questions and
  options written in Italian are not validated.
- Probabilities of generic models (`qwen3.5-*`) are **not** calibrated, and for the default model only NLL and Brier are measured here (no ECE); check them on your own data before
  routing automatic actions on a threshold.
- At most 26 options per question; state + questions must fit in 8192 tokens (otherwise `400`).
- Native engine: one request at a time (FIFO queue); 1.08 req/s with 8 clients in the benchmark above.
- Numbers come from one machine (aarch64, 4 cores). Nothing here was measured on x86 or GPUs.

## Quickstart

Full stack. Requirements: Linux aarch64, Docker with Compose v2, ~6 GB of disk for models, ~3 GB of RAM for
the always-resident decision engine (plus the chat model when loaded), `python3` with `PyYAML` and `Jinja2`, `curl`.
The native engine is compiled for the CPU it runs on (`GGML_NATIVE=ON`): build the image on the target machine.

```bash
cp .env.example .env        # optional: ports, bind addresses, API key
make up                     # render config + build + start
make pull-all               # download the catalog GGUFs (~6 GB)
make test                   # smoke test noul/choice/score
```

Then:

```bash
curl -s localhost:11436/v1/systemone -H 'Content-Type: application/json' -d '{
  "model": "decider-2b",
  "state": {"ticket": "I was charged twice for order A-104. Please refund the duplicate today."},
  "questions": {
    "refund_requested": {"type": "noul",  "instructions": "Does the customer request a refund?"},
    "department":       {"type": "choice","instructions": "Which team should handle this?",
                         "criteria": {"billing": "Charges, invoices, refunds", "shipping": "Delivery status", "other": null}},
    "urgency":          {"type": "score", "instructions": "How urgent is the request?",
                         "criteria": ["can wait", "this week", "today"]}
  }
}'
```

Web UI of llama-swap: <http://127.0.0.1:11435/ui>. OpenAI-compatible chat:
`POST localhost:11435/v1/chat/completions` with `"model": "qwen3.5-4b"`.

**Light path (any Linux, no Docker, no models).** Unit tests and the gateway end-to-end check against fake
providers:

```bash
python3 -m venv .venv && .venv/bin/pip install -r services/system-one/requirements.txt pytest pyyaml aiohttp
.venv/bin/pytest tests -q
PATH="$PWD/.venv/bin:$PATH" bash services/llm-gateway/sonda/e2e.sh   # ~80 "ok" lines, one per check
```

The last step of the gateway check asserts the latency the gateway adds (ceiling 30 ms); on a loaded machine
it can print `KO sn-15 … latenza` while every functional step passes (seen here at load average ~19 on 4 cores).

## Commands

`make help` lists them: `render`, `list`, `pull MODEL=…`, `up/down/restart`, `logs/ps/health`, `test`,
`eval MODELS=…`, `bench MODEL=… N=16 C=8`, `export` (portable tarball without weights).

## Configuration

- `config/models.yaml` is the source of truth for the catalog; `config/rendered/` is generated by `make render`
  (llama-swap hot-reloads it). A new model: one entry, `make pull`, `make render`.
- `.env` (not tracked): ports and bind addresses (default `127.0.0.1`), `SYSTEM_ONE_API_KEY`
  (Bearer auth; enable it when exposing the port), provider keys.
- `config/gateway.yaml` (not tracked): provider key **paths** for the gateway. Copy
  [`config/gateway.example.yaml`](config/gateway.example.yaml) and edit.
- To expose the services to other devices, set `ROUTER_BIND`/`SYSTEMONE_BIND` (`0.0.0.0` or a VPN address)
  in `.env` and set an API key.

## Models

| id | base | license | size | use |
|---|---|---|---|---|
| `qwen3.5-4b` | Qwen3.5-4B | Apache-2.0 | 2.9 GB (Q4_K_M) | general chat, multilingual |
| `qwen3.5-0.8b` | Qwen3.5-0.8B | Apache-2.0 | 0.6 GB (Q4_K_M) | very light, high parallelism |
| `decider-2b` | Qwen3.5-2B-Base | Apache-2.0 | 1.9 GB (Q8_0) | **default System One**, native engine |
| `jevstyle-2b` | Qwen3.5-2B-Base | Apache-2.0 | 1.3 GB (Q4_K_M) | decision model, ECE 0.017 reported by its authors, not measured here |

The weights are third-party and are downloaded by `make pull`, never redistributed here. Licenses read from the
Hugging Face model cards on 2026-12-12: `cosetoenor/decider-2b-GGUF` (from `Mapika/decider-2b`),
`chaoliangUNSW/Jev-Style-Qwen3.5-2B-Decision-GGUF`, `bartowski/Qwen_Qwen3.5-*-GGUF` all declare Apache-2.0.
Check the cards again before redistributing anything.

Licenses of the models were checked again on 2026-12-12 against the Hugging Face model cards (read-only) and the
base models `Qwen/Qwen3.5-2B-Base`, `Qwen3.5-4B`, `Qwen3.5-0.8B`: all Apache-2.0.

## Status

Runs in production on one ARM machine, serving several local projects. The wire format of `POST /v1/systemone`
is frozen (additive changes only; a test guards it).

### Service tiers

Without `X-Service-Tier` nothing leaves the machine. Opt-in tiers, chosen by the caller (guide: [`docs/LIVELLI.md`](docs/LIVELLI.md)):
**urgent** (`X-Service-Tier: urgent`: Gemini/Jev within a time budget, then local; p95 0.39 s over 50 calls) and
**batch** (`POST /v1/systemone/batch`: a local queue emptied in a daily Colab T4 window, with a local fallback before
the deadline; 300 elements in 14.6 min of window). Secrets are stopped at the boundary; private data stays local.
Details and measurements: [`services/colab-elephant/README.md`](services/colab-elephant/README.md).

## Documentation

Italian: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md), [`docs/MODELS.md`](docs/MODELS.md),
[`docs/API.md`](docs/API.md), [`docs/OPERATIONS.md`](docs/OPERATIONS.md), [`docs/GATEWAY.md`](docs/GATEWAY.md),
[`docs/ROADMAP.md`](docs/ROADMAP.md); agent conventions in [`CLAUDE.md`](CLAUDE.md).

## License

MIT, see [`LICENSE`](LICENSE). Upstream components: llama.cpp (MIT), llama-swap (MIT). The decision-layer
semantics follow the public TypeSafe/Jev interface and the open reproductions GitHub30/OpenJev (MIT) and
chaoliangUNSW/Jev-Style (Apache-2.0).
