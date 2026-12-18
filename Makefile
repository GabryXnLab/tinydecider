SHELL := /bin/bash
# Stesse porte/bind del compose: .env è opzionale.
-include .env
COMPOSE := docker compose
PY := python3

.DEFAULT_GOAL := help

BATCH_DEPLOY := services/colab-elephant/deploy
UNITS_DIR := $(HOME)/.config/systemd/user

.PHONY: batch-unit help render list pull pull-all up down restart logs ps health ui test eval bench shell export clean

help: ## Mostra questo aiuto
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

render: ## Rigenera config/rendered/llama-swap.yaml da config/models.yaml
	@$(PY) scripts/models.py render

list: ## Elenca i modelli del catalogo e se i pesi sono presenti
	@$(PY) scripts/models.py list

pull: ## Scarica un modello: make pull MODEL=qwen3.5-4b
	@$(PY) scripts/models.py pull $(MODEL)

pull-all: ## Scarica tutti i modelli del catalogo
	@$(PY) scripts/models.py pull-all

up: render ## Avvia lo stack (build + config aggiornata)
	@mkdir -p -m 0700 data/system-one
	@$(COMPOSE) up -d --build
	@echo "Router  : http://$${ROUTER_BIND:-127.0.0.1}:$${ROUTER_PORT:-11435}"
	@echo "SystemOne: http://$${SYSTEMONE_BIND:-127.0.0.1}:$${SYSTEMONE_PORT:-11436}"

down: ## Ferma e rimuove i container
	@$(COMPOSE) down

restart: ## Riavvia i container
	@$(COMPOSE) restart

logs: ## Segue i log di tutti i servizi
	@$(COMPOSE) logs -f --tail=100

ps: ## Stato dei container
	@$(COMPOSE) ps

health: ## Verifica salute di router, gateway e motore nativo
	@curl -fsS --max-time 5 http://127.0.0.1:$(or $(ROUTER_PORT),11435)/health && echo " <- llama-swap"
	@curl -fsS --max-time 5 http://127.0.0.1:$(or $(SYSTEMONE_PORT),11436)/health && echo " <- system-one"
	@$(COMPOSE) exec -T decision-engine curl -fsS --max-time 5 http://localhost:8080/health && echo " <- decision-engine"

ui: ## Stampa l'URL della web UI di llama-swap
	@echo "http://$${ROUTER_BIND:-127.0.0.1}:$${ROUTER_PORT:-11435}/ui"

test: ## Smoke test dell'endpoint System One
	@bash scripts/smoke-test.sh

eval: ## Accuratezza/latenza sul set etichettato: make eval MODELS=decider-2b,qwen3.5-4b
	@python3 scripts/eval.py --models $${MODELS:-decider-2b} --repeat $${REPEAT:-2} --verbose

bench: ## Benchmark concorrenza: make bench MODEL=decider-2b N=16 C=8
	@python3 scripts/bench.py --model $${MODEL:-decider-2b} --requests $${N:-16} --concurrency $${C:-8}

shell: ## Shell nel container llama-swap
	@$(COMPOSE) exec llama-swap sh

export: ## Crea un tarball esportabile (senza i pesi)
	@tar --exclude='./models' --exclude='./config/rendered' --exclude='./.git' \
		-czf /tmp/ai-stack.tar.gz -C .. ai-stack
	@echo "Creato /tmp/ai-stack.tar.gz"

clean: ## Rimuove container, immagini buildate e config generata
	@$(COMPOSE) down --rmi local -v || true
	@rm -rf config/rendered/*

batch-unit: ## Copia le unità della finestra Colab in ~/.config/systemd/user (solo se diverse; non le abilita né le avvia)
	@mkdir -p $(UNITS_DIR); changed=0; \
	ora=$$(grep -m1 finestra_utc config/livelli.yaml | sed 's/.*"\([0-9][0-9]:[0-9][0-9]\)".*/\1/'); \
	for f in $(BATCH_DEPLOY)/*.service $(BATCH_DEPLOY)/*.timer; do \
	  tmp=$$(mktemp); sed "s/@FINESTRA_UTC@/$$ora/" $$f > $$tmp; dest=$(UNITS_DIR)/$$(basename $$f); \
	  if cmp -s $$tmp $$dest; then rm $$tmp; else install -m 644 $$tmp $$dest; rm $$tmp; echo "installata $$dest"; changed=1; fi; \
	done; \
	if [ $$changed = 1 ]; then systemctl --user daemon-reload; fi
