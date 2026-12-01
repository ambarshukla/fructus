#!/usr/bin/env bash
# REFERENCE COPY of the script the deploy key is pinned to on the host (decision D-022).
# The copy that runs is /opt/fructus/bin/deploy.sh: root-owned, not writable by the deploy user, and
# installed by hand. It is deliberately not run from this repository: if it were, a push to main could
# change what the key may do, and the forced command would stop being a boundary.
#
# ~/.ssh/authorized_keys on the host:
#   command="/opt/fructus/bin/deploy.sh",restrict ssh-ed25519 AAAA... fructus-deploy
set -euo pipefail
LOG=/opt/fructus/deploy.log
exec >>"$LOG" 2>&1
echo "$(date -u +%FT%TZ) deploy requested: '${SSH_ORIGINAL_COMMAND:-}' (script sha256 $(sha256sum "$0" | cut -c1-12))"

case "${SSH_ORIGINAL_COMMAND:-}" in
  deploy)
    exec 9>/opt/fructus/.deploy.lock && flock 9                       # one deploy at a time
    cd /opt/fructus/src && git fetch --quiet origin main && git reset --quiet --hard origin/main
    export CODE_VERSION="$(git rev-parse --short HEAD)"
    cd /opt/fructus/src/deploy
    docker compose build --quiet
    docker compose up -d web
    for i in $(seq 1 30); do                                           # running is not the same as serving
      if docker exec fructus-web python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"; then
        git -C /opt/fructus/src rev-parse HEAD >/opt/fructus/DEPLOYED_COMMIT
        echo "deployed $CODE_VERSION"; exit 0
      fi
      sleep 2
    done
    echo "fructus-web did not become healthy"; exit 1
    ;;
  *) echo "refused"; exit 1 ;;
esac
