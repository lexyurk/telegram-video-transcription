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
CONTAINER=${CONTAINER:-telegram-transcription-bot}
LOCAL_IMAGE=${LOCAL_IMAGE:-transcription-bot}
CURRENT=$LOCAL_IMAGE:current   # what docker-compose.yml runs
GOOD=$LOCAL_IMAGE:good         # the newest release that passed its check
PREVIOUS=$LOCAL_IMAGE:previous # the good release before that
REJECTED=$STATE_DIR/rejected   # image IDs that are not installed again
REPO_DIR=${REPO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}

log() { echo "$*" >&2; }
image_id() { docker image inspect --format '{{.Id}}' "$1" 2>/dev/null || true; }
running_id() { docker inspect --format '{{if .State.Running}}{{.Image}}{{end}}' "$CONTAINER" 2>/dev/null || true; }
revision() { docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$1" 2>/dev/null; }
is_rejected() { grep -qxF "$1" "$REJECTED" 2>/dev/null; }

# Check out the docker-compose.yml that belongs to an image.
checkout() {
  local commit
  commit=$(revision "$1") || return 1
  [[ -n $commit ]] || return 0 # an image built by hand
  # A reboot during a checkout leaves a lock file that stops every later one.
  find "$REPO_DIR/.git" -maxdepth 1 -name '*.lock' -mmin +10 -delete
  git -C "$REPO_DIR" cat-file -e "$commit^{commit}" 2>/dev/null ||
    git -C "$REPO_DIR" fetch --quiet origin "$commit" || return 1
  git -C "$REPO_DIR" checkout --quiet --detach "$commit"
}

in_place() {
  local commit
  commit=$(revision "$1")
  [[ $(running_id) == "$1" && (-z $commit || $(git -C "$REPO_DIR" rev-parse HEAD) == "$commit") ]]
}

start() {
  docker tag "$1" "$CURRENT" &&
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

# Each step below can be interrupted. Every run therefore starts with run_good, which brings
# back the state that the tags and the rejected list describe.

run_good() {
  local good
  # An interrupted rollback: the good release is on the rejected list.
  good=$(image_id "$GOOD")
  if [[ -n $good ]] && is_rejected "$good"; then
    docker tag "$PREVIOUS" "$GOOD"
    good=$(image_id "$GOOD")
  fi
  [[ -n $good ]] || { log "There is no good release yet."; return 1; }
  in_place "$good" && return 0
  log "Going back to $good ($(revision "$good"))"
  checkout "$good" && start "$good" && healthy
}

install_image() {
  local image=$1
  log "Installing $image ($(revision "$image"))"
  # The bot is untouched if this fails, and the next run tries again.
  checkout "$image" || { log "Could not check out its commit."; return 1; }
  if start "$image" && healthy; then
    docker tag "$(image_id "$GOOD" | grep . || echo "$image")" "$PREVIOUS"
    docker tag "$image" "$GOOD"
    remove_old_images
    log "Installed $image"
    return 0
  fi
  docker logs --tail 30 "$CONTAINER" >&2 || true
  log "$image did not start."
  echo "$image" >>"$REJECTED"
  if ! run_good; then
    log "The good release does not start either, so the cause may be something else. Trying again at the next run."
    sed -i '$d' "$REJECTED"
  fi
  return 1
}

update() {
  local newest
  run_good || true # a newer release may fix what stops this one
  docker pull --quiet "$REMOTE_IMAGE" >/dev/null
  newest=$(image_id "$REMOTE_IMAGE")
  if [[ $newest != "$(image_id "$GOOD")" ]] && ! is_rejected "$newest"; then
    install_image "$newest"
  fi
}

rollback() {
  local good target
  good=$(image_id "$GOOD")
  target=$(image_id "$PREVIOUS")
  if [[ -z $target || $target == "$good" ]] || is_rejected "$target"; then
    log "There is no previous release to go back to."
    return 1
  fi
  echo "$good" >>"$REJECTED"
  run_good || { log "The previous release does not start."; return 1; }
  log "Rolled back. A newer merge is installed as usual."
}

status() {
  local running
  running=$(running_id)
  echo "running:  $running $(revision "$running")"
  echo "good:     $(image_id "$GOOD")"
  echo "previous: $(image_id "$PREVIOUS")"
  echo "rejected: $(cat "$REJECTED" 2>/dev/null | tr '\n' ' ')"
  docker ps --filter "name=^$CONTAINER$" --format 'state:    {{.Status}}'
}

# At the first run, a bot that somebody built by hand (so without a commit label) is the good
# release. A labelled image here comes from an interrupted first run, and is not checked yet.
adopt_manual_install() {
  local running
  running=$(running_id)
  if [[ -z $(image_id "$GOOD") && -n $running && -z $(revision "$running") ]]; then
    docker tag "$running" "$GOOD"
  fi
}

main() {
  mkdir -p "$STATE_DIR"
  case ${1:-} in
    status) status ;;
    update | rollback | retry)
      exec 9>"$STATE_DIR/lock"
      flock 9
      adopt_manual_install
      case $1 in
        update) update ;;
        rollback) rollback ;;
        retry) rm -f "$REJECTED" && update ;;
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
