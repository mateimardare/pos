"""/api/manager/users - maintainers known to this service and what is assigned to them (Lab 3).

Documents are created at a maintainer's first assignment (PUT /{computers|clusters}/{id}/users/{uid}):
_id, id_user_grpc (uid in the Identity service), username, role, id_comp_clust [{id, type}].
Admins see every user; a maintainer sees only their own document (403 for another one).
"""
from fastapi import APIRouter, Depends, HTTPException, status
from motor.motor_asyncio import AsyncIOMotorDatabase

from .. import views
from ..common import BASE, PageParams, not_found, oid_or_404
from ..db import get_db
from ..security import Principal, any_user

router = APIRouter(prefix=f"{BASE}/users", tags=["users"])
COLL = f"{BASE}/users"


async def _assigned(db, docs: list[dict]) -> dict:
    """Map user _id -> (computers, clusters) assigned to them, from id_users (two queries per page)."""
    ids = [d["_id"] for d in docs]
    out = {i: ([], []) for i in ids}
    async for c in db.computers.find({"id_users": {"$in": ids}}, {"hostname": 1, "id_users": 1}).sort("hostname", 1):
        for u in c.get("id_users", []):
            if u in out:
                out[u][0].append(c)
    async for c in db.clusters.find({"id_users": {"$in": ids}}, {"name": 1, "id_users": 1}).sort("name", 1):
        for u in c.get("id_users", []):
            if u in out:
                out[u][1].append(c)
    return out


@router.get("", summary="List users with their assigned computers / clusters (maintainers: only themselves)")
async def list_users(pg: PageParams = Depends(), principal: Principal = Depends(any_user),
                     db: AsyncIOMotorDatabase = Depends(get_db)):
    flt = {} if principal.is_admin else {"id_user_grpc": principal.username}
    total = await db.users.count_documents(flt)
    docs = await db.users.find(flt).sort("username", 1).skip(pg.skip).limit(pg.items_per_page).to_list(None)
    assigned = await _assigned(db, docs)
    items = [views.user(d, *assigned[d["_id"]]) for d in docs]
    return views.collection("users", items, href=COLL, parent=BASE, page=pg.page,
                            items_per_page=pg.items_per_page, total=total)


@router.get("/{user_id}", summary="One user with their assigned computers / clusters")
async def get_user(user_id: str, principal: Principal = Depends(any_user),
                   db: AsyncIOMotorDatabase = Depends(get_db)):
    doc = await db.users.find_one({"_id": oid_or_404(user_id, "User")})
    if doc is None:
        raise not_found("User")
    if not principal.is_admin and doc.get("id_user_grpc") != principal.username:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Maintainers can only see their own user")
    return views.user(doc, *(await _assigned(db, [doc]))[doc["_id"]])
