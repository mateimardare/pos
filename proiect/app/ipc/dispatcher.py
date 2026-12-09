"""REST side of the IPC channel to the SSH executor (FR-ASYNC-01, NFR-PERF-01).

The REST service never runs scripts itself. It stores the `tasks` documents and sends their ids to the
runner process over a Unix domain socket (IPC_SOCKET; multiprocessing.connection, HMAC-authenticated
with IPC_AUTHKEY), then answers the HTTP call immediately with 202 Accepted.
"""
import socket
from multiprocessing import AuthenticationError
from multiprocessing.connection import Client

from ..config import settings


class RunnerUnavailable(RuntimeError):
    pass


def dispatch(task_ids: list[str], timeout: float = 5.0) -> None:
    """Hand the tasks to the runner; it acknowledges them all at once."""
    old = socket.getdefaulttimeout()
    socket.setdefaulttimeout(timeout)
    try:
        with Client(settings.ipc_socket, family="AF_UNIX", authkey=settings.ipc_authkey) as conn:
            conn.send({"op": "run", "task_ids": list(task_ids)})
            if not conn.poll(timeout):
                raise RunnerUnavailable("runner did not acknowledge the tasks")
            ack = conn.recv()
            if not ack.get("ok"):
                raise RunnerUnavailable(ack.get("error", "runner rejected the tasks"))
    except (OSError, EOFError, AuthenticationError) as exc:     # wrong IPC_AUTHKEY -> AuthenticationError
        raise RunnerUnavailable(f"cannot reach runner at {settings.ipc_socket}: {exc}")
    finally:
        socket.setdefaulttimeout(old)
