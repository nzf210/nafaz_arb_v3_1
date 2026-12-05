---
name: code-review
description: "Review a branch, PR, or working diff against repository standards and its originating specification, reporting the two axes separately."
---

# Code Review

Review changes since a user-supplied fixed point along two independent axes:

- **Standards:** Does the change follow documented repository standards and applicable Nafaz skills?
- **Spec:** Does it implement the originating issue/design/spec without omissions or scope creep?

This environment may not provide isolated parallel agents. Perform the two passes sequentially and keep their findings separate; do not imply parallel execution.

## 1. Pin the diff

Ask for a fixed point if the user did not provide one. Verify that the ref resolves, identify the merge base, inspect tracked and untracked changes, and list commits since the fixed point. If no diff exists, report that and stop.

## 2. Find the spec

Use this order:
1. issue references in commit messages (only if the repository issue workflow is configured and accessible);
2. a spec path supplied by the user;
3. relevant files under `docs/`, `specs/`, or `.scratch/` matching the feature/branch.

If no spec is found, ask where it is. If the user confirms there is none, mark the Spec axis "no spec available" rather than inventing requirements.

## 3. Standards pass

Read `AGENTS.md`, relevant `.github/skills/` and `.agents/skills/`, coding standards, and applicable ADRs. Repository rules override generic heuristics. Consider these labelled heuristics only where not already enforced by tooling or explicitly accepted by project standards:

- Mysterious Name; Duplicated Code; Feature Envy; Data Clumps; Primitive Obsession; Repeated Switches; Shotgun Surgery; Divergent Change; Speculative Generality; Message Chains; Middle Man; Refused Bequest.

Report each issue with file/line or hunk, the governing rule, impact, and a practical fix. Distinguish hard documented-standard violations from judgement-call smells.

## 4. Spec pass

Compare each relevant behavior to the originating spec. Report:
- required behavior missing or partial;
- unrequested behavior/scope creep;
- behavior that appears implemented incorrectly;
- tests that do not demonstrate the requirement.

Quote or pinpoint the supporting spec text and diff evidence.

## 5. Report

Present exactly two top-level sections, `## Standards` and `## Spec`. Within each finding include severity, evidence, and impact. Keep findings actionable and avoid duplicating one finding across axes unless it independently fails both. End with counts per axis and the worst issue within each axis. Do not collapse the two axes into one overall score.

Review findings are not permission to change code, commit, push, merge, or deploy.
