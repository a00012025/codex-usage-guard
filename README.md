# codex-usage-guard

Run a Codex task with a local usage guard. The guard reads your ChatGPT account's Codex quota, watches the task it starts, asks the agent to wrap up near the limit, and interrupts the turn when the limit is reached. An optional Agent Skill tells Codex how to write a useful checkpoint.

The default weekly budget is **5 percentage points of your account's weekly allowance**. If the account is at 40% when the task starts, this run's stop threshold is 45%. This is an account-wide meter: work in another Codex session can move it too.

## Install

You need Python 3.11 or newer and an installed, signed-in Codex CLI. Install the guard with [pipx](https://pipx.pypa.io/) so it is available from any directory:

```sh
pipx install 'git+https://github.com/a00012025/codex-usage-guard.git'
codex-usage-guard --help
```

To install it in an existing Python environment instead:

```sh
python -m pip install 'git+https://github.com/a00012025/codex-usage-guard.git'
```

Install the optional skill for all your Codex projects:

```sh
codex-usage-guard skill install --scope user
```

Or install it only in the current project:

```sh
codex-usage-guard skill install --scope project
```

Start a new Codex session after installing the skill so Codex discovers it. The CLI guard works without the skill: it supplies the budget instructions when it starts a task.

## Run a guarded task

```sh
codex-usage-guard run --weekly-points 5 -- 'Inspect the failing tests, fix the cause, and report the verification.'
```

You can also set an independent task token budget. The first limit reached ends the run:

```sh
codex-usage-guard run --weekly-points 5 --token-budget 100000 -- 'Complete this refactor and run the relevant tests.'
```

The guard prints task progress and the agent's final reply in the terminal. Use `codex-usage-guard status` to read the current account quota without starting a model turn. Use `codex-usage-guard status --json` for machine-readable output.

### Goals

Start a guarded persistent Goal with `--goal`, or pass a prompt that starts with `/goal`:

```sh
codex-usage-guard run --goal --weekly-points 5 -- 'Finish the migration and verify its tests.'
codex-usage-guard run --weekly-points 5 -- '/goal Finish the migration and verify its tests.'
```

The CLI creates a real Codex Goal through `thread/goal/set` and watches continuation turns. At its stop threshold it pauses the Goal before it interrupts the active turn, so the Goal does not automatically restart. A completed Goal ends the guard. A Goal that remains active without another turn for 60 seconds exits with `goal_idle` in the saved state.

To guard an **existing active `/goal` in the Codex CLI**, connect to the shared app-server that owns its thread:

```sh
codex-usage-guard watch --thread <thread-uuid> --weekly-points 5
```

Leave `watch` running while the Goal works. The budget starts when `watch` attaches; it does not count usage from before attachment. `watch` reads the Goal's own token accounting when `--token-budget` is set. If you know the owning app-server's Unix socket path, pass `--socket /path/to/socket`.

If the watcher loses its control connection, it reports `control_lost` and exits. It cannot interrupt a Goal after losing the owning server connection. Restart the watcher with a fresh budget only after checking the Goal's current state and quota.

The default Codex Desktop app currently uses a separate app-server for its threads. The shared CLI daemon cannot control a Desktop thread that it does not own. The same restriction applies to an isolated `codex --no-daemon` session. `watch` rejects a thread it cannot attach to; do not treat a failed attachment as protection. Codex does not currently document a general external control endpoint for existing Desktop threads. See the [Codex app-server protocol](https://learn.chatgpt.com/docs/app-server) and [OpenAI's thread-writer explanation](https://github.com/openai/codex/issues/63991).

By default, the guard warns at 80% of the task budget and requests a final checkpoint at 90%. `--wrap-at 0.95` requests a later checkpoint for the token budget or a weekly budget whose telemetry can resolve that threshold. **With the default 5-point weekly budget, Codex reports whole weekly percentages. The guard therefore starts wrap-up at 80% (4 points), regardless of `--wrap-at`: 90% and 95% would be indistinguishable from the 100% stop.**

## What a stop means

The guard uses Codex app-server's [`turn/steer` and `turn/interrupt`](https://learn.chatgpt.com/docs/app-server) methods. `run` controls the task it launches. `watch` can control an existing Goal only when it connects to the app-server that owns that thread. An interrupted turn keeps its thread history, but the agent cannot write more text after interruption. Any earlier checkpoint is therefore the handoff if the final reply does not finish.

The weekly quota is reported as an integer `usedPercent`, and updates can arrive after a model request has spent usage. **The guard is a best-effort stop, not an exact spending cap.** It cannot infer a fixed token value for 5% of the weekly allowance. Other sessions on the same account can consume the allowance during a guarded run. The Codex five-hour limit can also stop a task first.

If the weekly quota is unavailable before a run, the CLI refuses to start it. If telemetry becomes unavailable during a run, the guard interrupts the owned task. It does not silently continue without a meter. The tool reads quota through the official app-server account method; it does not read or copy credentials from Codex's auth files.

## Skill

The bundled [`codex-usage-guard` skill](skills/codex-usage-guard/SKILL.md) gives an agent a short checkpoint format: completed work, verification, unfinished work, and the next action. The skill cannot read account quota or interrupt a turn on its own. The CLI owns those operations.

## How it works

1. The CLI starts a Codex app-server task and records the current weekly `usedPercent` and reset time.
2. The guard tracks task token use and reads weekly quota through `account/rateLimits/read` and its update notifications.
3. At the warning and wrap thresholds, the guard steers the active turn with the corresponding instruction.
4. At the stop threshold, it pauses an active Goal and interrupts its active turn. For `run`, the most recent agent text is retained in `~/.local/state/codex-usage-guard/last-run.json` (or under `XDG_STATE_HOME`). A checkpoint is available if the agent wrote one before interruption.

The design uses the [documented Codex app-server protocol](https://learn.chatgpt.com/docs/app-server). For local development, install the project in a virtual environment, then run `python -m unittest discover -s tests`. The existing-session watcher uses WebSocket over the owning server's Unix socket; it does not read Codex authentication files.

## License

MIT. See [LICENSE](LICENSE).
