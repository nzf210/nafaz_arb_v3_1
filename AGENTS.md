# Project Rules: nafaz_arb_v3_1

## Codebase Architecture
- **Scanner (`scanner-go`)**: High-performance Go scanner for market orderbook differences and arbitrage opportunities.
- **Executor (`executor-py`)**: Python executor service handling trade execution and arbitrage lifecycle.
- **Compose (`compose.yaml`)**: Orchestration for `nafaz_scanner`, `nafaz_executor`, `nafaz_directional_scanner`, `nafaz_postgres`, and `nafaz_redis`. `compose.second.yaml` is the stack-2 override (suffix `_2`, redis 6380, postgres 5433) used by the active directional deployment.

---

## Change, Commit, Push & Deployment Safety (CRITICAL)

Code changes do **not** imply permission to commit, push, merge, or deploy. These are separate actions and each requires explicit user approval for the exact action and target:

1. **Implement and verify**: Make the requested scoped changes and run relevant tests/checks. Report what changed and the actual verification results.
2. **Commit**: Only commit after the user explicitly approves committing the identified changes. Do not stage unrelated files; never use `git add -A` as a default.
3. **Push**: Only push after explicit approval naming the target remote and branch. Do not infer push approval from commit approval.
4. **Merge**: Only merge after explicit approval naming the target PR/branch.
5. **Production deployment**: Only deploy after a separate, explicit approval naming the target environment and commit/branch. Commit or push approval is never deployment approval.

Never automatically run a commit/push/deploy pipeline after editing code. Before invoking any helper script, inspect its behavior and ensure it cannot perform additional unapproved actions. If approval scope is unclear, stop and ask.

Deployment is governed by `.agents/skills/vps-deploy/SKILL.md`. The deployment helper is `.agents/skills/vps-deploy/scripts/deploy.sh`; it must not create commits or push branches and requires a deployment confirmation before connecting to the VPS.

---

## Agent Skills

Engineering workflows are available under `.agents/skills/`. Use the routing guide in [docs/agents/matt-pocock-skills.md](docs/agents/matt-pocock-skills.md) to select the relevant skill for design clarification, TDD, bug diagnosis, code review, domain modeling, or research. Read the selected skill's `SKILL.md` and its linked references before applying it.

These skills supplement the Nafaz-specific skills under `.github/skills/`. For trading/execution behavior, Redis contracts, CEX adapters, watchdogs, or code quality, load the corresponding Nafaz skill as well. If guidance conflicts, follow this file's approval and safety rules, preserve actual implementation truth, and surface material product-behavior conflicts before changing behavior.
