"""FastAPI application for WatchAlert Home Assistant Add-on."""

from __future__ import annotations

import os
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.cron_utils import next_n_runs
from app.db import SchedulerDB
from app.models import (
    ChannelOut,
    ChannelPayload,
    CronPreviewRequest,
    JobOut,
    JobPayload,
    JobRunOut,
)
from app.notifiers import NotificationDispatcher, discover_ha_notify_services, remove_ha_job_state
from app.scheduler_engine import JobExecutor, SchedulerEngine, playwright_available
from app.templates import get_job_templates

STATIC_DIR = Path(__file__).resolve().parent / "static"


def _default_db_path() -> str:
    env_path = os.environ.get("SCHEDULER_DB_PATH")
    if env_path:
        return env_path
    if os.path.isdir("/data") and os.access("/data", os.W_OK):
        return "/data/scheduler.db"
    return os.path.join(tempfile.gettempdir(), "haos_watchalert", "scheduler.db")


def create_app(db_path: Optional[str] = None, start_scheduler: bool = True) -> FastAPI:
    resolved_db_path = db_path or _default_db_path()
    default_tz = os.environ.get("SCHEDULER_TIMEZONE", "UTC")
    default_notify = os.environ.get("SCHEDULER_DEFAULT_NOTIFY", "notify.notify")

    db = SchedulerDB(resolved_db_path)
    db.ensure_default_channel(default_notify)
    dispatcher = NotificationDispatcher()
    executor = JobExecutor(db, dispatcher)
    engine = SchedulerEngine(db, executor)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if start_scheduler:
            await engine.start()
        try:
            yield
        finally:
            if start_scheduler:
                await engine.stop()

    app = FastAPI(
        title="WatchAlert",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.db = db
    app.state.engine = engine
    app.state.dispatcher = dispatcher

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> HTMLResponse:
        # Version the asset URLs and disable caching of the page so browsers (and HA Ingress) never pair
        # a new index.html with a stale app.js after an add-on update.
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        for asset in ("static/app.js", "static/styles.css", "static/icon.png"):
            html = html.replace(f'"{asset}"', f'"{asset}?v={__version__}"')
        return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

    def _with_running_state(job: dict) -> dict:
        return {**job, "is_running": engine.is_running(job["id"])}

    @app.get("/api/health")
    async def health():
        return {
            "status": "ok",
            "version": __version__,
            "timezone": default_tz,
            "supervisor_connected": bool(os.environ.get("SUPERVISOR_TOKEN")),
            "playwright_available": playwright_available(),
            "running_job_ids": engine.running_job_ids(),
            "job_count": len(db.list_jobs()),
            "channel_count": len(db.list_channels()),
        }

    @app.get("/api/templates")
    async def templates():
        return get_job_templates(default_tz)

    @app.post("/api/cron/preview")
    async def preview_cron(req: CronPreviewRequest):
        try:
            runs = next_n_runs(req.cron_expr, req.timezone, count=req.count)
            return {
                "valid": True,
                "next_runs": [dt.isoformat() for dt in runs],
            }
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # --- Jobs ---

    @app.get("/api/jobs", response_model=List[JobOut])
    async def list_jobs():
        return [_with_running_state(j) for j in db.list_jobs()]

    @app.post("/api/jobs", response_model=JobOut, status_code=201)
    async def create_job(payload: JobPayload):
        return _with_running_state(db.create_job(payload))

    @app.get("/api/jobs/{job_id}", response_model=JobOut)
    async def get_job(job_id: str):
        job = db.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        return _with_running_state(job)

    @app.put("/api/jobs/{job_id}", response_model=JobOut)
    async def update_job(job_id: str, payload: JobPayload):
        existing = db.get_job(job_id)
        updated = db.update_job(job_id, payload)
        if not updated:
            raise HTTPException(status_code=404, detail="Job not found")
        if existing and existing.get("publish_ha_entity", True) and not updated.get("publish_ha_entity", True):
            await remove_ha_job_state(existing)
        return _with_running_state(updated)

    @app.post("/api/jobs/{job_id}/toggle", response_model=JobOut)
    async def toggle_job(job_id: str):
        updated = db.toggle_job(job_id)
        if not updated:
            raise HTTPException(status_code=404, detail="Job not found")
        return _with_running_state(updated)

    @app.delete("/api/jobs/{job_id}")
    async def delete_job(job_id: str):
        existing = db.get_job(job_id)
        if not existing or not db.delete_job(job_id):
            raise HTTPException(status_code=404, detail="Job not found")
        await remove_ha_job_state(existing)
        return {"deleted": True}

    @app.post("/api/jobs/{job_id}/run", response_model=JobRunOut)
    async def run_job_now(job_id: str, force_notify: bool = Query(default=False)):
        run = await engine.run_job_now(job_id, force_notify=force_notify)
        if not run:
            raise HTTPException(status_code=404, detail="Job not found")
        return run

    # --- Runs ---

    @app.get("/api/runs", response_model=List[JobRunOut])
    async def list_runs(job_id: Optional[str] = None, limit: int = Query(default=50, ge=1, le=500)):
        # Lightweight list for the dashboard poll; fetch one run's details via /api/runs/{run_id}.
        return db.list_runs(job_id=job_id, limit=limit)

    @app.get("/api/runs/{run_id}", response_model=JobRunOut)
    async def get_run(run_id: str):
        run = db.get_run(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found")
        return run

    @app.delete("/api/runs/{run_id}")
    async def delete_run(run_id: str):
        if not db.delete_run(run_id):
            raise HTTPException(status_code=404, detail="Run not found")
        return {"deleted": True}

    @app.delete("/api/runs")
    async def clear_runs(job_id: Optional[str] = None):
        if job_id and not db.get_job(job_id):
            raise HTTPException(status_code=404, detail="Job not found")
        return {"deleted": db.clear_runs(job_id=job_id)}

    @app.get("/api/jobs/{job_id}/runs", response_model=List[JobRunOut])
    async def list_job_runs(job_id: str, limit: int = Query(default=30, ge=1, le=200)):
        if not db.get_job(job_id):
            raise HTTPException(status_code=404, detail="Job not found")
        return db.list_runs(job_id=job_id, limit=limit, include_details=True)

    # --- Notification Channels ---

    @app.get("/api/channels", response_model=List[ChannelOut])
    async def list_channels():
        return db.list_channels()

    @app.post("/api/channels", response_model=ChannelOut, status_code=201)
    async def create_channel(payload: ChannelPayload):
        return db.create_channel(payload)

    @app.put("/api/channels/{channel_id}", response_model=ChannelOut)
    async def update_channel(channel_id: str, payload: ChannelPayload):
        updated = db.update_channel(channel_id, payload)
        if not updated:
            raise HTTPException(status_code=404, detail="Channel not found")
        return updated

    @app.delete("/api/channels/{channel_id}")
    async def delete_channel(channel_id: str):
        if not db.delete_channel(channel_id):
            raise HTTPException(status_code=404, detail="Channel not found")
        return {"deleted": True}

    @app.post("/api/channels/{channel_id}/test")
    async def test_channel(channel_id: str):
        ch = db.get_channel(channel_id)
        if not ch:
            raise HTTPException(status_code=404, detail="Channel not found")
        ok, detail = await dispatcher.send_to_channel(
            ch,
            title="WatchAlert Test Notification",
            message="Your notification channel is configured and working.",
            context={
                "job_id": "test",
                "job_name": "Channel Test",
                "job_slug": "channel_test",
                "status": "ok",
                "matched": True,
                "summary": "Your notification channel is configured and working.",
                "target": "",
            },
        )
        return {"ok": ok, "detail": detail}

    @app.get("/api/ha/services")
    async def ha_services():
        return await discover_ha_notify_services()

    return app


app = create_app()
