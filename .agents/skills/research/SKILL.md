---
name: research
description: "Research technical questions, exchange/API behavior, and protocol details using primary sources; save a cited Markdown note when useful."
---

# Research

Use for technical investigations where correctness depends on documentation, protocol specifications, source code, or current external behavior.

## Process

1. **Frame the question.** State the decision or uncertainty the research must resolve, scope, and what would count as a useful answer.
2. **Prefer primary sources.** Use official exchange documentation, official API references, protocol specifications, upstream source code, and first-party release notes. Use secondary sources only to discover leads or corroborate, and label them.
3. **Verify each claim.** Follow important claims to the source that owns them. Record version/date, endpoint or protocol context, units, limits, and caveats when applicable.
4. **Compare with this repository.** Inspect the actual adapter, configuration, tests, and callers. Separate documented external behavior from what Nafaz currently implements.
5. **Record findings.** Save a Markdown note under the repository's existing research/documentation convention; if none exists, use `docs/research/`. Include question, concise findings, source links next to claims, assumptions, unknowns, and implementation implications.
6. **Report.** Summarize what is verified, what remains uncertain, and whether a code change is recommended. Ask before changing product behavior.

## Research quality

- Do not treat an unofficial blog or forum post as the authority for an exchange contract.
- Check whether documentation applies to spot, linear/inverse perpetual, account mode, region, API version, and rate-limit tier in question.
- Preserve exact units and time intervals; do not compare normalized and raw rates without stating conversion.
- Never expose credentials, account identifiers, signed requests, or private endpoint data.
- This workflow runs in the active agent session; it does not assume a background-agent facility.
