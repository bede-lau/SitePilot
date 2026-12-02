"""No-login showcase with a fresh sample database and no external integrations."""

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import get_db
from app.models.models import Component, Project
from app.routes import analytics, components, feasibility, inspections, invoices, overview, projects, purchase_orders, vendors
from app.seed import seed
from app.services.feasibility_engine import FeasibilityError, run_feasibility_for_project

FRONTEND = Path(__file__).resolve().parents[2] / "frontend" / "dist"
MAX_DESIGN_BODY_BYTES = 4096
MAX_DATABASE_ID = 2**63 - 1

demo_engine = create_async_engine("sqlite+aiosqlite:///:memory:")
demo_session = async_sessionmaker(demo_engine, expire_on_commit=False)


async def get_demo_db():
    async with demo_session() as session:
        yield session


@asynccontextmanager
async def lifespan(_: FastAPI):
    try:
        await seed(database_engine=demo_engine, session_factory=demo_session, public_demo=True)
        async with demo_session() as db:
            sample_projects = await db.scalars(select(Project).where(Project.monthly_consumption_kwh.is_not(None)))
            for project in sample_projects.all():
                await run_feasibility_for_project(db, project_id=project.id, panel_count=project.total_panels)
        yield
    finally:
        await demo_engine.dispose()


class CatalogChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    component_id: int = Field(ge=1, le=MAX_DATABASE_ID)


class SampleDesign(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: int = Field(ge=1, le=MAX_DATABASE_ID)
    system_type: Literal["on_grid", "hybrid"] | None = None
    panel_count: int | None = Field(default=None, ge=1, le=5000)
    module: CatalogChoice | None = None
    inverter: CatalogChoice | None = None
    monthly_consumption_kwh: float | None = Field(default=None, ge=0, le=1_000_000)
    budget_tier: Literal["entry", "mid", "premium"] = "mid"


api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
api.dependency_overrides[get_db] = get_demo_db
api.include_router(analytics.router)
api.include_router(components.router)
api.include_router(overview.router)
api.include_router(projects.router)
api.include_router(vendors.router)
api.get("/inspections")(inspections.list_inspections)
api.get("/invoices")(invoices.list_invoices)
api.get("/purchase-orders")(purchase_orders.list_purchase_orders)
api.get("/api/feasibility")(feasibility.list_feasibility_runs)
api.get("/api/feasibility/{run_id}")(feasibility.get_feasibility_run)


@api.post("/api/feasibility/run")
async def run_sample_design(request: Request, db: AsyncSession = Depends(get_demo_db)):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_DESIGN_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Design input is too large.")
        body.extend(chunk)
    try:
        design = SampleDesign.model_validate_json(body)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="Enter a valid sample design.") from exc
    for kind, choice in (("module", design.module), ("inverter", design.inverter)):
        if choice is not None:
            component = await db.get(Component, choice.component_id)
            if component is None or component.kind != kind:
                raise HTTPException(status_code=422, detail=f"Choose a {kind} from the sample catalog.")
    try:
        run = await run_feasibility_for_project(db, **design.model_dump(), persist=False)
    except FeasibilityError as exc:
        raise HTTPException(status_code=404, detail="Sample project not found.") from exc
    return run.results


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/backend", api)
app.mount("/assets", StaticFiles(directory=FRONTEND / "assets"), name="assets")


@app.get("/healthz")
async def health():
    return {"status": "ok", "mode": "public-demo"}


@app.get("/favicon.svg")
async def favicon():
    return FileResponse(FRONTEND / "favicon.svg")


@app.get("/")
@app.get("/feasibility")
@app.get("/components")
@app.get("/projects")
@app.get("/projects/{project_id:int}")
@app.get("/vendors")
@app.get("/purchase-orders")
async def dashboard():
    return FileResponse(FRONTEND / "index.html")
