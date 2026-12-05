---
name: vps-deploy
description: >-
  Deploy an already committed and pushed Nafaz revision to the production VPS.
  Use only when the user explicitly requests deployment and separately approves
  the exact target revision/environment.
---

# VPS Deployment Skill (nafaz_arb_v3_1)

This skill covers production deployment only. It does not commit, stage, or push code.

## Approval gate (mandatory)

A code change, successful test, commit, or push is not deployment approval. Before deployment, obtain explicit user approval for the target environment and exact branch/commit. If either is unclear, stop and ask.

Never invoke this workflow automatically after code changes. Never combine commit, push, and deployment into one implicit action.

## Preconditions

1. Verify the current branch and exact commit to deploy.
2. Confirm that commit is already pushed to its intended upstream branch.
3. Confirm the local working tree is clean.
4. Review the deployment diff/release notes and any migration, configuration, or rollback implications.
5. Confirm the user approved deploying that exact revision to the production VPS.

## Server details

- Host: `163.52.135.3`
- Port: `3209`
- User: `deploy`
- SSH key path: `~/.ssh/github_actions_wch` (never read, print, copy, or request its contents)
- Remote project directory: `~/nafaz_arb_v3_1`
- Podman Compose executable: `~/.venvs/podman-compose/bin/podman-compose`

SSH connection template:
```bash
ssh -i ~/.ssh/github_actions_wch -p 3209 deploy@163.52.135.3
```

## Deployment procedure

Run the helper only after all preconditions and the explicit approval gate are satisfied:

```bash
.agents/skills/vps-deploy/scripts/deploy.sh --approve-deploy
```

The helper verifies a clean tree and an up-to-date upstream, does not commit or push, and asks for the exact interactive confirmation `DEPLOY <branch>` before connecting to the VPS. Do not bypass that confirmation.

The remote operation uses fast-forward-only pull and rebuilds/restarts containers with Podman Compose. If the pull, build, or startup fails, stop and report the actual state; do not improvise destructive recovery actions.

## Post-deployment verification

Only after an approved deployment, inspect:

```bash
ssh -i ~/.ssh/github_actions_wch -p 3209 deploy@163.52.135.3 "podman ps"
ssh -i ~/.ssh/github_actions_wch -p 3209 deploy@163.52.135.3 "podman logs --tail 50 nafaz_scanner"
ssh -i ~/.ssh/github_actions_wch -p 3209 deploy@163.52.135.3 "podman logs --tail 50 nafaz_executor"
```

Report the deployed commit, container status, relevant logs, and any unresolved risk. Do not claim success unless verified.
