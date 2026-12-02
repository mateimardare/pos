"""Fill the `users`, `scripts`/`computers` (if needed) and `tasks` collections with mock data (lab 4).

    python -m tools.seed_history [--count 60]
In Docker:  docker compose exec api python -m tools.seed_history

Safe to run again: tasks is rebuilt from scratch, users are upserted by username,
and mock scripts are created only when fewer than 3 scripts exist.
"""
import argparse
import os
import random
import sys
from datetime import datetime, timedelta, timezone

from pymongo import MongoClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.config import settings  # noqa: E402

USERS = [("admin", "admin"), ("ana", "maintainer"), ("bob", "maintainer"), ("carla", "maintainer")]
MOCK_SCRIPTS = ["mock-clean-tmp", "mock-update-packages", "mock-disk-report"]
STDERR = ["", "", "permission denied", "disk almost full", "service not found"]


def seed(db, count: int = 60, rng: random.Random | None = None) -> int:
    rng = rng or random.Random()
    for username, role in USERS:
        db.users.update_one({"username": username}, {"$setOnInsert": {"role": role}}, upsert=True)
        # id_user_grpc = the user's uid in the Identity service (token `sub`); a placeholder until you set the real one
        db.users.update_one({"username": username, "id_user_grpc": {"$exists": False}},
                            {"$set": {"id_user_grpc": f"uid-{username}"}})
    users = list(db.users.find({}, {"_id": 1}))
    if db.scripts.count_documents({}) < 3:
        for name in MOCK_SCRIPTS:
            db.scripts.update_one({"name": name}, {"$setOnInsert": {
                "name": name, "description": "mock script (history seed)", "interpreter": "bash",
                "marked_for_deletion": False, "created_at": datetime.now(timezone.utc)}}, upsert=True)
    scripts = list(db.scripts.find({}, {"_id": 1}))
    if db.computers.count_documents({}) == 0:
        for i in range(1, 4):
            db.computers.update_one({"hostname": f"mock-station-{i:02d}"}, {"$setOnInsert": {
                "hostname": f"mock-station-{i:02d}", "ip_address": f"10.99.0.{i}", "ssh_port": 22,
                "ssh_user": "maintenance", "status": "unknown", "scripts": []}}, upsert=True)
    computers = list(db.computers.find({}, {"_id": 1}))
    clusters = list(db.clusters.find({}, {"_id": 1}))

    now = datetime.now(timezone.utc)
    docs = []
    for _ in range(count):
        doc = {"id_user": rng.choice(users)["_id"], "id_script": rng.choice(scripts)["_id"]}
        if clusters and rng.random() < 0.4:            # a cluster run is a single document
            cl = rng.choice(clusters)
            members = [c for c in cl.get("computer_ids", [])] or [rng.choice(computers)["_id"]]
            doc["target"] = {"id": cl["_id"], "type": "cluster"}
        else:
            members = [rng.choice(computers)["_id"]]
            doc["target"] = {"id": members[0], "type": "computer"}
        doc["id_computers"] = members                   # stations covered (used by the computerId filter)
        state = rng.choices(["pending", "active", "finished", None], weights=[2, 2, 6, 1])[0]
        if state:                                      # `state` may be missing (== pending)
            doc["state"] = state
        if state != "pending" or rng.random() < 0.3:   # `date` may be missing
            doc["date"] = now - timedelta(minutes=rng.randint(0, 7 * 24 * 60))
        if state == "finished":                        # `status` and `results` only once finished
            results = []
            for comp in members:
                code = rng.choice([0, 0, 0, 1, 2])
                results.append({"id_comp": comp, "exit_code": code,
                                "stdout": "ok\n" if code == 0 else "",
                                "stderr": "" if code == 0 else rng.choice(STDERR[2:]),
                                "finished_at": doc["date"]})
            doc["results"] = results
            ok = sum(1 for r in results if r["exit_code"] == 0)
            doc["status"] = "succeeded" if ok == len(results) else ("failed" if ok == 0 else "partial")
        if rng.random() < 0.8:                         # `notification` may be missing
            doc["notification"] = rng.random() < 0.5
        docs.append(doc)
    db.tasks.delete_many({})
    if docs:
        db.tasks.insert_many(docs)
    return len(docs)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=60)
    n = ap.parse_args().count
    client = MongoClient(settings.mongo_uri)
    print(f"inserted {seed(client[settings.mongo_db], n)} mock tasks documents")
