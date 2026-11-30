"""Build / refresh the Korado persona principles.

Run inside the web container:
    docker exec korado-web-1 python -m scripts.build_persona

Idempotent: UPSERT on (category, title). Safe to re-run after each new episode.
"""
from __future__ import annotations

import json
import logging
import sys

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

from app.persona_extract import build_persona


def main() -> int:
    result = build_persona()
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if result.get("status") != "ok":
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
