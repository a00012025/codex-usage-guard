"""Command-line entry point for guarded Codex app-server tasks."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from codex_usage_guard import __version__
from codex_usage_guard.app_server import AppServer, AppServerError
from codex_usage_guard.policy import GuardPolicy, UsageUnavailable, WeeklyReading, weekly_reading

PROTOCOL = (
    "This task has an external usage guard. Keep a concise record of completed work and evidence. "
    "When the guard says WRAP UP, stop starting new work and immediately give a final answer "
    "with completed work, verification, unfinished items, and the next action. "
    "The guard may interrupt the turn at its limit."
)
WARN = (
    "USAGE GUARD: You have used 80% of this task's budget. Save progress and prioritize completion."
)
WRAP = (
    "USAGE GUARD — WRAP UP NOW. Stop new work. Give the final answer immediately: completed work, "
    "verification, unfinished items, and the next action."
)


def _state_path() -> Path:
    root = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return root / "codex-usage-guard" / "last-run.json"


def _save_state(data: dict[str, Any]) -> None:
    path = _state_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as stream:
        temporary = Path(stream.name)
        os.chmod(temporary, 0o600)
        json.dump(data, stream, indent=2, sort_keys=True)
        stream.write("\n")
    temporary.replace(path)


def _quota_summary(reading: WeeklyReading) -> str:
    reset = datetime.fromtimestamp(reading.resets_at).astimezone().isoformat(timespec="minutes")
    return f"weekly usage {reading.used_percent}% (resets {reset})"


async def _read_weekly(server: AppServer) -> WeeklyReading:
    return weekly_reading(await server.request("account/rateLimits/read"))


async def _status(args: argparse.Namespace) -> int:
    async with AppServer(args.codex_bin) as server:
        reading = await _read_weekly(server)
    if args.json:
        print(json.dumps(reading.__dict__, sort_keys=True))
    else:
        print(_quota_summary(reading))
    return 0


def _skill_source() -> Path:
    packaged = Path(sys.prefix) / "share" / "codex-usage-guard" / "SKILL.md"
    if packaged.is_file():
        return packaged
    checkout = Path(__file__).resolve().parents[2] / "skills" / "codex-usage-guard" / "SKILL.md"
    if checkout.is_file():
        return checkout
    raise FileNotFoundError("Bundled skill is missing from this installation")


def _install_skill(args: argparse.Namespace) -> int:
    if args.scope == "project":
        target = Path.cwd() / ".agents" / "skills" / "codex-usage-guard" / "SKILL.md"
    else:
        codex_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
        target = codex_home / "skills" / "codex-usage-guard" / "SKILL.md"
    source = _skill_source()
    content = source.read_bytes()
    if target.exists():
        if target.read_bytes() == content:
            print(f"Skill already installed: {target}")
            return 0
        if not args.force:
            raise FileExistsError(f"Skill differs at {target}; use --force to replace it")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    print(f"Installed skill: {target}")
    return 0


async def _steer(server: AppServer, thread_id: str, turn_id: str, message: str) -> None:
    try:
        await server.request(
            "turn/steer",
            {
                "threadId": thread_id,
                "expectedTurnId": turn_id,
                "input": [{"type": "text", "text": message}],
            },
        )
    except AppServerError as exc:
        if "no active turn" not in str(exc):
            raise


async def _interrupt(server: AppServer, thread_id: str, turn_id: str) -> bool:
    try:
        await server.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})
    except AppServerError as exc:
        if "no active turn" not in str(exc) and "no turn found" not in str(exc):
            raise
        return False
    return True


async def _pause_goal(server: AppServer, thread_id: str) -> None:
    # Pause first so the Goal dispatcher cannot start another turn after an
    # interrupted one. The API preserves existing goal usage when objective is omitted.
    try:
        await server.request("thread/goal/set", {"threadId": thread_id, "status": "paused"})
    except AppServerError as exc:
        print(f"Could not pause Goal before interruption: {exc}", file=sys.stderr)


async def _run(args: argparse.Namespace) -> int:
    prompt = " ".join(args.prompt).strip()
    if not prompt:
        raise ValueError("A task prompt is required after --")
    cwd = Path(args.cwd).resolve()
    if not cwd.is_dir():
        raise ValueError(f"Working directory does not exist: {cwd}")
    goal_mode = args.goal or prompt.startswith("/goal ")
    if prompt.startswith("/goal "):
        prompt = prompt.removeprefix("/goal ").strip()
    if goal_mode and not 0 < len(prompt) <= 4000:
        raise ValueError("A Goal objective must be 1 to 4000 characters")
    async with AppServer(args.codex_bin, cwd=cwd) as server:
        start = await _read_weekly(server)
        if start.used_percent + args.weekly_points > 100:
            raise UsageUnavailable("The requested weekly allowance exceeds the remaining quota")
        guard = GuardPolicy(
            start,
            weekly_points=args.weekly_points,
            token_budget=args.token_budget,
            warn_at=args.warn_at,
            wrap_at=args.wrap_at,
        )
        thread = await server.request(
            "thread/start",
            {"cwd": str(cwd), "approvalPolicy": "never", "sandbox": "workspace-write"},
        )
        thread_id = thread["thread"]["id"]
        if goal_mode:
            await server.request(
                "thread/goal/set",
                {"threadId": thread_id, "objective": prompt, "status": "active"},
            )
        turn = await server.request(
            "turn/start",
            {
                "threadId": thread_id,
                "input": [{"type": "text", "text": f"{PROTOCOL}\n\nTask: {prompt}"}],
            },
        )
        turn_id = turn["turn"]["id"]
        state: dict[str, Any] = {
            "thread_id": thread_id,
            "turn_id": turn_id,
            "status": "running",
            "weekly_start_percent": start.used_percent,
            "weekly_resets_at": start.resets_at,
            "weekly_points": args.weekly_points,
            "token_budget": args.token_budget,
            "goal_mode": goal_mode,
            "last_agent_message": "",
        }
        _save_state(state)
        print(f"Guarding Codex thread {thread_id}; {_quota_summary(start)}", file=sys.stderr)
        last_tokens: int | None = None
        completed = False
        stopped = False
        last_weekly = start
        message_streamed = False
        idle_since: float | None = None
        pending_actions: list[str] = []
        next_poll_at = time.monotonic() + args.poll_seconds
        while not completed:
            try:
                event = await server.next_notification(
                    timeout=max(0.001, next_poll_at - time.monotonic())
                )
            except AppServerError as exc:
                if "Timed out waiting" not in str(exc):
                    state["status"] = "control_lost"
                    _save_state(state)
                    raise
                event = {}
            method = event.get("method")
            params = event.get("params") or {}
            if method == "turn/started" and params.get("threadId") == thread_id:
                new_id = (params.get("turn") or {}).get("id")
                if isinstance(new_id, str):
                    turn_id = new_id
                    state["turn_id"] = turn_id
                    state["status"] = "running"
                    idle_since = None
                    message_streamed = False
                    _save_state(state)
                    for pending in pending_actions:
                        await _steer(
                            server, thread_id, turn_id, WRAP if pending == "wrap" else WARN
                        )
                    pending_actions.clear()
            if method == "item/agentMessage/delta" and params.get("threadId") == thread_id:
                delta = params.get("delta")
                if isinstance(delta, str):
                    print(delta, end="", flush=True)
                    state["last_agent_message"] = (state["last_agent_message"] + delta)[-12000:]
                    message_streamed = True
                    _save_state(state)
            elif method == "item/completed" and params.get("threadId") == thread_id:
                item = params.get("item") or {}
                if item.get("type") == "agentMessage" and not message_streamed:
                    message = item.get("text")
                    if isinstance(message, str):
                        print(message, flush=True)
                        state["last_agent_message"] = message[-12000:]
                        _save_state(state)
            elif method == "thread/tokenUsage/updated" and params.get("threadId") == thread_id:
                total = (params.get("tokenUsage") or {}).get("total") or {}
                value = total.get("totalTokens")
                if isinstance(value, int):
                    last_tokens = value
            elif method == "turn/completed" and params.get("threadId") == thread_id:
                reported = params.get("turn") or {}
                if reported.get("id") == turn_id:
                    turn_status = reported.get("status", "completed")
                    state["status"] = turn_status
                    _save_state(state)
                    if goal_mode and turn_status == "completed" and not stopped:
                        goal = (
                            await server.request("thread/goal/get", {"threadId": thread_id})
                        ).get("goal") or {}
                        goal_status = goal.get("status")
                        if goal_status == "active":
                            turn_id = ""
                            idle_since = time.monotonic()
                        else:
                            state["status"] = f"goal_{goal_status or 'missing'}"
                            _save_state(state)
                            completed = True
                    else:
                        completed = True
                    continue
            if goal_mode and idle_since is not None and time.monotonic() - idle_since >= 60:
                state["status"] = "goal_idle"
                _save_state(state)
                completed = True
                continue
            if (
                method in {"thread/tokenUsage/updated", "account/rateLimits/updated"}
                or time.monotonic() >= next_poll_at
            ):
                next_poll_at = time.monotonic() + args.poll_seconds
                try:
                    last_weekly = await _read_weekly(server)
                    actions = guard.evaluate(last_weekly, last_tokens)
                except (AppServerError, UsageUnavailable) as exc:
                    print(
                        f"Usage telemetry unavailable; stopping guarded task: {exc}",
                        file=sys.stderr,
                    )
                    state["status"] = "telemetry_unavailable"
                    _save_state(state)
                    if goal_mode:
                        await _pause_goal(server, thread_id)
                    if turn_id:
                        stopped = await _interrupt(server, thread_id, turn_id)
                    else:
                        completed = True
                    continue
                if "stop" in actions:
                    state["status"] = "budget_reached"
                    _save_state(state)
                    if goal_mode:
                        await _pause_goal(server, thread_id)
                    if turn_id:
                        stopped = await _interrupt(server, thread_id, turn_id)
                        if stopped:
                            print("\nBudget reached; turn interrupted.", file=sys.stderr)
                        else:
                            print("\nBudget reached after the turn finished.", file=sys.stderr)
                    else:
                        completed = True
                    continue
                for action in actions:
                    if action == "wrap":
                        print("\nBudget wrap-up threshold reached.", file=sys.stderr)
                        if turn_id:
                            await _steer(server, thread_id, turn_id, WRAP)
                        else:
                            pending_actions.append("wrap")
                    elif action == "warn":
                        print("\nBudget warning threshold reached.", file=sys.stderr)
                        if turn_id:
                            await _steer(server, thread_id, turn_id, WARN)
                        else:
                            pending_actions.append("warn")
        print(
            f"\nFinal guard status: {state['status']}; {_quota_summary(last_weekly)}",
            file=sys.stderr,
        )
        print(f"Saved run state: {_state_path()}", file=sys.stderr)
        return 0 if not stopped and state["status"] in {"completed", "goal_complete"} else 2


async def _watch(args: argparse.Namespace) -> int:
    from codex_usage_guard.socket_server import SocketAppServer, daemon_socket

    socket = Path(args.socket) if args.socket else await daemon_socket(args.codex_bin)
    async with SocketAppServer(socket) as server:
        start = await _read_weekly(server)
        if start.used_percent + args.weekly_points > 100:
            raise UsageUnavailable("The requested weekly allowance exceeds the remaining quota")
        try:
            await server.request("thread/resume", {"threadId": args.thread, "excludeTurns": True})
        except AppServerError as exc:
            raise AppServerError(
                f"Cannot control thread {args.thread} through this app-server. "
                "Connect to its owning server; a separate Codex Desktop process may hold it. "
                f"Original error: {exc}"
            ) from exc
        goal = (await server.request("thread/goal/get", {"threadId": args.thread})).get("goal")
        if not isinstance(goal, dict) or goal.get("status") != "active":
            raise ValueError("The selected thread has no active Goal to guard")
        goal_objective = goal.get("objective")
        token_start = goal.get("tokensUsed")
        if args.token_budget is not None and not isinstance(token_start, int):
            raise UsageUnavailable("Goal token usage is unavailable")
        recent = await server.request(
            "thread/turns/list", {"threadId": args.thread, "limit": 1, "sortDirection": "desc"}
        )
        turns = recent.get("data") or []
        current = turns[0] if turns else {}
        turn_id = current.get("id") if current.get("status") == "inProgress" else None
        guard = GuardPolicy(
            start,
            weekly_points=args.weekly_points,
            token_budget=args.token_budget,
            token_start=token_start or 0,
            warn_at=args.warn_at,
            wrap_at=args.wrap_at,
        )
        state: dict[str, Any] = {
            "thread_id": args.thread,
            "turn_id": turn_id,
            "status": "watching_goal",
            "weekly_start_percent": start.used_percent,
            "weekly_resets_at": start.resets_at,
            "weekly_points": args.weekly_points,
            "token_budget": args.token_budget,
            "goal_mode": True,
        }
        _save_state(state)
        print(f"Watching existing Goal {args.thread}; {_quota_summary(start)}", file=sys.stderr)
        last_weekly = start
        pending: list[str] = []
        last_goal_tokens = token_start if isinstance(token_start, int) else None
        next_poll_at = time.monotonic() + args.poll_seconds
        while True:
            try:
                event = await server.next_notification(
                    timeout=max(0.001, next_poll_at - time.monotonic())
                )
            except AppServerError as exc:
                if "Timed out waiting" not in str(exc):
                    state["status"] = "control_lost"
                    _save_state(state)
                    raise
                event = {}
            method = event.get("method")
            params = event.get("params") or {}
            if params.get("threadId") == args.thread and method == "turn/started":
                candidate = (params.get("turn") or {}).get("id")
                if isinstance(candidate, str):
                    turn_id = candidate
                    state["turn_id"] = turn_id
                    _save_state(state)
                    for action in pending:
                        await _steer(
                            server, args.thread, turn_id, WRAP if action == "wrap" else WARN
                        )
                    pending.clear()
            elif (
                params.get("threadId") == args.thread
                and method == "turn/completed"
                and (params.get("turn") or {}).get("id") == turn_id
            ):
                turn_id = None
                state["turn_id"] = None
                _save_state(state)
            if (
                method
                in {
                    "account/rateLimits/updated",
                    "thread/tokenUsage/updated",
                    "thread/goal/updated",
                }
                or time.monotonic() >= next_poll_at
            ):
                next_poll_at = time.monotonic() + args.poll_seconds
                try:
                    last_weekly = await _read_weekly(server)
                    goal = (await server.request("thread/goal/get", {"threadId": args.thread})).get(
                        "goal"
                    ) or {}
                    goal_status = goal.get("status")
                    if goal_status != "active":
                        state["status"] = f"goal_{goal_status or 'missing'}"
                        _save_state(state)
                        print(f"Goal ended: {state['status']}", file=sys.stderr)
                        return 0 if goal_status == "complete" else 2
                    if goal.get("objective") != goal_objective:
                        raise UsageUnavailable("Goal objective changed during the guarded run")
                    total_tokens = goal.get("tokensUsed")
                    if args.token_budget is not None and not isinstance(total_tokens, int):
                        raise UsageUnavailable("Goal token usage is unavailable")
                    if isinstance(total_tokens, int):
                        if last_goal_tokens is not None and total_tokens < last_goal_tokens:
                            raise UsageUnavailable("Goal token usage moved backwards")
                        last_goal_tokens = total_tokens
                    actions = guard.evaluate(last_weekly, total_tokens)
                except (AppServerError, UsageUnavailable) as exc:
                    print(f"Usage telemetry unavailable; stopping Goal: {exc}", file=sys.stderr)
                    await _pause_goal(server, args.thread)
                    if turn_id:
                        await _interrupt(server, args.thread, turn_id)
                    state["status"] = "telemetry_unavailable"
                    _save_state(state)
                    return 2
                if "stop" in actions:
                    print(
                        "Budget reached; pausing Goal and interrupting its turn.", file=sys.stderr
                    )
                    await _pause_goal(server, args.thread)
                    if turn_id:
                        await _interrupt(server, args.thread, turn_id)
                    state["status"] = "budget_reached"
                    _save_state(state)
                    return 2
                for action in actions:
                    print(f"Goal budget {action} threshold reached.", file=sys.stderr)
                    if turn_id:
                        await _steer(
                            server, args.thread, turn_id, WRAP if action == "wrap" else WARN
                        )
                    else:
                        pending.append(action)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="codex-usage-guard", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="Start and supervise a Codex task")
    run.add_argument("--weekly-points", type=int, default=5)
    run.add_argument("--token-budget", type=int)
    run.add_argument(
        "--goal", action="store_true", help="Create and supervise a persistent Codex Goal"
    )
    run.add_argument("--warn-at", type=float, default=0.8)
    run.add_argument("--wrap-at", type=float, default=0.9)
    run.add_argument("--poll-seconds", type=float, default=15.0)
    run.add_argument("--cwd", default=".")
    run.add_argument("--codex-bin", default="codex")
    run.add_argument("prompt", nargs=argparse.REMAINDER)
    watch = sub.add_parser("watch", help="Guard an existing Goal on the shared Codex app-server")
    watch.add_argument("--thread", required=True, help="Existing Codex thread UUID")
    watch.add_argument("--socket", help="Unix socket of the app-server that owns the thread")
    watch.add_argument("--weekly-points", type=int, default=5)
    watch.add_argument("--token-budget", type=int)
    watch.add_argument("--warn-at", type=float, default=0.8)
    watch.add_argument("--wrap-at", type=float, default=0.9)
    watch.add_argument("--poll-seconds", type=float, default=15.0)
    watch.add_argument("--codex-bin", default="codex")
    status = sub.add_parser("status", help="Read the current Codex weekly quota")
    status.add_argument("--json", action="store_true")
    status.add_argument("--codex-bin", default="codex")
    skill = sub.add_parser("skill", help="Manage the optional Codex skill")
    skill_sub = skill.add_subparsers(dest="skill_command", required=True)
    install = skill_sub.add_parser("install", help="Install the bundled skill")
    install.add_argument("--scope", choices=("user", "project"), default="user")
    install.add_argument("--force", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "run":
            if args.prompt and args.prompt[0] == "--":
                args.prompt = args.prompt[1:]
            if args.poll_seconds <= 0:
                raise ValueError("poll-seconds must be positive")
            return asyncio.run(_run(args))
        if args.command == "status":
            return asyncio.run(_status(args))
        if args.command == "watch":
            if args.poll_seconds <= 0:
                raise ValueError("poll-seconds must be positive")
            return asyncio.run(_watch(args))
        if args.command == "skill" and args.skill_command == "install":
            return _install_skill(args)
    except (
        AppServerError,
        UsageUnavailable,
        ValueError,
        FileExistsError,
        FileNotFoundError,
        KeyError,
    ) as exc:
        print(f"codex-usage-guard: {exc}", file=sys.stderr)
        return 2
    return 2
