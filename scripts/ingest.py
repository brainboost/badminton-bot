"""Ingest documents into the RAG knowledge base.

    uv run scripts/ingest.py FILE... --profile bboost

Uses the deployed stack's config (SSM), database and originals bucket.
"""

import argparse
import asyncio
import os
import sys
from pathlib import Path

import boto3

from badminton_bot import cloudflare, config
from badminton_bot.db import Db
from badminton_bot.rag.ingest import ingest


async def main(files: list[Path]) -> int:
    cfg = config.load()
    if not (workers := cloudflare.workers(cfg)):
        sys.exit("cloudflare_account_id / cloudflare_api_token missing in SSM")
    outputs = boto3.client("cloudformation").describe_stacks(StackName="BadmintonBot")["Stacks"][0][
        "Outputs"
    ]
    bucket = next(o["OutputValue"] for o in outputs if o["OutputKey"] == "KnowledgeBucket")
    s3 = boto3.client("s3")

    def put_original(key: str, data: bytes) -> None:
        s3.put_object(Bucket=bucket, Key=key, Body=data)

    db = await Db.connect(cfg.database_url)
    done = failed = 0
    try:
        for path in files:
            try:
                s = await ingest(
                    path.name, path.read_bytes(), db=db, workers=workers, put_original=put_original
                )
                print(f"{s.name}: {s.status} · {s.kind} · {s.chunks} chunks · {s.seconds:.1f}s")
                done += 1
            except Exception as e:
                print(f"{path.name}: FAILED {e}")
                failed += 1
        if done:
            await db.vacuum_chunks()
            print("BM25 statistics refreshed")
    finally:
        await db.close()
    return 1 if failed else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("files", nargs="+", type=Path)
    ap.add_argument("--profile", default="bboost")
    args = ap.parse_args()
    boto3.setup_default_session(profile_name=args.profile, region_name="eu-central-1")
    os.environ.setdefault("SSM_PREFIX", "/badminton-bot")
    # psycopg async can't run on Windows' default Proactor loop.
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    sys.exit(asyncio.run(main(args.files), loop_factory=factory))
