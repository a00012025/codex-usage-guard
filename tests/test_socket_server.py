"""Verify that an existing Goal is paused before its active turn is interrupted."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from websockets.asyncio.server import unix_serve

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipIf(os.name == "nt", "Unix app-server socket is not available on Windows")
class ExistingGoalTests(unittest.IsolatedAsyncioTestCase):
    async def test_watch_pauses_goal_then_interrupts_active_turn(self):
        with tempfile.TemporaryDirectory() as temporary:
            socket = str(Path(temporary) / "app.sock")
            calls: list[str] = []
            goal_reads = 0

            async def handler(connection):
                nonlocal goal_reads
                async for raw in connection:
                    request = json.loads(raw)
                    if "id" not in request:
                        continue
                    method = request["method"]
                    calls.append(method)
                    if method == "initialize":
                        result = {}
                    elif method == "account/rateLimits/read":
                        result = {
                            "accountId": "account-1",
                            "rateLimitsByLimitId": {
                                "codex": {
                                    "secondary": {
                                        "usedPercent": 40,
                                        "windowDurationMins": 10080,
                                        "resetsAt": 123,
                                    }
                                }
                            },
                        }
                    elif method == "thread/resume":
                        result = {"thread": {"id": "thread-1"}}
                    elif method == "thread/goal/get":
                        goal_reads += 1
                        result = {
                            "goal": {
                                "status": "active",
                                "tokensUsed": 0 if goal_reads == 1 else 100,
                            }
                        }
                    elif method == "thread/turns/list":
                        result = {"data": [{"id": "turn-1", "status": "inProgress"}]}
                    elif method == "thread/goal/set":
                        result = {"goal": {"status": "paused"}}
                    elif method == "turn/interrupt":
                        result = {}
                    else:
                        result = {}
                    await connection.send(json.dumps({"id": request["id"], "result": result}))
                    if method == "thread/turns/list":
                        await connection.send(
                            json.dumps(
                                {
                                    "method": "thread/tokenUsage/updated",
                                    "params": {"threadId": "thread-1", "turnId": "turn-1"},
                                }
                            )
                        )

            async with unix_serve(handler, path=socket):
                env = os.environ.copy()
                env["PYTHONPATH"] = str(ROOT / "src")
                env["XDG_STATE_HOME"] = temporary
                process = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-m",
                    "codex_usage_guard",
                    "watch",
                    "--thread",
                    "thread-1",
                    "--socket",
                    socket,
                    "--token-budget",
                    "100",
                    "--poll-seconds",
                    "0.1",
                    cwd=temporary,
                    env=env,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                _stdout, stderr = await asyncio.wait_for(process.communicate(), 5)
            self.assertEqual(process.returncode, 2, stderr.decode())
            self.assertIn("Budget reached; pausing Goal", stderr.decode())
            self.assertLess(calls.index("thread/goal/set"), calls.index("turn/interrupt"))


if __name__ == "__main__":
    unittest.main()
