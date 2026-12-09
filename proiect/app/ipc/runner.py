"""SSH executor (runner) - a separate process that receives task ids over IPC (FR-ASYNC-02, FR-SCR-03).

Run with:  python -m app.ipc.runner

* Listens on the Unix domain socket IPC_SOCKET (multiprocessing.connection, HMAC-authenticated
  with IPC_AUTHKEY). The Job Management service sends {"op": "run", "task_ids": [...]}.
* The `tasks` documents (lab 4, Table 1) are created by the Job Management service (state=pending,
  notification=false). For each one the runner moves it to `active`, runs the script on every target
  station over SSH using key authentication only (NFR-SEC-01), appends one `results` element per
  station {id_comp, exit_code, stdout, stderr, finished_at} (output truncated to 64 KB), and moves it to
  `finished` with `status` succeeded / failed / partial. Every state change sets notification=false.
* A monitor thread probes every station's SSH port periodically and updates its status (FR-CLUST-03).
* When a task finishes, the Notification service is called if NOTIFY_URL is set (FR-ASYNC-03).
"""
import json
import logging
import os
import shlex
import socket
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from multiprocessing.connection import Listener
from pathlib import Path

from bson import ObjectId
from bson.errors import InvalidId
from pymongo import MongoClient, ReturnDocument

from ..config import settings

log = logging.getLogger("runner")
MAX_OUTPUT = 64 * 1024
COMMANDS = {"bash": "bash -s --", "sh": "sh -s --", "python3": "python3 -"}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class StationUnreachable(Exception):
    pass


# ------------------------------------------------------------------ executors
class DryRunExecutor:
    """Pretends to run the script - handy when no station containers are up."""

    def run(self, computer: dict, script_text: str, interpreter: str, args: list[str]):
        time.sleep(0.2)
        cmd = f"{COMMANDS[interpreter]} {' '.join(shlex.quote(a) for a in args)}".strip()
        return 0, f"[dry-run] {computer['ssh_user']}@{computer['ip_address']}: {cmd} ({len(script_text)} bytes)\n", ""


class SSHExecutor:
    """Streams the script to the station's interpreter over SSH; nothing is written on the station."""

    def __init__(self):
        import paramiko  # imported lazily so the REST service does not need it
        self.paramiko = paramiko
        key_path = Path(settings.ssh_key_path)
        if not key_path.is_file():
            raise SystemExit(f"SSH private key not found at {key_path} (set SSH_KEY_PATH)")
        self.key_path = str(key_path)

    def _client(self):
        client = self.paramiko.SSHClient()
        client.load_system_host_keys()
        if settings.ssh_known_hosts:
            client.load_host_keys(settings.ssh_known_hosts)
        client.set_missing_host_key_policy(self.paramiko.AutoAddPolicy() if settings.ssh_accept_unknown_hosts
                                           else self.paramiko.RejectPolicy())
        return client

    def run(self, computer: dict, script_text: str, interpreter: str, args: list[str]):
        client = self._client()
        try:
            try:
                client.connect(hostname=computer["ip_address"], port=computer.get("ssh_port", 22),
                               username=computer["ssh_user"], key_filename=self.key_path,
                               look_for_keys=False, allow_agent=False,
                               timeout=settings.ssh_timeout, banner_timeout=settings.ssh_timeout,
                               auth_timeout=settings.ssh_timeout)
            except (OSError, self.paramiko.SSHException) as exc:
                raise StationUnreachable(str(exc)) from exc
            chan = client.get_transport().open_session()
            chan.exec_command(f"{COMMANDS[interpreter]} {' '.join(shlex.quote(a) for a in args)}".strip())
            chan.sendall(script_text.encode())
            chan.shutdown_write()
            out, err = bytearray(), bytearray()
            deadline = time.monotonic() + settings.script_timeout
            while True:
                busy = False
                if chan.recv_ready():
                    out += chan.recv(65536); busy = True
                if chan.recv_stderr_ready():
                    err += chan.recv_stderr(65536); busy = True
                if chan.exit_status_ready() and not chan.recv_ready() and not chan.recv_stderr_ready():
                    break
                if time.monotonic() > deadline:
                    chan.close()
                    raise TimeoutError(f"script exceeded {settings.script_timeout}s")
                if not busy:
                    time.sleep(0.05)
            return chan.recv_exit_status(), _clip(out), _clip(err)
        finally:
            client.close()


def _clip(data: bytes) -> str:
    text = bytes(data[:MAX_OUTPUT]).decode("utf-8", errors="replace")
    return text + ("\n...[output truncated]" if len(data) > MAX_OUTPUT else "")


# ------------------------------------------------------------------ task processing
def _status(codes: list) -> str:
    ok = codes.count(0)
    return "succeeded" if codes and ok == len(codes) else ("failed" if ok == 0 else "partial")


class Runner:
    def __init__(self, db, executor):
        self.db = db
        self.executor = executor
        self.pool = ThreadPoolExecutor(max_workers=settings.runner_threads, thread_name_prefix="task")

    def submit(self, task_id: str) -> None:
        self.pool.submit(self._safe_process, task_id)

    def _set_state(self, flt: dict, state: str, **extra) -> None:
        """Record a state change; notification=false means 'not yet transmitted to the user'."""
        self.db.tasks.update_many({**flt, "state": {"$ne": state}},
                                  {"$set": {"state": state, "date": utcnow(), "notification": False, **extra}})

    def _add_result(self, tid, computer_id, exit_code, stdout: str = "", stderr: str = "") -> None:
        """Append the station's result; the station that completes the task also finishes it."""
        task = self.db.tasks.find_one_and_update(
            {"_id": tid},
            {"$push": {"results": {"id_comp": computer_id, "exit_code": exit_code, "stdout": stdout,
                                   "stderr": stderr, "finished_at": utcnow()}}},
            return_document=ReturnDocument.AFTER)
        if task and len(task["results"]) >= len(task["id_computers"]):
            self._finish(task, _status([r["exit_code"] for r in task["results"]]))

    def _fail_task(self, tid, reason: str) -> None:
        """Close a task that cannot complete (script gone, crash, restart): stations not run get exit_code None."""
        task = self.db.tasks.find_one({"_id": tid, "state": {"$ne": "finished"}})
        if task is None:
            return
        done = {r["id_comp"] for r in task.get("results", [])}
        missing = [{"id_comp": c, "exit_code": None, "stdout": "", "stderr": reason, "finished_at": utcnow()}
                   for c in task["id_computers"] if c not in done]
        if missing:
            self.db.tasks.update_one({"_id": tid}, {"$push": {"results": {"$each": missing}}})
        self._finish(task, _status([r["exit_code"] for r in task.get("results", [])] + [None] * len(missing)))

    def _finish(self, task: dict, status: str) -> None:
        self._set_state({"_id": task["_id"]}, "finished", status=status)
        log.info("task %s -> %s", task["_id"], status)
        self._notify(task, status)

    def _safe_process(self, task_id: str) -> None:
        try:
            self.process(ObjectId(task_id))
        except Exception:  # never let a task kill the worker thread silently
            log.exception("task %s crashed", task_id)
            self._fail_task(ObjectId(task_id), "internal runner error")

    def process(self, tid: ObjectId) -> None:
        # claim: pending (or no state) -> active; a task already taken is ignored
        task = self.db.tasks.find_one_and_update(
            {"_id": tid, "$or": [{"state": "pending"}, {"state": {"$exists": False}}]},
            {"$set": {"state": "active", "date": utcnow(), "notification": False}},
            return_document=ReturnDocument.AFTER)
        if task is None:
            return
        script = self.db.scripts.find_one({"_id": task["id_script"]})
        if script is None or not script.get("storage_path") or not Path(script["storage_path"]).is_file():
            self._fail_task(tid, "script or its content no longer exists")
            return
        text = Path(script["storage_path"]).read_text("utf-8")
        interpreter = script.get("interpreter", "bash")

        def run_one(computer_id):
            computer = self.db.computers.find_one({"_id": computer_id})
            if computer is None:
                code, out, err = None, "", "computer was removed"
            else:
                try:
                    code, out, err = self.executor.run(computer, text, interpreter, task.get("arguments", []))
                    self._station_status(computer["_id"], True)
                except StationUnreachable as exc:
                    code, out, err = None, "", f"unreachable: {exc}"
                    self._station_status(computer["_id"], False)
                except TimeoutError as exc:
                    code, out, err = None, "", str(exc)
            self._add_result(tid, computer_id, code, out, err)

        with ThreadPoolExecutor(max_workers=8, thread_name_prefix=f"t-{tid}") as inner:
            list(inner.map(run_one, task["id_computers"]))

    def _station_status(self, computer_id, online: bool) -> None:
        upd = {"status": "online" if online else "offline"}
        if online:
            upd["last_seen"] = utcnow()
        self.db.computers.update_one({"_id": computer_id}, {"$set": upd})

    def _notify(self, task: dict, status: str) -> None:
        if not settings.notify_url:
            return
        payload = json.dumps({"event": "task.finished", "task_id": str(task["_id"]), "status": status,
                              "id_user": str(task.get("id_user")),
                              "href": f"{settings.job_status_url}/tasks/{task['_id']}"}).encode()
        req = urllib.request.Request(settings.notify_url, data=payload, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=5).close()
        except OSError as exc:
            log.warning("notification failed: %s", exc)

    def recover(self) -> None:
        """Tasks interrupted by a runner restart (only tasks launched through the service, not mock data)."""
        launched = {"id_launch": {"$exists": True}}
        for t in self.db.tasks.find({**launched, "state": "active"}, {"_id": 1}):
            self._fail_task(t["_id"], "runner restarted during execution")
        for t in self.db.tasks.find({**launched, "$or": [{"state": "pending"}, {"state": {"$exists": False}}]},
                                    {"_id": 1}):
            self.submit(str(t["_id"]))


def monitor_loop(db, interval: int) -> None:
    """FR-CLUST-03: periodic reachability probe of every station's SSH port."""
    while True:
        for c in db.computers.find({}, {"ip_address": 1, "ssh_port": 1}):
            try:
                socket.create_connection((c["ip_address"], c.get("ssh_port", 22)), timeout=3).close()
                db.computers.update_one({"_id": c["_id"]}, {"$set": {"status": "online", "last_seen": utcnow()}})
            except OSError:
                db.computers.update_one({"_id": c["_id"]}, {"$set": {"status": "offline"}})
        time.sleep(interval)


def _listen() -> Listener:
    """Unix domain socket of the IPC channel. Only the REST service and the runner mount its directory;
    the HMAC challenge (IPC_AUTHKEY) authenticates the peer, so the socket itself is world-writable
    (the REST service runs as another user)."""
    path = settings.ipc_socket
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    if os.path.exists(path):
        os.unlink(path)                      # stale socket from a previous run
    listener = Listener(path, family="AF_UNIX", authkey=settings.ipc_authkey)
    os.chmod(path, 0o666)
    return listener


def serve() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    db = MongoClient(settings.mongo_uri)[settings.mongo_db]
    executor = DryRunExecutor() if settings.runner_mode == "dry-run" else SSHExecutor()
    runner = Runner(db, executor)
    runner.recover()
    interval = int(os.getenv("MONITOR_INTERVAL", "60"))
    if interval > 0 and settings.runner_mode != "dry-run":
        threading.Thread(target=monitor_loop, args=(db, interval), daemon=True, name="monitor").start()

    with _listen() as listener:
        log.info("runner (%s mode) listening on %s", settings.runner_mode, settings.ipc_socket)
        accept_loop(listener, runner.submit)


def accept_loop(listener: Listener, submit, max_connections: int | None = None) -> None:
    """Accept IPC connections: {"op": "run", "task_ids": [...]} -> ack {"ok": true}, then submit each id."""
    served = 0
    while max_connections is None or served < max_connections:
        try:
            conn = listener.accept()
        except Exception as exc:  # bad authkey, aborted handshake...
            log.warning("rejected IPC connection: %s", exc)
            continue
        finally:
            served += 1
        with conn:
            try:
                msg = conn.recv()
                if not isinstance(msg, dict) or msg.get("op") != "run":
                    conn.send({"ok": False, "error": "unknown operation"})
                    continue
                ids = [str(ObjectId(t)) for t in msg["task_ids"]]
                conn.send({"ok": True})
                for tid in ids:
                    submit(tid)
            except (EOFError, OSError, KeyError, InvalidId, TypeError) as exc:
                log.warning("bad IPC message: %s", exc)
                try:
                    conn.send({"ok": False, "error": "bad message"})
                except OSError:
                    pass


if __name__ == "__main__":
    serve()
