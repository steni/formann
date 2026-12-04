---
status: accepted
---

# The Proof document is assembled from the tracker, by one script

The Outer Host's **Proof Card** reads a block in the pull request's body. Formann has a proof producer (`framework/runner/proof.py`: a schema, a
validator, the card and the Audit Trail), per issue and meant to run inside the sandbox, but no runner path calls it.
What reached the Board was omumu's `open-pr.sh`, which wrote the block as constants (status proven, every review passed, tests passed equal to the number of commits),
and a pull request opened by the Branch review carried none. The Board therefore showed either a proof nobody had
established or "missing". We decided that the **Proof document** is assembled when the pull request is opened, by one
Formann script that every pull-request writer calls, from what the tracker already records for the feature's issues:
each criterion with its **Promised proof**, the **Delivered proof** the Evidence block points to, the **Claims
reviewer**'s verdict, and the **Decision ledger**. No field is written by the step whose work it describes.

## Considered options

- **Each dispatch appends to a proof file on the branch.** Rejected: the branch is what is being judged, and a file
  on it is one the implementer can write.
- **The Outer Host assembles it at read time.** Rejected: the pull request would carry nothing for a reader on
  GitHub, and a consumer without an Outer Host would have no Proof document at all.
- **Keep one writer per consumer script.** Rejected: that is how the constants got there.

## Consequences

- A branch with no issues (hands-on work) gets a Proof document that says so: no criteria, the branch review's verdict
  only, and the **Decision ledger** its code reviewer derived.
- The tracker Binding needs a verb that reads an issue's criteria, Evidence and verdicts in a form the script can
  rely on; the comment formats those steps write become a contract.
- Until ADR-0014 is built a **Dispatch** can write the tracker comments the document is assembled from. The document
  is evidence for a person; it never makes a branch mergeable unattended (ADR-0015, ADR-0018).
- The existing producer's schema, validator and renderers are kept and fed from the tracker on the host, per feature
  rather than per issue. Its entry point that takes the sandbox's own account of its tests and reviews goes.
- The **Proof Card** shows what the document says and stops inferring a status of its own.
