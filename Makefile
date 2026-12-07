.PHONY: up down test lint audit secrets eval media clean

up:            ## start PostgreSQL, the agent worker, the review UI and the demo inbox
	docker compose up -d --build

down:
	docker compose down

test:          ## full test suite against a real PostgreSQL (separate test database)
	docker compose --profile test run --rm --build tests

lint:          ## ruff + mypy --strict
	docker compose --profile test run --rm --no-deps tests sh -c "ruff format --check . && ruff check . && mypy"

eval:          ## score the agent on eval/cases.yaml (writes eval/report.md and report.json)
	docker compose --profile test run --rm --no-deps --user "$(shell id -u)" -v "$(PWD)/eval:/app/eval" tests hitl eval

audit:         ## known-vulnerability scan of the locked runtime dependencies
	docker compose --profile test run --rm --no-deps tests sh -c \
	  "uv export --no-dev --extra mailsink --no-emit-project --format requirements-txt > /tmp/r.txt && pip-audit --strict --require-hashes --disable-pip -r /tmp/r.txt"

secrets:       ## gitleaks over the whole git history
	docker run --rm -v "$(PWD):/repo" zricethezav/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f git /repo --redact --verbose

media:         ## re-capture docs/portfolio screenshots and the demo GIF
	./scripts/capture_media.sh

clean:         ## remove containers AND volumes (deletes all requests and the audit log)
	docker compose --profile test down -v
