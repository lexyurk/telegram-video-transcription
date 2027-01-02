#!/usr/bin/env bash
# Runs release.sh against real containers: tiny images in a local registry instead of the bot.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
work=$(mktemp -d)
source_label="org.opencontainers.image.source=https://github.com/lexyurk/telegram-video-transcription"
export REPO_DIR=$work/server STATE_DIR=$work/state START_TIMEOUT=6 STEADY_TIME=2
export COMPOSE_PROJECT_NAME=release-test

if docker inspect telegram-transcription-bot >/dev/null 2>&1; then
  echo "A bot container already exists here. This test would replace it." >&2
  exit 1
fi

cleanup() {
  docker rm -f telegram-transcription-bot release-test-registry >/dev/null 2>&1 || true
  docker network rm release-test_default >/dev/null 2>&1 || true
  docker images --quiet --no-trunc --filter label=release-test | sort -u | xargs -r docker rmi -f >/dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT

docker run -d --name release-test-registry -p 127.0.0.1::5000 registry:2 >/dev/null
REMOTE_IMAGE=$(docker port release-test-registry 5000/tcp)/bot:main
export REMOTE_IMAGE

git init -q -b main "$work/origin"
git -C "$work/origin" config uploadpack.allowAnySHA1InWant true
commit() { git -C "$work/origin" -c user.name=test -c user.email=test@example.invalid commit -q "$@"; }

# publish NAME SCRIPT: a commit and its image, as CI makes them from main
publish() {
  cat >"$work/origin/docker-compose.yml" <<COMPOSE
services:
  telegram-bot:
    image: transcription-bot:current
    container_name: telegram-transcription-bot
    restart: unless-stopped
    stop_grace_period: 1s
    environment: {RELEASE: "$1"}
COMPOSE
  git -C "$work/origin" add -A
  commit -m "$1"
  docker build -q -t "$REMOTE_IMAGE" --label release-test --label "$source_label" \
    --label "org.opencontainers.image.revision=$(git -C "$work/origin" rev-parse HEAD)" - >/dev/null <<DOCKER
FROM busybox:1.37
ENV NAME=$1
CMD ["sh", "-c", "$2"]
DOCKER
  docker push -q "$REMOTE_IMAGE" >/dev/null
  docker rmi "$REMOTE_IMAGE" >/dev/null
}

release() { bash "$here/release.sh" "$@" 2>"$work/log"; }
fail() {
  echo "FAILED: $*" >&2
  cat "$work/log" >&2
  exit 1
}
# expect NAME: this image runs, with the docker-compose.yml of the same commit
expect() {
  local env
  env=$(docker inspect --format '{{.State.Running}} {{.Config.Env}}' telegram-transcription-bot)
  [[ $env == true* && $env == *"NAME=$1"* && $env == *"RELEASE=$1"* ]] || fail "expected $1, found $env"
  echo "ok: $2"
}
container() { docker inspect --format '{{.Id}}' telegram-transcription-bot; }

good='echo Bot is running; exec sleep 1000'
publish one "$good"
git clone -q "$work/origin" "$REPO_DIR"

release update || fail "first release"
expect one "first release"

before=$(container)
release update || fail "no new release"
[[ $(container) == "$before" ]] || fail "restarted without a new release"
echo "ok: nothing happens without a new release"

publish two "$good"
release update || fail "second release"
expect two "a new release is installed"

publish crash 'echo starting; exit 1'
release update && fail "a crashing release was accepted"
expect two "a release that crashes is rolled back"
before=$(container)
release update || fail "after a rejected release"
[[ $(container) == "$before" ]] || fail "the rejected release was tried again"
echo "ok: a rejected release is not tried again"

publish late 'echo Bot is running; sleep 1; exit 1'
release update && fail "a release that crashes after its start was accepted"
expect two "a release that crashes after its start is rolled back"

publish three "$good"
release update || fail "release after a rejected one"
expect three "the next good release is installed"

release rollback || fail "rollback"
expect two "manual rollback"
release update || fail "update after rollback"
expect two "the timer does not undo a rollback"
release retry || fail "retry"
expect three "retry installs the release again"

publish four "$good"
docker pull -q "$REMOTE_IMAGE" >/dev/null
docker image inspect --format '{{.Id}}' "$REMOTE_IMAGE" >"$STATE_DIR/candidate"
release update || fail "interrupted release"
expect four "an interrupted release is continued"
release rollback || fail "rollback after an interrupted release"
expect three "rollback works after an interrupted release"

count=$(docker images --quiet --no-trunc --filter label=release-test | sort -u | wc -l)
((count <= 3)) || fail "$count images are kept"
echo "ok: old images are removed"
