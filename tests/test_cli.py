"""Exercise the CLI through a fake newline-delimited app-server process."""

import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FAKE_SERVER = r"""
import json
import sys

mode = sys.argv[1] if len(sys.argv) > 1 else ""
started = False
reads = 0
goal_status = "active"

def send(value):
    print(json.dumps(value), flush=True)

for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    if "id" not in request:
        continue
    request_id = request["id"]
    if method == "initialize":
        result = {"userAgent": "fake"}
    elif method == "account/rateLimits/read":
        reads += 1
        used = 44 if mode == "weekly_wrap" and reads > 1 else 40
        windows = {"primary": {"usedPercent": used, "windowDurationMins": 10080, "resetsAt": 123}}
        if mode == "missing":
            windows = {"primary": {"usedPercent": 40, "windowDurationMins": 300, "resetsAt": 123}}
        result = {"accountId": "account-1", "rateLimitsByLimitId": {"codex": windows}}
    elif method == "thread/start":
        started = True
        result = {"thread": {"id": "thread-1"}}
    elif method == "turn/start":
        result = {"turn": {"id": "turn-1"}}
    elif method == "turn/interrupt" and mode == "late":
        send({"id": request_id, "error": {"code": -32600, "message": "no active turn"}})
        send({"method": "turn/completed", "params": {
            "threadId": "thread-1", "turn": {"id": "turn-1", "status": "completed"}}})
        continue
    elif method == "turn/interrupt":
        result = {}
    elif method == "thread/goal/set":
        goal_status = request["params"]["status"]
        result = {"goal": {"status": goal_status, "tokensUsed": 0}}
    elif method == "thread/goal/get":
        result = {"goal": {"status": "complete", "tokensUsed": 100}}
    elif method == "turn/steer":
        result = {"turnId": "turn-1"}
    else:
        send({"id": request_id, "error": {"code": -32601, "message": "unsupported"}})
        continue
    send({"id": request_id, "result": result})
    if method == "turn/start" and mode in {"stop", "late"}:
        send({"method": "thread/tokenUsage/updated", "params": {
            "threadId": "thread-1", "turnId": "turn-1", "tokenUsage": {"total": {"totalTokens": 100}}}})
    if method == "turn/start" and mode == "goal":
        send({"method": "turn/completed", "params": {
            "threadId": "thread-1", "turn": {"id": "turn-1", "status": "completed"}}})
    if method == "turn/start" and mode == "weekly_wrap":
        send({"method": "account/rateLimits/updated", "params": {"rateLimits": {"limitId": "codex"}}})
    if method == "turn/steer" and "WRAP UP NOW" in request["params"]["input"][0]["text"]:
        send({"method": "turn/completed", "params": {
            "threadId": "thread-1", "turn": {"id": "turn-1", "status": "completed"}}})
    if method == "turn/interrupt":
        send({"method": "turn/completed", "params": {
            "threadId": "thread-1", "turn": {"id": "turn-1", "status": "interrupted"}}})
    if mode == "missing" and started:
        sys.exit(9)
"""


class CliProtocolTests(unittest.TestCase):
    def _invoke(self, mode: str, *args: str) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as temporary:
            fake = Path(temporary) / "fake-codex"
            fake.write_text(
                "#!/bin/sh\nexec "
                + sys.executable
                + " "
                + str(Path(temporary) / "fake.py")
                + " "
                + mode
                + "\n"
            )
            fake.chmod(0o755)
            (Path(temporary) / "fake.py").write_text(textwrap.dedent(FAKE_SERVER))
            env = os.environ.copy()
            env["PYTHONPATH"] = str(ROOT / "src")
            env["XDG_STATE_HOME"] = temporary
            command_args = list(args)
            command_args[command_args.index("--") : command_args.index("--")] = [
                "--codex-bin",
                str(fake),
            ]
            return subprocess.run(
                [sys.executable, "-m", "codex_usage_guard", *command_args],
                cwd=temporary,
                env=env,
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )

    def test_missing_weekly_window_refuses_to_start_task(self):
        result = self._invoke("missing", "run", "--", "Do a task")
        self.assertEqual(result.returncode, 2)
        self.assertIn("seven-day quota window", result.stderr)
        self.assertNotIn("Guarding Codex thread", result.stderr)

    def test_token_limit_interrupts_owned_turn(self):
        result = self._invoke("stop", "run", "--token-budget", "100", "--", "Do a task")
        self.assertEqual(result.returncode, 2)
        self.assertIn("Budget reached; turn interrupted.", result.stderr)
        self.assertIn("Final guard status: interrupted", result.stderr)

    def test_late_usage_event_does_not_claim_turn_was_interrupted(self):
        result = self._invoke("late", "run", "--token-budget", "100", "--", "Do a task")
        self.assertEqual(result.returncode, 0)
        self.assertIn("Budget reached after the turn finished.", result.stderr)
        self.assertNotIn("turn interrupted", result.stderr)
        self.assertIn("Final guard status: completed", result.stderr)

    def test_weekly_four_point_change_requests_wrap(self):
        result = self._invoke("weekly_wrap", "run", "--", "Do a task")
        self.assertEqual(result.returncode, 0)
        self.assertIn("Budget wrap-up threshold reached.", result.stderr)
        self.assertIn("Final guard status: completed", result.stderr)

    def test_goal_slash_prompt_creates_and_watches_goal(self):
        result = self._invoke("goal", "run", "--", "/goal Finish a tiny task")
        self.assertEqual(result.returncode, 0)
        self.assertIn("Final guard status: goal_complete", result.stderr)


if __name__ == "__main__":
    unittest.main()
