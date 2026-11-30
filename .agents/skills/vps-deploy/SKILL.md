---
name: vps-deploy
description: >-
  Deploy and sync code changes to the production VPS via SSH, git pull, and podman-compose.
  Use this skill whenever changes, bug fixes, or updates are made to the nafaz_arb_v3_1 codebase and need to be committed, pushed, and redeployed on the VPS server (163.52.135.3).
---

# VPS Deployment Skill (nafaz_arb_v3_1)

This skill describes the workflow and commands to commit, push, pull, and rebuild/restart containers on the production VPS server.

## Server Connection Details

- **Host IP**: `163.52.135.3`
- **Port**: `3209`
- **User**: `deploy`
- **SSH Key**: `~/.ssh/github_actions_wch`
- **Remote Project Directory**: `~/nafaz_arb_v3_1` (full path: `/home/deploy/nafaz_arb_v3_1`)
- **Podman Compose Executable**: `~/.venvs/podman-compose/bin/podman-compose`

SSH command template:
```bash
ssh -i ~/.ssh/github_actions_wch -p 3209 deploy@163.52.135.3
```

---

## Standard Deployment Workflow

Whenever changes or fixes are implemented in the project, follow this 3-step procedure:

### 1. Local Commit and Push

1. Check current branch and git status:
   ```bash
   git status
   git branch --show-current
   ```
2. Stage and commit changes:
   ```bash
   git add <modified-files>
   git commit -m "<descriptive commit message>"
   ```
3. Push changes to remote:
   > **Note**: Remote name is `v3` locally (or verify with `git remote -v`).
   ```bash
   git push v3 $(git branch --show-current)
   ```

### 2. Pull and Redeploy on VPS

Connect to the VPS and run git pull followed by rebuilding and starting containers in detached mode:

```bash
ssh -i ~/.ssh/github_actions_wch -p 3209 deploy@163.52.135.3 "cd ~/nafaz_arb_v3_1 && git pull && ~/.venvs/podman-compose/bin/podman-compose up -d --build"
```

### 3. Verify Container Status & Logs

1. Check running containers:
   ```bash
   ssh -i ~/.ssh/github_actions_wch -p 3209 deploy@163.52.135.3 "podman ps"
   ```
   Expected active containers:
   - `nafaz_scanner`
   - `nafaz_executor`
   - `nafaz_postgres`
   - `nafaz_redis`

2. Inspect logs if needed to ensure no crash loops or startup errors:
   - Scanner logs:
     ```bash
     ssh -i ~/.ssh/github_actions_wch -p 3209 deploy@163.52.135.3 "podman logs --tail 50 nafaz_scanner"
     ```
   - Executor logs:
     ```bash
     ssh -i ~/.ssh/github_actions_wch -p 3209 deploy@163.52.135.3 "podman logs --tail 50 nafaz_executor"
     ```

---

## Helper Script

A deployment script is provided at `scripts/deploy.sh` for one-command execution:

```bash
.agents/skills/vps-deploy/scripts/deploy.sh
```
Or with custom commit message:
```bash
.agents/skills/vps-deploy/scripts/deploy.sh "Fix arbitrage latency calculation"
```
