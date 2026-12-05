---
name: domain-modeling
description: "Evolve the domain language and record consequential architecture decisions in the project's glossary and ADRs."
---

# Domain Modeling

Use this skill when domain terms are ambiguous or conflicting, when a domain concept changes, or when a consequential architectural decision needs to be recorded. Reading the glossary for context is a habit; this skill is for actively changing the domain model. When called by `grill-with-docs`, treat the confirmed design summary as the decision input; do not restart the requirement interview unless new implementation evidence exposes a material ambiguity.

## Repository layout

This repository currently appears to use a single repository-wide context unless a `GLOSSARY-MAP.md` is introduced. Use:
- root `GLOSSARY.md` for canonical domain language;
- `docs/adr/` for numbered architecture decision records;
- `GLOSSARY-MAP.md` only if multiple genuinely separate bounded contexts need independent glossaries.

Create these files lazily when there is something resolved to record. Follow [GLOSSARY-FORMAT.md](GLOSSARY-FORMAT.md) and [ADR-FORMAT.md](ADR-FORMAT.md).

## Responsibility boundary

- `grill-with-docs` owns eliciting requirements, comparing design alternatives, and obtaining user confirmation.
- This skill owns translating settled decisions into canonical domain language and justified ADRs.
- If a term remains unsettled and changes behavior, return one focused clarification to the grilling workflow rather than independently running a second interview.

## Process

1. Read existing glossary/map and relevant ADRs.
2. Challenge conflicting or overloaded terms immediately; propose a precise canonical term and ask when the distinction changes behavior.
3. Stress-test relationships with concrete scenarios and edge cases.
4. Compare stated domain behavior with code, tests, message schemas, and consumers. Surface contradictions; code/tests establish current implementation, but do not silently decide intended product behavior.
5. Update the glossary as terms are resolved. Glossary definitions describe domain concepts, not implementation details.
6. Offer an ADR only when all three conditions hold: the decision is hard to reverse, surprising without context, and reflects a genuine trade-off.
7. Verify references, numbering, and links.

## Nafaz vocabulary to verify in context

Terms such as route, leg, directional signal, funding interval, normalized funding, stale signal, position drift, partial fill, unwind, reconciliation, and kill-switch can carry operational meaning. Do not assume two services use a term identically; inspect producers, consumers, schemas, and tests before canonizing it.
