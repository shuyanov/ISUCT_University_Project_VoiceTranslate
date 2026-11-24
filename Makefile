.PHONY: swagger

swagger: docs/openapi.yaml
	@echo "Откройте http://localhost:8080 после запуска Swagger UI. Для остановки нажмите Ctrl+C."
	docker run --rm \
		-p 127.0.0.1:8080:8080 \
		-v "$(CURDIR)/docs/openapi.yaml:/spec/openapi.yaml:ro" \
		-e SWAGGER_JSON=/spec/openapi.yaml \
		docker.swagger.io/swaggerapi/swagger-ui
