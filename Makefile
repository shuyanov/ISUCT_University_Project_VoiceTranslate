.PHONY: swagger

swagger: docs/openapi.yaml
	@echo "Откройте http://localhost:8080 после запуска Swagger UI. Для остановки нажмите Ctrl+C."
	docker run --rm \
		-p 127.0.0.1:8080:8080 \
		-v "$(CURDIR)/docs/openapi.yaml:/spec/openapi.yaml:ro" \
		-e SWAGGER_JSON=/spec/openapi.yaml \
		docker.swagger.io/swaggerapi/swagger-ui

# Optional per-machine target variables (models and runtimes).
-include .runtime/api.mk

PYTHON ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)
.PHONY: api
api: export VOICECLONE_TOKENS ?= {"u1":"demo-anna","u2":"demo-ilya"}
api:
	$(PYTHON) -m app.status_api
