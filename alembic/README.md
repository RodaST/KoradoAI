# Alembic migrations for Korado

`init.sql` is the fresh-volume baseline. Alembic tracks incremental schema
changes layered on top.

## Bootstrapping an existing database

```
docker compose exec web alembic stamp 0001_baseline
docker compose exec web alembic upgrade head
```

The second command applies revisions past the baseline (e.g., the feedback
table and knowledge-graph seeds that are missing from databases whose
postgres volume was created before 2026-04-04).

## Adding a new migration

```
docker compose exec web alembic revision -m "add foo to bar"
```

Edit the generated file under `alembic/versions/`, then:

```
docker compose exec web alembic upgrade head
```

Also mirror the DDL into `init.sql` so fresh-volume boots end up at the same
schema without replaying history.
