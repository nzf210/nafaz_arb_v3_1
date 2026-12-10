#!/usr/bin/env bash
set -euo pipefail

SSH_KEY="${HOME}/.ssh/github_actions_wch"
SSH_PORT="3209"
SSH_USER="deploy"
SSH_HOST="163.52.135.3"
REMOTE_DIR="~/nafaz_arb_directional"
REMOTE_BRANCH="main"
PODMAN_COMPOSE="~/.venvs/podman-compose/bin/podman-compose"
COMPOSE_ARGS="-p nafaz2 -f compose.yaml -f compose.second.yaml"

if [[ "${1:-}" != "--approve-deploy" || $# -ne 1 ]]; then
  echo "Usage: $0 --approve-deploy"
  echo "This deploy-only script requires explicit approval and never commits or pushes."
  exit 2
fi

CURRENT_BRANCH="$(git branch --show-current)"
if [[ -z "$CURRENT_BRANCH" ]]; then
  echo "ERROR: Could not determine the current branch."
  exit 1
fi

if [[ -n "$(git status --porcelain)" ]]; then
  echo "ERROR: Working tree is not clean. Commit and push through separately approved actions first."
  exit 1
fi

UPSTREAM="$(git rev-parse --abbrev-ref --symbolic-full-name '@{upstream}' 2>/dev/null)" || {
  echo "ERROR: Current branch has no upstream. Refusing deployment."
  exit 1
}
COUNTS="$(git rev-list --left-right --count "HEAD...$UPSTREAM")"
AHEAD="$(awk '{print $1}' <<< "$COUNTS")"
BEHIND="$(awk '{print $2}' <<< "$COUNTS")"
if [[ "$AHEAD" != "0" || "$BEHIND" != "0" ]]; then
  echo "ERROR: Local HEAD and upstream differ (ahead=$AHEAD, behind=$BEHIND). Refusing deployment."
  exit 1
fi

if [[ "$CURRENT_BRANCH" != "$REMOTE_BRANCH" ]]; then
  echo "ERROR: Only $REMOTE_BRANCH is a deployment branch; current branch is $CURRENT_BRANCH."
  exit 1
fi

REVISION="$(git rev-parse HEAD)"
echo "Deployment target: $CURRENT_BRANCH @ $REVISION"
echo "Environment: production VPS $SSH_USER@$SSH_HOST:$SSH_PORT"
echo "Remote checkout: $REMOTE_DIR (branch $REMOTE_BRANCH) - directional stack (nafaz2)"
echo "This operation will pull the approved upstream revision and rebuild/restart containers."
read -r -p "Type 'DEPLOY $CURRENT_BRANCH' to continue: " CONFIRM
if [[ "$CONFIRM" != "DEPLOY $CURRENT_BRANCH" ]]; then
  echo "Deployment cancelled."
  exit 1
fi

echo "Connecting to VPS and deploying..."
ssh -i "$SSH_KEY" -p "$SSH_PORT" -o StrictHostKeyChecking=accept-new \
  "$SSH_USER@$SSH_HOST" \
  "bash -l -c 'set -euo pipefail; cd $REMOTE_DIR;
    branch=\$(git rev-parse --abbrev-ref HEAD);
    if [ \"\$branch\" != \"$REMOTE_BRANCH\" ]; then echo \"ERROR: remote checkout is on \$branch, expected $REMOTE_BRANCH\"; exit 1; fi;
    git pull --ff-only;
    if [ ! -f compose.second.yaml ]; then echo \"ERROR: compose.second.yaml missing in $REMOTE_DIR after pull\"; exit 1; fi;
    $PODMAN_COMPOSE $COMPOSE_ARGS up -d --build --force-recreate;
    podman ps'"

echo "Deployment command completed. Verify service logs and application health separately."
