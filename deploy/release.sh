#!/usr/bin/env bash
# Installs the newest image that CI published from main, and goes back if it does not start.
#
#   release.sh update     install the newest image, if there is one (the timer runs this)
#   release.sh rollback   go back to the previous release; the current one is not installed again
#   release.sh retry      allow the rejected release again
#   release.sh status     show what is running
#
# Only the telegram-bot container is ever touched.
set -euo pipefail

REMOTE_IMAGE=${REMOTE_IMAGE:-ghcr.io/lexyurk/telegram-video-transcription:main}
STATE_DIR=${STATE_DIR:-/var/lib/transcription-bot}
START_TIMEOUT=${START_TIMEOUT:-180} # seconds a release may take to start
STEADY_TIME=${STEADY_TIME:-30}      # seconds it must then run without a restart
CONTAINER=telegram-transcription-bot
CURRENT=transcription-bot:current
PREVIOUS=transcription-bot:previous
REPO_DIR=${REPO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}

log() { echo "$*" >&2; }
image_id() { docker image inspect --format '{{.Id}}' "$1" 2>/dev/null || true; }
running_id() { docker inspect --format '{{.Image}}' "$CONTAINER" 2>/dev/null || true; }
revision() { docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$1"; }
state() { cat "$STATE_DIR/$1" 2>/dev/null || true; }

# Run an image with the docker-compose.yml of the same commit.
start() {
  local image=$1 commit
  commit=$(revision "$image")
  if [[ -n $commit ]]; then
    git -C "$REPO_DIR" cat-file -e "$commit^{commit}" 2>/dev/null || git -C "$REPO_DIR" fetch --quiet origin "$commit"
    git -C "$REPO_DIR" checkout --quiet --detach "$commit"
  fi
  docker tag "$image" "$CURRENT"
  docker compose --project-directory "$REPO_DIR" up --detach --no-deps --no-build --pull never telegram-bot
}

healthy() {
  local deadline=$((SECONDS + START_TIMEOUT)) started last='' since=0
  while ((SECONDS < deadline)); do
    # .State.Running is also true while Docker waits to restart a crashed container.
    started=$(docker inspect --format '{{if eq .State.Status "running"}}{{.State.StartedAt}}{{end}}' "$CONTAINER" 2>/dev/null || true)
    if [[ -z $started || $started != "$last" ]]; then
      ((since == 0)) || return 1 # it started, then crashed
      last=$started
    elif ((since == 0)); then
      if docker logs --since "$started" "$CONTAINER" 2>&1 | grep 'Bot is running' >/dev/null; then
        since=$SECONDS deadline=$((SECONDS + STEADY_TIME + 10))
      fi
    elif ((SECONDS - since >= STEADY_TIME)); then
      return 0
    fi
    sleep 1
  done
  return 1
}

remove_old_images() {
  local id
  for id in $(docker images --quiet --no-trunc --filter "label=org.opencontainers.image.source=https://github.com/lexyurk/telegram-video-transcription" | sort -u); do
    if [[ $(docker image inspect --format '{{len .RepoTags}}' "$id") == 0 ]]; then
      docker rmi "$id" >/dev/null || true
    fi
  done
}

# The candidate file makes an interrupted release continue at the next run.
install_image() {
  local image=$1 running
  running=$(running_id)
  echo "$image" >"$STATE_DIR/candidate"
  if [[ -n $running && $running != "$image" ]]; then
    docker tag "$running" "$PREVIOUS"
  fi
  log "Installing $image ($(revision "$image"))"
  if start "$image" && healthy; then
    rm -f "$STATE_DIR/candidate" "$STATE_DIR/rejected"
    remove_old_images
    log "Installed $image"
    return 0
  fi
  docker logs --tail 30 "$CONTAINER" >&2 || true
  log "$image did not start. Going back to the previous release."
  if start "$(image_id "$PREVIOUS")" && healthy; then
    echo "$image" >"$STATE_DIR/rejected"
    log "The previous release runs again. $image is not tried again."
  else
    log "The previous release does not start either, so the cause is probably not the release."
  fi
  rm -f "$STATE_DIR/candidate"
  return 1
}

update() {
  local candidate newest
  candidate=$(state candidate)
  if [[ -n $candidate ]]; then
    log "Continuing an interrupted release."
    install_image "$candidate"
  fi
  docker pull --quiet "$REMOTE_IMAGE" >/dev/null
  newest=$(image_id "$REMOTE_IMAGE")
  if [[ $newest == "$(running_id)" || $newest == "$(state rejected)" ]]; then
    return 0
  fi
  install_image "$newest"
}

rollback() {
  local bad target
  bad=$(running_id)
  target=$(image_id "$PREVIOUS")
  if [[ -z $target || $target == "$bad" ]]; then
    log "There is no previous release to go back to."
    return 1
  fi
  echo "$bad" >"$STATE_DIR/rejected"
  rm -f "$STATE_DIR/candidate"
  start "$target"
  healthy || { log "The previous release does not start."; return 1; }
  log "Rolled back to $target ($(revision "$target")). A newer merge is installed as usual."
}

status() {
  local running
  running=$(running_id)
  echo "running:  $running $(revision "$running")"
  echo "previous: $(image_id "$PREVIOUS")"
  echo "rejected: $(state rejected)"
  docker ps --filter "name=^$CONTAINER$" --format 'state:    {{.Status}}'
}

main() {
  mkdir -p "$STATE_DIR"
  case ${1:-} in
    status) status ;;
    update | rollback | retry)
      exec 9>"$STATE_DIR/lock"
      flock 9
      case $1 in
        update) update ;;
        rollback) rollback ;;
        retry) rm -f "$STATE_DIR/rejected" && update ;;
      esac
      ;;
    *)
      sed -n '2,9s/^# \{0,1\}//p' "${BASH_SOURCE[0]}"
      return 2
      ;;
  esac
}

# A release replaces this file while it runs, so bash must have read all of it first.
main "$@"
exit
