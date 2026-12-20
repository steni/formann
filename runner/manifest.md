# Post-implement steps manifest.
# Each non-comment, non-blank line is a step path resolved against
# consumer root (runner/) first, then framework root (.formann/runner/steps/).
# A *.md entry is a prompt step; any other entry is a command step, an
# executable run in the sandbox with the issue ref as $1.
review-and-gate.md
