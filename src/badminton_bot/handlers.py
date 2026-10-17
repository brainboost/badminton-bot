"""Lambda entry points: refresh (EventBridge). Webhook and worker come with the bot features."""

import asyncio
import logging

from . import config, dates, schedule, twojtenis
from .db import Db

log = logging.getLogger(__name__)


def refresh(event, context):
    asyncio.run(_refresh())


async def _refresh() -> None:
    db = await Db.connect(config.load().database_url)
    try:
        rows = await schedule.refresh(db, twojtenis.schedule_fetcher(), dates.today())
        log.info("schedule refreshed", extra={"rows": rows})
    finally:
        await db.close()
