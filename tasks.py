"""Redis job queue (arq) for the poll step: idempotent, capped retries, dead-letter list."""
import asyncio
import json
import logging
import os
from pathlib import Path
import re

from arq.connections import RedisSettings
from arq.worker import Retry
from opentelemetry import propagate, trace

import outage_feed_watch as watch
import telemetry

log = logging.getLogger("outage_feed_watch.tasks")

MAX_TRIES = 5
BACKOFF_BASE_SECONDS = 5
BACKOFF_CAP_SECONDS = 300
LOCK_TTL_SECONDS = 120
DONE_TTL_SECONDS = 24 * 3600
DEAD_LETTER_KEY = "outage-feed-watch:dead-letter"
SLOT_PATTERN = re.compile(r"\d{8}T\d{4}Z")


def db_path():
    return Path(os.environ.get("DB_PATH", "data/outages.db"))


def current_slot(now=None):
    """The 15-minute scheduling window, for example 20261211T2045Z."""
    now = now or watch.datetime.now(watch.UTC)
    return now.replace(minute=now.minute // 15 * 15).strftime("%Y%m%dT%H%MZ")


def backoff_seconds(job_try):
    return min(BACKOFF_BASE_SECONDS * 2 ** (job_try - 1), BACKOFF_CAP_SECONDS)


def idem_key(slot, kind):
    return f"outage-feed-watch:poll:{slot}:{kind}"


async def enqueue_poll(pool, slot):
    """Enqueue one poll for the slot. The arq job id also dedupes duplicate enqueues."""
    carrier = {}
    propagate.inject(carrier)
    job = await pool.enqueue_job("poll_feed", slot, carrier, _job_id=f"poll:{slot}")
    return job.job_id if job else None


async def poll_feed(ctx, slot, carrier=None):
    """Poll the feed once for a slot.

    Idempotency: SET NX claims the slot with a short TTL, and success leaves a
    24-hour done marker, so a duplicate delivery does nothing. A failure releases
    the claim so the retry can run. Failures retry with capped exponential backoff,
    and the last failure goes to the dead-letter list. Only IDs are logged.
    """
    redis = ctx["redis"]
    try_number = ctx.get("job_try", 1)
    job_id = ctx.get("job_id", f"poll:{slot}")
    with telemetry.tracer().start_as_current_span(
        "poll_feed", context=propagate.extract(carrier or {}),
        attributes={"job.id": job_id, "job.slot": slot, "job.try": try_number},
    ) as span:
        if not SLOT_PATTERN.fullmatch(slot):
            raise ValueError("invalid slot")
        if await redis.get(idem_key(slot, "done")):
            span.set_attribute("job.outcome", "duplicate")
            log.info("poll job=%s try=%d outcome=duplicate", job_id, try_number)
            return "duplicate"
        if not await redis.set(idem_key(slot, "lock"), job_id, nx=True, ex=LOCK_TTL_SECONDS):
            span.set_attribute("job.outcome", "in_progress")
            log.info("poll job=%s try=%d outcome=in_progress", job_id, try_number)
            return "in_progress"
        try:
            status = await asyncio.to_thread(watch.poll, db_path())
            if status != 0:
                raise RuntimeError("poll failed")
        except Exception as exc:
            await redis.delete(idem_key(slot, "lock"))
            span.record_exception(exc)
            span.set_status(trace.StatusCode.ERROR)
            if try_number >= MAX_TRIES:
                await redis.lpush(DEAD_LETTER_KEY, json.dumps(
                    {"job_id": job_id, "slot": slot, "tries": try_number,
                     "error": type(exc).__name__}))
                span.set_attribute("job.outcome", "dead_letter")
                log.error("poll job=%s try=%d outcome=dead_letter error=%s",
                          job_id, try_number, type(exc).__name__)
                return "dead_letter"
            delay = backoff_seconds(try_number)
            span.set_attribute("job.outcome", "retry")
            log.warning("poll job=%s try=%d outcome=retry delay=%ds error=%s",
                        job_id, try_number, delay, type(exc).__name__)
            raise Retry(defer=delay) from exc
        await redis.set(idem_key(slot, "done"), job_id, ex=DONE_TTL_SECONDS)
        await redis.delete(idem_key(slot, "lock"))
        span.set_attribute("job.outcome", "done")
        log.info("poll job=%s try=%d outcome=done", job_id, try_number)
        return "done"


async def startup(ctx):
    telemetry.setup()


class WorkerSettings:
    """Run with: arq tasks.WorkerSettings"""
    functions = [poll_feed]
    on_startup = startup
    max_tries = MAX_TRIES
    job_timeout = 60
    redis_settings = RedisSettings.from_dsn(os.environ.get("REDIS_URL", "redis://localhost:6379"))
