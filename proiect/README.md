# Cluster Manager – REST services (POS, Labs 3–5 + project)

The REST side of the distributed system described in Lab 1 v2. It is made of separate services, each
in its own container:

| Service | Port | Base path | Role |
|---|---|---|---|
| **Job Management** (`app.main`) | 8000 | `/api/manager` | computers, clusters, scripts, users/assignments; launches tasks |
| **Job Status Service** (`app.job_status`) | 8001 | `/api/jobs` | task history (read-only) + WebSocket notifications |
| **SSH executor** (`app.ipc.runner`) | – | Unix socket | runs the scripts on the stations over SSH, writes the task results |
| **Identity service** (`idm/`, Lab 2) | 50051 | gRPC | login, token validation |

Stack: Python 3.10+, FastAPI, MongoDB (motor/pymongo), paramiko (SSH), gRPC (Identity service from Lab 2) for token validation.

```
app/
  main.py              Job Management app: root entry point, OpenAPI
  job_status.py        Job Status Service app (separate container)
  common.py            shared helpers, 400/415/422 error mapping
  config.py            settings from environment variables
  db.py                Model: Mongo connection, unique indexes, transaction helper
  schemas.py           Model: input DTOs + validation rules
  views.py             View: output DTOs with HATEOAS links (self, parent, actions)
  controllers/         Controller: computers, clusters, users, scripts, tasks (launch), script-requests,
                       job_status (history + WebSocket)
  assignments.py       maintainer <-> computer/cluster assignments (one MongoDB transaction each)
  security.py          token validation (gRPC) + RBAC (admin / maintainer)
  idm.py               gRPC client of the Lab 2 Identity service (ValidateToken)
  proto/               idm.proto + generated stubs
  scope.py             what a maintainer may see (computers assigned to them + those of their clusters)
  ipc/dispatcher.py    REST -> SSH executor IPC client (Unix domain socket)
  ipc/runner.py        SSH executor: task processing, results, station monitoring, notifications
deploy/                Mongo users init script, station (sshd) image, docker-manual.sh (Lab 5 without Compose)
tools/                 mint_token.py (Login via gRPC -> token), gen_keys.sh (runner SSH keys), seed_history,
                       ws_client, gen_postman
tests/                 API tests on an in-memory MongoDB
```

## Running it

First, once: `./tools/gen_keys.sh` (SSH keys of the executor) and `cp .env.example .env` (change the secrets).

**Docker, step by step (Lab 5):** `deploy/docker-manual.sh` does what the lab asks without Compose.
It builds the images, creates the virtual networks (`docker network create`), and runs every container
with a symbolic name (`--name`) on that network (`--network`). Databases start first; the services start
only after each database reports healthy, because a started container is not yet a ready server.
```bash
./deploy/docker-manual.sh up       # down: remove containers + networks; purge: also the data volumes
```
The symbolic names are configured through environment variables, and the services use them as host names:
`MONGO_HOST=mongo`, `IDM_DB_HOST=idm-db`, `IDM_HOST=idm`, and also `RUNNER_HOST`, `API_HOST`, `JOBS_HOST`,
`NETWORK`, `API_PORT`, `JOBS_PORT`, `IDM_PORT`. The full list is at the top of the script. Under the hood:
```bash
docker network create pos-backend
docker run -d --name mongo  --network pos-backend --health-cmd ... mongo:7 ...     # 1. databases
docker run -d --name idm-db --network pos-backend --health-cmd ... mariadb:11
#    wait until both are healthy
docker run -d --name idm --network pos-backend -p 127.0.0.1:50051:50051 -e DB_HOST=idm-db ... pos-idm
docker run -d --name runner --network pos-backend -v pos-ipc:/run/ipc ... pos-service python -m app.ipc.runner
docker run -d --name api --network pos-backend -p 8000:8000 -e MONGO_URI=mongodb://...@mongo:27017/... pos-service
docker run -d --name job-status --network pos-backend -p 8001:8001 ... pos-service uvicorn app.job_status:app ...
```

**Docker Compose (optional task):** `docker compose up --build`. Both ways start the same containers:
* a secured MongoDB: `--auth`, the lab's users, and a single-node replica set `rs0` for transactions,
  initiated by the healthcheck;
* MariaDB and the Identity service;
* the two REST services and the SSH executor;
* two stations at `172.28.0.11` and `172.28.0.12` (user `maintenance`, port 22).

Swagger UI is at `http://localhost:8000/api/manager/docs` and `http://localhost:8001/api/jobs/docs`.

**Locally without Docker** (needs a mongod on localhost and the Identity service):
```bash
pip install -r requirements-dev.txt
MONGO_TRANSACTIONS=0 uvicorn app.main:app --reload                     # Job Management (a standalone mongod has no transactions)
uvicorn app.job_status:app --port 8001 --reload                         # Job Status Service
RUNNER_MODE=dry-run python -m app.ipc.runner                            # SSH executor that only pretends
python -m tools.mint_token USER PASSWORD                                # token from the Identity service
pytest -q
```

**Postman:** run `python -m tools.gen_postman` and import `postman/*.json`. The collection covers both
services (`{{base_url}}`, `{{jobs_url}}`). Alternatively, *Import → Link* each `openapi.json`.

## Authorization

Tokens are issued by the **Identity service** (Lab 2). Every route of both REST services sends the bearer token to its gRPC
`ValidateToken` (`IDM_GRPC_ADDR`, default `localhost:50051`): invalid/missing -> **401**, service down -> **503**,
wrong role -> **403**. The returned claims are `sub` (the user's uid) and `role` (`administrator` / `maintainer`).
`sub` identifies a maintainer everywhere through `users.id_user_grpc`.

| Action | Admin | Maintainer |
|---|---|---|
| Create, edit and delete computers, clusters, scripts; upload script files | ✔ | ✘ |
| Assign maintainers to computers / clusters, attach scripts to computers / clusters | ✔ | ✘ |
| View computers / clusters | all | computers assigned to them + computers of clusters assigned to them |
| View users (`/users`) | all | only their own document |
| Mark a script for deletion (`PATCH {"marked_for_deletion": true}`) | ✔ | ✔ |
| Request a new script (`POST /script-requests`) | ✘ | ✔ |
| Launch tasks (`POST /tasks`) | ✘ (**403**) | ✔ (on assigned stations) |
| View tasks (Job Status Service) | all | their own (**403** for another user's) |
| Open a notification WebSocket | ✘ | ✔ |

## Job Management endpoints (`/api/manager`)

| Route | Methods |
|---|---|
| `/` | GET – links to every collection |
| `/computers` | GET (`?page&items_per_page&status`), POST |
| `/computers/{id}` | GET, PUT (create/replace), PATCH, DELETE |
| `/computers/{id}/scripts` | GET (`?is_active=true|false`, `?verbose`, pagination) |
| `/computers/{id}/scripts/{scriptId}` | GET, PUT `{"is_active": bool}`, DELETE |
| `/computers/{id}/users/{id_user_grpc}` | PUT `{"username"}` / DELETE (assignment) |
| `/clusters` · `/clusters/{id}` | same pattern as computers |
| `/clusters/{id}/computers[/{computerId}]` | GET · PUT / DELETE (membership) |
| `/clusters/{id}/scripts[/{scriptId}]` | GET (`?is_active`, `?verbose`, pagination) · PUT `{"is_active": bool}` / DELETE |
| `/clusters/{id}/users/{id_user_grpc}` | PUT `{"username"}` / DELETE (assignment) |
| `/users` · `/users/{id}` | GET – maintainers with their assigned computers / clusters |
| `/scripts` · `/scripts/{id}` | GET (`?markedForDeletion`), POST · GET, PUT, PATCH, DELETE |
| `/scripts/{id}/content` | PUT (multipart field `file` or `text/plain` body), GET |
| `/tasks` | POST `{"id_script", "computer_id"? \| "cluster_id"?, "arguments"?}` → **202** + `Location` (Job Status Service) |
| `/script-requests` · `/script-requests/{id}` | GET, POST · GET, PATCH (approve/reject) |
| `/openapi.json` | GET – OpenAPI 3.1 document (public) |

### Status codes (as specified in Lab 3)
* **201** on creation (with `Location`). **204** when PUT replaces an existing resource or DELETE succeeds.
* **404** for an unknown id. Maintainers also get 404 for stations outside their clusters, so those stations are not revealed.
* **409** for a unique constraint (hostname, cluster name, script name, username), a cluster rule (see below)
  or an impossible state (running a script with no content, or one marked for deletion).
* **415** when the `Content-Type` is not accepted (the body is not `application/json`).
* **422** when a mandatory property is missing or a value is not allowed (unknown property, wrong type,
  bad IP, hostname, port, interpreter, unknown `id_script`…).
* **400** for malformed JSON and bad query/path parameters (e.g. `page=0`). **401/403** for missing tokens or wrong roles.
* **202** for task launches. **503** (+`Retry-After`) when the SSH executor is unreachable.

### Clusters, scripts and assignments
* A computer belongs to at most one cluster. The scripts of a cluster's computers are managed **only at
  cluster level**: `PUT/DELETE /clusters/{id}/scripts/{sid}` changes the cluster and copies its script list
  to every member in the same transaction. Changing a member's scripts directly → **409**.
* Adding a computer (navigation route or `computer_ids` in POST/PUT) that is in another cluster, or whose
  scripts (`script_id` + `is_active`) differ from the cluster's → **409**. A computer leaving a cluster keeps its scripts.
* `PUT /{computers|clusters}/{id}/users/{id_user_grpc}` assigns a maintainer, identified by their uid in the
  Identity service, with body `{"username": ...}`. The first assignment creates their `users` document.
  Assigning and revoking update `id_users` (computers/clusters) and `id_comp_clust` (users, `[{id, type}]`)
  in **one MongoDB transaction**; deleting a computer or cluster removes it from `id_comp_clust` too.

### HATEOAS
Every representation has `self` and `parent`. The other links depend on the role and the state.
For example, a script without uploaded content has no `content`/`run` link, and a script already
marked for deletion has no `mark-for-deletion` link. Collections also expose `first/prev/next/last`.
Links use the `{"href": ..., "type": "POST"}` form from the lab. Links to the other service are absolute.
They are built from `MANAGER_URL` and `JOB_STATUS_URL`.

## Launching tasks (project)
1. A maintainer calls `POST /api/manager/tasks` with `{"id_script"}` plus `"computer_id"`, `"cluster_id"`,
   or neither. Neither means all their stations (FR-SCR-04). Only stations where the script is attached
   **and active** are targeted.
2. The Job Management service creates the `tasks` documents with `state=pending` and `notification=false`:
   * one document for a computer, or one for a whole cluster;
   * one per station for "all my stations".

   It sends their ids to the SSH executor over a **Unix domain socket** (`IPC_SOCKET`;
   `multiprocessing.connection`, HMAC-authenticated with `IPC_AUTHKEY`) and answers **202** at once (NFR-PERF-01).
   `Location` points to the task in the Job Status Service (`JOB_STATUS_URL/tasks/{id}`). When there are
   several tasks, it points to `JOB_STATUS_URL/tasks?launchId=...`.
3. The executor moves the task to `active` and streams the script over SSH, using key auth only, into
   `bash -s` / `sh -s` / `python3 -`. Arguments are shell-quoted, nothing is written on the station, and up
   to 8 stations run in parallel.
   * Each station appends `{id_comp, exit_code, stdout, stderr, finished_at}` to `results`; output is
     truncated to 64 KB.
   * The last station moves the task to `finished`. Its `status` is `succeeded` if every exit code is 0,
     `failed` if none is, and `partial` otherwise.
   * **Every state change sets `notification=false`.**
4. The executor also checks every station's SSH port each `MONITOR_INTERVAL` seconds and updates
   `status`/`last_seen` (FR-CLUST-03). If `NOTIFY_URL` is set, it POSTs a `task.finished` event (FR-ASYNC-03).

## Job Status Service (`/api/jobs`, Lab 4)
The `tasks` collection (Lab 4, Table 1) has these fields: `id_user`, `id_script`,
`target {id, type: computer|cluster}`, `date`, `state` (pending/active/finished; missing means pending),
`status`, `results` and `notification`. The service is read-only. Its only write sets `notification` to
true once a state has been pushed. Notification sessions live in its memory.

| Route | Who | Purpose |
|---|---|---|
| `GET /tasks` | admin: all tasks; maintainer: own | filters `state`, `status`, `userId`, `scriptId`, `computerId`, `clusterId`, `launchId`, `notification`, `since`; no `results` |
| `GET /tasks/{id}` | admin: any; maintainer: own (**403** for another user's, 404 if unknown) | includes `results` |
| `POST /notifications` | maintainer | starts a session; returns a one-time `uri` (valid `WS_SESSION_TTL`=60 s) |
| `GET /notifications/{token}` | the holder of the token | WebSocket upgrade |

Over the WebSocket the service polls every `WS_POLL_INTERVAL` seconds (default 2). For each of the
user's tasks whose `notification` is false or missing, it sends the current state as
`{"event": "task.pending|task.active|task.finished", "task": {...}}` and then sets `notification` to true.
* The executor resets the flag at the next state change, so every transition is sent once.
* A finished task never changes again, so only the first `finished` notification is sent.
* Notifications carry `status` and the `self` link, never the script output.

Admins cannot open a stream, because it would consume the notifications of the maintainers who requested
the tasks. They use `GET /tasks` instead.

```bash
python -m tools.seed_history --count 60      # mock tasks (docker: docker compose exec api python -m tools.seed_history)
python -m tools.ws_client ana PASSWORD       # demo client: session + WebSocket, prints every state change
```

The IPC socket lives in a volume mounted only by `api` and `runner`. Keep `IPC_AUTHKEY` secret.
