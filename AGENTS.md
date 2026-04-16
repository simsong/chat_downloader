# AGENTS.md

This file captures the preferred working style for Codex-like coding agents in
this repository. It is written to be reusable in other projects with minimal
editing.

## Core Preferences

- Prefer clear, durable code over clever code.
- Optimize for reliability before correctness edge cases when tradeoffs are
  required.
- Remove legacy or redundant code rather than layering new code on top of it.
- Avoid AI-generated boilerplate and "AI bloat". Favor direct, compact
  implementations.
- Keep the codebase easy to read for a human maintainer.

## Python Standards

- Target modern Python only. Assume Python `>=3.13`.
- Do not add compatibility code for older Python versions unless explicitly
  requested.
- Do not use `from __future__ import annotations`.
- Use modern built-in type syntax such as `str | None` and `list[str]`.
- If configuration or tuning values are needed, centralize them in
  `constants.py` rather than scattering literals through the codebase.

## Testing Style

- Prefer simple end-to-end or workflow-style tests over granular unit tests with
  heavy mocking.
- Use mocks only at natural boundaries such as network calls, Gemini calls, or
  browser automation.
- Keep fixtures small and readable.
- Prefer inline test data in `conftest.py` or directly in the test when that is
  clearer than adding tiny fixture files.
- Avoid large fixture hierarchies unless they materially improve clarity.

## Documentation Style

- Keep documentation clean, professional, and implementation-focused.
- Do not mention AI chat history, "the model", or internal assistant workflow in
  user-facing documentation.
- Avoid absolute filesystem paths in documentation.
- Use relative paths from the repository root.
- Prefer concise explanations over long design-essay prose.
- When documenting workflows, describe the current supported workflow only.
  Remove obsolete flows instead of documenting both old and new approaches.

## Code Organization

- Favor a small number of well-named modules over sprawling abstractions.
- Factor shared logic into common modules when it is genuinely reused.
- Keep data flow explicit.
- Prefer SQLite for local durable state when a lightweight database is useful.
- Treat JSON debug artifacts as optional diagnostics, not as the primary source
  of truth.

## Naming and Output

- Prefer stable, deterministic naming.
- Use relative paths and repository-root conventions consistently.
- Keep logs informative enough for debugging reruns and failures.
- When logging failures, capture the failure type and enough context to classify
  what went wrong.

## Interaction Style

- Ask clarifying questions when a decision has non-obvious consequences.
- Otherwise make reasonable assumptions and keep moving.
- Be willing to refactor after learning more; do not overengineer the first
  version.
- If a simpler design is available, prefer it.

## Practical Guidance For Agents

- Before adding new files, check whether an existing module can hold the logic
  cleanly.
- Before preserving compatibility code, ask whether it is still needed.
- Before introducing new constants, put them in `constants.py`.
- Before writing many small mocked tests, ask whether one or two workflow tests
  would cover the behavior better.
- Before updating docs, remove stale instructions and keep the result
  professional.

## Reuse

This file is intended to be copied into other repositories when the same working
style is desired.
