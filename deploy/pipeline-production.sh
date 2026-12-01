#!/usr/bin/env bash
# ON THE LAPTOP: run pipeline steps against the PRODUCTION database through an SSH tunnel.
# The pipeline stays where the raw archive and the local LLM are; only its writes travel.
#
#   deploy/pipeline-production.sh refresh            # the routine update
#   deploy/pipeline-production.sh match checks       # any steps, in order
#
# Needs fructus/.env.production (gitignored) with PRODUCTION_PIPELINE_URL, PRODUCTION_OWNER_URL and
# PRODUCTION_SSH (user@host), as printed by setup-database.sh. Migrations run first, as the owner role;
# the steps run as fructus_pipeline, which cannot DELETE or TRUNCATE anything.
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck disable=SC1091
. ./.env.production
: "${PRODUCTION_SSH:?}" "${PRODUCTION_PIPELINE_URL:?}" "${PRODUCTION_OWNER_URL:?}"
SSH_KEY="${PRODUCTION_SSH_KEY:-$HOME/.ssh/hetzner_data_yard}"
[ $# -gt 0 ] || set -- refresh

SOCK="$(mktemp -u)"
ssh -i "$SSH_KEY" -o IdentitiesOnly=yes -o ExitOnForwardFailure=yes -M -S "$SOCK" -fN -L 15432:127.0.0.1:5432 "$PRODUCTION_SSH"
trap 'ssh -S "$SOCK" -O exit "$PRODUCTION_SSH" 2>/dev/null' EXIT

PY=.venv/Scripts/python.exe; [ -x "$PY" ] || PY=.venv/bin/python
export PYTHONPATH=src PYTHONIOENCODING=utf-8
DATABASE_URL="$PRODUCTION_OWNER_URL" "$PY" -m fructus.pipeline migrate
for step in "$@"; do
  echo "== $step (production)"
  DATABASE_URL="$PRODUCTION_PIPELINE_URL" "$PY" -m fructus.pipeline "$step"
done
