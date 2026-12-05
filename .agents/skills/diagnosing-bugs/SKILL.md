---
name: diagnosing-bugs
description: "Diagnose difficult bugs and performance regressions using a reproducible, red-capable feedback loop before forming or applying a fix."
---

# Diagnosing Bugs

Use this workflow for intermittent defects, incorrect trading signals, executor drift, race conditions, and performance regressions. Do not skip reproduction phases without stating why.

## 1. Build the feedback loop

Invest most effort in a fast, deterministic check that goes red on the reported symptom. Prefer, in order:

1. failing test at the seam that reaches the defect;
2. local HTTP/CLI reproduction with a fixture;
3. replay of a redacted captured payload, event, or trace;
4. minimal harness with controlled dependencies;
5. property/fuzz or stress loop for intermittent behavior;
6. bisection/differential comparison when two known revisions or configurations are available;
7. human-in-the-loop reproduction only when no automated route exists.

Tighten the loop: reduce runtime, assert the exact symptom, pin time/randomness, isolate filesystem/network, and make its verdict repeatable.

If no credible loop can be built, stop. State what was attempted and request the smallest safe artifact or access needed. Do not proceed with speculative root-cause claims.

**Gate:** Phase 1 is complete only after one exact command has been run and shown to detect the reported symptom. If it has not been run, label it a proposed check, not a reproduction.

## 2. Reproduce and minimize

Confirm the failure matches the user's report. Capture the exact output, state transition, or timing. Reduce inputs, callers, configuration, and steps one at a time; rerun after each reduction. Keep only load-bearing elements.

## 3. Rank hypotheses

Generate 3–5 falsifiable, ranked hypotheses. For each, state what observation or controlled change would support or reject it. Show the list to the user before testing when domain knowledge could change the ranking; continue with clearly labeled hypotheses if waiting would add no value.

## 4. Instrument selectively

Use debugger/REPL first, then targeted logs at boundaries that distinguish hypotheses. Change one variable at a time. Tag temporary logs with a unique prefix and remove them before completion. For performance issues, establish a measured baseline and profile before changing code.

## 5. Hand off to TDD and lock the regression

This skill owns the investigation: a repeatable reproduction, minimized input, ranked hypotheses, and evidence for the supported root cause. Once that feedback loop is reliable, use `.agents/skills/tdd/SKILL.md` for the regression-test/fix cycle. Reuse the minimized reproduction as the TDD regression test when it already exercises the correct public seam; do not create a duplicate test. Observe the regression test fail, apply the smallest fix, observe it pass, then rerun the original reproduction. If no correct test seam exists, record that architectural gap and explain the residual risk.

For a straightforward defect with an obvious, deterministic regression test, skip this extended diagnosis workflow and use TDD directly.

## 6. Cleanup and report

- Re-run the original feedback loop.
- Run the regression test and relevant suite.
- Remove temporary logs, harnesses, and prototypes unless intentionally retained as test fixtures.
- State the supported root cause, evidence, fix, and any remaining uncertainty.

## Safety

Redact API keys, private keys, account IDs, auth headers, and personal data from every command, log, fixture, and artifact. Never request or expose `.env` contents. Do not enable production instrumentation or touch live trading systems without explicit approval.
