"""RAG top-1 regression test.

Fails if more than `MAX_REGRESSION_RATIO` (default 10%) of captured fixture
questions retrieve a different top-1 QA than they did when the fixture was
captured. Refresh the fixture file intentionally with:

    docker compose exec web python -m scripts.capture_rag_regression_fixtures

Run locally:

    docker compose exec web python -m pytest tests/test_rag_regression.py -q
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app import rag as rag_mod


FIXTURE_PATH = Path(__file__).parent / "fixtures" / "rag_regression.json"
MAX_REGRESSION_RATIO = float(os.getenv("RAG_REGRESSION_MAX_RATIO", "0.10"))


def _load_fixtures():
    if not FIXTURE_PATH.exists():
        pytest.skip(f"No fixtures at {FIXTURE_PATH}; run capture_rag_regression_fixtures")
    data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    return data.get("fixtures", [])


def _retrieve_top1_qa(question: str) -> dict | None:
    q_vec = rag_mod._embed_texts([question], prefix="query")[0]
    cands = rag_mod._hybrid_search(question, q_vec, top_k=3, korado_only=True)
    qa = [c for c in cands if c.get("_source", "qa") == "qa"]
    if not qa:
        return None
    top = qa[0]
    return {"qa_id": int(top["id"]), "episode_id": int(top.get("episode_id") or 0)}


def test_rag_top1_regression_below_threshold():
    fixtures = _load_fixtures()
    if not fixtures:
        pytest.skip("Empty fixture file")

    mismatches = []
    for f in fixtures:
        current = _retrieve_top1_qa(f["question"])
        frozen = f["frozen_top1"]
        if not current or current["qa_id"] != frozen["qa_id"]:
            mismatches.append(
                {
                    "question": f["question"],
                    "frozen_qa_id": frozen["qa_id"],
                    "current_qa_id": current["qa_id"] if current else None,
                }
            )

    ratio = len(mismatches) / len(fixtures)
    assert ratio <= MAX_REGRESSION_RATIO, (
        f"{len(mismatches)}/{len(fixtures)} fixtures regressed "
        f"(ratio={ratio:.2%}, max={MAX_REGRESSION_RATIO:.0%}):\n"
        + json.dumps(mismatches[:10], indent=2, ensure_ascii=False)
    )
