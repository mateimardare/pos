"""Task launch - Job Management side (Lab 3 project task, FR-SCR-02..04, FR-ASYNC-01..03).

POST /api/manager/tasks  (maintainers only; admins get 403)
  body {"id_script", "computer_id"? | "cluster_id"?, "arguments"?}
  1. creates the `tasks` documents (state=pending, notification=false): one for a computer, one for a
     whole cluster, or one per assigned computer when no target is given;
  2. sends their ids to the SSH executor over the Unix domain socket (IPC);
  3. answers 202 Accepted at once, with Location -> the task resource of the Job Status Service
     (JOB_STATUS_URL; for several tasks, the Job Status list filtered by this launch).
Only computers where the script is attached and active are targeted.
"""
from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.concurrency import run_in_threadpool
from motor.motor_asyncio import AsyncIOMotorDatabase

from .. import views
from ..common import BASE, conflict, now, require_json, unprocessable
from ..config import settings
from ..db import get_db
from ..ipc import dispatcher
from ..schemas import TaskIn
from ..scope import assigned_computer_ids, current_user_id
from ..security import Principal, maintainer_only

router = APIRouter(prefix=f"{BASE}/tasks", tags=["tasks"])


def _forbidden(detail: str) -> HTTPException:
    return HTTPException(status.HTTP_403_FORBIDDEN, detail=detail)


@router.post("", status_code=status.HTTP_202_ACCEPTED, dependencies=[Depends(require_json)],
             responses={202: {"description": "Accepted; follow Location (Job Status Service)"},
                        409: {"description": "The script has no content or is marked for deletion"},
                        503: {"description": "SSH executor unavailable"}},
             summary="Launch a script on a computer, a cluster, or all your assigned computers (maintainer)")
async def launch_task(body: TaskIn, response: Response, principal: Principal = Depends(maintainer_only),
                      db: AsyncIOMotorDatabase = Depends(get_db)):
    if body.computer_id and body.cluster_id:
        raise unprocessable("Give computer_id or cluster_id, not both")
    script = await db.scripts.find_one({"_id": ObjectId(body.id_script)})
    if script is None:
        raise unprocessable("id_script does not refer to an existing script")
    if not script.get("storage_path"):
        raise conflict("The script has no uploaded content yet")
    if script.get("marked_for_deletion"):
        raise conflict("The script is marked for deletion")

    user_id = await current_user_id(db, principal)
    assigned = await assigned_computer_ids(db, principal) or set()
    target_name = None
    if body.computer_id:
        cid = ObjectId(body.computer_id)
        if cid not in assigned:
            if await db.computers.count_documents({"_id": cid}) == 0:
                raise unprocessable("computer_id does not refer to an existing computer")
            raise _forbidden("The computer is not assigned to you")
        candidates, target = {cid}, {"id": cid, "type": "computer"}
    elif body.cluster_id:
        cluster = await db.clusters.find_one({"_id": ObjectId(body.cluster_id)})
        if cluster is None:
            raise unprocessable("cluster_id does not refer to an existing cluster")
        if user_id is None or user_id not in cluster.get("id_users", []):
            raise _forbidden("The cluster is not assigned to you")
        candidates, target = set(cluster.get("computer_ids", [])), {"id": cluster["_id"], "type": "cluster"}
        target_name = cluster["name"]
    else:
        candidates, target = assigned, None

    computers = await db.computers.find({
        "_id": {"$in": list(candidates)},
        "scripts": {"$elemMatch": {"script_id": script["_id"], "is_active": True}},
    }, {"hostname": 1}).sort("hostname", 1).to_list(None)
    if not computers:
        raise unprocessable("The script is not active on any of the targeted computers")

    # one task for a computer or a whole cluster; one per computer for "all my computers"
    groups = ([(target, [c["_id"] for c in computers])] if target else
              [({"id": c["_id"], "type": "computer"}, [c["_id"]]) for c in computers])
    launch_id = ObjectId()
    docs = [{"id_user": user_id, "id_script": script["_id"], "target": tgt, "id_computers": ids,
             "arguments": body.arguments, "id_launch": launch_id, "date": now(),
             "state": "pending", "notification": False} for tgt, ids in groups]
    await db.tasks.insert_many(docs)
    task_ids = [str(d["_id"]) for d in docs]
    try:
        await run_in_threadpool(dispatcher.dispatch, task_ids)
    except dispatcher.RunnerUnavailable:
        await db.tasks.delete_many({"id_launch": launch_id})     # nothing was started
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="SSH executor is unavailable",
                            headers={"Retry-After": "30"})

    jobs = settings.job_status_url
    launch_href = f"{jobs}/tasks?launchId={launch_id}"
    response.headers["Location"] = f"{jobs}/tasks/{task_ids[0]}" if len(docs) == 1 else launch_href
    hosts = {c["_id"]: c["hostname"] for c in computers}
    username = (await db.users.find_one({"_id": user_id}, {"username": 1}) or {}).get("username")
    items = [views.task(d, username, script["name"],
                        target_name if d["target"]["type"] == "cluster" else hosts.get(d["target"]["id"]),
                        jobs_base=jobs) for d in docs]
    return {"launch_id": str(launch_id), "_embedded": {"tasks": items},
            "_links": {"self": views.link(launch_href), "parent": views.link(BASE),
                       "script": views.link(f"{BASE}/scripts/{script['_id']}")}}
