# Быстрые команды для стенда. Всё, что делает docker, можно вызывать напрямую —
# здесь просто собраны типовые шаги, чтобы не держать их в голове.
#
#   make help        — что есть
#   make up          — собрать и поднять (одна машина)
#   make release TAG=v1.2.0 — тег + пуш (образы соберёт CI)
#   make backup      — дамп базы и артефактов в ./backups

SHELL := /bin/bash
COMPOSE := docker compose
COMPOSE_SPLIT_STORAGE := docker compose --env-file deploy/.env -f deploy/storage/docker-compose.yml
COMPOSE_SPLIT_EDGE := docker compose --env-file deploy/.env -f deploy/edge/docker-compose.yml
BACKUP_DIR ?= backups
TAG ?= $(shell git describe --tags --always --dirty 2>/dev/null || echo dev)

.PHONY: help build up down restart ps logs migrate backup restore release tag lint test

help:
	@echo "make build      — собрать образы data/api/web"
	@echo "make up         — поднять весь стенд (одна машина)"
	@echo "make down       — остановить"
	@echo "make ps         — статус контейнеров"
	@echo "make logs       — хвост логов всех сервисов"
	@echo "make migrate    — перенести старую SQLite в Postgres (legacy)"
	@echo "make backup     — дамп базы + артефакты в $(BACKUP_DIR)/"
	@echo "make restore F=backups/nnir-...dump — восстановить базу"
	@echo "make test       — go test и сборка фронта"
	@echo "make release TAG=v1.2.0 — тег и пуш (образы собирает CI)"
	@echo
	@echo "Разнесённый стенд:"
	@echo "  $(COMPOSE_SPLIT_STORAGE) up -d   — postgres + data"
	@echo "  $(COMPOSE_SPLIT_EDGE) up -d      — api + web + redis + nginx"

build:
	$(COMPOSE) build data api web

up:
	$(COMPOSE) up -d --build

down:
	$(COMPOSE) down

restart:
	$(COMPOSE) restart

ps:
	$(COMPOSE) ps

logs:
	$(COMPOSE) logs -f --tail=100

migrate:
	$(COMPOSE) run --rm -T -v it_api-data:/legacy:ro data \
		nnir-migrate -sqlite /legacy/data.db -posters /legacy/posters -media /srv/media

backup:
	./deploy/scripts/backup.sh "$(BACKUP_DIR)"

restore:
	@test -n "$(F)" || (echo "укажите файл: make restore F=backups/nnir-2026-12-02.dump"; exit 1)
	@cat "$(F)" | docker exec -i nnir-postgres pg_restore -U $${NNIR_PG_USER:-nnir} -d $${NNIR_PG_DB:-nnir} --clean --if-exists

tag:
	@test -n "$(TAG)" || (echo "укажите тег: make tag TAG=v1.2.0"; exit 1)
	git tag -a "$(TAG)" -m "release $(TAG)"

release: test tag
	@test -n "$(TAG)" || (echo "укажите тег: make release TAG=v1.2.0"; exit 1)
	git push origin HEAD --tags
	@echo "тег $(TAG) отправлен: CI соберёт и запушит образы в ghcr.io"

test:
	cd data && go test ./...
	cd site && npx ng build
