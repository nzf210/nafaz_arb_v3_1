# Mocking Guidelines

Mock at true external seams when the real dependency is slow, unavailable, nondeterministic, or unsafe to invoke:

- exchange HTTP/WebSocket APIs;
- wall-clock time and randomness;
- external persistence or message infrastructure when an integration fixture is impractical;
- filesystem or process boundaries when they are not the subject of the test.

Prefer real implementations or test instances for modules owned by this repository. Avoid mocking internal collaborators: it couples tests to implementation and can hide broken integration contracts.

## Design for testability

- Inject external dependencies at a narrow interface instead of constructing hidden clients deep inside business logic.
- Keep adapters specific to their external operation and data contract.
- Use deterministic fixtures; pin time and random seeds where relevant.
- Never use live trading credentials or live exchange endpoints in automated tests.
- Redact credentials and account identifiers from logs and captured fixtures.
