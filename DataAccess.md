# Looking inside the data stores

How to open Postgres, SQLite, Redis and Qdrant while the demo runs, so you can see what the agents wrote.

## Which store holds what

| Store | When | What's in it |
|---|---|---|
| SQLite (`shop.db`) | `make dev`, everything in one process | the same tables as Postgres |
| Postgres + pgvector | `docker compose up` | customers, orders, charges, requests, session store, audit, cost, uploads |
| Redis | `docker compose up` (`make dev` uses an in-memory fake) | live agent trace, idempotency keys, rate limits |
| Qdrant | `docker compose up` | policy vectors and uploaded-document vectors |

## Connection details

| Store | Host from your laptop | Host from another container | Port | Login | Database |
|---|---|---|---|---|---|
| Postgres | `localhost` | `postgres` | 5432 | `shop` / `shop` | `shop` |
| Redis | `localhost` | `redis` | 6379 | none | 0 |
| Qdrant | `localhost` | `qdrant` | 6333 | none | — |
| SQLite | the file `shop.db` in the project folder | — | — | — | — |

The "from another container" column matters for pgAdmin and Redis Insight below: they run inside Docker, so for them `localhost` is the container itself.

## Browser UIs (in Docker)

Two optional containers are in `docker-compose.yml` under the `tools` profile. They don't start with a plain `docker compose up`.

```bash
docker compose up -d                                   # the app, if it isn't running yet
docker compose --profile tools up -d pgadmin redisinsight
```

Give them a minute the first time; both download and set themselves up.

### Postgres: pgAdmin at http://localhost:5050

1. Log in with `admin@example.com` / `admin`.
2. Right-click **Servers → Register → Server**.
3. **General** tab: name it `demoshop`.
4. **Connection** tab: host `postgres`, port `5432`, database `shop`, username `shop`, password `shop`. Tick "Save password".
5. Open **demoshop → Databases → shop → Schemas → public → Tables**. Right-click a table → **View/Edit Data → All Rows**, or open **Tools → Query Tool** and write SQL.

### Redis: Redis Insight at http://localhost:5540

1. Accept the terms on first start.
2. **Add Redis database → Connection settings**: host `redis`, port `6379`, no password.
3. Open it. The trace for each chat session is a stream named `trace:<session_id>`; click it to page through the events the UI shows live.

### Qdrant: built-in dashboard at http://localhost:6333/dashboard

Nothing to install. **Collections** lists `store_policies` and one `docs__<index>` per uploaded index; **Visualize** plots the vectors.

To stop the UIs: `docker compose --profile tools stop pgadmin redisinsight`.

## Desktop apps (no Docker changes)

Use `localhost` here, since these run on your laptop.

- **DBeaver**, for both Postgres and SQLite: `brew install --cask dbeaver-community`. New connection → PostgreSQL, using the details above; or New connection → SQLite, then pick `shop.db`.
- **DB Browser for SQLite**: `brew install --cask db-browser-for-sqlite`, then **Open Database → shop.db**. The VS Code extension "SQLite Viewer" also works.
- **Redis Insight desktop**: `brew install --cask redis-insight`, then connect to `localhost:6379`.

On Windows or Linux, download the same apps from their websites.

## Command line

```bash
# Postgres
docker compose exec postgres psql -U shop shop
  \dt                                         -- list tables
  select id, kind, status, reason from service_requests order by created_at desc limit 10;
  \q

# SQLite (make dev)
sqlite3 shop.db
  .tables
  select role, substr(content, 1, 80) from conversation_messages order by id desc limit 10;
  .quit

# Redis
docker compose exec redis redis-cli
  keys trace:*                                # one stream per chat session
  xrange trace:<session_id> - + count 5       # the first five trace events
  keys idem:*                                 # writes that already ran once
  keys rl:*                                   # rate-limit counters, gone after a minute

# Qdrant
curl localhost:6333/collections
curl -X POST localhost:6333/collections/store_policies/points/scroll \
  -H 'Content-Type: application/json' -d '{"limit": 3, "with_payload": true}'
```

## Tables worth opening during the demo

| Table | Why |
|---|---|
| `service_requests` | every write the agents asked for, with the decision: `auto_approved`, `pending_approval`, `denied` |
| `audit_events` | who did what, including human approvals |
| `conversation_messages` | the session store: every user and agent message |
| `shared_state` | what one agent left for another in the same session |
| `cost_events` | model tokens and cost per call (empty in scripted mode) |
| `ingested_files` | uploads from the Documents tab: index, file, chunk count, held-back chunks |
| `doc_chunks`, `rag_chunks` | uploaded and policy chunks, only with `RAG_BACKEND=pgvector` |
| `customers`, `orders`, `charges`, `wallets` | the seeded store data |

With the LLM coordinator on, ADK adds its own `sessions` and `events` tables to the same database.

## When something doesn't connect

- **pgAdmin says "connection refused" on localhost.** Use host `postgres`, not `localhost`; see the second column above.
- **Port 5432 or 6379 already in use.** A local Postgres or Redis is running. Stop it (`brew services stop postgresql` / `brew services stop redis`) or change the left side of the port mapping in `docker-compose.yml`, for example `"5433:5432"`.
- **No `shop.db` file.** You're running in Docker, so the data is in Postgres. The SQLite file only exists after `make dev`.
- **Redis has no `trace:*` keys.** No one has chatted yet since Redis started. Send a message in the UI.
