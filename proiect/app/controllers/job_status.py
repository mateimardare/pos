"""Job Status Service (lab 4 + project): read-only task history and WebSocket notifications.

`tasks` documents (lab 4, Table 1) are created by the Job Management service (state=pending,
notification=false) and updated by the SSH executor, which sets notification=false at every state change:
_id (job id), id_user -> users, id_script -> scripts, target {id, type: computer|cluster}, date,
state in {pending, active, finished} (missing == pending), status in {succeeded, failed, partial}
(once finished), results [{id_comp, exit_code, stdout, stderr, finished_at}] (single-task view only),
notification (bool).

REST (read only):
  GET  /api/jobs/tasks, /api/jobs/tasks/{id}     admin: every task; maintainer: their own
  POST /api/jobs/notifications                   maintainer: start a notification session -> one-time WebSocket URI
WebSocket:
  GET  /api/jobs/notifications/{token}  (Upgrade) pushes the latest state of each task whose notification is
                                        false or missing (pending / active / finished), then sets it to true.

The only write of this module is `notification = true`. Notification sessions are kept in memory.
"""
import asyncio
import logging
import secrets
import time
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect, status
from motor.motor_asyncio import AsyncIOMotorDatabase

from .. import views
from ..common import JOBS_BASE, PageParams, not_found, oid_or_404
from ..config import settings
from ..db import get_db
from ..schemas import TaskState, TaskStatus
from ..security import Principal, any_user, maintainer_only

log = logging.getLogger("job-status")
router = APIRouter(tags=["job-status"])
COLL = f"{JOBS_BASE}/tasks"
WS_COLL = f"{JOBS_BASE}/notifications"

# one-time notification sessions: token -> (token `sub` of the maintainer, expiry as time.monotonic())
_sessions: dict[str, tuple[str, float]] = {}


async def _user_id(db, sub: str):
    """users._id of the token's `sub` (users.id_user_grpc), or None."""
    user = await db.users.find_one({"id_user_grpc": sub}, {"_id": 1})
    return user["_id"] if user else None


async def _scope(db, principal: Principal) -> dict:
    """Admins see every task, maintainers only the tasks they requested."""
    if principal.is_admin:
        return {}
    return {"id_user": await _user_id(db, principal.username)}


async def _names(db, docs: list[dict], with_results: bool = False):
    def ids(key):
        return list({d[key] for d in docs if d.get(key)})
    users = {u["_id"]: u["username"] async for u in db.users.find({"_id": {"$in": ids("id_user")}}, {"username": 1})}
    scripts = {s["_id"]: s["name"] async for s in db.scripts.find({"_id": {"$in": ids("id_script")}}, {"name": 1})}
    comp_ids = {d["target"]["id"] for d in docs if d["target"]["type"] == "computer"}
    if with_results:
        comp_ids |= {r["id_comp"] for d in docs for r in d.get("results", [])}
    hosts = {c["_id"]: c["hostname"] async for c in db.computers.find({"_id": {"$in": list(comp_ids)}}, {"hostname": 1})}
    clusters = {c["_id"]: c["name"] async for c in
                db.clusters.find({"_id": {"$in": [d["target"]["id"] for d in docs if d["target"]["type"] == "cluster"]}},
                                 {"name": 1})}
    return users, scripts, hosts, clusters


def _view(doc, names, with_results: bool = False):
    users, scripts, hosts, clusters = names
    tgt = doc["target"]
    target_name = (clusters if tgt["type"] == "cluster" else hosts).get(tgt["id"])
    return views.task(doc, users.get(doc["id_user"]), scripts.get(doc["id_script"]), target_name,
                      with_results=with_results, hostnames=hosts)


def _forbidden(detail: str) -> HTTPException:
    return HTTPException(status.HTTP_403_FORBIDDEN, detail=detail)


@router.get(COLL, summary="Task history (read-only; refresh it periodically)")
async def list_tasks(
        pg: PageParams = Depends(),
        state: Optional[TaskState] = Query(None, description="pending | active | finished"),
        task_status: Optional[TaskStatus] = Query(None, alias="status", description="succeeded | failed | partial"),
        userId: Optional[str] = Query(None, description="only tasks of this user (id_user); a maintainer may only use their own"),
        scriptId: Optional[str] = Query(None, description="only tasks of this script"),
        computerId: Optional[str] = Query(None, description="only tasks run on this computer"),
        clusterId: Optional[str] = Query(None, description="only tasks started on this cluster"),
        launchId: Optional[str] = Query(None, description="only the tasks created by one launch request"),
        notification: Optional[bool] = Query(None, description="notified (true) or not yet (false)"),
        since: Optional[datetime] = Query(None, description="only tasks updated at or after this date"),
        principal: Principal = Depends(any_user),
        db: AsyncIOMotorDatabase = Depends(get_db)):
    flt = await _scope(db, principal)
    if userId:
        uid = oid_or_404(userId, "User")
        if not principal.is_admin and flt.get("id_user") != uid:
            raise _forbidden("Maintainers can only list their own tasks")
        flt["id_user"] = uid
    if task_status:
        flt["status"] = task_status.value
    if state == TaskState.pending:      # a missing `state` means pending
        flt["$or"] = [{"state": "pending"}, {"state": {"$exists": False}}]
    elif state:
        flt["state"] = state.value
    if scriptId:
        flt["id_script"] = oid_or_404(scriptId, "Script")
    if computerId:        # tasks run on this computer, directly or as part of a cluster run
        flt["id_computers"] = oid_or_404(computerId, "Computer")
    if clusterId:
        flt["target.id"], flt["target.type"] = oid_or_404(clusterId, "Cluster"), "cluster"
    if launchId:
        flt["id_launch"] = oid_or_404(launchId, "Launch")
    if notification is not None:
        flt["notification"] = notification
    if since:
        flt["date"] = {"$gte": since}
    total = await db.tasks.count_documents(flt)
    docs = await (db.tasks.find(flt).sort([("date", -1), ("_id", -1)])
                  .skip(pg.skip).limit(pg.items_per_page).to_list(None))
    names = await _names(db, docs)
    query = {"state": state.value if state else None, "status": task_status.value if task_status else None,
             "userId": userId, "scriptId": scriptId, "computerId": computerId, "clusterId": clusterId,
             "launchId": launchId, "since": since.isoformat() if since else None,
             "notification": None if notification is None else str(notification).lower()}
    return views.collection("tasks", [_view(d, names) for d in docs], href=COLL, parent=JOBS_BASE, page=pg.page,
                            items_per_page=pg.items_per_page, total=total, query=query,
                            extra_links={} if principal.is_admin else
                            {"notifications": views.link(WS_COLL, "POST")})


@router.get(f"{COLL}/{{task_id}}", summary="One task, with the results of every target computer")
async def get_task(task_id: str, principal: Principal = Depends(any_user),
                   db: AsyncIOMotorDatabase = Depends(get_db)):
    doc = await db.tasks.find_one({"_id": oid_or_404(task_id, "Task")})
    if doc is None:
        raise not_found("Task")
    if (await _scope(db, principal)).get("id_user", doc["id_user"]) != doc["id_user"]:
        raise _forbidden("This task belongs to another user")
    return _view(doc, await _names(db, [doc], with_results=True), with_results=True)


# ---------------------------------------------------------------- notification session
@router.post(WS_COLL, status_code=status.HTTP_201_CREATED,
             summary="Start a notification session: returns a one-time WebSocket URI (maintainer)")
async def start_notification_session(request: Request, principal: Principal = Depends(maintainer_only)):
    """Only maintainers: the stream marks tasks as notified, so an admin listening would consume
    the notifications that belong to the maintainer who requested the task."""
    clock = time.monotonic()
    for token, (_, expires) in list(_sessions.items()):     # forget expired sessions
        if expires <= clock:
            _sessions.pop(token, None)
    token = secrets.token_urlsafe(32)
    _sessions[token] = (principal.username, clock + settings.ws_session_ttl)
    scheme = "wss" if request.url.scheme == "https" else "ws"
    uri = f"{scheme}://{request.url.netloc}{WS_COLL}/{token}"
    return {"token": token, "uri": uri, "expires_in": settings.ws_session_ttl,
            "_links": {"self": views.link(WS_COLL), "parent": views.link(JOBS_BASE), "websocket": views.link(uri)}}


# ---------------------------------------------------------------- WebSocket
async def _deliver(ws: WebSocket, db, sub: str) -> None:
    """Send the current state of every task of the user whose notification is FALSE (or missing), then
    mark it TRUE. The SSH executor resets it to FALSE at the next state change, so each transition
    (pending, active, finished) is sent once; a finished task never changes again.

    A task is claimed (notification=true) *before* sending, atomically, so two connections of the
    same user never get the same notification; if the send fails the claim is released."""
    user_id = await _user_id(db, sub)
    if user_id is None:
        return
    cursor = db.tasks.find({"id_user": user_id, "notification": {"$ne": True}}).sort("date", 1)
    for doc in await cursor.to_list(100):
        claim = await db.tasks.update_one({"_id": doc["_id"], "notification": {"$ne": True},
                                           "state": doc.get("state", {"$exists": False})},
                                          {"$set": {"notification": True}})
        if claim.modified_count == 0:
            continue                     # another connection took it, or the state changed meanwhile
        doc["notification"] = True
        try:
            await ws.send_json({"event": f"task.{doc.get('state', 'pending')}",
                                "task": _view(doc, await _names(db, [doc]))})
        except Exception:
            await db.tasks.update_one({"_id": doc["_id"], "state": doc.get("state", {"$exists": False})},
                                      {"$set": {"notification": False}})
            raise


@router.websocket(f"{WS_COLL}/{{token}}")
async def notifications(ws: WebSocket, token: str, db: AsyncIOMotorDatabase = Depends(get_db)):
    session = _sessions.pop(token, None)                 # one-time
    if session is None or session[1] <= time.monotonic():
        await ws.close(code=status.WS_1008_POLICY_VIOLATION)   # unknown, expired or already used
        return
    sub = session[0]
    await ws.accept()
    log.info("notification stream opened for %s", sub)
    try:
        while True:
            await _deliver(ws, db, sub)
            try:      # waits for the next poll, but notices at once when the client leaves
                await asyncio.wait_for(ws.receive_text(), timeout=settings.ws_poll_interval)
            except asyncio.TimeoutError:
                pass
    except WebSocketDisconnect:
        pass
    finally:
        log.info("notification stream closed for %s", sub)
