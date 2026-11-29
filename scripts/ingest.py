"""Ingest documents into the RAG knowledge base.

    uv run scripts/ingest.py FILE... --profile bboost [--llm deepseek-flash|gemma]
    uv run scripts/ingest.py NEW_FILE --replace OLD_FILE_NAME   # new version, different name

Uses the deployed stack's config (SSM), database and originals bucket. Classify / outline /
contexts go to DeepSeek when /badminton-bot/deepseek_api_key is set (default deepseek-v4-pro),
else to Workers AI's Gemma; `--llm gemma` forces Gemma.
"""

import argparse
import asyncio
import os
import sys
from pathlib import Path

import boto3

from badminton_bot import cloudflare, config, deepseek
from badminton_bot.db import Db
from badminton_bot.rag.ingest import ingest


def ingest_llm(choice: str, workers):
    """Read straight from SSM, not config.load(): the key stays out of the Lambda's config."""
    if choice == "gemma":
        return workers, cloudflare.CHAT_MODEL
    ssm = boto3.client("ssm")
    try:
        key = ssm.get_parameter(
            Name=f"{os.environ['SSM_PREFIX']}/deepseek_api_key", WithDecryption=True
        )["Parameter"]["Value"]
    except ssm.exceptions.ParameterNotFound:
        return workers, cloudflare.CHAT_MODEL
    return deepseek.DeepSeek(key, choice), choice


async def main(files: list[Path], llm_choice: str, replace: str | None = None) -> int:
    cfg = config.load()
    if not (workers := cloudflare.workers(cfg)):
        sys.exit("cloudflare_account_id / cloudflare_api_token missing in SSM")
    llm, llm_name = ingest_llm(llm_choice, workers)
    print(f"LLM: {llm_name}")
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
        if replace and replace not in {d["name"] for d in await db.documents()}:
            sys.exit(f"--replace: no ingested document named {replace!r} (see /rag list)")
        for path in files:
            try:
                s = await ingest(
                    path.name,
                    path.read_bytes(),
                    db=db,
                    workers=workers,
                    put_original=put_original,
                    llm=llm,
                    replaces=replace,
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
    ap.add_argument("--llm", choices=[*deepseek.MODELS, "gemma"], default=deepseek.MODELS[0])
    ap.add_argument("--replace", metavar="OLD_NAME", help="drop this older version with the write")
    args = ap.parse_args()
    if args.replace and len(args.files) != 1:
        ap.error("--replace takes exactly one FILE")
    boto3.setup_default_session(profile_name=args.profile, region_name="eu-central-1")
    os.environ.setdefault("SSM_PREFIX", "/badminton-bot")
    # psycopg async can't run on Windows' default Proactor loop.
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    sys.exit(asyncio.run(main(args.files, args.llm, args.replace), loop_factory=factory))
