---
name: codex-usage-guard
description: Prepare a concise, evidence-based checkpoint when a Codex task is running under a usage budget or receives a usage-guard warning. Use for guarded work and budget handoffs; the CLI enforces the limits.
---

# Budget handoff

When the guard warns that the budget is running low, finish the current safe step and record a checkpoint. Keep it in the conversation so a later turn can resume from it.

When the guard requests wrap-up, start no new investigation or edit. Report:

1. Completed work and the files or artifacts that contain it.
2. Verification performed and its observed result.
3. Unfinished work, including any failed or unavailable check.
4. The next concrete action needed to continue.

If a change is in progress, state whether it is saved, committed, or still uncommitted. Mark uncertain results as uncertain. Do not claim completion because the budget ended.

The `codex-usage-guard` CLI reads quota and interrupts its own Codex task. This skill provides the handoff format; it cannot enforce a limit or monitor an unrelated session.
