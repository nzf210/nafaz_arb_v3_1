---
name: tdd
description: "Test-driven development for features and bug fixes. Use when behavior can be verified through a public interface or integration seam."
---

# Test-Driven Development

TDD is a red → green loop. Work in vertical slices: one behavior, one test, one minimal implementation, then repeat.

## Workflow selection

- For a straightforward defect with a deterministic reproduction, use this TDD workflow directly.
- For a difficult, intermittent, or poorly understood defect, first use `.agents/skills/diagnosing-bugs/SKILL.md` to establish and minimize a reliable reproduction. Then return here for the regression-test/fix cycle.
- Reuse the diagnosis reproduction as the regression test when it already covers the correct public seam; do not duplicate it.

## Before the loop

1. Read `AGENTS.md`, relevant Nafaz skills, the domain glossary, applicable ADRs, and existing test conventions.
2. Trace the behavior through callers, consumers, message contracts, and failure paths.
3. Identify proposed public seams. A seam is the interface through which production callers observe behavior.
4. Agree with the user on the important seams before writing tests when the seam or test scope is a design choice. For a narrow, obvious regression test, state the seam and proceed unless the user has asked to approve test design.
5. Consult [tests.md](tests.md) and [mocking.md](mocking.md).

## Red → green → review

1. **Red:** write one test for an observable behavior and run it. Confirm it fails for the intended reason.
2. **Green:** implement only enough to pass that test. Avoid speculative abstractions or future behavior.
3. **Repeat:** choose the next vertical slice based on what the previous cycle taught you.
4. **Review/refactor:** after the behavior is green, inspect design, duplication, naming, precision, error handling, and test quality. Keep refactoring separate from the red/green cycle.
5. **Verify:** run focused tests, then the relevant broader suite and static checks. Report commands and actual results.

## Test quality

- Assert externally observable behavior, not private methods or internal call choreography.
- Use an independent expected value: a known literal, specification, fixture, or independently calculated example.
- Name tests in terms of capability or behavior (what), not implementation mechanics (how).
- Prefer integration-style tests at meaningful interfaces when they provide a reliable signal.
- Avoid horizontal slicing (all tests first, all implementation later) and speculative test scaffolding.

## Nafaz-specific test surfaces

Select seams appropriate to the behavior: Go scanner engine/public package interfaces; exchange adapter interfaces; Redis producer/consumer contract; Python executor orchestration or exchange adapter interfaces. Do not bypass a production contract merely to make a test easier. Include precision, stale data, retry/idempotency, partial-fill, unwind, and reconciliation cases when relevant.

Completion means the intended test was observed red, the minimal implementation made it green, and the relevant regression suite passed—or any unavailable check is explicitly reported.
