# Project Rules: nafaz_arb_v3_1

## Codebase Architecture
- **Scanner (`scanner-go`)**: High-performance Go scanner for market orderbook differences and arbitrage opportunities.
- **Executor (`executor-py`)**: Python executor service handling trade execution and arbitrage lifecycle.
- **Compose (`compose.yaml`)**: Orchestration for `nafaz_scanner`, `nafaz_executor`, `nafaz_postgres`, and `nafaz_redis`.

---

## Deployment & Workflow Rule (CRITICAL)

Whenever fixes, improvements, or code modifications are completed in this repository:
1. **Commit & Push to Remote**:
   - Remote name locally is `v3` (tracking `git@github.com:nzf210/nafaz_arb_v3_1.git`).
   - Push to current branch: `git push v3 <branch>`.

2. **Pull and Deploy to VPS**:
   - Access the VPS using SSH:
     ```bash
     ssh -i ~/.ssh/github_actions_wch -p 3209 deploy@163.52.135.3
     ```
   - Remote path is `~/nafaz_arb_v3_1` (or `/home/deploy/nafaz_arb_v3_1`).
   - In the VPS directory, pull the latest code and rebuild/restart containers with Podman:
     ```bash
     ssh -i ~/.ssh/github_actions_wch -p 3209 deploy@163.52.135.3 "cd ~/nafaz_arb_v3_1 && git pull && ~/.venvs/podman-compose/bin/podman-compose up -d --build"
     ```

3. **Verify Deployment**:
   - Verify running containers:
     ```bash
     ssh -i ~/.ssh/github_actions_wch -p 3209 deploy@163.52.135.3 "podman ps"
     ```
   - Check service logs:
     ```bash
     ssh -i ~/.ssh/github_actions_wch -p 3209 deploy@163.52.135.3 "podman logs --tail 50 nafaz_scanner"
     ssh -i ~/.ssh/github_actions_wch -p 3209 deploy@163.52.135.3 "podman logs --tail 50 nafaz_executor"
     ```

For complete details or one-command deployment, use the `vps-deploy` skill or run `.agents/skills/vps-deploy/scripts/deploy.sh`.


## Agent Skills

Engineering workflows are available under `.agents/skills/`. Use the routing guide in [docs/agents/matt-pocock-skills.md](docs/agents/matt-pocock-skills.md) to select the relevant skill for design clarification, TDD, bug diagnosis, code review, domain modeling, or research. Read the selected skill's `SKILL.md` and its linked references before applying it.

These skills supplement (and never override) the repository rules above and the Nafaz-specific skills under `.github/skills/`. For trading/execution behavior, Redis contracts, CEX adapters, watchdogs, code quality, or deployment, load the corresponding Nafaz skill as well. When guidance conflicts, preserve safety constraints and actual implementation truth; surface material product-behavior conflicts to the user before changing behavior.
