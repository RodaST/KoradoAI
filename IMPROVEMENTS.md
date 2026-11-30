# Korado AI — Combined Improvement Backlog

Single source of truth, merging two reviews:

- **Hardening review (2026-06-24)** — security / correctness / ops / legal. Finding IDs **F#**.
- **AI architecture review (2026-06-27)** — retrieval, reasoning, product capability. IDs **A#**.

Overlapping findings from the two reviews have been merged into one entry (the
F-ID is kept and the A-perspective folded in). Capability items with no F-equivalent
get new A-IDs.

---

## ✅ Applied

### 2026-06-27 (AI architecture session)
| ID | Change | File(s) |
|----|--------|---------|
| A0a | **RRF segment-key bug.** `_hybrid_search` wrote segment fusion scores under key `("seg", id)` but read them back under the candidate's real `_source="segment"`, so every segment scored 0 and sorted last — the 25% segment retriever was dead. Unified key derivation via one `_rid()` helper. | `app/rag.py` |
| A0b | **Rerank ID-collision bug.** Post-rerank remap keyed candidates by bare `id`; `qa_pairs` and `segment_chunks` both start at 1, so a QA and a segment with the same id mapped to each other. Now keyed by `(source, id)`. | `app/rag.py` |
| A3 | **EvidenceObject.** Typed `Evidence` dataclass; `_build_factual_context` now flows context blocks + citations through it. Citations gained `episode_id`, `source_type`, timestamp, rerank score, and a `confidence` label. | `app/evidence.py`, `app/rag.py` |
| A2 | **KG → retrieval (GraphRAG v1).** Query → entity linking → KG-relevant episodes → entity-anchored QA injected into the pool before MMR + entity/`kg_boost` annotations on evidence. Flag-gated `ENABLE_KG_EXPANSION`. | `app/kg_retrieval.py`, `app/rag.py` |
| A1 | **Embedding upgrade → BGE-M3 (1024d). ✅** All 6 vector columns re-embedded to 1024d (0 NULLs), model-aware prefixing (BGE = symmetric), answer-cache `v3→v4`, `.env`+compose set to BGE-M3, Alembic `0007`. Resumable migration script (survived an OOM mid-run). Verified end-to-end: `/health` 200, paraphrased query top_sim 0.68, no dim errors. | `app/rag.py`, `.env`, `docker-compose.yml`, `alembic/.../0007_*`, `scripts/migrate_embeddings_bge_m3.py` |
| F18 | **Standardized vector indexes on HNSW** — rebuilt `segment_chunks` as HNSW (was ivfflat `lists=50`) during the A1 reindex. | `scripts/migrate_embeddings_bge_m3.py` |
| F21a | **Web `--workers 2 → 1`** so BGE-M3 (~2.2GB) loads once, not twice (2 workers OOM'd this 15GB host). Full F21 hardening still pending. | `docker-compose.yml` |
| — | Captured 50 regression fixtures (the test was silently skipping — no baseline existed). | `tests/fixtures/rag_regression.json` |
| F5 | **Path-traversal guard** in `/audio/ingest`: only a bare filename resolving directly inside `audio_dir` is accepted (`../../…` rejected). | `app/main.py` |
| F10 | **Thread-pool leak** fixed: replaced per-request `ThreadPoolExecutor(max_workers=1)` (never shut down) with one shared module-level `_BG_POOL`. | `app/rag.py` |
| F11a | Deprecated `req.dict()` → `model_dump()`. (on_event→lifespan still pending — needs a startup test.) | `app/main.py` |
| A8a | **KG linking v2:** index transcript surface forms from `entity_mentions` + a conservative prefix-stem fallback (≥5-char names) so Croatian declensions ("Tesli"→Tesla, "Hrvatskoj"→Hrvatska) link without a lemmatizer. | `app/kg_retrieval.py` |
| F12a | Added `pytest` to `requirements.txt` so the regression test can run in-container. | `requirements.txt` |
| F12b | **Unit tests** (17, passing) for `_decide_answer_mode`, `_classify_query_intent`, `_validate_answer`, `Evidence`, KG linking — **plus** a self-supervised **retrieval-metrics harness** (Recall@k / MRR / nDCG / segment-representation). Metrics run is staged until the BGE-M3 re-embed completes. | `tests/test_rag_units.py`, `scripts/eval_retrieval.py` |
| F22a | **Prometheus cardinality:** label by matched route *template* (`/kg/entities/{entity_id}`) instead of raw path; 404s collapse to `"unmatched"`. (Multiprocess-registry under `--workers 2` still pending.) | `app/main.py` |
| A10a | **Safe persona re-extract from the web.** `_embed_principles` now reuses the shared embedding model (was loading a 2nd BGE-M3 copy → OOM); `/admin/persona/build` runs in the background with a Redis single-flight lock, verifies embeddings (dim/NULL), and flushes the answer cache; new `/admin/persona/build/status` + UI polling. | `app/persona_extract.py`, `app/main.py`, `app/static/admin.html` |
| F8/F9-docs | **Reconciled `ARCHITECTURE.md`:** removed the deleted-`agentic_rag.py` Level-3 section, updated embeddings 384→1024 (BGE-M3), added `evidence.py`/`kg_retrieval.py`/`segment_chunks`, fixed index claims. | `ARCHITECTURE.md` |

### 2026-06-24 (hardening session)
| ID | Change | File(s) |
|----|--------|---------|
| F-cache | Reindex flush matched `qa:v2:*` but answers wrote `qa:v3:*` → stale answers cached. Now flushes `qa:v*`. | `app/worker.py` |
| F13 | `ask()` re-encoded every candidate on the hot path. Now reuses stored `qa_pairs.embedding` / `segment_chunks.embedding`. | `app/rag.py` |
| F16 | QA keyword search had no matching index (seq scan, tsvector recomputed per row). Added expression GIN index. | `alembic/.../0005_qa_fts_index.py` |
| F14 | `/ask/stream` fake-streamed a precomputed answer. Now streams real LLM tokens. | `app/rag.py`, `app/main.py` |
| F17 | `speaker_filtered=TRUE` set unconditionally while implying diarization. Added honest `episodes.diarization_applied`; `speaker_filtered` is now an explicit eligibility flag. | `app/ingest.py`, `app/database.py`, `app/main.py`, `alembic/.../0006_*` |

**Activation:** run `alembic upgrade head` (F16, F17, and now **0007** BGE-M3 dim resize for fresh DBs).

---

## 🔴 P0 — Security (do before any non-localhost exposure)

> Highest priority in the whole repo. None of the capability work below matters if these ship open.

- **F1 — Admin open by configuration.** `.env` `ALLOW_OPEN_ADMIN=true` + `require_admin` lets everyone reach `/ingest`, `/reindex`, `/admin/persona/*` (incl. DELETE), `/admin/health/recover/*`, and the agent-exec endpoints `/agents/{code,debug,monitor}`. **Fix:** remove the open-admin branch; require a strong `ADMIN_TOKEN`; UI sends `X-Admin-Token`; fail closed.
- **F2 — Live API keys on disk, mounted into containers.** Real `OPENAI/GROQ/ANTHROPIC` keys in `.env`; compose bind-mounts the whole repo (`./:/app`). **Fix:** rotate all three now; compose `secrets:`/vault; mount only `./app` + `./data`.
- **F3 — Datastores exposed with weak/default creds.** Postgres `5432` (`korado_secure_password`, also hardcoded default in `database.py`), Redis `6379` no-auth (unauth RQ queue ≈ RCE), Grafana `admin/admin`. **Fix:** drop `ports:` for pg/redis; secret-managed pg password; Redis `requirepass`; change Grafana.
- **F4 — No rate limiting / auth on cost endpoints.** `/ask`, `/ask/stream`, `/ask/agentic`, `/tts` (unbounded text → billing), `/kg/*`. **Fix:** Redis per-IP/session limits (`slowapi`); hard length caps; concurrency semaphore around LLM calls.
- **F5 — Path traversal in audio ingest. ✅ DONE** (2026-06-27, see Applied). `Path(filename).name` + parent-dir assertion now reject `../` escapes.
- **F6 — Internal error strings returned to clients.** Pervasive `HTTPException(500, str(e))` / `{'error': str(e)}`. **Fix:** log with correlation ID; return generic message.
- **F7 — Client-controlled session memory.** Client UUID used directly as Redis/`query_traces` key, no principal binding. **Fix:** treat as low-trust; bind to an authenticated user if it holds anything sensitive.

---

## 🟠 P1 — AI capability (the architecture roadmap)

- **A14 — Reduce generation hallucination (grounding prompt). ⭐ TOP OPEN LEVER.** The faithfulness eval (n=12) found **hallucination_rate 0.333 / faithfulness 0.738**: retrieval is solved (0 no-context) but the generator **over-extrapolates beyond the evidence** — adds interpretation/analysis/speculation the sources don't support. **Fix:** tighten the grounded `_korado_answer_system_prompt` to forbid unsupported claims and prefer "to nisam izravno obradio" over elaboration; re-run `scripts/eval_faithfulness.py` to confirm the drop. **Tradeoff:** more faithful but more conservative voice (product decision). *S / +++ (directly attacks the measured weakness).*

> Net-new from the 2026-06-27 review. A1–A3 done above; rest below.

- **A4 — Real query planner.** Today `_classify_query_intent` is keyword matching and every query runs the same pipeline. **Plan:** one cheap structured-output call (Haiku) returns `{intent, retrievers[], filters, needs_graph, needs_history}`; skip retrievers the plan doesn't select. *M / ++.*
- **A5 — Reranker. ✅ ADOPTED bge-reranker-v2-m3, measured 2026-06-27.** The `rerank_score: null` was just `ENABLE_RERANK=false` in `.env`. Measured on the paraphrase eval (n=30): no-rerank **0.936 MRR**; mmarco **regresses** to 0.917 (kept off); **bge-reranker-v2-m3 improves to 0.967 MRR / 0.967 recall@5 (+3.4 pts)** and loads fine alongside BGE-M3 (did NOT OOM — an earlier empty result was just the 2.2GB download still running). Shipped: `ENABLE_RERANK=true`, `RERANK_MODEL=BAAI/bge-reranker-v2-m3`, **reorder-only thresholds** (`HARD_CUTOFF`/`MIN_SCORE` = -1000) in `.env` + compose. **Remaining:** tune drop-thresholds for its score scale to restore FAST_FAIL (currently reorder-only); confirm the live MMR-then-rerank pool size captures the full eval gain (eval reranked a 20-pool; live reranks MMR's TOP_K=5). *S.*
- **A6 — Segment representation in the rerank pool.** A0a revived segment scoring, but QA volume + RRF weights (QA 0.55 + keyword 0.20 stacking vs segment 0.25) still truncate segments before they reach the reranker. Guarantee top-N segments a slot, or rebalance weights. **Gated on A7-eval.** *S / ++.*
- **A8 — KG linking v2. 🟡 PARTIAL** (2026-06-27). Surface-form indexing + prefix-stem fallback now link simple declensions ("Tesli"→Tesla). **Remaining:** consonant-mutation cases ("Amerika"→"Americi") and ≤4-char entities ("Kina"/"EU") still need a real lemmatizer (classla) or an alias table; optionally blend `kg_boost` into final ranking (gated on eval). *S / +.*
- **A9 — Prompt-cache. 🔵 ANALYZED, deferred (low ROI as-is), 2026-06-27.** The system prompt is **query-dependent** (`_persona_block(query_vec)` selects principles by similarity per query) and the variable persona sits *before* the stable rules — so there's no cacheable stable prefix and caching would near-zero-hit. Repeats are already served by the answer cache (qa:v4), and the model is Haiku (cheap). **To make it worth doing:** restructure `_korado_answer_system_prompt` so stable identity+rules form a cached prefix and the per-query persona is appended last, then add `cache_control`. *M / +.*
- **A10 — Embedding-version hygiene.** Now that embeddings are model-specific and re-embeddable, record the producing model on each vector source and refuse cross-model mixing (prevents the 384-vs-1024 class of bug). *S / +.*

---

## 🟠 P1 — RAG / functionality (deferred, merged)

- **F8/F9 + A11 — Decompose `rag.py` (2,463 lines, ~550-line `ask()`).** Split into `retrieval/ planning/ evidence/ generation/ memory/` behind a `RAGPipeline` orchestrator. Reconcile `ARCHITECTURE.md` (references deleted `agentic_rag.py`, wrong line counts, wrong index claims). *L / ++.*
- **F12 + A7 — Tests **and** eval harness. 🟡 PARTIAL** (2026-06-27). Done: `pytest` in deps, 17 passing unit tests (`_decide_answer_mode`, `_classify_query_intent`, `_validate_answer`, `Evidence`, KG linking), and the self-supervised metrics harness (`scripts/eval_retrieval.py`: Recall@k / MRR / nDCG / segment-representation). **Remaining:** run the metrics post-migration to baseline BGE-M3; add live RRF-fusion + `_candidate_vectors` parity integration tests; faithfulness/citation-accuracy/cost metrics; wire into CI. **Gates A1/A5/A6.** *M / ++.* **✅ Faithfulness eval shipped (2026-06-27)** — `scripts/eval_faithfulness.py` mirrors the grounded ask() path and LLM-judges (question, context, answer): faithfulness, relevance, hallucination_rate, no_context_rate, + worst-offender verdicts. **Baseline (n=12): faithfulness 0.738, relevance 0.821, hallucination_rate 0.333, no_context 0.0.** Decisive finding: retrieval is solved (0 no-context) but the **generator over-extrapolates beyond the evidence** (~1/3 of answers) — a *prompt* problem, not retrieval. **Next:** tighten the grounded system prompt to suppress unsupported interpretation, re-measure (the eval now gates it). This is the highest-value open lever.

**🟡 Paraphrase mode shipped (2026-06-27).** `scripts/eval_retrieval.py` now supports `--paraphrase` (LLM-reworded queries, cached to `tests/fixtures/paraphrase_cache.json`) and `--rerank`. Verbatim still saturates at 1.0; **paraphrase gives a real signal: BGE-M3 recall@5 = 0.933, MRR = 0.936** (n=30) — and it's what proved mmarco rerank regresses (A5). `seg_repr@5 = 0.0` corroborates A6 (segments never reach top-5). **Remaining:** larger sample + held-out set, faithfulness/citation/cost metrics, CI wiring.
- **F17-remainder + A-provenance — Diarization honesty.** F17 added the honest column; the outstanding half is provisioning a real `HF_TOKEN` so diarization actually runs (0/33 today) — until then the "Korado's voice only" claim is unenforced and the grounded prompt over-promises. *S–M / ++.*
- **F-HyDE — HyDE is a silent no-op on the active backend.** `_expand_query_with_hyde` returns the question unchanged unless `LLM_BACKEND=ollama`; with the `anthropic` backend `ENABLE_HYDE=true` does nothing. **Plan:** implement for anthropic/openai or document as Ollama-only; measure lift before defaulting on. *S / +.*
- **F15 — Contextual-enrichment cost scales with corpus.** `_contextual_enrich` makes one Haiku call per chunk at index build; a full reindex re-enriches everything. **Plan:** cache by chunk content-hash; batch; make full-corpus enrichment opt-in. *M / +.*

---

## 🟡 P2 — Database / performance

- **F18 + A1-index — Standardize vector indexes. ✅ DONE** (2026-06-27). All embedding columns now HNSW (`segment_chunks` switched from ivfflat during the A1 reindex).
- **A12 — Service / repository layer.** Raw psycopg2 + inline SQL in `main.py`/`rag.py`; the SQLAlchemy + Alembic already in `requirements.txt` are unused for the data plane. Introduce repositories; prerequisite for multi-tenancy. *L / +.*
- **A13 — Config consolidation.** One `settings.py` (pydantic-settings); kill the model/threshold default drift between `docker-compose.yml` and Python fallbacks. *S / +.*
- **F19 — No data lifecycle for logs.** `query_traces`, `feedback`, `unanswered_questions`, `system_metrics` grow unbounded. **Plan:** time-partition / scheduled purge; documented retention (ties to F23). *M / +.*
- **F22 — Prometheus labels. 🟡 PARTIAL** (2026-06-27). Route-template labelling done (cardinality bounded). **Remaining:** multiprocess registry under `--workers 2` (default registry still diverges per worker) — needs `PROMETHEUS_MULTIPROC_DIR` + the multiprocess collector in `/metrics`. *S / +.*

---

## 🟡 P2 — DevOps / code quality

- **F21 — Container hardening. 🟡 PARTIAL** (2026-06-27). Web dropped to `--workers 1` so BGE-M3 loads once (the OOM that killed the migration twice would also hit serving). **Remaining:** non-root `USER`, pin base image + lockfile, `mem_limit`/`cpus`, and a shared model-serving process (model still loads in both web and worker).
- **F10 — Thread-pool leak. ✅ DONE** (2026-06-27). Shared module-level `_BG_POOL` replaces the per-request executors.
- **F11 — Deprecated FastAPI APIs. 🟡 PARTIAL.** `req.dict()`→`model_dump()` done; `@app.on_event("startup")` → lifespan still pending (needs a startup test, deferred until containers can be safely restarted).
- **F24 — Repo junk.** Untracked files named from a broken heredoc (`"\n  sudo mv …"`), `Makefile.old`, committed `backup_*/yt_hr_transcripts.db`. Clean up; verify the broken `sudo` script never ran.

---

## 🟠 P1 — Business / legal

- **F23 — Personality likeness & GDPR.** Product answers "as Korado" (a real, named person), clones his voice (ElevenLabs), and persists all Q&A with no consent / retention / deletion path, in an EU context. **Plan:** documented likeness + voice license; privacy notice + lawful basis; retention limits + DSAR/delete tooling; assess biometric-adjacent consent for voice cloning. **Blocking for any public launch.**

---

## Suggested order of execution

1. **F1–F3** — lock admin, rotate keys, close datastore ports. Hours; unblocks everything.
2. **F4, F5, F6** — rate limits, path-traversal guard, error hygiene. Same day.
3. **Finish A1** — recreate `web`/`worker` on BGE-M3 env, re-capture fixtures, verify; fold **F18** (HNSW on `segment_chunks`) into the in-flight reindex.
4. **F12 + A7 eval harness** — unblocks safe iteration on A5/A6 and proves the A1 quality gain.
5. **A5, A6, A4** — reranker, segment rebalance, planner (measured against #4).
6. **F-HyDE, A8, A9** — backend HyDE, KG linking v2, prompt caching.
7. **F23** — legal basis (parallel track, blocking for public launch).
8. **F8/F9+A11 decompose, A12 repo layer, A13 config** — structural, as capacity allows.
9. **F15, F19, F21, F22, F10, F11, F24** — ops/quality, ongoing.
