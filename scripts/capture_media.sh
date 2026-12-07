#!/bin/sh
# Re-create docs/portfolio/*.png and demo.gif from a fresh demo stack.
# WARNING: `docker compose down -v` deletes the local demo database first.
# Chromium runs only inside the `capture` container and may only reach `web`.
set -eu
cd "$(dirname "$0")/.."
OUT=docs/portfolio
mkdir -p "$OUT"
run_capture() {
  docker compose --profile media run --rm --no-deps --user "$(id -u):$(id -g)" -e HOME=/tmp \
    -v "$PWD/$OUT:/out" capture python capture.py "$1" /out
}

docker compose --profile media build capture
docker compose down -v
docker compose up -d --build --wait
# Wait until the worker has triaged the demo inbox.
for _ in $(seq 1 30); do
  n=$(docker compose exec -T db psql -U postgres -d hitl -tAc \
    "SELECT count(*) FROM hitl.requests WHERE status IN ('received', 'processing')")
  [ "$n" = "0" ] && break
  sleep 2
done
run_capture cover
run_capture gif
run_capture shots
ls -l "$OUT"
