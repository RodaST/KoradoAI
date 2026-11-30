"""Text-level speaker labelling: which sentences are the host's, which Korado's.

    docker compose exec -T web python -m scripts.label_speakers --episode 100 --show
    docker compose exec -T web python -m scripts.label_speakers --all --workers 6
    docker compose exec -T web python -m scripts.label_speakers --all --missing

Why: transcripts mix the host's (Elvis Mileta) questions and Korado's answers,
so the host's words ended up as Korado's facts ("Nisam išao u vrtić" was the
host's line). Audio-based separation is postponed; this pass reads the text and
uses conversational cues (questions, "Korado," in the vocative, ti/si, intros).

Per episode: split all segments into sentences, number them, ask the model for
the numbers spoken by the host (short output: ranges), then write
segments.labeled_text with "VODITELJ:" / "KORADO:" turn markers.
Cost: ~12k input + ~1k output tokens per episode on Haiku 5.5 (≈ $0.002).
"""
from __future__ import annotations

import argparse
import os
import logging
import re
import sys
from concurrent.futures import ThreadPoolExecutor

from app.database import get_db_cursor, transaction

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("label_speakers")

HOST = "VODITELJ"
GUEST = "KORADO"
EFFORT = os.getenv("LABEL_EFFORT", "medium")
_SPLIT = re.compile(r"(?<=[.!?…])\s+")

_SYSTEM = (
    "Označavaš govornike u prijepisu radijske emisije Explora. Govore dvojica: "
    "VODITELJ (Elvis Mileta) — najavljuje emisiju, postavlja pitanja, čita pitanja slušatelja, "
    "kratko reagira, obraća se gostu imenom ('Korado, ...'), koristi 'ti/si/tvoj' prema gostu; "
    "i GOST Korado Korlević — dugo objašnjava, iznosi stavove, priča iskustva. "
    "Prijepis je automatski i ima grešaka. Odgovaraš samo traženim formatom."
)


def split_sentences(text: str) -> list[str]:
    return [s.strip() for s in _SPLIT.split(text or "") if s.strip()]


def _prompt(numbered: str) -> str:
    return (
        "Rečenice prijepisa, numerirane redom:\n\n"
        f"{numbered}\n\n"
        "Koje rečenice izgovara VODITELJ? Sve ostale izgovara Korado. Pazi:\n"
        "- pitanje upućeno Koradu, najava, odjava, čitanje pitanja slušatelja = VODITELJ\n"
        "- kratke upadice ('Da.', 'Molim?', 'Aha') pripiši onome tko ih po kontekstu izgovara\n"
        "- kad Korado sam postavi retoričko pitanje pa odgovori, to je Korado\n"
        "Vrati SAMO brojeve voditeljevih rečenica kao raspone odvojene zarezom, npr.:\n"
        "<voditelj>1-4, 17, 30-31</voditelj>\n"
        "Ako voditelj ne govori ništa: <voditelj></voditelj>"
    )


def _parse_ranges(raw: str, n: int) -> set[int]:
    m = re.search(r"<voditelj>(.*?)</voditelj>", raw or "", re.S)
    if not m:
        raise ValueError("no <voditelj> tag")
    out: set[int] = set()
    for part in re.split(r"[,\s]+", m.group(1).strip()):
        if not part:
            continue
        r = re.fullmatch(r"(\d+)\s*-\s*(\d+)", part)
        if r:
            a, b = int(r.group(1)), int(r.group(2))
            out.update(i for i in range(min(a, b), max(a, b) + 1) if 1 <= i <= n)
        elif part.isdigit() and 1 <= int(part) <= n:
            out.add(int(part))
    return out


def _render(sents: list[tuple[int, str]], host: set[int]) -> str:
    """Join one segment's sentences into turns: 'VODITELJ: ... KORADO: ...'."""
    turns: list[str] = []
    cur, buf = None, []
    for idx, s in sents:
        spk = HOST if idx in host else GUEST
        if spk != cur and buf:
            turns.append(f"{cur}: {' '.join(buf)}")
            buf = []
        cur = spk
        buf.append(s)
    if buf:
        turns.append(f"{cur}: {' '.join(buf)}")
    return "\n".join(turns)


def label_episode(episode_id: int, show: bool = False) -> dict:
    from app import llm
    with get_db_cursor() as cur:
        cur.execute("SELECT id, text FROM segments WHERE episode_id = %s ORDER BY start_time, segment_index",
                    (episode_id,))
        segs = [dict(r) for r in cur.fetchall()]
    if not segs:
        return {"episode": episode_id, "status": "no_segments"}

    per_seg: list[list[tuple[int, str]]] = []
    lines: list[str] = []
    k = 0
    for s in segs:
        items = []
        for sent in split_sentences(s["text"]):
            k += 1
            items.append((k, sent))
            lines.append(f"{k}. {sent}")
        per_seg.append(items)
    if k == 0:
        return {"episode": episode_id, "status": "empty"}

    raw = llm.complete(_prompt("\n".join(lines)), _SYSTEM, max_tokens=16000, effort=EFFORT, build=True)
    host = _parse_ranges(raw, k)
    host_share = len(host) / k
    # Sanity: the host normally speaks 5-45 % of sentences. Outside that the
    # labelling is probably broken — do not write it.
    if not (0.02 <= host_share <= 0.6):
        return {"episode": episode_id, "status": "suspicious", "host_share": round(host_share, 3)}

    rendered = [(s["id"], _render(items, host)) for s, items in zip(segs, per_seg)]
    if show:
        for sid, txt in rendered[:12]:
            print(f"--- segment {sid}\n{txt}")
        return {"episode": episode_id, "status": "shown", "sentences": k, "host_share": round(host_share, 3)}
    with transaction() as cur:
        for sid, txt in rendered:
            cur.execute("UPDATE segments SET labeled_text = %s WHERE id = %s", (txt, sid))
    return {"episode": episode_id, "status": "ok", "sentences": k, "host_share": round(host_share, 3)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--episode", type=int)
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--missing", action="store_true", help="only episodes not yet labelled")
    ap.add_argument("--show", action="store_true", help="print, do not write")
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()

    if args.episode:
        print(label_episode(args.episode, show=args.show))
        return 0
    if not args.all:
        ap.error("--episode N or --all")
    with get_db_cursor() as cur:
        cur.execute("""SELECT e.id FROM episodes e WHERE e.status = 'completed'
                       AND (%s = FALSE OR EXISTS (SELECT 1 FROM segments s
                            WHERE s.episode_id = e.id AND s.labeled_text IS NULL))
                       ORDER BY e.id""", (args.missing,))
        ids = [r["id"] for r in cur.fetchall()]
    log.info("Labelling %d episodes", len(ids))

    def run(i):
        try:
            return label_episode(i)
        except Exception as e:
            return {"episode": i, "status": "error", "error": str(e)[:200]}

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(run, ids))
    bad = [r for r in results if r["status"] != "ok"]
    shares = [r["host_share"] for r in results if r["status"] == "ok"]
    log.info("Done: %d ok, %d not ok; host share median %.2f", len(results) - len(bad), len(bad),
             sorted(shares)[len(shares) // 2] if shares else 0)
    for r in bad:
        log.warning("  %s", r)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
