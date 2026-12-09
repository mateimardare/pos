"""Model layer: MongoDB connection, indexes and transactions."""
from contextlib import asynccontextmanager
from typing import AsyncIterator, Optional

from motor.motor_asyncio import AsyncIOMotorClientSession, AsyncIOMotorDatabase, AsyncIOMotorClient
from pymongo import ASCENDING, DESCENDING

from .config import settings

_db: Optional[AsyncIOMotorDatabase] = None


def set_database(db: AsyncIOMotorDatabase) -> None:
    """Inject a database (used by tests)."""
    global _db
    _db = db


def init_database() -> AsyncIOMotorDatabase:
    global _db
    if _db is None:
        client = AsyncIOMotorClient(settings.mongo_uri, uuidRepresentation="standard")
        _db = client[settings.mongo_db]
    return _db


async def get_db() -> AsyncIOMotorDatabase:
    return init_database()


@asynccontextmanager
async def transaction(db: AsyncIOMotorDatabase) -> AsyncIterator[Optional[AsyncIOMotorClientSession]]:
    """Run the enclosed operations in one MongoDB transaction (pass `session=` to each of them).

    Committed when the block ends, aborted if it raises. Needs a replica set; with
    MONGO_TRANSACTIONS=0 the session is None and the operations run one by one."""
    if not settings.mongo_transactions:
        yield None
        return
    async with await db.client.start_session() as session:
        async with session.start_transaction():
            yield session


async def ensure_indexes(db: AsyncIOMotorDatabase) -> None:
    await db.computers.create_index([("hostname", ASCENDING)], unique=True)
    await db.computers.create_index([("id_users", ASCENDING)])
    await db.clusters.create_index([("name", ASCENDING)], unique=True)
    await db.clusters.create_index([("id_users", ASCENDING)])
    await db.clusters.create_index([("computer_ids", ASCENDING)])
    await db.scripts.create_index([("name", ASCENDING)], unique=True)
    await db.script_requests.create_index([("requested_by", ASCENDING)])
    await db.users.create_index([("username", ASCENDING)], unique=True)
    await db.users.create_index([("id_user_grpc", ASCENDING)], unique=True, sparse=True)
    await db.tasks.create_index([("id_user", ASCENDING), ("date", DESCENDING)])
    await db.tasks.create_index([("id_script", ASCENDING)])
    await db.tasks.create_index([("state", ASCENDING)])
    await db.tasks.create_index([("id_launch", ASCENDING)])
    await db.tasks.create_index([("id_computers", ASCENDING)])
