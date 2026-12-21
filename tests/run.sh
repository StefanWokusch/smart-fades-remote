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
  docker stop "$name" >/dev/null 2>&1 || true
  docker network rm "$network" >/dev/null || true
  docker volume rm "$volume" >/dev/null || true
}
trap cleanup EXIT
docker volume create "$volume" >/dev/null
# Warm up public weights. No port or test token is present during download.
docker run --rm -v "$root/worker.py:/lab/worker.py:ro" -v "$root/tests:/lab/tests:ro" -v "$volume:/models" -e TORCH_HOME=/models \
  --entrypoint /app/venv/bin/python "$image" /lab/tests/warmup.py
docker run --rm -d --name "$name" --network "$network" \
  -e SF_ISOLATED_TEST=1 -v "$root/worker.py:/lab/worker.py:ro" -v "$root/tests:/lab/tests:ro" -v "$volume:/models" -e TORCH_HOME=/models \
  --entrypoint /app/venv/bin/python "$image" /lab/tests/start_worker.py >/dev/null
docker run --rm --network "container:$name" -e SF_ISOLATED_TEST=1 -v "$root/tests:/lab/tests:ro" \
  -v "$root/smart_fades:/app/venv/lib/python3.14/site-packages/music_assistant/providers/smart_fades:ro" \
  --entrypoint /app/venv/bin/python "$image" -u /lab/tests/server.py
