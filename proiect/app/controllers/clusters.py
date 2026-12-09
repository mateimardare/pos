"""/api/manager/clusters - subgroups of stations, their scripts and their maintainers (FR-CLUST-04, 05).

Rules (Lab 3):
  * a computer belongs to at most one cluster;
  * the scripts (id_script) of a cluster's computers are managed at cluster level: every member has
    exactly the cluster's script configuration. Adding a computer that is in another cluster, or whose
    scripts differ from the cluster's, is answered with 409 Conflict.
"""
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, Query, Response, status
from motor.motor_asyncio import AsyncIOMotorClientSession, AsyncIOMotorDatabase
from pymongo.errors import DuplicateKeyError

from .. import assignments, views
from ..assignments import ID_USER_GRPC
from ..common import (BASE, PageParams, conflict, flag, not_found, now, oid_or_404, oid_or_422,
                      require_json, unprocessable)
from ..db import get_db, transaction
from ..schemas import ClusterIn, ClusterPatch, ScriptLink, UserAssignment
from ..scope import cluster_filter
from ..security import Principal, admin_only, any_user

router = APIRouter(prefix=f"{BASE}/clusters", tags=["clusters"])
COLL = f"{BASE}/clusters"


async def _computers_of(db, docs: list[dict]) -> dict:
    ids = {i for d in docs for i in d.get("computer_ids", [])}
    found = {c["_id"]: c async for c in db.computers.find({"_id": {"$in": list(ids)}},
                                                           {"hostname": 1, "status": 1})}
    return {d["_id"]: [found[i] for i in d.get("computer_ids", []) if i in found] for d in docs}


async def _represent(db, doc, principal):
    comps, users = await _computers_of(db, [doc]), await assignments.users_of(db, [doc])
    return views.cluster(doc, principal, comps[doc["_id"]], users[doc["_id"]])


def script_config(entries) -> set:
    return {(e["script_id"], e.get("is_active", True)) for e in entries}


async def _check_members(db, cluster_id: Optional[ObjectId], scripts: list[dict], computer_ids: list[ObjectId],
                         session: Optional[AsyncIOMotorClientSession]) -> None:
    """422 for unknown computers; 409 if one is in another cluster or has a different script configuration."""
    if not computer_ids:
        return
    members = await db.computers.find({"_id": {"$in": computer_ids}}, {"hostname": 1, "scripts": 1},
                                      session=session).to_list(None)
    if len(members) != len(set(computer_ids)):
        raise unprocessable("computer_ids contains unknown computers")
    other = await db.clusters.find_one({"computer_ids": {"$in": computer_ids}, "_id": {"$ne": cluster_id}},
                                       {"name": 1}, session=session)
    if other is not None:
        raise conflict(f"A computer already belongs to cluster '{other['name']}'")
    wanted = script_config(scripts)
    for c in members:
        if script_config(c.get("scripts", [])) != wanted:
            raise conflict(f"Computer '{c['hostname']}' has a different script configuration (id_script) "
                           f"than the cluster")


async def _load_visible(db, principal: Principal, cluster_id: str) -> dict:
    oid = oid_or_404(cluster_id, "Cluster")
    doc = await db.clusters.find_one({"_id": oid, **await cluster_filter(db, principal)})
    if doc is None:
        raise not_found("Cluster")
    return doc


@router.get("", summary="List clusters (maintainers: only assigned ones)")
async def list_clusters(pg: PageParams = Depends(), principal: Principal = Depends(any_user),
                        db: AsyncIOMotorDatabase = Depends(get_db)):
    flt = await cluster_filter(db, principal)
    total = await db.clusters.count_documents(flt)
    docs = await db.clusters.find(flt).sort("name", 1).skip(pg.skip).limit(pg.items_per_page).to_list(None)
    comps, users = await _computers_of(db, docs), await assignments.users_of(db, docs)
    items = [views.cluster(d, principal, comps[d["_id"]], users[d["_id"]]) for d in docs]
    extra = {"create": views.link(COLL, "POST")} if principal.is_admin else None
    return views.collection("clusters", items, href=COLL, parent=BASE, page=pg.page,
                            items_per_page=pg.items_per_page, total=total, extra_links=extra)


@router.post("", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_json)],
             responses={409: {"description": "Name taken, or a computer is in another cluster / has other scripts"}},
             summary="Create a cluster (admin)")
async def create_cluster(body: ClusterIn, response: Response,
                         principal: Principal = Depends(admin_only),
                         db: AsyncIOMotorDatabase = Depends(get_db)):
    computer_ids = [oid_or_422(i) for i in body.computer_ids]
    doc = {"name": body.name, "description": body.description, "computer_ids": computer_ids,
           "scripts": [], "id_users": [], "created_at": now(), "updated_at": now()}
    try:
        async with transaction(db) as s:
            await _check_members(db, None, [], computer_ids, s)
            res = await db.clusters.insert_one(doc, session=s)
    except DuplicateKeyError:
        raise conflict(f"A cluster named '{body.name}' already exists")
    doc["_id"] = res.inserted_id
    response.headers["Location"] = f"{COLL}/{res.inserted_id}"
    return await _represent(db, doc, principal)


@router.get("/{cluster_id}", summary="Get one cluster")
async def get_cluster(cluster_id: str, principal: Principal = Depends(any_user),
                      db: AsyncIOMotorDatabase = Depends(get_db)):
    return await _represent(db, await _load_visible(db, principal, cluster_id), principal)


@router.put("/{cluster_id}", dependencies=[Depends(require_json)],
            responses={201: {"description": "Created"}, 204: {"description": "Replaced"},
                       409: {"description": "Name taken, or a computer is in another cluster / has other scripts"}},
            summary="Create or replace a cluster (admin; its scripts and users are kept)")
async def put_cluster(cluster_id: str, body: ClusterIn, response: Response,
                      principal: Principal = Depends(admin_only),
                      db: AsyncIOMotorDatabase = Depends(get_db)):
    oid = oid_or_422(cluster_id)
    computer_ids = [oid_or_422(i) for i in body.computer_ids]
    fields = {"name": body.name, "description": body.description, "computer_ids": computer_ids,
              "updated_at": now()}
    try:
        async with transaction(db) as s:
            existing = await db.clusters.find_one({"_id": oid}, {"scripts": 1}, session=s)
            await _check_members(db, oid, (existing or {}).get("scripts", []), computer_ids, s)
            res = await db.clusters.update_one(
                {"_id": oid},
                {"$set": fields, "$setOnInsert": {"scripts": [], "id_users": [], "created_at": now()}},
                upsert=True, session=s)
    except DuplicateKeyError:
        raise conflict(f"A cluster named '{body.name}' already exists")
    if res.upserted_id is not None:
        response.status_code = status.HTTP_201_CREATED
        response.headers["Location"] = f"{COLL}/{oid}"
        return await _represent(db, await db.clusters.find_one({"_id": oid}), principal)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch("/{cluster_id}", dependencies=[Depends(require_json)],
              summary="Rename / re-describe a cluster (admin)")
async def patch_cluster(cluster_id: str, body: ClusterPatch,
                        principal: Principal = Depends(admin_only),
                        db: AsyncIOMotorDatabase = Depends(get_db)):
    oid = oid_or_404(cluster_id, "Cluster")
    changes = body.model_dump(exclude_unset=True)
    if "name" in changes and changes["name"] is None:
        raise unprocessable("'name' cannot be null")
    try:
        res = await db.clusters.update_one({"_id": oid}, {"$set": {**changes, "updated_at": now()}})
    except DuplicateKeyError:
        raise conflict(f"A cluster named '{changes.get('name')}' already exists")
    if res.matched_count == 0:
        raise not_found("Cluster")
    return await _represent(db, await db.clusters.find_one({"_id": oid}), principal)


@router.delete("/{cluster_id}", status_code=status.HTTP_204_NO_CONTENT,
               summary="Delete a cluster (admin; the stations themselves are kept)")
async def delete_cluster(cluster_id: str, principal: Principal = Depends(admin_only),
                         db: AsyncIOMotorDatabase = Depends(get_db)):
    oid = oid_or_404(cluster_id, "Cluster")
    async with transaction(db) as s:
        res = await db.clusters.delete_one({"_id": oid}, session=s)
        if res.deleted_count == 0:
            raise not_found("Cluster")
        await assignments.forget(db, "clusters", oid, s)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ------------------------------------------------------------ navigation: cluster <-> computers
@router.get("/{cluster_id}/computers", summary="Computers of a cluster")
async def list_cluster_computers(cluster_id: str, pg: PageParams = Depends(),
                                 principal: Principal = Depends(any_user),
                                 db: AsyncIOMotorDatabase = Depends(get_db)):
    doc = await _load_visible(db, principal, cluster_id)
    flt = {"_id": {"$in": doc.get("computer_ids", [])}}
    total = await db.computers.count_documents(flt)
    docs = await db.computers.find(flt).sort("hostname", 1).skip(pg.skip).limit(pg.items_per_page).to_list(None)
    items = [views.computer(d, principal, [doc]) for d in docs]
    return views.collection("computers", items, href=f"{COLL}/{cluster_id}/computers",
                            parent=f"{COLL}/{cluster_id}", page=pg.page,
                            items_per_page=pg.items_per_page, total=total)


@router.put("/{cluster_id}/computers/{computer_id}",
            responses={201: {"description": "Added"}, 204: {"description": "Already a member"},
                       409: {"description": "The computer is in another cluster or has other scripts"}},
            summary="Add a computer to a cluster (admin)")
async def add_cluster_computer(cluster_id: str, computer_id: str, response: Response,
                               principal: Principal = Depends(admin_only),
                               db: AsyncIOMotorDatabase = Depends(get_db)):
    oid = oid_or_404(cluster_id, "Cluster")
    cid = oid_or_404(computer_id, "Computer")
    async with transaction(db) as s:
        cluster = await db.clusters.find_one({"_id": oid}, {"computer_ids": 1, "scripts": 1}, session=s)
        if cluster is None:
            raise not_found("Cluster")
        if await db.computers.count_documents({"_id": cid}, session=s) == 0:
            raise not_found("Computer")
        if cid in cluster.get("computer_ids", []):
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        await _check_members(db, oid, cluster.get("scripts", []), [cid], s)
        await db.clusters.update_one({"_id": oid}, {"$addToSet": {"computer_ids": cid}}, session=s)
    response.status_code = status.HTTP_201_CREATED
    response.headers["Location"] = f"{BASE}/computers/{computer_id}"
    return await _represent(db, await db.clusters.find_one({"_id": oid}), principal)


@router.delete("/{cluster_id}/computers/{computer_id}", status_code=status.HTTP_204_NO_CONTENT,
               summary="Remove a computer from a cluster (admin; it keeps the cluster's scripts)")
async def remove_cluster_computer(cluster_id: str, computer_id: str,
                                  principal: Principal = Depends(admin_only),
                                  db: AsyncIOMotorDatabase = Depends(get_db)):
    oid = oid_or_404(cluster_id, "Cluster")
    cid = oid_or_404(computer_id, "Computer")
    res = await db.clusters.update_one({"_id": oid, "computer_ids": cid}, {"$pull": {"computer_ids": cid}})
    if res.matched_count == 0:
        raise not_found("Cluster membership")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ------------------------------------------------------------ navigation: cluster <-> scripts
@router.get("/{cluster_id}/scripts", summary="Scripts of a cluster (shared by all its computers)",
            description="`?is_active=true|false` filters; `?verbose` adds names and storage paths.")
async def list_cluster_scripts(
    cluster_id: str,
    pg: PageParams = Depends(),
    is_active: Optional[bool] = Query(None, description="only active (true) / inactive (false) scripts"),
    verbose: Optional[str] = Query(None, description="presence flag: ?verbose"),
    principal: Principal = Depends(any_user),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    doc = await _load_visible(db, principal, cluster_id)
    entries = doc.get("scripts", [])
    if is_active is not None:
        entries = [e for e in entries if e.get("is_active", True) == is_active]
    total = len(entries)
    entries = entries[pg.skip: pg.skip + pg.items_per_page]
    is_verbose = flag(verbose)
    scripts = {}
    if is_verbose and entries:
        async for s in db.scripts.find({"_id": {"$in": [e["script_id"] for e in entries]}}):
            scripts[s["_id"]] = s
    items = [views.computer_script(cluster_id, e, scripts.get(e["script_id"]), is_verbose, "clusters")
             for e in entries]
    return views.collection("scripts", items, href=f"{COLL}/{cluster_id}/scripts", parent=f"{COLL}/{cluster_id}",
                            page=pg.page, items_per_page=pg.items_per_page, total=total,
                            query={"is_active": None if is_active is None else str(is_active).lower(),
                                   "verbose": "true" if is_verbose else None})


@router.get("/{cluster_id}/scripts/{script_id}", summary="One script of a cluster")
async def get_cluster_script(cluster_id: str, script_id: str, principal: Principal = Depends(any_user),
                             db: AsyncIOMotorDatabase = Depends(get_db)):
    doc = await _load_visible(db, principal, cluster_id)
    sid = oid_or_404(script_id, "Script")
    entry = next((e for e in doc.get("scripts", []) if e["script_id"] == sid), None)
    if entry is None:
        raise not_found("Script association")
    return views.computer_script(cluster_id, entry, await db.scripts.find_one({"_id": sid}), True, "clusters")


async def _set_cluster_scripts(db, oid: ObjectId, change) -> bool:
    """Apply `change(scripts) -> (new scripts, existed)` to the cluster and copy the new list to all its
    computers, in one transaction. Returns whether the script was attached before."""
    async with transaction(db) as s:
        cluster = await db.clusters.find_one({"_id": oid}, {"scripts": 1, "computer_ids": 1}, session=s)
        if cluster is None:
            raise not_found("Cluster")
        after, existed = change(cluster.get("scripts", []))
        await db.clusters.update_one({"_id": oid}, {"$set": {"scripts": after, "updated_at": now()}}, session=s)
        await db.computers.update_many({"_id": {"$in": cluster.get("computer_ids", [])}},
                                       {"$set": {"scripts": after}}, session=s)
    return existed


@router.put("/{cluster_id}/scripts/{script_id}", dependencies=[Depends(require_json)],
            responses={201: {"description": "Attached"}, 204: {"description": "Updated"}},
            summary="Attach a script to a cluster / toggle is_active (admin); applied to every member")
async def put_cluster_script(cluster_id: str, script_id: str, body: ScriptLink, response: Response,
                             principal: Principal = Depends(admin_only),
                             db: AsyncIOMotorDatabase = Depends(get_db)):
    oid = oid_or_404(cluster_id, "Cluster")
    sid = oid_or_404(script_id, "Script")
    if await db.scripts.count_documents({"_id": sid}) == 0:
        raise not_found("Script")

    def change(scripts):
        existed = any(e["script_id"] == sid for e in scripts)
        others = [e for e in scripts if e["script_id"] != sid]
        return others + [{"script_id": sid, "is_active": body.is_active}], existed

    if await _set_cluster_scripts(db, oid, change):
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    response.status_code = status.HTTP_201_CREATED
    response.headers["Location"] = f"{COLL}/{cluster_id}/scripts/{script_id}"
    return views.computer_script(cluster_id, {"script_id": sid, "is_active": body.is_active}, None, False,
                                 "clusters")


@router.delete("/{cluster_id}/scripts/{script_id}", status_code=status.HTTP_204_NO_CONTENT,
               summary="Detach a script from a cluster and all its computers (admin)")
async def delete_cluster_script(cluster_id: str, script_id: str, principal: Principal = Depends(admin_only),
                                db: AsyncIOMotorDatabase = Depends(get_db)):
    oid = oid_or_404(cluster_id, "Cluster")
    sid = oid_or_404(script_id, "Script")

    def change(scripts):
        return [e for e in scripts if e["script_id"] != sid], any(e["script_id"] == sid for e in scripts)

    if not await _set_cluster_scripts(db, oid, change):
        raise not_found("Script association")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ------------------------------------------------------------ cluster <-> users (FR-CLUST-05)
@router.put("/{cluster_id}/users/{id_user_grpc}", dependencies=[Depends(require_json)],
            responses={201: {"description": "Assigned"}, 204: {"description": "Already assigned"}},
            summary="Assign a maintainer (uid from the Identity service) to a cluster (admin)")
async def assign_user(cluster_id: str, body: UserAssignment, response: Response,
                      id_user_grpc: str = ID_USER_GRPC, principal: Principal = Depends(admin_only),
                      db: AsyncIOMotorDatabase = Depends(get_db)):
    oid = oid_or_404(cluster_id, "Cluster")
    user_id, created = await assignments.assign(db, "clusters", oid, id_user_grpc, body.username)
    if not created:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    response.status_code = status.HTTP_201_CREATED
    response.headers["Location"] = f"{BASE}/users/{user_id}"
    return await _represent(db, await db.clusters.find_one({"_id": oid}), principal)


@router.delete("/{cluster_id}/users/{id_user_grpc}", status_code=status.HTTP_204_NO_CONTENT,
               summary="Revoke a maintainer's assignment to a cluster (admin)")
async def unassign_user(cluster_id: str, id_user_grpc: str = ID_USER_GRPC,
                        principal: Principal = Depends(admin_only),
                        db: AsyncIOMotorDatabase = Depends(get_db)):
    await assignments.unassign(db, "clusters", oid_or_404(cluster_id, "Cluster"), id_user_grpc)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
