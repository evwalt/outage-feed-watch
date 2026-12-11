"""FastAPI service for Cloud Run: health, report, and a poll trigger.

With REDIS_URL set, POST /poll enqueues a job for the arq worker. Without it,
the poll runs inline.
"""
import asyncio
from contextlib import asynccontextmanager, redirect_stdout
import hmac
from io import StringIO
import logging
import os
from pathlib import Path

from arq import create_pool
from arq.connections import RedisSettings
from fastapi import Depends, FastAPI, Header, HTTPException

import outage_feed_watch as watch
import tasks
import telemetry

logging.basicConfig(level=logging.INFO)


@asynccontextmanager
async def lifespan(app):
    url = os.environ.get("REDIS_URL")
    app.state.pool = await create_pool(RedisSettings.from_dsn(url)) if url else None
    yield
    if app.state.pool:
        await app.state.pool.aclose()


app = FastAPI(title="Outage Feed Watch", lifespan=lifespan)
telemetry.setup(app)


def require_token(authorization: str | None = Header(default=None)):
    token = os.environ.get("POLL_TOKEN")
    if token and not hmac.compare_digest(authorization or "", f"Bearer {token}"):
        raise HTTPException(status_code=401, detail="unauthorized")


@app.get("/healthz")
async def healthz():
    return {"status": "ok", "queue": bool(app.state.pool)}


@app.post("/poll", status_code=202, dependencies=[Depends(require_token)])
async def poll(slot: str | None = None):
    slot = slot or tasks.current_slot()
    if not tasks.SLOT_PATTERN.fullmatch(slot):
        raise HTTPException(status_code=422, detail="slot must look like 20261211T2045Z")
    if app.state.pool:
        return {"slot": slot, "mode": "queued", "job_id": await tasks.enqueue_poll(app.state.pool, slot)}
    status = await asyncio.to_thread(watch.poll, tasks.db_path())
    return {"slot": slot, "mode": "inline", "poll_exit": status}


@app.get("/report", dependencies=[Depends(require_token)])
async def report():
    path = tasks.db_path()
    out = StringIO()
    with redirect_stdout(out):
        status = watch.report(path, Path(os.environ.get("ALERTS_LOG", path.parent / "alerts.log")), 99, 45)
    return {"exit": status, "report": out.getvalue()}
