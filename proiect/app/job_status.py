"""RESTful Job Status Service (Lab 4 + project): a separate service, in its own container.

Run:  uvicorn app.job_status:app --port 8001
OpenAPI document (JSON, GET):  /api/jobs/openapi.json      Swagger UI: /api/jobs/docs

Read-only over the `tasks` collection; its only write is setting `notification` to true once a task's
state has been pushed over the WebSocket.
"""
from fastapi import Depends, FastAPI

from . import views
from .common import JOBS_BASE, install_error_handlers
from .config import settings
from .controllers import job_status
from .security import Principal, any_user

app = FastAPI(
    title="Job Status Service",
    version="1.0.0",
    description="History of the script runs (tasks) and real-time notifications of their state changes "
                "over WebSocket. Admins see every task; maintainers see their own.",
    openapi_url=f"{JOBS_BASE}/openapi.json",
    docs_url=f"{JOBS_BASE}/docs",
    redoc_url=None,
)
install_error_handlers(app)


@app.get(JOBS_BASE, tags=["root"], summary="Entry point")
async def root(principal: Principal = Depends(any_user)):
    links = {"self": views.link(JOBS_BASE), "tasks": views.link(f"{JOBS_BASE}/tasks"),
             "manager": views.link(settings.manager_url), "openapi": views.link(f"{JOBS_BASE}/openapi.json")}
    if not principal.is_admin:
        links["notifications"] = views.link(f"{JOBS_BASE}/notifications", "POST")
    return {"user": {"username": principal.username, "role": principal.role.value}, "_links": links}


app.include_router(job_status.router)
