#!/bin/sh
# Deploy on the server. Pins one image to a commit that passed CI on main (CI
# built and pushed it to ghcr.io), pulls it and restarts whatever changed.
# GitHub Actions runs it over SSH with a key that may run nothing else
# (docs/deploy.md).
#
#   deploy/deploy.sh                    start or refresh the stack with the pinned tags
#   deploy/deploy.sh backend|ui <sha>   deploy that commit of this repo or of the UI
#
# The tags live in .deploy.env (git-ignored); without it the stack runs `main`.
#
# All the work happens inside main(), so the shell has read this whole file
# before git checks out another version of it.
set -euf

main() {
  cd "$(dirname "$0")/.."
  # A forced SSH command gets the client's words here, not as arguments.
  if [ -n "${SSH_ORIGINAL_COMMAND:-}" ]; then
    # shellcheck disable=SC2086 # word splitting wanted; globbing is off (set -f)
    set -- $SSH_ORIGINAL_COMMAND
  fi

  exec 9>/tmp/dispatch-deploy.lock
  flock 9 # one deploy at a time: both repositories may finish CI together

  if [ $# -eq 2 ]; then
    checkout "$1" "$2"
  elif [ $# -ne 0 ]; then
    echo "usage: deploy.sh [backend|ui <commit sha>]" >&2
    exit 2
  fi

  touch .deploy.env
  compose() {
    docker compose -f docker-compose.yml -f docker-compose.prod.yml \
      --env-file .env.prod --env-file .deploy.env "$@"
  }
  compose pull --quiet --ignore-buildable
  compose up --detach --build --wait --wait-timeout 300 --remove-orphans
  docker image prune --all --force >/dev/null
  echo "running: $(tr '\n' ' ' < .deploy.env)"
}

# Remember which commit an image tag stands for, replacing any earlier line.
pin() {
  { grep -v "^$1=" .deploy.env || true; echo "$1=$2"; } > .deploy.env.new
  mv .deploy.env.new .deploy.env
}

checkout() {
  sha=$2
  case "$sha" in
    *[!0-9a-f]*) echo "not a commit sha: $sha" >&2; exit 2 ;;
  esac
  [ ${#sha} -eq 40 ] || { echo "not a full commit sha: $sha" >&2; exit 2; }

  touch .deploy.env
  case "$1" in
    backend) repo=. ;;
    # The UI repository is private and not cloned here: its image is all the
    # server needs. CI cancels superseded runs, so no ordering check either.
    ui) pin UI_TAG "$sha"; return ;;
    *) echo "unknown repository: $1" >&2; exit 2 ;;
  esac

  git -C "$repo" fetch --quiet origin main
  if ! git -C "$repo" merge-base --is-ancestor "$sha" origin/main 2>/dev/null; then
    echo "$sha is not on $1's main branch" >&2
    exit 1
  fi
  # CI runs can finish out of order: never move back to an older commit.
  current=$(git -C "$repo" rev-parse HEAD)
  if [ "$current" != "$sha" ] && git -C "$repo" merge-base --is-ancestor "$sha" "$current"; then
    echo "$1 already runs a newer commit ($(git -C "$repo" rev-parse --short HEAD)); nothing to do"
    exit 0
  fi
  git -C "$repo" checkout --quiet --detach "$sha"
  pin BACKEND_TAG "$sha"
}

main "$@"
