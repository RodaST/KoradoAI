# Korado AI - Makefile for common operations
.PHONY: help build up down restart logs shell test clean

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
@echo "  Grafana: http://localhost:3000"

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

status: ## Check system health
@curl -s http://localhost:8000/health | jq .

clean: ## Remove containers and volumes
docker compose down -v

rebuild: clean build up ## Full rebuild
