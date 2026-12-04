---
status: accepted
---

# A criterion promises its proof at triage, and the promise is binding

An acceptance criterion said what must hold and left the implementer to choose how to show it. The **Claims reviewer**
then judged whatever proof the implementer picked, so a criterion could reach `done` on a proof that was real but
showed something easier than what the maintainer had in mind, and nobody could tell without rereading the code. We
decided that each criterion in the agent brief carries a **Promised proof**: a **Proof kind** (`test`, `command`,
`shot` or `human`) and an **Example** (given, when, then, in the domain's words, never naming a file or class). Triage
writes it, because triage is the step that has just read the code, and the maintainer approves it before the issue
becomes `ready-for-agent`. It is binding: the implementer may prove more, never something else, and the **Claims
reviewer** asks one question, "is this the proof that was promised?".

## Considered options

- **Written at `/to-issues`.** Rejected: slicing has not read the code, so its examples describe a system that may
  not exist, and an unrealisable example is binding all the same.
- **Advisory, with the implementer free to substitute.** Rejected: it is today's behaviour with more text. The value
  is that the maintainer reads the promise once, before the work, instead of the proof after it.
- **An Example that cannot be amended.** Rejected: an AFK issue whose givens turn out wrong would block on a detail
  the maintainer does not care about.

## Consequences

- An implementer who cannot realise an Example as written may amend it. When only the givens changed, the criterion
  can still be shown and the issue can reach `done`; the **Amended example** goes on the Proof's short list. When the
  outcome (the "then") changed, the criterion is not shown and the issue stays `in-review`. The **Claims reviewer**
  decides which side a change is on.
- A fast-lane issue takes its Examples from the feature's parent, written once. A lone fast-lane fix with no parent,
  and any brief written before this decision, is judged as it is today.
- Triage gets slower and the maintainer's approval of a brief means more: it is where the proof is agreed.
- `human` is a Proof kind, so "a person must look at this" is stated before the work rather than discovered when no
  automated proof turns up.
