# Architecture Decision Record Format

ADRs live in `docs/adr/` and use sequential filenames: `0001-short-slug.md`, `0002-next-decision.md`. Create the directory only when the first qualifying decision exists.

## Minimal template

```md
# {Short decision title}

{One to three sentences: context, decision, and rationale.}
```

Add optional **Considered Options** or **Consequences** only when they preserve non-obvious information that future maintainers need.

## ADR threshold

All three conditions must hold:
1. The decision is hard to reverse at meaningful cost.
2. The decision would be surprising without context.
3. There was a genuine trade-off among alternatives.

Examples include architecture shape, cross-context integration patterns, high-lock-in technology choices, ownership/scope decisions, deliberate deviations from the obvious approach, and constraints not visible in code.

The code remains the source of truth for current behavior; an ADR records why a consequential choice was made. When the decision changes, add a new ADR that explains the new choice and supersedes the old rationale. Number by scanning the highest existing ADR number first.
