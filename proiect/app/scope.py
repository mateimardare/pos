"""What a maintainer is allowed to see (FR-CLUST-05).

Assignments live in `id_users` (ObjectIds of `users` documents) on computers and clusters, mirrored by
`users.id_comp_clust`. A maintainer sees the computers assigned to them directly plus every computer of
the clusters assigned to them. The `users` document is found through the token's `sub` (id_user_grpc).
"""
from typing import Optional

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase

from .security import Principal


async def current_user_id(db: AsyncIOMotorDatabase, principal: Principal) -> Optional[ObjectId]:
    """_id of the caller's `users` document (None if they were never assigned anything)."""
    user = await db.users.find_one({"id_user_grpc": principal.username}, {"_id": 1})
    return user["_id"] if user else None


async def assigned_computer_ids(db: AsyncIOMotorDatabase, principal: Principal) -> Optional[set[ObjectId]]:
    """None means 'no restriction' (admin)."""
    if principal.is_admin:
        return None
    uid = await current_user_id(db, principal)
    if uid is None:
        return set()
    ids = {c["_id"] async for c in db.computers.find({"id_users": uid}, {"_id": 1})}
    async for c in db.clusters.find({"id_users": uid}, {"computer_ids": 1}):
        ids.update(c.get("computer_ids", []))
    return ids


def computer_filter(ids: Optional[set[ObjectId]]) -> dict:
    return {} if ids is None else {"_id": {"$in": list(ids)}}


async def cluster_filter(db: AsyncIOMotorDatabase, principal: Principal) -> dict:
    if principal.is_admin:
        return {}
    uid = await current_user_id(db, principal)
    return {"id_users": uid} if uid else {"_id": {"$in": []}}
