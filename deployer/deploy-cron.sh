#!/usr/bin/env bash
# Cron entrypoint for GitOps auto-deploy (run every 1-2 minutes on Docker host):
#   */2 * * * * /bin/bash /opt/agent-host/gt-agents/deployer/deploy-cron.sh >> /opt/agent-host/gt-agents-state/deploy.log 2>&1
#
# Requires:
#   - read-only Git deploy token on origin/main
#   - SOPS_AGE_KEY_FILE pointing to host-only age private key (chmod 600)
set -euo pipefail

export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:${PATH:-}"
export SOPS_AGE_KEY_FILE="${SOPS_AGE_KEY_FILE:-$HOME/.config/sops/age/gt-agents-sandbox.txt}"

REPO_DIR="${GT_AGENTS_REPO_DIR:-$HOME/gt-agents}"
STATE_DIR="${GT_AGENTS_STATE_DIR:-$HOME/gt-agents-state}"
LOCK_FILE="${STATE_DIR}/.reconcile.lock"

mkdir -p "${STATE_DIR}"
exec 9>"${LOCK_FILE}"
flock -n 9 || exit 0

cd "${REPO_DIR}"
git fetch --quiet origin main
git merge --ff-only --quiet origin/main

# Rebuild base image automatically if platform/ changed; prune dangling images afterwards
PLATFORM_HASH_FILE="${STATE_DIR}/.platform.sha"
CURR_PLATFORM_HASH="$(git rev-parse HEAD:platform)"
PREV_PLATFORM_HASH="$(cat "${PLATFORM_HASH_FILE}" 2>/dev/null || true)"
if [ "${CURR_PLATFORM_HASH}" != "${PREV_PLATFORM_HASH}" ]; then
  docker build -t gt-agent-runtime:latest "${REPO_DIR}/platform"
  printf '%s\n' "${CURR_PLATFORM_HASH}" > "${PLATFORM_HASH_FILE}"
  docker image prune -f >/dev/null 2>&1 || true
fi

PYTHON_BIN="${STATE_DIR}/.venv/bin/python"
if [ ! -x "${PYTHON_BIN}" ]; then
  PYTHON_BIN="python3"
fi

PYTHONPATH="${REPO_DIR}/platform:${REPO_DIR}/deployer" \
  "${PYTHON_BIN}" "${REPO_DIR}/deployer/reconciler.py" \
  --repo-dir "${REPO_DIR}" \
  --state-dir "${STATE_DIR}" \
  --quiet-noop
