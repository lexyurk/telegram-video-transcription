#!/usr/bin/env bash
# Runs release.sh against real containers: tiny images in a local registry instead of the bot.
# The two parts are independent and run at the same time.
set -euo pipefail

if [[ -z ${1:-} ]]; then
  "$0" releases & first=$!
  "$0" interruptions & second=$!
  status=0
  wait $first || status=1
  wait $second || status=1
  exit $status
fi
part=$1
export CONTAINER=release-test-$part-bot LOCAL_IMAGE=release-test-$part
registry=release-test-$part-registry

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
work=$(mktemp -d)
source_label="org.opencontainers.image.source=https://github.com/lexyurk/telegram-video-transcription"
export REPO_DIR=$work/server STATE_DIR=$work/state START_TIMEOUT=10 STEADY_TIME=2
export COMPOSE_PROJECT_NAME=release-test-$part

cleanup() {
  docker rm -fv "$CONTAINER" "$registry" >/dev/null 2>&1 || true
  docker network rm "release-test-${part}_default" >/dev/null 2>&1 || true
  docker images --quiet --no-trunc --filter "label=release-test=$part" | sort -u | xargs -r docker rmi -f >/dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT

docker run -d --name "$registry" -p 127.0.0.1::5000 registry:2 >/dev/null
REMOTE_IMAGE=$(docker port "$registry" 5000/tcp)/bot:main
export REMOTE_IMAGE

git init -q -b main "$work/origin"
git -C "$work/origin" config uploadpack.allowAnySHA1InWant true
commit() { git -C "$work/origin" -c user.name=test -c user.email=test@example.invalid commit -q "$@"; }

# publish NAME SCRIPT: a commit and its image, as CI makes them from main
publish() {
  cat >"$work/origin/docker-compose.yml" <<COMPOSE
services:
  telegram-bot:
    image: $LOCAL_IMAGE:current
    container_name: $CONTAINER
    restart: unless-stopped
    stop_grace_period: 1s
    environment: {RELEASE: "$1"}
COMPOSE
  git -C "$work/origin" add -A
  commit -m "$1"
  docker build -q -t "$REMOTE_IMAGE" --label "release-test=$part" --label "$source_label" \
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
  env=$(docker inspect --format '{{.State.Running}} {{.Config.Env}}' "$CONTAINER")
  [[ $env == true* && $env == *"NAME=$1"* && $env == *"RELEASE=$1"* ]] || fail "expected $1, found $env"
  echo "ok: $2"
}
container() { docker inspect --format '{{.Id}}' "$CONTAINER"; }

good='echo Bot is running; exec sleep 1000'
publish one "$good"
git clone -q "$work/origin" "$REPO_DIR"

# A first run that was interrupted before its check must not count as good.
docker build -q -t "$LOCAL_IMAGE:current" --label "release-test=$part" --label org.opencontainers.image.revision=unchecked - >/dev/null <<DOCKER
FROM busybox:1.37
CMD ["sh", "-c", "exec sleep 1000"]
DOCKER
docker compose --project-directory "$REPO_DIR" up -d 2>/dev/null
release update || fail "first release"
[[ $(docker image inspect --format '{{.Id}}' "$LOCAL_IMAGE:good") == $(docker inspect --format '{{.Image}}' "$CONTAINER") ]] || fail "good tag"
expect one "first release"


if [[ $part == releases ]]; then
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
else
publish two "$good"
release update || fail "second release"
publish three "$good"
release update || fail "third release"

publish crash2 'exit 1'
release update && fail "a crashing release was accepted"
release rollback || fail "rollback after a rejected release"
expect two "a rejected release does not use up the rollback"
release update || fail "update after that rollback"
expect two "the rejected release stays rejected after a rollback"

publish four "$good"
touch -d '1 hour ago' "$REPO_DIR/.git/index.lock"
mv "$work/origin" "$work/gone"
release update && fail "a release without its commit was accepted"
expect two "nothing changes when the commit cannot be fetched"
mv "$work/gone" "$work/origin"
release update || fail "after the commit can be fetched"
expect four "the release is installed once its commit can be fetched"

# The states that a reboot can leave behind.
docker image inspect --format '{{.Id}}' "$LOCAL_IMAGE:good" >>"$STATE_DIR/rejected"
release update || fail "interrupted rollback"
expect two "an interrupted rollback is finished"
docker stop -t 1 "$CONTAINER" >/dev/null
release update || fail "stopped container"
expect two "a bot that was left stopped is started"
rm "$STATE_DIR/rejected"
docker pull -q "$REMOTE_IMAGE" >/dev/null
docker tag "$REMOTE_IMAGE" "$LOCAL_IMAGE:current"
git -C "$REPO_DIR" fetch -q
git -C "$REPO_DIR" checkout -q origin/main
docker compose --project-directory "$REPO_DIR" up -d 2>/dev/null
release update || fail "interrupted installation"
expect four "an interrupted installation is finished"
release rollback || fail "rollback after an interrupted installation"
expect two "rollback works after an interrupted installation"
fi

count=$(docker images --quiet --no-trunc --filter "label=release-test=$part" | sort -u | wc -l)
((count <= 4)) || fail "$count images are kept"
echo "ok: old images are removed"
