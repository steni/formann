---
name: tdd
description: Judgment-based test-first development. Use red-green-refactor where it buys real signal (bugs, security/billing/state-machine invariants, shared primitives) and direct implement-plus-test cycles for patterned features.
---

# Test-Driven Development (Judgment-Based)

## Philosophy

**Core principle**: Tests should verify behavior through public interfaces, not implementation details. Code can change entirely; tests shouldn't.

**Good tests** exercise real code paths through public APIs. They describe _what_ the system does, not _how_ it does it. A good test reads like a specification — "user can checkout with valid cart" tells you exactly what capability exists. These tests survive refactors because they don't care about internal structure.

**Bad tests** are coupled to implementation. They mock internal collaborators, test private methods, or restate static configuration. The warning sign: your test breaks when you refactor, even though behavior hasn't changed.

See `${CLAUDE_SKILL_DIR}/tests.md` for examples and `${CLAUDE_SKILL_DIR}/mocking.md` for mocking guidelines.

## When to Use Strict Red → Green vs. Direct Implement + Test

Use test-first where it buys genuine signal — **not as a mechanical ritual** that burns extra build cycles on dummy stubs. If the project's `CLAUDE.md` specifies tighter or looser testing rules, honor the project's policy.

### Use Strict Red → Green (failing test first) for:
- **Bug fixes** — reproduce the failure first so the fix is proven against the real root cause.
- **Security, tenant isolation, billing, concurrency, and state-machine invariants** — where subtle edge cases are expensive.
- **Shared primitives and framework helpers** — tested thoroughly once so every caller inherits the guarantee.

### Write Implementation + Behavioral Tests Together (no ritual stub/red run) for:
- **Patterned features and UI screens** built from established components/conventions — write the implementation and focused behavioral tests in one tight pass, then run the verification loop.
- **Straightforward wiring, CRUD, and small refactors** — focus test assertions on domain branches, permissions, validation, and state transitions rather than re-testing mechanics already guaranteed by shared primitives.

## Anti-Pattern: Bulk Speculative Tests

**DO NOT write a giant batch of speculative tests before understanding the interface.** Whether working strict Red → Green or implement + test together, work in **vertical slices**: one coherent behavior slice → verify → next slice.

## Workflow

### 1. Planning (Interactive Only)

When exploring the codebase, use the project's domain glossary so test names and interface vocabulary match the project's language, and respect ADRs in the area you're touching.

- In **interactive** sessions where requirements are open, confirm the public interface and prioritized behaviors before writing code (look for deep modules — see `${CLAUDE_SKILL_DIR}/deep-modules.md` and `${CLAUDE_SKILL_DIR}/interface-design.md`).
- In **AFK** runs (or when an Agent Brief already specifies the contract and acceptance criteria), **skip interactive confirmation** and proceed directly from the brief.

### 2. Build & Verify in Vertical Slices

- **For strict Red → Green work:** write a failing test for the bug or invariant, run it to confirm it fails for the right reason (not a compile error), implement the minimal fix, and re-run until green.
- **For patterned/straightforward work:** implement the slice cleanly alongside focused behavioral tests covering its real branches and edge cases, then run the targeted tests and convention checks.

Rules:
- Keep tests focused on observable behavior through public interfaces.
- Don't re-test guarantees already held by shared primitives or structural checks.
- Don't add speculative code or tests for unrequested features.

### 3. Refactor on Green

Once tests pass, inspect for cleanup (see `${CLAUDE_SKILL_DIR}/refactoring.md`):

- [ ] Extract real duplication
- [ ] Deepen modules (move complexity behind simple interfaces)
- [ ] Re-run targeted tests and convention checks after refactoring

**Never refactor while failing.** Get green first.

## Checklist Per Slice

```
[ ] Test describes observable behavior, not internal wiring
[ ] Test uses public interface only and survives internal refactor
[ ] Bug fixes and high-risk invariants were reproduced/proven failing first
[ ] No speculative features or redundant configuration-restating tests added
[ ] Targeted tests and project checks ran green after the final edit
```
