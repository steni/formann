---
status: accepted
---

# Decisions are a ledger audited by the code reviewer, and a ruling never restores auto-merge

An unattended implementer makes choices the brief did not make, and they reached the maintainer as prose in an
Implementation comment, or not at all. We decided that every **Decision** (a choice observable outside the changed
code) goes into a **Decision ledger** with what it rests on. A **Citation** is a written source the maintainer wrote
or accepted: an ADR, a glossary entry, a consumer rule, a deterministic check, the PRD or the brief. A **Precedent**
is existing code the implementer followed, a separate and weaker class, named and grouped on the Proof. The
implementer writes the ledger and the code reviewer audits it: adds decisions the implementer left out and strikes
citations that do not support what they are cited for. Uncited decisions, **Precedent**s and **Amended example**s are
the short list the maintainer reads, and answers with a **Ruling**: accept, sharpen or reject.

## Considered options

- **The implementer's ledger, unaudited.** Rejected: the decisions worth reading are the ones an implementer does
  not notice it made.
- **Precedent counts as a citation.** Rejected: the consumer's code holds many patterns the maintainer wants gone,
  and "it is done like this elsewhere" would launder each of them. Kept visible instead: a rejected precedent becomes
  a check or a rule through the hardening protocol, and following it afterwards is a finding.
- **An unruled item blocks `done`.** Rejected: it would stop every AFK feature on the maintainer's reading speed.
- **A ruling makes the branch auto-mergeable again.** Rejected: a ruling is a record in the tracker, and a
  **Dispatch** can write the tracker.

## Consequences

- An item on the short list never keeps an issue from `done`. A branch carrying one is merged by a person, ruled on
  or not: the short list can only take the **Auto-merge opt-in**'s effect away (ADR-0015).
- Rulings are two canonical verbs in the tracker contract, "List what awaits a ruling" and "Rule on an item". The
  github-issues Binding realises them on the pull request (a ticked box and a comment on the item); `local-markdown`
  documents them as not supported yet.
- A hands-on branch has no implementer's ledger. Its ledger is derived at the branch review by the code reviewer;
  Formann ships that duty and the consumer's branch review dispatches it.
- "Sharpen" is the route from a decision to a principle: its outcome is a new ADR, glossary entry, rule or check, so
  the next implementer has something to cite.
