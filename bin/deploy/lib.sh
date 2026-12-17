#!/usr/bin/env bash
# Shared config + helpers for the Gaamos agent-driven deploy pipeline.
#
# Runs on the BUILD VM (this machine). Prod only RECEIVES: we build here,
# push to a prod-local registry over an SSH tunnel, and drive prod's
# rootless Docker over SSH. Nothing is ever built or edited on prod.
#
# Secrets never live here — prod's .env stays on prod. Auth is the deploy
# SSH key only.
set -euo pipefail

# ── prod target ──────────────────────────────────────────────────────────
PROD_HOST="${PROD_HOST:-178.238.229.234}"
PROD_USER="${PROD_USER:-deploy}"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/id_ed25519_gaamos}"

# prod runs Docker ROOTLESS under user appuser (uid 999). No system daemon.
APP_DOCKER_HOST="unix:///run/user/999/docker.sock"
APP_XDG="/run/user/999"

# ── registry / image / stack ─────────────────────────────────────────────
REGISTRY="127.0.0.1:5000"                 # prod-local, loopback only
IMAGE="$REGISTRY/gaamos-web"
PROJECT="gaamos-v2"                       # compose project (new prod stack)
PROD_DIR="/srv/appuser/app/gaamos-v2"
COMPOSE_FILE="docker-compose.v2.yml"

# ── smoke targets ────────────────────────────────────────────────────────
INTERNAL_URL="http://127.0.0.1:8006"      # v2 web, loopback on prod
LIVE_URL="https://gaamos.io"
PUBLIC_HOST="gaamos.io"

# ── local repo ───────────────────────────────────────────────────────────
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV="${ENV:-prod}"

log()  { printf '\033[1;34m[deploy]\033[0m %s\n' "$*" >&2; }
ok()   { printf '\033[1;32m[ ok  ]\033[0m %s\n' "$*" >&2; }
err()  { printf '\033[1;31m[fail ]\033[0m %s\n' "$*" >&2; }
die()  { err "$*"; exit 1; }

# The image tag for a build: <git-short-sha>[-dirty]-<env>. Unique per build,
# traceable to a commit (rule 2/3 of the design doc).
compute_tag() {
  local sha dirty=""
  sha="$(git -C "$REPO_ROOT" rev-parse --short HEAD)"
  [ -n "$(git -C "$REPO_ROOT" status --porcelain)" ] && dirty="-dirty"
  echo "${sha}${dirty}-${ENV}"
}

# Every call reuses ONE multiplexed SSH connection (ControlMaster). The
# pipeline makes a dozen calls in a row; opening a fresh connection for each
# got throttled by prod's sshd and showed up as false-red smoke
# ("Connection reset by peer", internal 000). The master lingers 120s.
SSH_MUX=(-o ControlMaster=auto -o "ControlPath=${TMPDIR:-/tmp}/gaamos-ssh-%r@%h:%p"
         -o ControlPersist=120)
ssh_prod() { ssh -i "$SSH_KEY" -o PreferredAuthentications=publickey \
                 -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 \
                 "${SSH_MUX[@]}" "$PROD_USER@$PROD_HOST" "$@"; }

# Run a bash script (from stdin) on prod AS appuser, with the rootless Docker
# env already exported and cwd at the v2 project dir.
prun() {
  ssh_prod "sudo -u appuser env DOCKER_HOST=$APP_DOCKER_HOST XDG_RUNTIME_DIR=$APP_XDG \
            bash -c 'cd $PROD_DIR && bash -s'"
}

# Open / close the SSH tunnel that exposes the prod-local registry at
# 127.0.0.1:5000 on the build VM. Uses a control socket so it is cleanly closed.
TUN_CTL="${TMPDIR:-/tmp}/gaamos-deploy-tun.sock"
tunnel_open() {
  ssh -i "$SSH_KEY" -o PreferredAuthentications=publickey \
      -o StrictHostKeyChecking=accept-new -fN -M -S "$TUN_CTL" \
      -L 127.0.0.1:5000:127.0.0.1:5000 "$PROD_USER@$PROD_HOST"
  ssh -S "$TUN_CTL" -O check "$PROD_USER@$PROD_HOST" 2>/dev/null
}
tunnel_close() { ssh -S "$TUN_CTL" -O exit "$PROD_USER@$PROD_HOST" 2>/dev/null || true; }

# The tag prod is ACTUALLY running, read from the live web container's image
# (not from .env, which says what was intended). Prints nothing and returns
# non-zero if it cannot be determined — callers must treat that as fatal,
# never as "no previous release" (that is how prev=none got recorded).
prod_current_tag() {
  local img
  img="$(prun <<'EOF'
docker inspect -f '{{.Config.Image}}' gaamos-v2-web-1
EOF
)" || return 1
  img="$(printf '%s' "$img" | tail -1 | tr -d '[:space:]')"
  case "$img" in
    "$IMAGE":*) printf '%s\n' "${img##*:}" ;;
    *) return 1 ;;
  esac
}

# Block until prod's web answers /healthz with 200 (or give up). A container in
# state "running" is not yet serving: uvicorn boots, migrations run. Smoking
# before this is what produced the repeated false-red first smoke.
wait_healthy() { # [timeout_seconds]
  local timeout="${1:-90}"
  log "waiting for /healthz=200 on prod (up to ${timeout}s)"
  if ssh_prod "for i in \$(seq 1 $timeout); do
        c=\$(curl -s -m 5 -o /dev/null -w '%{http_code}' \
             -H 'Host: $PUBLIC_HOST' -H 'X-Forwarded-Proto: https' '$INTERNAL_URL/healthz')
        [ \"\$c\" = 200 ] && exit 0; sleep 1; done; exit 1"; then
    ok "web is serving"
  else
    err "web did not answer /healthz=200 within ${timeout}s"; return 1
  fi
}

# Only a clean, committed main that is already on origin may be built for
# prod: the tag must trace to a commit everyone can see. Set
# ALLOW_UNRELEASED=1 only to deliberately build a test image (never release it).
require_releasable_tree() {
  [ "${ALLOW_UNRELEASED:-0}" = 1 ] && { log "ALLOW_UNRELEASED=1 — skipping release guard"; return 0; }
  local branch
  branch="$(git -C "$REPO_ROOT" rev-parse --abbrev-ref HEAD)"
  [ "$branch" = main ] || die "on '$branch' — prod builds come from main only"
  [ -z "$(git -C "$REPO_ROOT" status --porcelain)" ] || die "working tree is dirty — commit or stash first"
  git -C "$REPO_ROOT" fetch -q origin main || die "could not fetch origin/main"
  [ "$(git -C "$REPO_ROOT" rev-parse HEAD)" = "$(git -C "$REPO_ROOT" rev-parse origin/main)" ] \
    || die "main is not equal to origin/main — push (or pull) first"
}
