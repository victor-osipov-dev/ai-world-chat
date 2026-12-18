from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.responses import HTMLResponse
from contextlib import asynccontextmanager
from app.core.database import init_db, async_session
from app.models.models import EventLog
from app.services.llm_service import llm_service
from app.services.scheduler import Scheduler
from app.services.agent_service import AgentService
from app.services.world_service import WorldService
from app.api.routes import router
from pathlib import Path

scheduler = Scheduler()


async def _seed_goals() -> None:
    async with async_session() as session:
        svc = AgentService(session)
        await svc._ensure_min_goals()
        await session.commit()


async def _seed_world() -> None:
    async with async_session() as session:
        svc = WorldService(session)
        await svc.seed_world()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    await _seed_world()
    await _seed_goals()
    llm_service.start_load()
    async with async_session() as session:
        session.add(EventLog(event_type="app_startup", payload={"model": llm_service.current_model_name()}))
        await session.commit()
    yield
    await scheduler.stop()


app = FastAPI(
    title="AI Communication World",
    description="Experimental AI society simulation",
    version="0.1.0",
    lifespan=lifespan
)

app.mount("/static", StaticFiles(directory="app/static"), name="static")
templates = Jinja2Templates(directory="app/templates")

app.include_router(router)


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    from fastapi.responses import FileResponse
    return FileResponse("app/templates/index.html", media_type="text/html")


@app.get("/api/scheduler/stats")
async def scheduler_stats():
    return scheduler.stats


@app.post("/api/scheduler/tick")
async def scheduler_tick():
    await scheduler.tick_once(async_session)
    return {"status": "tick completed"}


@app.post("/api/scheduler/start")
async def scheduler_start():
    await scheduler.start(async_session)
    return {"status": "started"}


@app.post("/api/scheduler/stop")
async def scheduler_stop():
    await scheduler.stop()
    return {"status": "stopped"}
