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
- Remote hedge checkout: `~/nafaz_arb_v3_1` (stack 1, stopped)
- Remote directional checkout: `~/nafaz_arb_directional` (stack 2, deploy target)
- Podman Compose executable: `~/.venvs/podman-compose/bin/podman-compose`

SSH connection template:
```bash
ssh -i ~/.ssh/github_actions_wch -p 3209 deploy@163.52.135.3
```

## Stacks and branches (as of 2026-12-07)

The VPS runs two independent stacks from two checkouts:

| Stack | Purpose | VPS checkout | Branch | Containers (prefix) | Status |
|---|---|---|---|---|---|
| Hedge (stack 1) | Legacy hedge scanner/executor | `~/nafaz_arb_v3_1` | `master` | `nafaz_*` (scanner, executor, redis, postgres) | **Stopped — hedge is no longer developed** |
| Directional (stack 2, `-p nafaz2`) | Active directional trading | `~/nafaz_arb_directional` | `main` | `nafaz_*_2` (scanner_2, executor_2, directional_scanner_2, redis_2, postgres_2) | **Running — deploy target** |

Rules:
- The `main` branch is the source of truth. `master` exists only for the frozen hedge stack and receives no further development; do not merge or align `master` into `main` as part of deployment.
- Deploy changes only to the directional stack. Compose invocation for stack 2:
  ```bash
  cd ~/nafaz_arb_directional
  ~/.venvs/podman-compose/bin/podman-compose -p nafaz2 -f compose.yaml -f compose.second.yaml up -d --build
  ```
- `--build` alone does not recreate containers that keep running on an older image (observed with podman 3.4.4 / podman-compose 1.6.0). Add `--force-recreate` (or recreate the app services explicitly) and verify the running image IDs afterwards.
- `nafaz_scanner_2` is **part of the directional stack**, not part of the stopped hedge stack. It publishes the shared Hedge universe snapshot (`directional:opportunities:active`) that the directional scanner and executor consume. Stopping it makes the directional scanner fail closed with "Hedge universe snapshot is stale". Only the stack-1 containers (`~/nafaz_arb_v3_1`, no `_2` suffix) are the hedge stack that must stay down.
- Stack 2 uses host ports 6380 (redis_2) and 5433 (postgres_2) and volumes `redis_data_2`/`pg_data_2`. Never remove those volumes; they hold production state.
- Podman 3.4.4 quirk: stale empty pods (`pod_nafaz2`, `pod_nafazdir`) cause "dependency container is not a member of the pod" errors. If recreating containers fails with that error, remove only the stale empty pod (`podman pod rm <name>`) and retry; never force-remove containers that hold state.

## Bringing the hedge stack down (already done 2026-12-07)

The hedge stack was stopped on the VPS (containers `nafaz_scanner`, `nafaz_executor`, `nafaz_redis`, `nafaz_postgres` stopped; containers may remain in `podman ps -a` as Exited). Its volumes (`redis_data`, `pg_data`) and the `~/nafaz_arb_v3_1` checkout are preserved in case a rollback is ever needed. Do not restart the hedge stack without an explicit user request, and do not delete its volumes or checkout.

## Deployment procedure

Run the helper only after all preconditions and the explicit approval gate are satisfied:

```bash
.agents/skills/vps-deploy/scripts/deploy.sh --approve-deploy
```

The helper verifies a clean tree and an up-to-date upstream, refuses to deploy anything but `main`, checks the remote checkout is on `main`, fast-forwards it, and only then verifies `compose.second.yaml` exists (the file may arrive with the approved revision), does not commit or push, and asks for the exact interactive confirmation `DEPLOY <branch>` before connecting to the VPS. Do not bypass that confirmation.

The remote operation uses fast-forward-only pull and rebuilds/restarts the directional stack with Podman Compose (`-p nafaz2 -f compose.yaml -f compose.second.yaml up -d --build --force-recreate`). If the pull, build, or startup fails, stop and report the actual state; do not improvise destructive recovery actions.

## Post-deployment verification

Only after an approved deployment, inspect:

```bash
ssh -i ~/.ssh/github_actions_wch -p 3209 deploy@163.52.135.3 "podman ps"
ssh -i ~/.ssh/github_actions_wch -p 3209 deploy@163.52.135.3 "podman logs --tail 50 nafaz_scanner_2"
ssh -i ~/.ssh/github_actions_wch -p 3209 deploy@163.52.135.3 "podman logs --tail 50 nafaz_executor_2"
```

Report the deployed commit, container status, relevant logs, and any unresolved risk. Do not claim success unless verified.
