#!/usr/bin/env bash
# Smoke test of the Docker image (CI and local): first start, /healthz, the login page through the published port,
# `user add`, `doctor` (may report missing keys, must not crash) and data kept over a new container.
# Usage: scripts/docker-smoke.sh <image> [host port]. Waits are bounded; the container and volume are removed.
set -euo pipefail

image="${1:?usage: scripts/docker-smoke.sh <image> [host port]}"
port="${2:-18765}"
name="nd-smoke-$$"
volume="nd-smoke-$$"
keys_volume="nd-smoke-keys-$$"
base="http://127.0.0.1:${port}"

cleanup() {
  docker rm -f "$name" >/dev/null 2>&1 || true
  docker volume rm "$volume" "$keys_volume" >/dev/null 2>&1 || true
}
trap cleanup EXIT

start() {
  docker run -d --name "$name" --init -e TZ=Africa/Tunis -p "127.0.0.1:${port}:8765" -v "${volume}:/data" -v "${keys_volume}:/keys" "$image" >/dev/null
}

wait_healthy() {
  for _ in $(seq 1 60); do # at most about 2 minutes
    status="$(docker inspect -f '{{.State.Health.Status}}' "$name")"
    if [ "$status" = healthy ]; then
      echo "healthy"
      return 0
    fi
    sleep 2
  done
  echo "not healthy in time (last status: ${status})" >&2
  docker logs "$name" >&2
  return 1
}

start
wait_healthy
grep -q 'wrote /data/config.toml' <<<"$(docker logs "$name" 2>&1)"
docker exec "$name" grep -q '^remote_access = "login"' /data/config.toml
docker exec "$name" grep -q '^timezone = "Africa/Tunis"' /data/config.toml
test "$(docker exec "$name" id -u)" = 10001

# The published port is not 8765, so its Host must be in [server] hosts.
docker exec "$name" sed -i "s|^hosts = \[\]|hosts = [\"127.0.0.1:${port}\"]|" /data/config.toml
docker restart "$name" >/dev/null
wait_healthy
test "$(curl -fsS "${base}/healthz")" = ok
test "$(curl -s -o /dev/null -w '%{http_code}' "${base}/login")" = 200
test "$(curl -s -o /dev/null -w '%{http_code}' "${base}/")" = 303

printf 'smoke-test-password-1\nsmoke-test-password-1\n' |
  docker exec -i "$name" news-digest user add --email smoke@example.com --admin 2>/dev/null

set +e
docker exec "$name" news-digest doctor
code=$?
set -e
if [ "$code" -gt 1 ]; then
  echo "doctor crashed (exit ${code})" >&2
  exit 1
fi

# A new container on the same volume keeps the config and the account, and does not run init again.
docker rm -f "$name" >/dev/null
start
wait_healthy
if grep -q 'first start' <<<"$(docker logs "$name" 2>&1)"; then
  echo "init ran again on an existing volume" >&2
  exit 1
fi
grep -q '^smoke@example.com  admin  active' <<<"$(docker exec "$name" news-digest user list)"
test "$(curl -s -o /dev/null -w '%{http_code}' "${base}/login")" = 200
# The master key of saved keys goes to its own volume, not to /data.
grep -q 'master key: /keys/master.key' <<<"$(docker exec "$name" news-digest keys list)"
echo "smoke test passed"
