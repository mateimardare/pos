"""Assigning maintainers to computers / clusters (Lab 3).

PUT    /{computers|clusters}/{id}/users/{id_user_grpc}   body {"username": ...}
DELETE /{computers|clusters}/{id}/users/{id_user_grpc}

The maintainer is identified by their uid in the Identity service (gRPC, Lab 2). The first assignment
creates their `users` document. Both operations update, in the same MongoDB transaction,
`id_users` of the computer / cluster and `id_comp_clust` of the user.
"""
from typing import Iterable, Optional

from bson import ObjectId
from fastapi import Path
from motor.motor_asyncio import AsyncIOMotorClientSession, AsyncIOMotorDatabase
from pymongo.errors import DuplicateKeyError

from .common import conflict, not_found, now
from .db import transaction
from .schemas import USERNAME_RE

ID_USER_GRPC = Path(pattern=USERNAME_RE, description="uid of the maintainer in the Identity service (gRPC)")
_TYPE = {"computers": "computer", "clusters": "cluster"}


def _ref(kind: str, resource_id: ObjectId) -> dict:
    return {"id": resource_id, "type": _TYPE[kind]}


async def assign(db: AsyncIOMotorDatabase, kind: str, resource_id: ObjectId, id_user_grpc: str,
                 username: str) -> tuple[ObjectId, bool]:
    """Return (users._id, True if the assignment is new)."""
    coll = db[kind]
    try:
        async with transaction(db) as s:
            if await coll.count_documents({"_id": resource_id}, session=s) == 0:
                raise not_found(_TYPE[kind].capitalize())
            user = await db.users.find_one({"id_user_grpc": id_user_grpc}, {"username": 1}, session=s)
            if user is None:                                     # first assignment of this maintainer
                res = await db.users.insert_one({"id_user_grpc": id_user_grpc, "username": username,
                                                 "role": "maintainer", "id_comp_clust": [],
                                                 "created_at": now()}, session=s)
                user_id = res.inserted_id
            else:
                user_id = user["_id"]
                if user.get("username") != username:
                    await db.users.update_one({"_id": user_id}, {"$set": {"username": username}}, session=s)
            res = await coll.update_one({"_id": resource_id}, {"$addToSet": {"id_users": user_id}}, session=s)
            await db.users.update_one({"_id": user_id},
                                      {"$addToSet": {"id_comp_clust": _ref(kind, resource_id)}}, session=s)
    except DuplicateKeyError:
        raise conflict(f"The username '{username}' belongs to another user")
    return user_id, res.modified_count == 1


async def unassign(db: AsyncIOMotorDatabase, kind: str, resource_id: ObjectId, id_user_grpc: str) -> None:
    async with transaction(db) as s:
        user = await db.users.find_one({"id_user_grpc": id_user_grpc}, {"_id": 1}, session=s)
        res = None
        if user is not None:
            res = await db[kind].update_one({"_id": resource_id, "id_users": user["_id"]},
                                            {"$pull": {"id_users": user["_id"]}}, session=s)
        if res is None or res.matched_count == 0:
            raise not_found("Assignment")
        await db.users.update_one({"_id": user["_id"]},
                                  {"$pull": {"id_comp_clust": _ref(kind, resource_id)}}, session=s)


async def forget(db: AsyncIOMotorDatabase, kind: str, resource_id: ObjectId,
                 session: Optional[AsyncIOMotorClientSession]) -> None:
    """A computer / cluster was deleted: drop it from every user's id_comp_clust."""
    await db.users.update_many({"id_comp_clust.id": resource_id},
                               {"$pull": {"id_comp_clust": _ref(kind, resource_id)}}, session=session)


async def users_of(db: AsyncIOMotorDatabase, docs: Iterable[dict]) -> dict:
    """Map resource _id -> its assigned users' documents (one query for a whole page)."""
    docs = list(docs)
    ids = {u for d in docs for u in d.get("id_users", [])}
    found = {u["_id"]: u async for u in db.users.find({"_id": {"$in": list(ids)}},
                                                       {"username": 1, "id_user_grpc": 1})}
    return {d["_id"]: [found[u] for u in d.get("id_users", []) if u in found] for d in docs}
