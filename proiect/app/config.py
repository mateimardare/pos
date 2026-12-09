"""Runtime configuration, read from environment variables."""
import os
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    return os.getenv(name, default)


@dataclass(frozen=True)
class Settings:
    # MongoDB - the service connects with the readWrite user (see deploy/mongo-init)
    mongo_uri: str = field(default_factory=lambda: _env("MONGO_URI", "mongodb://localhost:27017"))
    mongo_db: str = field(default_factory=lambda: _env("MONGO_DB", "cluster_manager"))
    # Multi-document transactions need a replica set (docker-compose runs a single-node one).
    # MONGO_TRANSACTIONS=0 runs the same steps without a transaction (tests, standalone mongod).
    mongo_transactions: bool = field(default_factory=lambda: _env("MONGO_TRANSACTIONS", "1") == "1")

    # Uploaded script files
    scripts_dir: str = field(default_factory=lambda: _env("SCRIPTS_DIR", "./data/scripts"))
    max_script_size: int = field(default_factory=lambda: int(_env("MAX_SCRIPT_SIZE", str(256 * 1024))))

    # IPC channel between the REST service and the SSH executor (runner): a Unix domain socket
    ipc_socket: str = field(default_factory=lambda: _env("IPC_SOCKET", "./data/runner.sock"))
    ipc_authkey: bytes = field(default_factory=lambda: _env("IPC_AUTHKEY", "dev-ipc-key").encode())

    # Public base URLs of the two REST services (used in Location headers and cross-service links)
    manager_url: str = field(default_factory=lambda: _env("MANAGER_URL", "http://localhost:8000/api/manager").rstrip("/"))
    job_status_url: str = field(default_factory=lambda: _env("JOB_STATUS_URL", "http://localhost:8001/api/jobs").rstrip("/"))

    # Identity service (Lab 2, gRPC): validates the bearer tokens
    idm_grpc_addr: str = field(default_factory=lambda: _env("IDM_GRPC_ADDR", "localhost:50051"))
    idm_grpc_timeout: float = field(default_factory=lambda: float(_env("IDM_GRPC_TIMEOUT", "5")))

    # Runner (worker) settings
    runner_mode: str = field(default_factory=lambda: _env("RUNNER_MODE", "ssh"))  # ssh | dry-run
    runner_threads: int = field(default_factory=lambda: int(_env("RUNNER_THREADS", "4")))
    ssh_key_path: str = field(default_factory=lambda: _env("SSH_KEY_PATH", "./secrets/id_ed25519"))
    ssh_known_hosts: str = field(default_factory=lambda: _env("SSH_KNOWN_HOSTS", ""))
    ssh_accept_unknown_hosts: bool = field(default_factory=lambda: _env("SSH_ACCEPT_UNKNOWN_HOSTS", "0") == "1")
    ssh_timeout: int = field(default_factory=lambda: int(_env("SSH_TIMEOUT", "10")))
    script_timeout: int = field(default_factory=lambda: int(_env("SCRIPT_TIMEOUT", "300")))
    # Job Status Service: WebSocket notifications (sessions are kept in the service's memory)
    ws_poll_interval: float = field(default_factory=lambda: float(_env("WS_POLL_INTERVAL", "2")))
    ws_session_ttl: int = field(default_factory=lambda: int(_env("WS_SESSION_TTL", "60")))
    # Optional webhook of the Notification service, called when a task finishes
    notify_url: str = field(default_factory=lambda: _env("NOTIFY_URL", ""))


settings = Settings()
