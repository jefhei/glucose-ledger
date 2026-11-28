PY ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)
STACK_DIR ?= deploy
STACK_ENV ?= $(HOME)/glucose/secret.env
STACK_COMPOSE ?= deploy/docker-compose.yml
STACK_PROJECT ?= glucose-ledger
STACK_ARGS = --secret-env $(STACK_ENV) --compose-file $(STACK_COMPOSE) --project $(STACK_PROJECT)

.PHONY: verify lint test authcheck stack-up stack-down stack-status stack-cycle backup drill sync status

verify: lint test

lint:
	@(command -v ruff >/dev/null 2>&1 && ruff check . || $(PY) -m ruff check .) && echo "lint: clean"

test:
	@$(PY) -m pytest

authcheck:
	@PYTHONPATH=src $(PY) -m glucoseledger.authprobe

stack-up:
	@PYTHONPATH=src $(PY) -m glucoseledger.stackctl up $(STACK_ARGS)

stack-down:
	@PYTHONPATH=src $(PY) -m glucoseledger.stackctl down $(STACK_ARGS)

stack-status:
	@PYTHONPATH=src $(PY) -m glucoseledger.stackctl status $(STACK_ARGS)

# Destroys uptime, never data: stops the containers, starts them again, and asserts the
# entry count and the auth contract are unchanged. Never passes `-v` to down.
stack-cycle:
	@PYTHONPATH=src $(PY) -m glucoseledger.stackctl cycle $(STACK_ARGS)

backup:
	@bash scripts/backup.sh

drill:
	@bash scripts/restore_drill.sh

sync:
	@$(PY) -m glucoseledger sync

status:
	@$(PY) -m glucoseledger status
