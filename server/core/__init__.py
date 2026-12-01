"""Outer Host core: abstract Verbs, pure RADAR Policy Engine, and Host Orchestrator.

Strict invariant: zero direct GitHub, Slack, HTTP, socket, or subprocess calls
in this package. All external side effects go through abstract Verb bindings.
"""
