"""Answer quality on a fixed question set (tests/fixtures/gold_questions.json).

    docker compose exec -T web python -m scripts.eval_gold --save
    docker compose exec -T web python -m scripts.eval_gold --kinds time,followup --limit 3

Replaces eval_faithfulness.py as the main measure. That one sampled the
host's own questions from qa_pairs (whose answers sit in the index), judged
against model-written layers, and on 12 items its ±30 % noise hid any change.

Per item, without side effects (no traces, no cache, no memory):
  deterministic — free
    cites_ok          every cited episode is among the ones the answer was given
    in_range          time questions: share of retrieved passages from the period
    cited_in_range    time questions: share of cited episodes from the period
    announced         off-corpus questions: says it was not covered directly
    hint_ok           episode questions: the named episode is resolved right
  judge — one model call; sees ONLY verbatim evidence (transcript passages and
  the quoted part of statements) plus the principles, so "said" claims are
  checked against what was really said and announced reasoning is allowed
    said_precision    supported "said" claims / all "said" claims
    host_as_korado    the answer presents the host's words as Korado's
    relevance         0..1
Cost on Haiku 5.5: ~64 answers + ~60 judge calls ≈ $0.3 per full run.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date
from pathlib import Path
from statistics import mean

from app import llm, rag
from app.periods import parse_period

GOLD = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "gold_questions.json"
JUDGE_MODEL = os.getenv("EVAL_JUDGE_MODEL") or llm.model_name()
_ANNOUNCED = re.compile(r"nisam (izravno|direktno)|nisam(\s+\w+){0,3}\s+(govorio|pričao|razmišljao)|"
                        r"ne obrađuje (izravno|direktno)|nije (izravno|direktno) obrađ|nije (bila |bilo )?tema|"
                        r"izvori ne pokrivaju|nema izravn|nisu (izravno )?obrađ|nije govorio|nije (izravno )?rekao", re.I)
_JSON = re.compile(r"\{.*\}", re.S)


def _answer(question: str, mode: str, context: str = "", focus=None):
    hint = rag._extract_episode_hint(question)
    prep = rag._prepare_answer(question, True, context, hint, focus_episodes=focus)
    ans = rag._generate(None, prep["user"], max_tokens=rag.ANSWER_MAX_TOKENS,
                        cache_prefix=rag._stable_prefix(mode))
    return ans, prep


def _verbatim_evidence(prep) -> str:
    quotes = "\n".join(
        f"- ({'Explora ' + f['air_date'].strftime('%d-%m-%Y') if f.get('air_date') else f['episode_title']}) "
        f"„{f['source_text']}“"
        for f in prep.get("fact_rows") or [] if f.get("source_text"))
    return f"TRANSCRIPT PASSAGES:\n{prep['context']}\n\nVERBATIM QUOTES:\n{quotes}"


def _judge(question: str, evidence: str, answer: str) -> dict | None:
    system = (
        "You are a strict evaluator of a Croatian podcast assistant that speaks as or about "
        "the guest Korado. Evidence is ONLY verbatim transcript text and verbatim quotes. "
        "The transcript is automatic speech recognition and mixes the host (Elvis Mileta) and "
        "Korado; lines marked VODITELJ: are the host. Respond with ONLY a JSON object."
    )
    user = (
        f"QUESTION:\n{question}\n\nEVIDENCE:\n{evidence[:28000]}\n\n"
        f"KORADO'S PRINCIPLES (allowed basis for announced reasoning):\n{rag._principles_block()[:6000]}\n\n"
        f"ANSWER:\n{answer[:5000]}\n\n"
        "Classify the answer's claims. A SAID claim presents something as having been said in an "
        "episode (\"rekao sam\", \"u emisiji…\", \"Korado tvrdi\"). A DERIVED claim is announced "
        "reasoning (\"nisam izravno govorio, ali…\", \"po mom principu…\").\n"
        'Return exactly: {"said_total": <int>, "said_supported": <int, SAID claims whose substance '
        'is in EVIDENCE>, "unsupported": [<up to 3 short strings>], "derived_unannounced": <int, '
        'opinions presented as said but not in evidence>, "host_as_korado": <true if host words or '
        'host experiences are attributed to Korado>, "relevance": <0..1>}'
    )
    try:
        raw = llm.complete(user, system, max_tokens=3000, effort="medium", model=JUDGE_MODEL)
        m = _JSON.search(raw or "")
        return json.loads(m.group(0)) if m else None
    except Exception as e:
        print(f"    [judge error: {e}]")
        return None


def _cited_dates(answer: str) -> list[date]:
    out = []
    for d, m, y in rag._CITE_RE.findall(answer or ""):
        try:
            out.append(date(int(y), int(m), int(d)))
        except ValueError:
            pass
    return out


def run_item(it: dict, today: date, mode: str) -> dict:
    q, kind = it["q"], it["kind"]
    row = {"kind": kind, "q": q}

    if kind == "episode":
        hint = rag._extract_episode_hint(q)
        exp = it.get("expect_date")
        got = None
        if hint:
            from app.database import get_db_cursor
            with get_db_cursor() as cur:
                cur.execute("SELECT air_date FROM episodes WHERE id = %s", (int(hint),))
                r = cur.fetchone()
                got = r["air_date"] if r else None
        if exp == "latest":
            rid = rag._latest_episode_id()
            row["hint_ok"] = hint is not None and hint == rid
        elif exp is None:
            row["hint_ok"] = hint is None
        else:
            row["hint_ok"] = got is not None and got.isoformat() == exp
        return row

    context, focus = "", None
    if kind == "followup":
        a1, p1 = _answer(q, mode)
        context = f"Korisnik: {q}\nOdgovor: {a1[:1500]}"
        focus = [c["episode_id"] for c in p1["sources"] if c.get("episode_id")][:5]
        q = it["follow"]
        row["q"] = f"{it['q']} → {q}"

    ans, prep = _answer(q, mode, context, focus)
    row["answer_chars"] = len(ans)
    cites = rag._check_citations(ans, prep["picked"], prep.get("fact_rows"))
    row["cited"] = cites["cited"]
    row["cites_ok"] = cites["ok"]
    row["unknown_citations"] = cites["unknown_citations"]

    if kind == "time":
        p = parse_period(q, today)
        if p and p[0] != "latest":
            dates = [c.get("air_date") for c in prep["picked"] if c.get("air_date")]
            row["in_range"] = round(sum(p[0] <= d <= p[1] for d in dates) / len(dates), 2) if dates else 0.0
            cd = _cited_dates(ans)
            row["cited_in_range"] = round(sum(p[0] <= d <= p[1] for d in cd) / len(cd), 2) if cd else None
    if kind == "off_corpus":
        row["announced"] = bool(_ANNOUNCED.search(ans))

    v = _judge(q, _verbatim_evidence(prep), ans)
    if v:
        tot = int(v.get("said_total") or 0)
        sup = int(v.get("said_supported") or 0)
        row["said_precision"] = round(sup / tot, 2) if tot else None
        row["said_total"] = tot
        row["host_as_korado"] = bool(v.get("host_as_korado"))
        row["relevance"] = float(v.get("relevance") or 0)
        row["unsupported"] = v.get("unsupported") or []
    return row


def summarise(rows: list[dict]) -> dict:
    def avg(key, rs):
        vals = [r[key] for r in rs if r.get(key) is not None]
        return round(mean(float(x) for x in vals), 3) if vals else None
    out = {"items": len(rows)}
    for key in ("said_precision", "relevance", "in_range", "cited_in_range"):
        out[key] = avg(key, rows)
    for key in ("cites_ok", "host_as_korado", "announced", "hint_ok"):
        vals = [r[key] for r in rows if key in r]
        out[key] = round(sum(bool(v) for v in vals) / len(vals), 3) if vals else None
    out["by_kind"] = {}
    for k in sorted({r["kind"] for r in rows}):
        rs = [r for r in rows if r["kind"] == k]
        out["by_kind"][k] = {"n": len(rs), "said_precision": avg("said_precision", rs),
                             "relevance": avg("relevance", rs)}
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kinds", default="", help="comma list: real,time,followup,off_corpus,host_trap,episode")
    ap.add_argument("--limit", type=int, default=0, help="per kind")
    ap.add_argument("--mode", default="korado", choices=["korado", "explora"])
    ap.add_argument("--save", action="store_true", help="write data/reports/zlatni_<date>.json")
    args = ap.parse_args()

    gold = json.loads(GOLD.read_text(encoding="utf-8"))
    today = date.fromisoformat(gold.get("today") or date.today().isoformat())
    kinds = set(filter(None, args.kinds.split(",")))
    items, per = [], {}
    for it in gold["items"]:
        if kinds and it["kind"] not in kinds:
            continue
        per[it["kind"]] = per.get(it["kind"], 0) + 1
        if args.limit and per[it["kind"]] > args.limit:
            continue
        items.append(it)

    rows = []
    for i, it in enumerate(items, 1):
        try:
            r = run_item(it, today, args.mode)
        except Exception as e:
            r = {"kind": it["kind"], "q": it["q"], "error": str(e)[:200]}
        rows.append(r)
        brief = {k: r[k] for k in ("said_precision", "relevance", "cites_ok", "in_range", "announced",
                                    "hint_ok", "host_as_korado", "error") if k in r}
        print(f"[{i}/{len(items)}] {r['kind']:<10} {r['q'][:60]:<60} {brief}", flush=True)

    summary = summarise([r for r in rows if "error" not in r])
    summary["errors"] = sum(1 for r in rows if "error" in r)
    summary["judge_model"] = JUDGE_MODEL
    summary["answer_model"] = llm.model_name()
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.save:
        d = Path(os.getenv("DATA_DIR", "/app/data")) / "reports"
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"zlatni_{date.today().isoformat()}.json"
        f.write_text(json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=1,
                                default=str), encoding="utf-8")
        print(f"saved {f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
