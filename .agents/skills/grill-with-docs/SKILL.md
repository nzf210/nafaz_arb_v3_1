---
name: grill-with-docs
description: "Clarify a feature, plan, or design through a focused interview before implementation; capture settled domain language and consequential decisions."
---

# Grill With Docs

Use this workflow when requirements are ambiguous, the design has meaningful alternatives, or the user asks to shape a plan before code changes. It combines the upstream grilling and domain-modeling intent in one self-contained workflow.

## Process

1. **Explore first.** Read `AGENTS.md`, the relevant Nafaz skill(s), existing `GLOSSARY.md` or `GLOSSARY-MAP.md`, applicable ADRs, related code, tests, and the caller/consumer chain. Identify facts versus assumptions.
2. **Map the decision tree.** List the unresolved decisions that materially change behavior, interfaces, data contracts, risk, or scope. Do not ask about details already settled by code or docs.
3. **Interview one decision at a time.** Lead with the recommended answer and a short reason. Ask a single focused question, then use the answer to choose the next branch. Prefer concrete scenarios and edge cases over abstract preference questions. Stop asking when remaining choices are low-impact or can safely follow existing conventions.
4. **Cross-check the model.** Compare the user's explanation with implementation, tests, and Redis/API contracts. Surface contradictions explicitly. Do not silently rewrite product semantics.
5. **Summarize before implementation.** State goals, non-goals, behavior, constraints, failure handling, acceptance criteria, and unresolved questions. Ask for confirmation if any unresolved choice could materially change product behavior or risk.
6. **Hand off domain records.** After the user confirms the design, invoke the `domain-modeling` workflow for glossary/ADR maintenance. Pass the settled terms and decisions; do not repeat the interview. The domain-modeling skill owns the actual glossary and ADR edits.
7. **Record decisions selectively.** Create an ADR only when a decision is hard to reverse, surprising without context, and the result of a genuine trade-off. The domain-modeling workflow applies [ADR-FORMAT.md](../domain-modeling/ADR-FORMAT.md). Create docs lazily.
8. **Completion.** The user has a concise confirmed design summary and a clear record of domain-modeling hand-off. Only then proceed to implementation if requested.

## Nafaz-specific checks

For trading features, explicitly probe: direction/side semantics, symbol and contract normalization, funding interval normalization, data freshness, precision/minimum order constraints, account/margin separation, partial fills, retry/idempotency, stale signals, unwind/reconciliation, kill-switch interactions, and observability. Apply only the checks relevant to the proposed change.

Do not interpret this checklist as authorization to place orders, access production credentials, change live configuration, or deploy.
