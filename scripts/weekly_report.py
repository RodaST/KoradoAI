"""Weekly usage report — no LLM calls, costs nothing.

    docker compose exec web python -m scripts.weekly_report [--days 7]

Writes data/reports/tjedni_<date>.md with:
  * how many questions, by whom (count only), cache share
  * questions the corpus covers badly (top similarity under the weak threshold)
    — the list of themes people want and Explora doesn't answer
  * thumbs-down answers with the user's correction, if any
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
from pathlib import Path

from app.database import get_db_cursor

WEAK = float(os.getenv("CONF_WEAK_THRESHOLD", "0.25"))


def build(days: int) -> str:
    since = dt.datetime.now() - dt.timedelta(days=days)
    with get_db_cursor() as cur:
        cur.execute("""SELECT count(*) n, count(DISTINCT user_id) users,
                              avg(CASE WHEN cache_hit THEN 1 ELSE 0 END) cache
                       FROM query_traces WHERE created_at >= %s""", (since,))
        tot = cur.fetchone()
        cur.execute("""SELECT question, round(top_similarity::numeric, 2) sim, created_at::date d
                       FROM query_traces
                       WHERE created_at >= %s AND top_similarity IS NOT NULL AND top_similarity < %s
                       ORDER BY top_similarity ASC LIMIT 40""", (since, WEAK + 0.1))
        weak = cur.fetchall()
        cur.execute("""SELECT question, coalesce(reason_tag, '') tag, coalesce(correction_text, comment, '') fix
                       FROM feedback WHERE created_at >= %s AND rating = 'down'
                       ORDER BY created_at DESC LIMIT 30""", (since,))
        down = cur.fetchall()
        cur.execute("""SELECT count(*) n FROM feedback WHERE created_at >= %s AND rating = 'up'""", (since,))
        up = cur.fetchone()["n"]

    lines = [
        f"# Korado — tjedni izvještaj ({since:%d. %m.} – {dt.date.today():%d. %m. %Y.})",
        "",
        f"- Pitanja: **{tot['n']}** od {tot['users']} korisnika; iz spremnika odgovora "
        f"{(tot['cache'] or 0) * 100:.0f} %.",
        f"- Ocjene: {up} 👍 / {len(down)} 👎",
        "",
        "## Slabo pokrivena pitanja",
        "Pitanja za koja emisije nemaju dobar izravan izvor (sličnost ispod "
        f"{WEAK + 0.1:.2f}). Kandidati za nove teme ili dopunu znanja.",
        "",
    ]
    lines += [f"- ({r['sim']}) {r['question']} — {r['d']}" for r in weak] or ["- nema"]
    lines += ["", "## Loše ocijenjeni odgovori", ""]
    lines += [f"- {r['question']}" + (f" — *{r['tag']}*" if r["tag"] else "")
              + (f"\n  Ispravak: {r['fix']}" if r["fix"] else "") for r in down] or ["- nema"]
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    args = ap.parse_args()
    text = build(args.days)
    out = Path(os.getenv("DATA_DIR", "/app/data")) / "reports"
    out.mkdir(parents=True, exist_ok=True)
    f = out / f"tjedni_{dt.date.today().isoformat()}.md"
    f.write_text(text)
    print(text)
    print("saved:", f)


if __name__ == "__main__":
    main()
