#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
root=$PWD
image=ghcr.io/music-assistant/server:2.11.1
name=sf-test-$(date +%s)-$$
network=$name-internal
volume=$name-models
docker network create --internal "$network" >/dev/null
cleanup() {
  if [ "$?" -ne 0 ]; then docker logs --tail 35 "$name" 2>/dev/null || true; fi
  docker stop "$name" >/dev/null 2>&1 || true
  docker network rm "$network" >/dev/null || true
  docker volume rm "$volume" >/dev/null || true
}
trap cleanup EXIT
docker volume create "$volume" >/dev/null
worker=${1:-sf-worker-test:local}
if [ "$#" -eq 0 ]; then
  docker build -t "$worker" .
fi
# Download public weights before entering the isolated test network.
docker run --rm -v "$volume:/models" -w /opt/smart-fades \
  --entrypoint /app/venv/bin/python "$worker" -c 'import asyncio,worker; asyncio.run(worker.analyzer())'
export SF_TOKEN=$(openssl rand -hex 32)
docker run --rm -d --name "$name" --network "$network" \
  -e SF_SERVER=127.0.0.1 -e SF_TOKEN -v "$volume:/models" "$worker" >/dev/null
docker run --rm --network "container:$name" -e SF_ISOLATED_TEST=1 -e SF_TOKEN \
  -v "$root/tests:/lab/tests:ro" \
  -v "$root/smart_fades:/app/venv/lib/python3.14/site-packages/music_assistant/providers/smart_fades:ro" \
  --entrypoint /app/venv/bin/python "$image" -u /lab/tests/server.py
