"""Unit tests for pure-logic RAG helpers (F12).

These exercise decision/validation/evidence logic that needs no corpus
embeddings, so they run fast and are safe during an embedding migration. The
retrieval *quality* metrics (Recall@k / MRR / nDCG) live in
`scripts/eval_retrieval.py` because they depend on the live vector index.
"""
from __future__ import annotations

import pytest

from app import rag
from app.evidence import Evidence, _seconds_to_hhmmss


# --- answer modes / cache ------------------------------------------------

def test_cache_key_depends_on_mode():
    a = rag._build_cache_key("Što misliš o AI?", True, "korado")
    b = rag._build_cache_key("Što misliš o AI?", True, "explora")
    assert a != b and a.startswith("qa:v6:")


def test_confidence_label():
    assert rag._confidence_label(0.9).startswith("jako")
    assert rag._confidence_label(0.01).startswith("slabo")


# --- _classify_query_intent ----------------------------------------------

def test_intent_summary_keyword():
    assert rag._classify_query_intent("Daj mi sažetak epizode") in ("summary", "overview")


def test_intent_kako_is_not_summary():
    # "kako"/"zašto" used to route real questions to the summary path.
    assert rag._classify_query_intent("Objasni mi kako radi štit") == "factual"


def test_intent_opinion():
    assert rag._classify_query_intent("Što misliš o kriptovalutama?") == "opinion"


def test_intent_factual_default():
    assert rag._classify_query_intent("Koliko stupnjeva izdrži štit") == "factual"


# --- _validate_answer ----------------------------------------------------

def test_validate_socratic_is_skipped():
    out = rag._validate_answer("bilo što", [], answer_mode="socratic")
    assert out["mode_compliant"] is True
    assert out["validation"] is None


def test_validate_grounded_supported(monkeypatch):
    monkeypatch.setattr(rag, "ENABLE_ANSWER_VALIDATION", True)
    src = [{"question": "", "answer": "Štit sonde izdrži 2500 stupnjeva topline u svemiru"}]
    ans = "Štit sonde izdrži 2500 stupnjeva topline u svemiru prema epizodi."
    out = rag._validate_answer(ans, src, answer_mode="grounded")
    assert out["support_ratio"] is not None and out["support_ratio"] > 0.0


def test_validate_grounded_unsupported(monkeypatch):
    monkeypatch.setattr(rag, "ENABLE_ANSWER_VALIDATION", True)
    src = [{"question": "", "answer": "Štit sonde izdrži 2500 stupnjeva topline"}]
    ans = "Potpuno nepovezana izmišljena tvrdnja o nekoj drugoj nepostojećoj temi."
    out = rag._validate_answer(ans, src, answer_mode="grounded")
    assert out["support_ratio"] == 0.0


# --- Evidence ------------------------------------------------------------

def test_seconds_to_hhmmss():
    assert _seconds_to_hhmmss(0) == "0:00"
    assert _seconds_to_hhmmss(65) == "1:05"
    assert _seconds_to_hhmmss(3661) == "1:01:01"
    assert _seconds_to_hhmmss(None) == ""


def test_evidence_from_candidate_segment():
    cand = {"_source": "segment", "id": 3, "episode_id": 9, "title": "Ep",
            "audio_path": "/a.mp3", "answer": "tekst", "start_time": 65, "similarity": 0.7}
    ev = Evidence.from_candidate(cand)
    assert (ev.source_type, ev.source_id, ev.episode_id) == ("segment", 3, 9)
    assert ev.timestamp_hhmm == "1:05"
    assert ev.confidence == "visoka"  # similarity 0.7 >= 0.6


def test_evidence_rerank_overrides_similarity():
    # A low rerank score must lower confidence even when cosine similarity is high.
    cand = {"_source": "qa", "id": 1, "episode_id": 1, "title": "E", "audio_path": "",
            "answer": "x", "rerank_score": -3.0, "similarity": 0.95}
    assert Evidence.from_candidate(cand).confidence == "niska"


def test_evidence_citation_shape_is_enriched():
    cand = {"_source": "qa", "id": 1, "episode_id": 7, "title": "E",
            "audio_path": "/a.mp3", "answer": "x", "similarity": 0.55}
    c = Evidence.from_candidate(cand).to_citation(1, "/url")
    for key in ("rank", "title", "url", "episode_id", "source_type", "confidence"):
        assert key in c
    assert c["episode_id"] == 7 and c["source_type"] == "qa"


# --- KG linking (needs entities table; skipped if empty) -----------------

def test_kg_linking_exact_and_declension():
    from app import kg_retrieval as kg
    if not kg._load_entities():
        pytest.skip("no entities loaded")
    assert any(n == "Tesla" for _, n in kg.link_query_entities("Tesla je dobar"))
    # Croatian declension should still link via the prefix-stem fallback.
    linked = [n for _, n in kg.link_query_entities("Što si rekao o Tesli?")]
    assert "Tesla" in linked


# --- citation check, keyword query, episode hints -------------------------

def test_check_citations_flags_unknown_episode():
    from datetime import date
    picked = [{"air_date": date(2026, 11, 17)}]
    ok = rag._check_citations("U emisiji (Explora 17-11-2026, 12:34) sam rekao…", picked, [])
    assert ok["ok"] and ok["cited"] == 1
    bad = rag._check_citations("Kao što sam rekao (Explora 01-01-2024)", picked, [])
    assert not bad["ok"] and bad["unknown_citations"] == ["01-01-2024"]


def test_keyword_tsquery_drops_filler_and_folds_diacritics():
    q = rag._keyword_tsquery("Što Korado kaže o kriptovalutama?")
    assert q == "kriptovaluta:*"
    assert rag._keyword_tsquery("kako odgajati djecu") == "odgaja:* | djec:*"
    assert rag._keyword_tsquery("reci mi sve o Kini") == "kin:*"
    assert rag._keyword_tsquery("što misliš o tome") is None


def test_episode_number_is_not_a_hint():
    assert rag._extract_episode_hint("sažmi epizodu 5") is None
    assert rag._extract_episode_hint("ep 12 o raketama") is None
