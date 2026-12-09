#!/usr/bin/env bash
# Lab 5 without Docker Compose: build the images, create the virtual network, then run every container
# with a symbolic name (--name) attached to that network (--network): databases first, services after,
# waiting until each database really accepts connections (a started container is not a ready server).
#
#   ./deploy/docker-manual.sh up      # build + start everything
#   ./deploy/docker-manual.sh down    # stop and remove the containers and networks (data volumes are kept)
#   ./deploy/docker-manual.sh purge   # down + remove the data volumes
#
# Settings come from .env (credentials) and from these environment variables. The symbolic names of the
# database containers are also the host names the services use to reach them:
#   MONGO_HOST=mongo  IDM_DB_HOST=idm-db  IDM_HOST=idm  RUNNER_HOST=runner  API_HOST=api  JOBS_HOST=job-status
#   NETWORK=pos-backend  STATIONS_NETWORK=pos-stations  STATIONS_SUBNET=172.28.0.0/24 (stations at .11, .12)
#   API_PORT=8000  JOBS_PORT=8001  IDM_PORT=50051  (ports published on the host)
#   IMAGE_PREFIX=pos  VOLUME_PREFIX=pos
# The default stations subnet is the one of docker-compose.yml: stop that stack first, or change it.
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a

MONGO_HOST=${MONGO_HOST:-mongo}
IDM_DB_HOST=${IDM_DB_HOST:-idm-db}
IDM_HOST=${IDM_HOST:-idm}
RUNNER_HOST=${RUNNER_HOST:-runner}
API_HOST=${API_HOST:-api}
JOBS_HOST=${JOBS_HOST:-job-status}
NETWORK=${NETWORK:-pos-backend}
STATIONS_NETWORK=${STATIONS_NETWORK:-pos-stations}
STATIONS_SUBNET=${STATIONS_SUBNET:-172.28.0.0/24}
API_PORT=${API_PORT:-8000}
JOBS_PORT=${JOBS_PORT:-8001}
IDM_PORT=${IDM_PORT:-50051}
PREFIX=${IMAGE_PREFIX:-pos}          # image names: pos-service, pos-idm, pos-station
VP=${VOLUME_PREFIX:-pos}             # volume names: pos-mongo-data, pos-idm-data, pos-scripts, pos-ipc
STATION_NET_BASE=${STATIONS_SUBNET%.*}          # 172.28.0.0/24 -> 172.28.0
STATIONS=("station-01:${STATION_NET_BASE}.11" "station-02:${STATION_NET_BASE}.12")

MONGO_URI="mongodb://${MONGO_APP_USER}:${MONGO_APP_PASSWORD}@${MONGO_HOST}:27017/${MONGO_APP_DB}?authSource=${MONGO_APP_DB}&replicaSet=rs0"
MANAGER_URL=${MANAGER_URL:-http://localhost:${API_PORT}/api/manager}
JOB_STATUS_URL=${JOB_STATUS_URL:-http://localhost:${JOBS_PORT}/api/jobs}
CONTAINERS=("$JOBS_HOST" "$API_HOST" "$RUNNER_HOST" "${STATIONS[@]%%:*}" "$IDM_HOST" "$IDM_DB_HOST" "$MONGO_HOST")
VOLUMES=("$VP-mongo-data" "$VP-idm-data" "$VP-scripts" "$VP-ipc")

wait_healthy() {   # $1 = container; uses the --health-cmd given to docker run
  printf 'waiting for %s ' "$1"
  for _ in $(seq 1 60); do
    case "$(docker inspect -f '{{.State.Health.Status}}' "$1")" in
      healthy) echo ' ready'; return 0 ;;
      unhealthy) break ;;
    esac
    printf '.'; sleep 2
  done
  echo ' FAILED'; docker logs --tail 30 "$1"; exit 1
}

up() {
  echo "== images"
  docker build -q -t "$PREFIX-service" .                 # api, job-status and runner share one image
  docker build -q -t "$PREFIX-idm" ./idm
  docker build -q -t "$PREFIX-station" ./deploy/station

  echo "== networks"
  docker network inspect "$NETWORK" >/dev/null 2>&1 || docker network create "$NETWORK"
  docker network inspect "$STATIONS_NETWORK" >/dev/null 2>&1 || docker network create --subnet "$STATIONS_SUBNET" "$STATIONS_NETWORK"

  echo "== databases"
  # MongoDB: --auth + single-node replica set (transactions); keyFile generated at start, as in compose
  docker run -d --name "$MONGO_HOST" --network "$NETWORK" --restart unless-stopped \
    --env-file .env -e MONGO_INITDB_ROOT_USERNAME="$MONGO_ROOT_USER" -e MONGO_INITDB_ROOT_PASSWORD="$MONGO_ROOT_PASSWORD" \
    -v "$VP-mongo-data":/data/db -v "$PWD/deploy/mongo-init:/docker-entrypoint-initdb.d:ro" \
    --health-cmd "mongosh --quiet -u \"\$MONGO_INITDB_ROOT_USERNAME\" -p \"\$MONGO_INITDB_ROOT_PASSWORD\" --authenticationDatabase admin --eval 'try { rs.status() } catch (e) { rs.initiate({_id: \"rs0\", members: [{_id: 0, host: \"${MONGO_HOST}:27017\"}]}) } print(db.hello().isWritablePrimary)' | grep -q true" \
    --health-interval 5s --health-timeout 10s --health-retries 30 --health-start-period 20s \
    --entrypoint bash mongo:7 -c 'head -c 756 /dev/urandom | base64 > /tmp/mongo-keyfile && chmod 400 /tmp/mongo-keyfile && chown mongodb:mongodb /tmp/mongo-keyfile && exec docker-entrypoint.sh "$@"' \
    -- mongod --auth --replSet rs0 --keyFile /tmp/mongo-keyfile --bind_ip_all >/dev/null
  docker run -d --name "$IDM_DB_HOST" --network "$NETWORK" --restart unless-stopped \
    -e MARIADB_ROOT_PASSWORD="$IDM_DB_ROOT_PASSWORD" -e MARIADB_DATABASE=idm -e MARIADB_USER=idm_app \
    -e MARIADB_PASSWORD="$IDM_DB_PASSWORD" \
    -v "$VP-idm-data":/var/lib/mysql -v "$PWD/idm/schema.sql:/docker-entrypoint-initdb.d/01-schema.sql:ro" \
    --health-cmd "healthcheck.sh --connect --innodb_initialized" --health-interval 5s --health-retries 20 \
    mariadb:11 >/dev/null
  wait_healthy "$MONGO_HOST"
  wait_healthy "$IDM_DB_HOST"

  echo "== services"
  docker run -d --name "$IDM_HOST" --network "$NETWORK" --restart unless-stopped -p "127.0.0.1:${IDM_PORT}:50051" \
    -e DB_HOST="$IDM_DB_HOST" -e DB_PASSWORD="$IDM_DB_PASSWORD" -e JWT_SECRET="$IDM_JWT_SECRET" \
    -e JWT_ISSUER="http://${IDM_HOST}:50051" -e IDM_ADMIN_PASSWORD="$IDM_ADMIN_PASSWORD" \
    "$PREFIX-idm" >/dev/null
  for st in "${STATIONS[@]}"; do
    docker run -d --name "${st%%:*}" --hostname "${st%%:*}" --network "$STATIONS_NETWORK" --ip "${st#*:}" \
      --restart unless-stopped -v "$PWD/secrets/id_ed25519.pub:/keys/id_ed25519.pub:ro" "$PREFIX-station" >/dev/null
  done
  common=(-e MONGO_URI="$MONGO_URI" -e MONGO_DB="$MONGO_APP_DB" -e IDM_GRPC_ADDR="${IDM_HOST}:50051"
          -e MANAGER_URL="$MANAGER_URL" -e JOB_STATUS_URL="$JOB_STATUS_URL")
  ipc=(-e IPC_SOCKET=/run/ipc/runner.sock -e IPC_AUTHKEY="$IPC_AUTHKEY" -v "$VP-ipc":/run/ipc)
  docker run -d --name "$RUNNER_HOST" --network "$NETWORK" --restart unless-stopped --user 0 \
    "${common[@]}" "${ipc[@]}" -e RUNNER_MODE="${RUNNER_MODE:-ssh}" -e SSH_KEY_PATH=/run/secrets/ssh_key \
    -e SSH_ACCEPT_UNKNOWN_HOSTS=1 -e NOTIFY_URL="${NOTIFY_URL:-}" \
    -v "$PWD/secrets/id_ed25519:/run/secrets/ssh_key:ro" -v "$VP-scripts":/data/scripts:ro \
    "$PREFIX-service" python -m app.ipc.runner >/dev/null
  docker network connect "$STATIONS_NETWORK" "$RUNNER_HOST"
  docker run -d --name "$API_HOST" --network "$NETWORK" --restart unless-stopped -p "${API_PORT}:8000" \
    "${common[@]}" "${ipc[@]}" -e SCRIPTS_DIR=/data/scripts -v "$VP-scripts":/data/scripts \
    "$PREFIX-service" >/dev/null
  docker run -d --name "$JOBS_HOST" --network "$NETWORK" --restart unless-stopped -p "${JOBS_PORT}:8001" \
    "${common[@]}" "$PREFIX-service" uvicorn app.job_status:app --host 0.0.0.0 --port 8001 >/dev/null

  echo "== up"
  echo "Job Management: $MANAGER_URL   (docs: $MANAGER_URL/docs)"
  echo "Job Status:     $JOB_STATUS_URL   (docs: $JOB_STATUS_URL/docs)"
  echo "Identity gRPC:  127.0.0.1:${IDM_PORT}"
}

down() {
  docker rm -f "${CONTAINERS[@]}" >/dev/null 2>&1 || true
  docker network rm "$NETWORK" "$STATIONS_NETWORK" >/dev/null 2>&1 || true
  echo "containers and networks removed (volumes kept: ${VOLUMES[*]})"
}

case "${1:-}" in
  up) up ;;
  down) down ;;
  purge) down; docker volume rm "${VOLUMES[@]}" >/dev/null 2>&1 || true; echo "volumes removed" ;;
  *) echo "usage: $0 up|down|purge" >&2; exit 2 ;;
esac
