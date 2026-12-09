
"""End-to-end tests of the REST service against an in-memory MongoDB (mongomock-motor)."""
import os
import tempfile

import pytest
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

os.environ.setdefault("SCRIPTS_DIR", tempfile.mkdtemp(prefix="scripts-"))
os.environ.setdefault("WS_POLL_INTERVAL", "0.05")
os.environ.setdefault("MONGO_TRANSACTIONS", "0")      # mongomock has no sessions

from app import db as dbmod  # noqa: E402
from app.ipc import dispatcher  # noqa: E402
from app.main import app  # noqa: E402
from app.job_status import app as job_app  # noqa: E402
from app.config import settings  # noqa: E402
from app import idm  # noqa: E402

B = "/api/manager"
J = "/api/jobs"                 # Job Status Service (separate app)
# fake Identity service: token -> (sub, role); the real one is a gRPC call (app.idm.validate)
TOKENS = {"t-admin": ("admin", "administrator"), "t-ana": ("ana", "maintainer"), "t-bob": ("bob", "maintainer")}
ADMIN = {"Authorization": "Bearer t-admin"}
ANA = {"Authorization": "Bearer t-ana"}
BOB = {"Authorization": "Bearer t-bob"}


@pytest.fixture(autouse=True)
def fake_idm(monkeypatch):
    async def validate(token):
        if token not in TOKENS:
            raise idm.InvalidToken("Token invalid.")
        return TOKENS[token]
    monkeypatch.setattr(idm, "validate", validate)


@pytest.fixture()
def client(monkeypatch):
    dbmod.set_database(AsyncMongoMockClient()["test"])
    sent = []
    monkeypatch.setattr(dispatcher, "dispatch", lambda ids, timeout=5.0: sent.extend(ids))
    with TestClient(app) as c:
        c.dispatched = sent
        yield c


@pytest.fixture()
def jobs(client):
    """The Job Status Service, on the same (in-memory) database."""
    with TestClient(job_app) as c:
        yield c


def mk_computer(c, host="station-01", ip="172.28.0.11"):
    r = c.post(f"{B}/computers", json={"hostname": host, "ip_address": ip}, headers=ADMIN)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def mk_script(c, name="clean-tmp", content="#!/bin/bash\necho hi\n"):
    r = c.post(f"{B}/scripts", json={"name": name}, headers=ADMIN)
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    if content is not None:
        r = c.put(f"{B}/scripts/{sid}/content", files={"file": ("clean.sh", content, "text/plain")}, headers=ADMIN)
        assert r.status_code == 201, r.text
    return sid


def assign(c, kind, rid, uid, username=None):
    return c.put(f"{B}/{kind}/{rid}/users/{uid}", json={"username": username or uid}, headers=ADMIN)


# ---------------------------------------------------------------- auth
def test_auth_required_and_roles(client):
    assert client.get(f"{B}/computers").status_code == 401
    assert client.get(f"{B}/computers", headers={"Authorization": "Bearer junk"}).status_code == 401
    r = client.post(f"{B}/computers", json={"hostname": "x", "ip_address": "10.0.0.1"}, headers=ANA)
    assert r.status_code == 403


def test_identity_service_down_gives_503(client, monkeypatch):
    async def down(token):
        raise idm.IdmUnavailable("UNAVAILABLE")
    monkeypatch.setattr(idm, "validate", down)
    assert client.get(f"{B}/computers", headers=ADMIN).status_code == 503


def test_openapi_json_is_public(client, jobs):
    r = client.get(f"{B}/openapi.json")
    assert r.status_code == 200 and r.json()["openapi"].startswith("3.")
    paths = jobs.get(f"{J}/openapi.json").json()["paths"]
    assert f"{J}/tasks" in paths and not any(p.startswith(B) for p in paths)   # a separate service


# ---------------------------------------------------------------- status codes
def test_create_conflict_and_validation_codes(client):
    cid = mk_computer(client)
    r = client.get(f"{B}/computers/{cid}", headers=ADMIN)
    body = r.json()
    assert r.status_code == 200
    assert body["_links"]["self"]["href"] == f"{B}/computers/{cid}"
    assert body["_links"]["parent"]["href"] == f"{B}/computers"
    # duplicate hostname -> 409
    assert client.post(f"{B}/computers", json={"hostname": "station-01", "ip_address": "10.0.0.2"},
                       headers=ADMIN).status_code == 409
    # missing mandatory property -> 422
    assert client.post(f"{B}/computers", json={"hostname": "s2"}, headers=ADMIN).status_code == 422
    # unknown property, wrong JSON type -> 422
    assert client.post(f"{B}/computers", json={"hostname": "s2", "ip_address": "10.0.0.2", "x": 1},
                       headers=ADMIN).status_code == 422
    assert client.post(f"{B}/computers", json={"hostname": "s2", "ip_address": "10.0.0.2", "ssh_port": "x"},
                       headers=ADMIN).status_code == 422
    # Content-Type not accepted -> 415; malformed JSON -> 400
    assert client.post(f"{B}/computers", content="hostname=s2", headers={**ADMIN, "Content-Type": "text/plain"}
                       ).status_code == 415
    assert client.post(f"{B}/computers", content="{bad", headers={**ADMIN, "Content-Type": "application/json"}
                       ).status_code == 400
    # right shape, bad values -> 422
    assert client.post(f"{B}/computers", json={"hostname": "bad host!", "ip_address": "10.0.0.2"},
                       headers=ADMIN).status_code == 422
    assert client.post(f"{B}/computers", json={"hostname": "s2", "ip_address": "999.1.1.1"},
                       headers=ADMIN).status_code == 422
    # unknown / malformed id -> 404
    assert client.get(f"{B}/computers/0123456789abcdef01234567", headers=ADMIN).status_code == 404
    assert client.get(f"{B}/computers/nope", headers=ADMIN).status_code == 404


def test_put_creates_then_replaces(client):
    oid = "6553f0c2a1b2c3d4e5f60718"
    payload = {"hostname": "station-09", "ip_address": "172.28.0.19"}
    r = client.put(f"{B}/computers/{oid}", json=payload, headers=ADMIN)
    assert r.status_code == 201 and r.headers["location"].endswith(oid)
    r = client.put(f"{B}/computers/{oid}", json={**payload, "ssh_port": 2222}, headers=ADMIN)
    assert r.status_code == 204
    assert client.get(f"{B}/computers/{oid}", headers=ADMIN).json()["ssh_port"] == 2222
    assert client.put(f"{B}/computers/not-an-id", json=payload, headers=ADMIN).status_code == 422


def test_delete(client):
    cid = mk_computer(client)
    assert client.delete(f"{B}/computers/{cid}", headers=ADMIN).status_code == 204
    assert client.delete(f"{B}/computers/{cid}", headers=ADMIN).status_code == 404


# ---------------------------------------------------------------- pagination
def test_pagination(client):
    for i in range(5):
        mk_computer(client, f"st-{i}", f"10.0.0.{i + 1}")
    r = client.get(f"{B}/computers?page=2&items_per_page=2", headers=ADMIN).json()
    assert [c["hostname"] for c in r["_embedded"]["computers"]] == ["st-2", "st-3"]
    assert r["page"] == {"number": 2, "items_per_page": 2, "total_items": 5, "total_pages": 3}
    assert {"self", "parent", "first", "last", "prev", "next"} <= set(r["_links"])
    assert client.get(f"{B}/computers?page=0", headers=ADMIN).status_code == 400


# ---------------------------------------------------------------- maintainer scope
def test_maintainer_sees_only_assigned(client):
    c1 = mk_computer(client, "a1", "10.0.1.1")
    c2 = mk_computer(client, "b1", "10.0.2.1")
    r = client.post(f"{B}/clusters", json={"name": "lab-a", "computer_ids": [c1]}, headers=ADMIN)
    assert r.status_code == 201
    assert r.json()["computers"][0]["hostname"] == "a1"
    clid = r.json()["id"]
    assert client.get(f"{B}/computers", headers=ANA).json()["page"]["total_items"] == 0
    assert assign(client, "clusters", clid, "ana").status_code == 201
    ana = client.get(f"{B}/computers", headers=ANA).json()
    assert [c["hostname"] for c in ana["_embedded"]["computers"]] == ["a1"]
    assert ana["_embedded"]["computers"][0]["clusters"][0]["name"] == "lab-a"
    assert client.get(f"{B}/computers/{c2}", headers=ANA).status_code == 404
    assert client.get(f"{B}/clusters", headers=BOB).json()["page"]["total_items"] == 0
    assert assign(client, "clusters", clid, "bob").status_code == 201
    assert assign(client, "clusters", clid, "bob").status_code == 204
    assert client.get(f"{B}/clusters/{clid}", headers=BOB).status_code == 200
    assert client.put(f"{B}/clusters/{clid}/computers/{c2}", headers=ADMIN).status_code == 201
    assert client.get(f"{B}/clusters/{clid}/computers", headers=BOB).json()["page"]["total_items"] == 2
    # revoking the assignment hides the cluster again
    assert client.delete(f"{B}/clusters/{clid}/users/bob", headers=ADMIN).status_code == 204
    assert client.delete(f"{B}/clusters/{clid}/users/bob", headers=ADMIN).status_code == 404
    assert client.get(f"{B}/clusters/{clid}", headers=BOB).status_code == 404
    # unknown computer in cluster body -> 422
    assert client.post(f"{B}/clusters", json={"name": "x", "computer_ids": ["0123456789abcdef01234567"]},
                       headers=ADMIN).status_code == 422


# ---------------------------------------------------------------- users & assignments
def test_assignments_and_users(client):
    c1 = mk_computer(client, "a1", "10.0.1.1")
    cl = client.post(f"{B}/clusters", json={"name": "lab-a"}, headers=ADMIN).json()["id"]
    # admin only; body needs a username; unknown resource -> 404
    assert client.put(f"{B}/computers/{c1}/users/ana", json={"username": "ana"}, headers=ANA).status_code == 403
    assert client.put(f"{B}/computers/{c1}/users/ana", json={}, headers=ADMIN).status_code == 422
    assert assign(client, "computers", "0123456789abcdef01234567", "ana").status_code == 404
    assert client.get(f"{B}/users", headers=ADMIN).json()["page"]["total_items"] == 0

    # first assignment creates the users document
    r = assign(client, "computers", c1, "uid-ana", "ana")
    assert r.status_code == 201 and r.json()["users"][0]["username"] == "ana"
    user_href = r.headers["location"]
    assert assign(client, "clusters", cl, "uid-ana", "ana").status_code == 201
    users = client.get(f"{B}/users", headers=ADMIN).json()
    assert users["page"]["total_items"] == 1
    u = client.get(user_href, headers=ADMIN).json()
    assert u["id_user_grpc"] == "uid-ana" and u["username"] == "ana"
    assert [c["hostname"] for c in u["computers"]] == ["a1"] and [c["name"] for c in u["clusters"]] == ["lab-a"]
    assert {(e["id"], e["type"]) for e in u["id_comp_clust"]} == {(c1, "computer"), (cl, "cluster")}
    assert {"self", "parent"} <= set(u["_links"])
    # id_users is kept on the computer / cluster
    assert client.get(f"{B}/computers/{c1}", headers=ADMIN).json()["users"][0]["id_user_grpc"] == "uid-ana"
    # another uid cannot take the same username
    assert assign(client, "clusters", cl, "uid-other", "ana").status_code == 409

    # maintainers see only their own user
    assert client.get(f"{B}/users", headers=ANA).json()["page"]["total_items"] == 0     # ana's sub is "ana"
    assert client.get(user_href, headers=BOB).status_code == 403

    # revoke: both sides are updated
    assert client.delete(f"{B}/computers/{c1}/users/uid-ana", headers=ADMIN).status_code == 204
    u = client.get(user_href, headers=ADMIN).json()
    assert u["computers"] == [] and [e["type"] for e in u["id_comp_clust"]] == ["cluster"]
    assert client.get(f"{B}/computers/{c1}", headers=ADMIN).json()["users"] == []
    # deleting the cluster removes it from the user
    assert client.delete(f"{B}/clusters/{cl}", headers=ADMIN).status_code == 204
    assert client.get(user_href, headers=ADMIN).json()["id_comp_clust"] == []


def test_cluster_conflicts_and_scripts(client):
    c1 = mk_computer(client, "a1", "10.0.1.1")
    c2 = mk_computer(client, "a2", "10.0.1.2")
    c3 = mk_computer(client, "a3", "10.0.1.3")
    sid = mk_script(client)
    cl = client.post(f"{B}/clusters", json={"name": "lab-a", "computer_ids": [c1]}, headers=ADMIN).json()["id"]
    other = client.post(f"{B}/clusters", json={"name": "lab-b"}, headers=ADMIN).json()["id"]

    # a computer of another cluster -> 409 (navigation route, POST and PUT bodies)
    assert client.put(f"{B}/clusters/{other}/computers/{c1}", headers=ADMIN).status_code == 409
    assert client.post(f"{B}/clusters", json={"name": "lab-c", "computer_ids": [c1]}, headers=ADMIN).status_code == 409
    assert client.put(f"{B}/clusters/{other}", json={"name": "lab-b", "computer_ids": [c1]},
                      headers=ADMIN).status_code == 409
    assert client.put(f"{B}/clusters/{cl}", json={"name": "lab-a", "computer_ids": [c1]},
                      headers=ADMIN).status_code == 204          # its own member is fine

    # scripts are set at cluster level and copied to every member
    assert client.put(f"{B}/clusters/{cl}/scripts/{sid}", json={"is_active": True}, headers=ADMIN).status_code == 201
    assert client.put(f"{B}/clusters/{cl}/scripts/{sid}", json={"is_active": True}, headers=ADMIN).status_code == 204
    assert client.get(f"{B}/computers/{c1}/scripts", headers=ADMIN).json()["page"]["total_items"] == 1
    assert client.get(f"{B}/clusters/{cl}/scripts?verbose", headers=ADMIN).json()["_embedded"]["scripts"][0][
        "name"] == "clean-tmp"
    # changing a member's scripts directly -> 409
    assert client.put(f"{B}/computers/{c1}/scripts/{sid}", json={"is_active": False}, headers=ADMIN).status_code == 409
    assert client.delete(f"{B}/computers/{c1}/scripts/{sid}", headers=ADMIN).status_code == 409
    assert "attach-script" not in client.get(f"{B}/computers/{c1}", headers=ADMIN).json()["_links"]

    # a computer with another script configuration -> 409; once it matches it can join
    assert client.put(f"{B}/clusters/{cl}/computers/{c2}", headers=ADMIN).status_code == 409
    assert client.put(f"{B}/computers/{c2}/scripts/{sid}", json={"is_active": False}, headers=ADMIN).status_code == 201
    assert client.put(f"{B}/clusters/{cl}/computers/{c2}", headers=ADMIN).status_code == 409   # is_active differs
    assert client.put(f"{B}/computers/{c2}/scripts/{sid}", json={"is_active": True}, headers=ADMIN).status_code == 204
    assert client.put(f"{B}/clusters/{cl}/computers/{c2}", headers=ADMIN).status_code == 201
    # same configuration (no scripts on either side) -> it can join
    assert client.put(f"{B}/clusters/{other}/computers/{c3}", headers=ADMIN).status_code == 201

    # toggling at cluster level reaches both members; detaching too
    assert client.put(f"{B}/clusters/{cl}/scripts/{sid}", json={"is_active": False}, headers=ADMIN).status_code == 204
    for c in (c1, c2):
        assert client.get(f"{B}/computers/{c}/scripts?is_active=false", headers=ADMIN).json()["page"]["total_items"] == 1
    assert client.delete(f"{B}/clusters/{cl}/scripts/{sid}", headers=ADMIN).status_code == 204
    assert client.delete(f"{B}/clusters/{cl}/scripts/{sid}", headers=ADMIN).status_code == 404
    assert client.get(f"{B}/computers/{c2}/scripts", headers=ADMIN).json()["page"]["total_items"] == 0
    # once out of the cluster, the computer's scripts are its own again
    assert client.delete(f"{B}/clusters/{cl}/computers/{c2}", headers=ADMIN).status_code == 204
    assert client.put(f"{B}/computers/{c2}/scripts/{sid}", json={"is_active": True}, headers=ADMIN).status_code == 201
    # ...and with a script it no longer matches lab-b (no scripts)
    assert client.put(f"{B}/clusters/{other}/computers/{c2}", headers=ADMIN).status_code == 409


# ---------------------------------------------------------------- computer scripts
def test_computer_scripts_filters(client):
    cid = mk_computer(client)
    s1, s2 = mk_script(client, "s-one"), mk_script(client, "s-two")
    assert client.put(f"{B}/computers/{cid}/scripts/{s1}", json={"is_active": True}, headers=ADMIN).status_code == 201
    assert client.put(f"{B}/computers/{cid}/scripts/{s2}", json={"is_active": False}, headers=ADMIN).status_code == 201
    assert client.put(f"{B}/computers/{cid}/scripts/{s2}", json={"is_active": False}, headers=ADMIN).status_code == 204

    all_ = client.get(f"{B}/computers/{cid}/scripts", headers=ADMIN).json()
    assert all_["page"]["total_items"] == 2 and "name" not in all_["_embedded"]["scripts"][0]
    active = client.get(f"{B}/computers/{cid}/scripts?is_active=true", headers=ADMIN).json()
    assert [s["script_id"] for s in active["_embedded"]["scripts"]] == [s1]
    verbose = client.get(f"{B}/computers/{cid}/scripts?verbose", headers=ADMIN).json()
    first = verbose["_embedded"]["scripts"][0]
    assert first["name"] == "s-one" and first["storage_path"].endswith(".sh")
    assert client.delete(f"{B}/computers/{cid}/scripts/{s2}", headers=ADMIN).status_code == 204
    # deleting a script detaches it everywhere
    assert client.delete(f"{B}/scripts/{s1}", headers=ADMIN).status_code == 204
    assert client.get(f"{B}/computers/{cid}/scripts", headers=ADMIN).json()["page"]["total_items"] == 0


# ---------------------------------------------------------------- upload
def test_script_upload(client):
    sid = mk_script(client, content=None)
    links = client.get(f"{B}/scripts/{sid}", headers=ANA).json()["_links"]
    assert "content" not in links and "run" not in links
    r = client.put(f"{B}/scripts/{sid}/content", content="echo one\r\n",
                   headers={**ADMIN, "Content-Type": "text/plain"})
    assert r.status_code == 201 and r.json()["size"] == 10
    r = client.put(f"{B}/scripts/{sid}/content", files={"file": ("x.sh", b"echo two\n")}, headers=ADMIN)
    assert r.status_code == 204
    assert client.get(f"{B}/scripts/{sid}/content", headers=ANA).text == "echo two\n"
    assert client.put(f"{B}/scripts/{sid}/content", content=b"\xff\xfe", headers={**ADMIN, "Content-Type": "text/plain"}
                      ).status_code == 422
    assert client.put(f"{B}/scripts/{sid}/content", json={"a": 1}, headers=ADMIN).status_code == 415
    assert client.put(f"{B}/scripts/{sid}/content", content="echo", headers={**ANA, "Content-Type": "text/plain"}
                      ).status_code == 403
    assert "run" in client.get(f"{B}/scripts/{sid}", headers=ANA).json()["_links"]


def test_mark_for_deletion(client):
    sid = mk_script(client)
    assert client.patch(f"{B}/scripts/{sid}", json={"name": "hack"}, headers=ANA).status_code == 403
    r = client.patch(f"{B}/scripts/{sid}", json={"marked_for_deletion": True}, headers=ANA)
    assert r.status_code == 200 and r.json()["deletion_requested_by"] == "ana"
    assert client.get(f"{B}/scripts?markedForDeletion=true", headers=ADMIN).json()["page"]["total_items"] == 1


# ---------------------------------------------------------------- task launch
def _setup_run(client):
    c1 = mk_computer(client, "a1", "10.0.1.1")
    c2 = mk_computer(client, "a2", "10.0.1.2")
    c3 = mk_computer(client, "z9", "10.0.9.9")
    sid = mk_script(client)
    # c1: in ana's cluster, script active (set at cluster level); c2: assigned to ana directly, script
    # inactive; c3: script active but not assigned to ana
    cl = client.post(f"{B}/clusters", json={"name": "lab-a"}, headers=ADMIN).json()["id"]
    assert client.put(f"{B}/clusters/{cl}/scripts/{sid}", json={"is_active": True}, headers=ADMIN).status_code == 201
    for c, active in ((c1, True), (c2, False), (c3, True)):
        assert client.put(f"{B}/computers/{c}/scripts/{sid}", json={"is_active": active},
                          headers=ADMIN).status_code == 201
    assert client.put(f"{B}/clusters/{cl}/computers/{c1}", headers=ADMIN).status_code == 201
    assert assign(client, "clusters", cl, "ana").status_code == 201
    assert assign(client, "computers", c2, "ana").status_code == 201
    return c1, c2, c3, cl, sid


def launch(c, headers=None, **body):
    return c.post(f"{B}/tasks", json=body, headers=headers or ANA)


def test_task_launch(client, jobs):
    c1, c2, c3, cl, sid = _setup_run(client)
    # admins cannot launch scripts (role matrix)
    assert launch(client, ADMIN, id_script=sid).status_code == 403
    # whole assigned cluster: ONE task covering the computers where the script is active (c1)
    r = launch(client, id_script=sid, cluster_id=cl, arguments=["--dry"])
    assert r.status_code == 202, r.text
    task = r.json()["_embedded"]["tasks"][0]
    assert len(r.json()["_embedded"]["tasks"]) == 1
    assert task["state"] == "pending" and task["notification"] is False
    assert task["target"] == {"id": cl, "type": "cluster", "name": "lab-a"} and task["username"] == "ana"
    # Location -> the task resource of the Job Status Service (JOB_STATUS_URL)
    assert r.headers["location"] == f"{settings.job_status_url}/tasks/{task['id']}"
    assert task["_links"]["self"]["href"] == r.headers["location"]
    assert client.dispatched == [task["id"]]                  # the task id is sent to the SSH executor
    one = jobs.get(f"{J}/tasks/{task['id']}", headers=ANA).json()
    assert one["state"] == "pending" and one["target"]["type"] == "cluster"
    assert jobs.get(f"{J}/tasks/{task['id']}", headers=BOB).status_code == 403
    # computer not assigned to her -> 403; script inactive there -> 422; both targets -> 422
    assert launch(client, id_script=sid, computer_id=c3).status_code == 403
    assert launch(client, id_script=sid, computer_id=c2).status_code == 422
    assert launch(client, id_script=sid, computer_id=c1, cluster_id=cl).status_code == 422
    # missing / unknown script -> 422; cluster not assigned to bob -> 403
    assert launch(client).status_code == 422
    assert launch(client, id_script="0123456789abcdef01234567").status_code == 422
    assert launch(client, BOB, id_script=sid, cluster_id=cl).status_code == 403
    # a single computer -> one computer task
    r = launch(client, id_script=sid, computer_id=c1)
    assert r.status_code == 202 and r.json()["_embedded"]["tasks"][0]["target"]["name"] == "a1"
    # no target: one task per assigned computer where the script is active (only c1 here)
    r = launch(client, id_script=sid)
    assert r.status_code == 202 and len(r.json()["_embedded"]["tasks"]) == 1
    assert jobs.get(f"{J}/tasks?scriptId={sid}", headers=ANA).json()["page"]["total_items"] == 3


def test_launch_on_all_computers_gives_one_task_each(client, jobs):
    c1, c2, c3, cl, sid = _setup_run(client)
    assert client.put(f"{B}/computers/{c2}/scripts/{sid}", json={"is_active": True}, headers=ADMIN).status_code == 204
    r = launch(client, id_script=sid)
    assert r.status_code == 202 and len(r.json()["_embedded"]["tasks"]) == 2
    launch_id = r.json()["launch_id"]
    assert r.headers["location"] == f"{settings.job_status_url}/tasks?launchId={launch_id}"
    assert jobs.get(f"{J}/tasks?launchId={launch_id}", headers=ANA).json()["page"]["total_items"] == 2


def test_runner_down_gives_503(client, jobs, monkeypatch):
    *_, sid = _setup_run(client)

    def down(ids, timeout=5.0):
        raise dispatcher.RunnerUnavailable("down")
    monkeypatch.setattr(dispatcher, "dispatch", down)
    assert launch(client, id_script=sid).status_code == 503
    assert jobs.get(f"{J}/tasks", headers=ANA).json()["page"]["total_items"] == 0   # nothing left behind


def test_script_requests(client):
    r = client.post(f"{B}/script-requests", json={"name": "disk-report", "description": "df -h"}, headers=ANA)
    assert r.status_code == 201
    rid = r.json()["id"]
    assert client.post(f"{B}/script-requests", json={"name": "x", "description": "y"}, headers=ADMIN).status_code == 403
    assert client.get(f"{B}/script-requests", headers=BOB).json()["page"]["total_items"] == 0
    assert client.patch(f"{B}/script-requests/{rid}", json={"status": "approved"}, headers=ADMIN).status_code == 200
    assert client.patch(f"{B}/script-requests/{rid}", json={"status": "rejected"}, headers=ADMIN).status_code == 409
    assert client.patch(f"{B}/script-requests/{rid}", json={"status": "maybe"}, headers=ADMIN).status_code == 422


# ---------------------------------------------------------------- task history (lab 4)
def seed_history(c):
    """Insert users, scripts and tasks straight into the test database."""
    import asyncio
    from datetime import datetime, timedelta, timezone

    async def go():
        db = dbmod.init_database()
        ana = (await db.users.insert_one({"username": "ana", "id_user_grpc": "ana", "role": "maintainer"})).inserted_id
        bob = (await db.users.insert_one({"username": "bob", "id_user_grpc": "bob", "role": "maintainer"})).inserted_id
        s = (await db.scripts.insert_one({"name": "hist-script"})).inserted_id
        pc = (await db.computers.insert_one({"hostname": "hist-pc"})).inserted_id
        t = datetime(2026, 1, 1, tzinfo=timezone.utc)
        tgt = {"id": pc, "type": "computer"}
        res = [{"id_comp": pc, "exit_code": 0, "stdout": "hello\n", "stderr": "", "finished_at": t}]
        await db.tasks.insert_many([
            {"id_user": ana, "id_script": s, "target": tgt, "id_computers": [pc], "date": t, "state": "finished",
             "status": "succeeded", "results": res, "notification": True},
            {"id_user": ana, "id_script": s, "target": tgt, "id_computers": [pc], "date": t + timedelta(hours=1),
             "state": "active"},
            {"id_user": bob, "id_script": s, "target": tgt, "id_computers": [pc]},   # no state/date -> pending
        ])
    asyncio.run(go())


def test_history_is_read_only_and_scoped(client, jobs):
    seed_history(client)
    admin = jobs.get(f"{J}/tasks", headers=ADMIN)
    assert admin.status_code == 200 and admin.json()["page"]["total_items"] == 3
    items = admin.json()["_embedded"]["tasks"]
    assert items[0]["date"] > items[1]["date"] and items[0]["username"] == "ana"
    assert items[2]["state"] == "pending" and items[2]["script_name"] == "hist-script"
    assert items[0]["target"]["type"] == "computer" and items[0]["target"]["name"] == "hist-pc"
    assert all("results" not in i for i in items)                 # lists never carry the output
    # a maintainer only sees their own tasks
    assert jobs.get(f"{J}/tasks", headers=ANA).json()["page"]["total_items"] == 2
    bob_task = jobs.get(f"{J}/tasks", headers=BOB).json()["_embedded"]["tasks"][0]
    assert jobs.get(bob_task["_links"]["self"]["href"], headers=ANA).status_code == 403   # someone else's task
    assert jobs.get(bob_task["_links"]["self"]["href"], headers=BOB).status_code == 200
    assert jobs.get(f"{J}/tasks/64b64b64b64b64b64b64b64b", headers=ANA).status_code == 404
    assert jobs.get(f"{J}/tasks?userId={bob_task['id_user']}", headers=ANA).status_code == 403
    assert jobs.get(f"{J}/tasks?userId={bob_task['id_user']}", headers=ADMIN).json()["page"]["total_items"] == 1
    # one task: results (exit code, stdout, stderr per station) are included
    done = jobs.get(f"{J}/tasks?state=finished", headers=ANA).json()["_embedded"]["tasks"][0]
    one = jobs.get(done["_links"]["self"]["href"], headers=ANA).json()
    assert one["status"] == "succeeded" and one["results"][0]["exit_code"] == 0
    assert one["results"][0]["stdout"] == "hello\n" and one["results"][0]["computer"] == "hist-pc"
    assert jobs.get(f"{J}/tasks?status=partial", headers=ADMIN).json()["page"]["total_items"] == 0
    # filters
    assert jobs.get(f"{J}/tasks?state=pending", headers=ADMIN).json()["page"]["total_items"] == 1
    assert jobs.get(f"{J}/tasks?notification=true", headers=ADMIN).json()["page"]["total_items"] == 1
    assert jobs.get(f"{J}/tasks?state=bogus", headers=ADMIN).status_code == 400
    # nothing but GET
    for method in ("post", "put", "patch", "delete"):
        assert getattr(jobs, method)(f"{J}/tasks", headers=ADMIN).status_code == 405
    assert jobs.get(f"{J}/tasks").status_code == 401


# ---------------------------------------------------------------- job status: WebSocket + runner
def _insert(c, docs, **ids):
    import asyncio

    async def go():
        db = dbmod.init_database()
        if "ana" not in ids:
            ids["ana"] = (await db.users.insert_one({"username": "ana", "id_user_grpc": "ana", "role": "maintainer"})).inserted_id
            ids["bob"] = (await db.users.insert_one({"username": "bob", "id_user_grpc": "bob", "role": "maintainer"})).inserted_id
            ids["script"] = (await db.scripts.insert_one({"name": "ws-script"})).inserted_id
            ids["pc"] = (await db.computers.insert_one({"hostname": "ws-pc"})).inserted_id
        await db.tasks.insert_many([{**d(ids)} for d in docs])
    asyncio.run(go())
    return ids


def _task(user, state, **extra):
    return lambda ids: {"id_user": ids[user], "id_script": ids["script"],
                        "target": {"id": ids["pc"], "type": "computer"}, "id_computers": [ids["pc"]],
                        "state": state, **extra}


def test_notification_session_and_websocket(client, jobs):
    from starlette.websockets import WebSocketDisconnect
    ids = _insert(client, [_task("ana", "finished", status="ok", notification=False),
                           _task("ana", "finished", status="no flag"),                  # notification missing
                           _task("ana", "finished", status="old", notification=True),   # already sent
                           _task("ana", "active", notification=False),                  # a transition too
                           _task("bob", "finished", status="bob's", notification=False)])
    assert jobs.post(f"{J}/notifications").status_code == 401
    assert jobs.post(f"{J}/notifications", headers=ADMIN).status_code == 403
    r = jobs.post(f"{J}/notifications", headers=ANA)
    assert r.status_code == 201
    body = r.json()
    assert body["uri"].startswith("ws://") and body["uri"].endswith(body["token"])
    path = f"{J}/notifications/{body['token']}"
    with jobs.websocket_connect(path) as ws:
        got = sorted([ws.receive_json() for _ in range(3)], key=lambda m: m["task"]["status"] or "")
    assert [m["event"] for m in got] == ["task.active", "task.finished", "task.finished"]
    assert [m["task"]["status"] for m in got] == [None, "no flag", "ok"]
    assert got[1]["task"]["username"] == "ana" and got[1]["task"]["target"]["name"] == "ws-pc"
    assert "results" not in got[1]["task"] and got[1]["task"]["_links"]["self"]["href"].startswith(f"{J}/tasks/")
    # the session token is one-time
    with pytest.raises(WebSocketDisconnect):
        with jobs.websocket_connect(path):
            pass
    with pytest.raises(WebSocketDisconnect):
        with jobs.websocket_connect(f"{J}/notifications/bogus"):
            pass
    # delivered tasks are now notification=true: a new session only gets what is new, never bob's
    flags = {t["status"]: t["notification"] for t in
             jobs.get(f"{J}/tasks?items_per_page=50", headers=ADMIN).json()["_embedded"]["tasks"]
             if t["status"]}
    assert flags == {"ok": True, "no flag": True, "old": True, "bob's": False}
    _insert(client, [_task("ana", "finished", status="newest", notification=False)], **ids)
    token = jobs.post(f"{J}/notifications", headers=ANA).json()["token"]
    with jobs.websocket_connect(f"{J}/notifications/{token}") as ws:
        assert ws.receive_json()["task"]["status"] == "newest"


def test_runner_maintains_task_history(client):
    """The runner (dry-run executor) moves tasks pending -> active -> finished with notification=false."""
    from bson import ObjectId
    import mongomock
    from app.ipc.runner import DryRunExecutor, Runner

    db = mongomock.MongoClient()["runner"]
    script_file = os.path.join(tempfile.mkdtemp(), "s.sh")
    open(script_file, "w").write("echo hi")
    sid = db.scripts.insert_one({"name": "s", "storage_path": script_file, "interpreter": "bash"}).inserted_id
    pcs = [db.computers.insert_one({"hostname": h, "ip_address": "10.0.0.1", "ssh_user": "maintenance"}).inserted_id
           for h in ("a", "b")]
    cluster = ObjectId("64b64b64b64b64b64b64b64b")

    def new_task(**extra):     # what the Job Management service inserts
        return db.tasks.insert_one({"id_user": ObjectId(), "id_script": sid, "target": {"id": cluster, "type": "cluster"},
                                    "id_computers": pcs, "arguments": [], "id_launch": ObjectId(),
                                    "state": "pending", "notification": False, **extra}).inserted_id

    tid = new_task()
    runner = Runner(db, DryRunExecutor())
    runner.process(tid)
    task = db.tasks.find_one({"_id": tid})
    assert task["state"] == "finished" and task["status"] == "succeeded" and task["notification"] is False
    assert {r["id_comp"] for r in task["results"]} == set(pcs)
    assert all(r["exit_code"] == 0 and "dry-run" in r["stdout"] and r["stderr"] == "" for r in task["results"])
    db.tasks.update_one({"_id": tid}, {"$set": {"notification": True}})
    runner.process(tid)                                            # already taken: ignored
    assert db.tasks.find_one({"_id": tid})["notification"] is True

    # partial: one station fails
    class Flaky:
        def run(self, computer, text, interpreter, args):
            return (0 if computer["hostname"] == "a" else 3), "out", "err"
    tid2 = new_task()
    Runner(db, Flaky()).process(tid2)
    assert db.tasks.find_one({"_id": tid2})["status"] == "partial"

    # the executor sets state=active (notification=false) before running anything
    seen = []

    class Spy:
        def run(self, computer, text, interpreter, args):
            t = db.tasks.find_one({"_id": tid3})
            seen.append((t["state"], t["notification"]))
            return 0, "", ""
    tid3 = new_task()
    Runner(db, Spy()).process(tid3)
    assert seen and all(x == ("active", False) for x in seen)

    # recovery after a restart: active tasks fail, pending ones are resubmitted, mock data is left alone
    active = new_task(state="active")
    mock = db.tasks.insert_one({"id_script": sid, "target": {"id": pcs[0], "type": "computer"},
                                "id_computers": [pcs[0]], "state": "active"}).inserted_id
    r = Runner(db, DryRunExecutor())
    r.recover()
    assert db.tasks.find_one({"_id": active})["status"] == "failed"
    assert all(x["exit_code"] is None for x in db.tasks.find_one({"_id": active})["results"])
    assert db.tasks.find_one({"_id": mock})["state"] == "active"


def test_ipc_over_unix_socket(monkeypatch):
    """dispatcher.dispatch -> runner over a real Unix domain socket, HMAC-authenticated."""
    import dataclasses
    import threading
    from app.ipc import runner as runner_mod
    from app.ipc import dispatcher as disp

    sock = os.path.join(tempfile.mkdtemp(), "runner.sock")
    patched = dataclasses.replace(settings, ipc_socket=sock, ipc_authkey=b"k")
    monkeypatch.setattr(runner_mod, "settings", patched)
    monkeypatch.setattr(disp, "settings", patched)
    got = []
    with runner_mod._listen() as listener:
        assert oct(os.stat(sock).st_mode & 0o777) == "0o666"
        t = threading.Thread(target=runner_mod.accept_loop, args=(listener, got.append, 2), daemon=True)
        t.start()
        ids = ["64b64b64b64b64b64b64b64b", "64b64b64b64b64b64b64b64c"]
        disp.dispatch(ids)
        assert got == ids
        with pytest.raises(disp.RunnerUnavailable):        # malformed id -> rejected, nothing submitted
            disp.dispatch(["nope"])
        t.join(5)
    assert got == ids
    # wrong key -> refused
    wrong = dataclasses.replace(patched, ipc_authkey=b"other")
    monkeypatch.setattr(disp, "settings", wrong)
    with runner_mod._listen() as listener:
        t = threading.Thread(target=runner_mod.accept_loop, args=(listener, got.append, 1), daemon=True)
        t.start()
        with pytest.raises(disp.RunnerUnavailable):
            disp.dispatch(ids, timeout=2)
        t.join(5)
    # nobody listening (the listener removed its socket on close) -> RunnerUnavailable
    assert not os.path.exists(sock)
    with pytest.raises(disp.RunnerUnavailable):
        disp.dispatch(ids)
