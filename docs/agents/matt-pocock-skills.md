# Engineering skill routing

This repository includes adapted engineering workflows based on [Matt Pocock's skills](https://github.com/mattpocock/skills). They are stored in `.agents/skills/` and are separate from the Nafaz-specific skills in `.github/skills/`.

## Choose a workflow

| Skill | Use when | Required output / gate |
|---|---|---|
| `grill-with-docs` | A feature, design, or ambiguous requirement needs clarification before implementation. | Confirmed decisions; update the domain glossary and create an ADR only when justified. |
| `tdd` | Building a feature or fixing a bug where behavior can be tested. | Agreed public seams; a red test, minimal green implementation, then review/refactor. |
| `diagnosing-bugs` | A hard-to-reproduce defect or performance regression is reported. | A reproducible, red-capable feedback loop before hypotheses or fixes. |
| `code-review` | Reviewing a diff, branch, PR, or work since a fixed point. | Separate Standards and Spec findings, with evidence and severity. |
| `domain-modeling` | Domain terminology or a consequential design decision changes. | Canonical terms in `GLOSSARY.md`; justified ADRs in `docs/adr/`. |
| `research` | External API behavior, protocol details, or a technical question needs investigation. | A Markdown research note with primary-source citations and explicit unknowns. |

## Project-specific routing

- For Go scanner behavior, route construction, freshness, order books, funding, and collateral, also read `.github/skills/arb-engine/SKILL.md`.
- For exchange symbols, market contracts, intervals, rate limits, retries, and circuit breakers, also read `.github/skills/cex-adapter/SKILL.md`.
- For Redis signal keys, payloads, TTL, deduplication, and expiry, also read `.github/skills/signal-redis-bus/SKILL.md`.
- For paired execution, partial fills, unwind, reconciliation, and kill-switch behavior, also read `.github/skills/executor-watchdog/SKILL.md`.
- For static analysis and quality gates, also read `.github/skills/sonarqube-code-quality/SKILL.md`.
- Use `.agents/skills/vps-deploy/SKILL.md` only when the user explicitly requests a deployment; code changes alone never trigger deployment.

## Shared rules

1. Verify the current branch, working tree/diff, relevant source, tests, configuration, callers, and consumers before proposing a change.
2. Read an existing `GLOSSARY.md` and applicable ADRs before changing domain behavior. Repository implementation and tests remain the source of truth for what the software currently does.
3. Distinguish verified facts, assumptions, and recommendations. Do not silently resolve contradictions between docs and code when product behavior is affected; ask the user.
4. Keep changes narrow. Do not alter live exchange behavior, production configuration, credentials, or financial actions without explicit authorization.
5. Never request, print, commit, or copy secrets, API keys, private keys, seed phrases, or `.env` contents. Use redacted output and `.env.example`.
6. Run relevant tests and static checks when the environment permits; report commands and actual outcomes. If execution is unavailable, say so rather than claiming tests passed.
7. Treat commit, push, merge, and production deployment as four separate gated actions. Each requires explicit approval for its exact target; approval for one never authorizes another. Never run an automatic release pipeline after code changes.

## Skill boundaries and hand-offs

- `grill-with-docs` owns requirement clarification and design confirmation. It may hand off to `domain-modeling` after decisions are settled; do not conduct a second interview.
- `domain-modeling` owns canonical glossary and justified ADR maintenance. It does not independently reopen decisions already confirmed in the grilling workflow unless implementation evidence reveals a material contradiction.
- `diagnosing-bugs` owns reproduction, minimization, and evidence-based root-cause investigation for difficult/intermittent defects. Once a reliable reproduction exists, hand off to `tdd` for the regression test and minimal fix. Reuse the same regression test where it serves both purposes; do not duplicate it.
- `tdd` handles straightforward bugs directly. For difficult or intermittent bugs, start with diagnosis, then continue with TDD.
- `code-review` and `research` are advisory workflows; neither grants permission to change code or perform release actions.

## Adaptations from the upstream skills

The upstream workflows assume a Skill tool, parallel background agents, and a configured issue tracker. This repository integration is intentionally self-contained: skills are read as repository documentation; code review performs the Standards and Spec passes sequentially when isolated agents are unavailable; research is performed in the active session; and no issue tracker is assumed. Ask for the originating spec when it cannot be found in commit messages, user-provided paths, or relevant docs.
