# Quick Reference

## Start / stop

```bash
docker compose up -d          # start all services
docker compose down           # stop all services
docker compose build web      # rebuild after code changes
docker compose logs -f web    # tail web logs
docker compose logs -f worker # tail worker logs
```

## Ingest a new episode

```bash
# Drop MP3 into ./data/audio/, then trigger ingestion:
curl -X POST http://localhost:8000/ingest \
  -H "X-Admin-Token: $ADMIN_TOKEN"

# Or ingest a specific file:
curl -X POST http://localhost:8000/audio/ingest \
  -H "Content-Type: application/json" \
  -H "X-Admin-Token: $ADMIN_TOKEN" \
  -d '{"filename": "episode_42.mp3"}'
```

## Ask Korado a question

```bash
curl -X POST http://localhost:8000/ask \
  -H "Content-Type: application/json" \
  -d '{"question": "Što misliš o artificijnoj inteligenciji?"}'
```

## Rebuild the vector index

```bash
curl -X POST http://localhost:8000/reindex \
  -H "X-Admin-Token: $ADMIN_TOKEN" \
  -d '{}'
```

## Check system health (AI agent)

```bash
curl -H "X-Admin-Token: $ADMIN_TOKEN" http://localhost:8000/agents/monitor
```

## Debug a problem (AI agent)

```bash
curl -X POST http://localhost:8000/agents/debug \
  -H "Content-Type: application/json" \
  -H "X-Admin-Token: $ADMIN_TOKEN" \
  -d '{"issue": "worker is stuck on transcription"}'
```

## Code review (AI agent)

```bash
curl -X POST http://localhost:8000/agents/code \
  -H "Content-Type: application/json" \
  -H "X-Admin-Token: $ADMIN_TOKEN" \
  -d '{"task": "review rag.py retrieval quality", "file_path": "rag.py"}'
```

## Check ingestion status

```bash
curl http://localhost:8000/admin/status

# Watch live (SSE):
curl -N http://localhost:8000/admin/stream
```

## Database

```bash
docker compose exec postgres psql -U korado -d korado

-- Useful queries:
SELECT status, COUNT(*) FROM episodes GROUP BY status;
SELECT COUNT(*) FROM qa_pairs WHERE embedding IS NOT NULL;
SELECT speaker_filtered, COUNT(*) FROM episodes GROUP BY speaker_filtered;
```

## Redis

```bash
docker compose exec redis redis-cli

LRANGE korado:app_logs 0 20   -- recent app logs
LLEN korado                   -- job queue depth
```

## URLs

| Service | URL |
|---|---|
| Chat (ask Korado) | http://localhost:8000 |
| Ingest UI | http://localhost:8000/ingest.html |
| Admin UI | http://localhost:8000/admin.html |
| API docs (Swagger) | http://localhost:8000/docs |
| Grafana | http://localhost:3000 (admin / admin) |
| Prometheus | http://localhost:9090 |
