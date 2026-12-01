"""Retrieval recall over evals/questions.json (no LLM calls).

uv run scripts/rag_recall.py [--profile bboost]
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

import boto3

from badminton_bot import cloudflare, config, liquid
from badminton_bot.db import Db
from badminton_bot.rag.retrieve import rank, recall_summary, search

QUESTIONS = Path(__file__).parent.parent / "evals" / "questions.json"


async def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")  # ✓/✗ on a cp1250 Windows console
    cfg = config.load()
    if not (workers := cloudflare.workers(cfg)):
        sys.exit("cloudflare_account_id / cloudflare_api_token missing in SSM")
    questions = json.loads(QUESTIONS.read_text(encoding="utf-8"))
    db = await Db.connect(cfg.database_url)
    ranks = []
    try:
        for q in questions:
            r = rank(
                (await search(db, workers, q["question"], "other", liquid.reranker(cfg))).hits,
                q["document"],
                q["section"],
            )
            ranks.append(r)
            print(f"{'✓' if r else '✗'} {r or '–'}  {q['question']}")
    finally:
        await db.close()
    recall, mrr = recall_summary(ranks)
    print(f"recall@5 {recall:.2f} · MRR {mrr:.2f}")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--profile", default="bboost")
    args = ap.parse_args()
    boto3.setup_default_session(profile_name=args.profile, region_name="eu-central-1")
    os.environ.setdefault("SSM_PREFIX", "/badminton-bot")
    # psycopg async can't run on Windows' default Proactor loop.
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    sys.exit(asyncio.run(main(), loop_factory=factory))
