.PHONY: install dev test evals up down mesh api-split
URLS = BILLING_MCP_URL=http://127.0.0.1:8101 ORDERS_MCP_URL=http://127.0.0.1:8102 \
       SERVICE_MCP_URL=http://127.0.0.1:8103 KNOWLEDGE_MCP_URL=http://127.0.0.1:8104 \
       BILLING_AGENT_URL=http://127.0.0.1:8201 ORDERS_AGENT_URL=http://127.0.0.1:8202 \
       SERVICE_AGENT_URL=http://127.0.0.1:8203 KNOWLEDGE_AGENT_URL=http://127.0.0.1:8204
install:     ## dependencies
	pip install -r requirements-dev.txt
dev:         ## one process: API + coordinator + 4 agents + 4 MCP servers, SQLite, fakeredis, Qdrant in memory
	uvicorn app.main:app --reload --port 8000
test:
	pytest -q
evals:       ## golden-set evaluation against the in-process app
	python -m app.evals
up:          ## the whole diagram in containers
	cp -n .env.example .env || true
	docker compose up --build
down:
	docker compose down -v
mesh:        ## the 8 services as real HTTP services on 8101-8104 / 8201-8204 (needs REDIS_URL for a shared trace)
	python -m app.serve all
api-split:   ## the API pointing at `make mesh`
	$(URLS) uvicorn app.main:app --port 8000
