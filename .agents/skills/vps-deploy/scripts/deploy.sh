#!/usr/bin/env bash
set -e

# Configuration
SSH_KEY="${HOME}/.ssh/github_actions_wch"
SSH_PORT="3209"
SSH_USER="deploy"
SSH_HOST="163.52.135.3"
REMOTE_DIR="~/nafaz_arb_v3_1"
PODMAN_COMPOSE="~/.venvs/podman-compose/bin/podman-compose"

echo "=========================================="
echo "🚀 Nafaz Arb v3.1 VPS Deployment Pipeline"
echo "=========================================="

# 1. Determine local branch and remote
CURRENT_BRANCH=$(git branch --show-current)
if [ -z "$CURRENT_BRANCH" ]; then
    echo "❌ Error: Could not determine current git branch."
    exit 1
fi

if git remote get-url v3 >/dev/null 2>&1; then
    REMOTE_NAME="v3"
elif git remote get-url origin >/dev/null 2>&1; then
    REMOTE_NAME="origin"
else
    REMOTE_NAME=$(git remote | head -n 1)
fi

echo "📌 Local Branch : $CURRENT_BRANCH"
echo "📌 Remote Target: $REMOTE_NAME"

# 2. Handle commit if message is passed or changes exist
COMMIT_MSG="$1"
if [ -n "$COMMIT_MSG" ]; then
    echo "📦 Staging and committing changes with message: '$COMMIT_MSG'..."
    git add -A
    git commit -m "$COMMIT_MSG" || echo "⚠️ No new changes to commit."
elif [ -n "$(git status --porcelain)" ]; then
    echo "⚠️ Warning: You have uncommitted changes in your working tree."
    echo "👉 Tip: Pass a commit message: $0 \"Your commit message\""
fi

# 3. Push to remote
echo "📤 Pushing branch '$CURRENT_BRANCH' to '$REMOTE_NAME'..."
git push "$REMOTE_NAME" "$CURRENT_BRANCH"

# 4. SSH to VPS, pull, and run podman-compose
echo "🌐 Connecting to VPS ($SSH_USER@$SSH_HOST:$SSH_PORT)..."
ssh -i "$SSH_KEY" -p "$SSH_PORT" -o StrictHostKeyChecking=accept-new "$SSH_USER@$SSH_HOST" "bash -l -c '
    set -e
    echo \"📁 Switching to $REMOTE_DIR...\"
    cd $REMOTE_DIR

    echo \"📥 Pulling latest commits...\"
    git pull

    echo \"🐳 Rebuilding & starting containers with podman-compose...\"
    $PODMAN_COMPOSE up -d --build

    echo \"🔍 Active containers:\"
    podman ps
'"

echo "=========================================="
echo "✅ Deployment completed successfully!"
echo "=========================================="
