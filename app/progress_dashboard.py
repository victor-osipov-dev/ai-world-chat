"""Read-only live progress dashboard web app for resumable runs.

Run it with ``python scripts/run_progress_dashboard.py --run-dir ...``.
It never acquires a write lock on the simulation database and keeps serving
the last known snapshot if SQLite is temporarily busy.
"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse

from app.services.progress_dashboard_service import ProgressDashboardService

TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "progress.html"


def create_progress_app(
    run_dir: str | Path,
    db_ttl_seconds: float = 2.5,
) -> FastAPI:
    service = ProgressDashboardService(run_dir, db_ttl_seconds=db_ttl_seconds)
    app = FastAPI(
        title="AI World — Live Progress Dashboard",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
    )

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(
            str(TEMPLATE_PATH),
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/progress")
    async def api_progress():
        data = await service.snapshot()
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @app.get("/healthz")
    async def healthz():
        return {
            "ok": True,
            "run_dir": str(service.run_dir),
            "template_exists": TEMPLATE_PATH.exists(),
        }

    return app
