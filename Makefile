# Targets used in the handout. Add your own `chaos` target (kill/pause containers during a workload and check G5).
ADMIN_TOKEN ?= dev
export ADMIN_TOKEN

up:
	docker compose up -d --build --scale app=3

down:
	docker compose down -v

test:
	docker build -t mytests tests/
	docker run --rm --add-host=host.docker.internal:host-gateway -e BASE_URL=http://host.docker.internal:8080 -e SEED=1 -e ADMIN_TOKEN=$(ADMIN_TOKEN) mytests

durability:
	python3 tests/test_durability.py

.PHONY: up down test durability
