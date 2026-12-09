"""Cluster Manager / Job Management REST service (Lab 3 + project).

Run:  uvicorn app.main:app --reload
OpenAPI document (JSON, GET):  /api/manager/openapi.json      Swagger UI: /api/manager/docs
Task history and notifications are served by the separate Job Status Service (app.job_status).
"""
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI

from . import views
from .common import BASE, install_error_handlers
from .config import settings
from .controllers import clusters, computers, script_requests, scripts, tasks, users
from .db import ensure_indexes, init_database
from .security import Principal, any_user


@asynccontextmanager
async def lifespan(_: FastAPI):
    await ensure_indexes(init_database())
    yield


app = FastAPI(
    title="Cluster Manager - Job Management REST service",
    version="1.1.0",
    description="Manages the stations, subgroups (clusters), maintenance scripts and maintainers of a simulated "
                "computer cluster, and launches scripts (tasks). Admins manage resources; maintainers run "
                "scripts on assigned stations. Task status: Job Status Service.",
    openapi_url=f"{BASE}/openapi.json",
    docs_url=f"{BASE}/docs",
    redoc_url=None,
    lifespan=lifespan,
)
install_error_handlers(app)


@app.get(BASE, tags=["root"], summary="Entry point with links to every collection")
async def root(principal: Principal = Depends(any_user)):
    links = {
        "self": views.link(BASE),
        "computers": views.link(f"{BASE}/computers"),
        "clusters": views.link(f"{BASE}/clusters"),
        "scripts": views.link(f"{BASE}/scripts"),
        "users": views.link(f"{BASE}/users"),
        "script-requests": views.link(f"{BASE}/script-requests"),
        "task-status": views.link(f"{settings.job_status_url}/tasks"),
        "openapi": views.link(f"{BASE}/openapi.json"),
    }
    if not principal.is_admin:
        links["launch-task"] = views.link(f"{BASE}/tasks", "POST")
    return {"user": {"username": principal.username, "role": principal.role.value}, "_links": links}


for module in (computers, clusters, scripts, users, tasks, script_requests):
    app.include_router(module.router)
