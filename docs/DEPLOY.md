# Deployment runbook

How to bring Korado up as a multi-user service, and the traps that will bite if
you skip a step. Written for the home-server + tunnel setup; the same steps work
on a VPS with a different tunnel service at the end.

---

## 1. Migration traps — read before touching a database

### Trap A: `alembic upgrade head` destroys embeddings on an old database

Revision `0007_bge_m3_embeddings` **nulls every embedding column** and relies on
`scripts/migrate_embeddings_bge_m3.py` to re-embed afterwards. On a database
where that script has already run (embeddings are `vector(1024)` and populated),
running the revision wipes the retrieval index — a multi-hour re-embed to
recover.

Check before upgrading:

```bash
docker compose exec -T postgres psql -U korado -d korado -tc \
  "SELECT format_type(atttypid, atttypmod) FROM pg_attribute
    WHERE attrelid='qa_pairs'::regclass AND attname='embedding';"
docker compose exec -T postgres psql -U korado -d korado -tc \
  "SELECT count(embedding) FROM qa_pairs;"
```

`vector(1024)` with a non-zero count means the work is done — mark the revision
as applied instead of running it:

```bash
docker compose exec web alembic stamp 0007_bge_m3_embeddings
docker compose exec web alembic upgrade head
```

### Trap B: a fresh database was broken before `0008`

`query_traces` and `episode_summaries` existed only in
`scripts/migrations/20260405_add_summaries_traces.sql`, outside the Alembic
chain, and three `feedback` columns the code writes existed only because someone
ALTERed the dev database by hand. `0008_users_auth_history` folds all of that
into the chain, so a fresh database now works. Nothing to do — just don't
re-introduce out-of-band SQL.

### Fresh database

```bash
docker compose up -d postgres          # init.sql runs on first boot
docker compose exec web alembic stamp 0001_baseline
docker compose exec web alembic upgrade head
```

### Existing database

```bash
docker compose exec web alembic current    # see Trap A if this says 0006
docker compose exec web alembic upgrade head
```

---

## 2. Secrets

`.env` is gitignored and must contain, at minimum:

| Variable | Purpose |
|---|---|
| `POSTGRES_PASSWORD` | database; compose refuses to start without it |
| `REDIS_PASSWORD` | Redis auth; also embedded in `REDIS_URL` |
| `GRAFANA_PASSWORD` | replaces the `admin`/`admin` default |
| `ADMIN_TOKEN` | `X-Admin-Token` for CLI/curl admin calls |
| `PUBLIC_ORIGIN` | public URL; the CSRF origin check compares against it |
| `COOKIE_SECURE` | `true` once served over HTTPS |
| `ASK_DAILY_LIMIT` / `TTS_DAILY_LIMIT` | per-user spend caps |
| provider keys | `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GROQ_API_KEY`, `ELEVENLABS_API_KEY`, `HF_TOKEN` |

**Changing `POSTGRES_PASSWORD` does not change the database password.** Postgres
only reads it at initdb. On an existing volume you must also run:

```bash
docker compose exec -T postgres psql -U korado -d korado \
  -c "ALTER USER korado WITH PASSWORD 'new-password';"
```

Set a hard spend limit in the Anthropic, OpenAI and ElevenLabs consoles as well.
The in-app quotas are the first line of defence, not the last.

---

### Upgrading an existing deployment: model cache ownership

The image now runs as a non-root user and the Hugging Face cache moved from
`/root/.cache/huggingface` to `/home/app/.cache/huggingface`. The named volume
follows, but its files still belong to root, so the app can read the models and
cannot write new ones. Fix it once:

```bash
docker compose run --rm --user root --entrypoint sh web \
  -c 'chown -R 10001:10001 /home/app/.cache/huggingface'
```

Symptom if you skip it: `Permission denied` warnings from `huggingface_hub`
during startup. Existing models still load, so it is easy to miss until a
download fails.

---

## 3. First administrator

Admin pages are admin-gated, so the first account is created from the shell:

```bash
docker compose exec web python -m scripts.create_admin you@example.com
```

Re-running it for an existing address promotes that account to approved admin —
that is the lockout recovery path.

---

## 4. Access model

- Anyone may register. New accounts land in `pending` and **cannot chat**.
- An admin approves them under **Korisnici** in `/admin.html`.
- An invite code (generated on the same screen) skips approval — the account is
  active immediately.
- Blocking a user revokes their live sessions on the spot; role and status
  changes do the same, so the user has to log in again.

---

## 5. Going public with Tailscale Funnel

Chosen because it gives a stable HTTPS hostname without buying a domain.
Cloudflare Tunnel is the alternative and requires a domain in a Cloudflare
account; swapping to it later changes only this section.

```bash
# on the host
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
sudo tailscale funnel 8000
sudo tailscale funnel status      # prints https://<host>.<tailnet>.ts.net
```

Then, in `.env`:

```
PUBLIC_ORIGIN=https://<host>.<tailnet>.ts.net
COOKIE_SECURE=true
TRUST_PROXY_HEADERS=true
```

and `docker compose up -d web` to apply. `TRUST_PROXY_HEADERS` makes the rate
limiter read `X-Forwarded-For`; leave it `false` when nothing is proxying, or
clients can spoof their address and bypass per-IP login throttling.

Ports: only `8000` is published, and only on `127.0.0.1`. Postgres, Redis,
Prometheus and Grafana are not reachable from the network. Verify from another
machine:

```bash
nmap -Pn -p 3000,5432,6379,8000,9090 <host-lan-ip>
```

---

## 6. Data retention

`query_traces` grows with every question. Prune monthly:

```bash
docker compose exec -T postgres psql -U korado -d korado \
  -c "DELETE FROM query_traces WHERE created_at < NOW() - INTERVAL '90 days';"
```

Users delete individual conversations from the sidebar, and their whole account
from `/privacy.html`. Account deletion removes conversations, messages and query
traces, and anonymizes feedback (ratings are kept without the user link).

---

## 7. Still outstanding before a public launch

**Written consent from the person whose persona and voice the app reproduces.**
The system answers in a named individual's voice, using a clone of that voice,
over content attributed to them. That is a licensing and personality-rights
question that no amount of code resolves, and it is the one blocker that survives
everything in this document.
