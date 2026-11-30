# Korado AI - Makefile for common operations
.PHONY: help build up down restart logs shell test clean migrate create-admin prune-traces smoke knowledge report quality timers fetch health notify-test

# Colors
BLUE := \033[0;34m
GREEN := \033[0;32m
YELLOW := \033[1;33m
RED := \033[0;31m
NC := \033[0m

.DEFAULT_GOAL := help

help: ## Display help
	@echo "$(BLUE)Korado AI - Commands$(NC)"
	@awk 'BEGIN {FS = ":.*##"} /^[a-zA-Z_-]+:.*?##/ { printf "  $(GREEN)%-15s$(NC) %s\n", $$1, $$2 }' $(MAKEFILE_LIST)

build: ## Build Docker images
	docker compose build

up: ## Start all services
	@echo "$(GREEN)Starting services...$(NC)"
	docker compose up -d
	@echo "  Web: http://localhost:8000"

down: ## Stop all services
	docker compose down

restart: down up ## Restart services

logs: ## Follow all logs
	docker compose logs -f

logs-web: ## Follow web logs
	docker compose logs -f web

logs-worker: ## Follow worker logs
	docker compose logs -f worker

shell: ## Shell in web container
	docker compose exec web bash

shell-db: ## PostgreSQL shell
	docker compose exec postgres psql -U korado -d korado

db-backup: ## Backup database
	@mkdir -p backups
	@BACKUP=backups/korado_$$(date +%Y%m%d_%H%M%S).sql; \
	docker compose exec -T postgres pg_dump -U korado korado > $$BACKUP; \
	echo "$(GREEN)Backup: $$BACKUP$(NC)"

db-restore: ## Restore from latest backup
	@LATEST=$$(ls -t backups/*.sql | head -1); \
	docker compose exec -T postgres psql -U korado korado < $$LATEST; \
	echo "$(GREEN)Restored from $$LATEST$(NC)"

test: ## Run the test suite inside the web container
	docker compose exec web python -m pytest tests/ -q

smoke: ## End-to-end check of login, approval and access control
	./scripts/smoke_auth.sh

migrate: ## Apply database migrations (read docs/DEPLOY.md first — trap on 0007)
	docker compose exec web alembic current
	docker compose exec web alembic upgrade head

create-admin: ## Create/promote an admin account: make create-admin EMAIL=you@example.com
	@test -n "$(EMAIL)" || { echo "$(RED)Set EMAIL=you@example.com$(NC)"; exit 1; }
	docker compose exec web python -m scripts.create_admin $(EMAIL)

knowledge: ## Rebuild summaries, topic cards and principles from the whole corpus (~1 USD)
	docker compose exec web python -m scripts.build_knowledge

report: ## Weekly usage report into data/reports/ (free)
	docker compose exec web python -m scripts.weekly_report

quality: ## Answer-quality check on 20 questions into data/reports/ (a few cents)
	docker compose exec web python -m scripts.eval_faithfulness --sample 20 --save

timers: ## Install + enable health (15 min), weekly report (Mon 07:30) and episode fetch (Wed 08:00) timers
	mkdir -p $(HOME)/.config/systemd/user
	cp deploy/systemd/korado-*.service deploy/systemd/korado-*.timer $(HOME)/.config/systemd/user/
	systemctl --user daemon-reload
	systemctl --user enable --now korado-health.timer korado-weekly.timer korado-fetch.timer
	systemctl --user list-timers | grep korado

fetch: ## Fetch new Explora episodes from the HRT feed and queue them
	docker compose exec -T web python -m scripts.fetch_episodes

prune-traces: ## Delete query traces older than 90 days (retention policy)
	docker compose exec -T postgres psql -U korado -d korado \
	-c "DELETE FROM query_traces WHERE created_at < NOW() - INTERVAL '90 days';"

status: ## Check system health (database, Redis, worker, queue length)
	@curl -s http://localhost:8000/health | jq .

health: ## Run the health check now: restarts only failing services, notifies
	./scripts/healthcheck.sh

notify-test: ## Send a test notification (desktop + phone if NTFY_TOPIC is set in .env)
	bash -c '. scripts/notify.sh && korado_notify "Probna obavijest iz Korada."'

clean: ## DESTRUCTIVE — remove containers AND volumes (deletes the database)
	@echo "$(RED)This deletes the postgres volume: every episode, transcript,"
	@echo "QA pair, embedding and user account. Re-ingesting is hours of"
	@echo "Whisper and LLM spend. Run 'make db-backup' first.$(NC)"
	@read -p "Type DELETE to confirm: " ans; [ "$$ans" = "DELETE" ] || { echo "Aborted."; exit 1; }
	docker compose down -v

rebuild: ## Rebuild images and restart, keeping all data
	docker compose build
	docker compose up -d
