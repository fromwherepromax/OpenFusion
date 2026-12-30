"""Exercise Harbor's real model classes against a local HTTP server and an in-memory sandbox."""

import asyncio
import importlib.util
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from openfusion.demo import MemorySandbox, tool


@unittest.skipUnless(importlib.util.find_spec("harbor"), "install the bench extra on Python 3.12")
class HarborIntegration(unittest.TestCase):
    def test_sample_task(self):
        from harbor.models.task.task import Task

        task = Task(Path(__file__).resolve().parents[1] / "examples/greeting")
        self.assertIn("answer.txt", task.instruction)

    def test_local_http(self):
        from harbor.environments.base import ExecResult
        from harbor.models.agent.context import AgentContext
        from harbor.models.trajectories.trajectory import Trajectory

        from openfusion.harbor_agent import OpenFusionAgent

        calls = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append((self.path, self.headers.get("Authorization"), body))
                msg = [
                    tool("terminal", "printf 'hello\\n' > answer.txt"),
                    tool("verify", "cat answer.txt"),
                    {"content": "done"},
                    {"content": '{"verdict":"accept","feedback":"confirmed"}'},
                ][len(calls) - 1]
                data = json.dumps(
                    {
                        "choices": [{"message": msg}],
                        "usage": {
                            "prompt_tokens": 100,
                            "completion_tokens": 10,
                            "prompt_cache_hit_tokens": 50,
                        },
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        class Environment(MemorySandbox):
            async def exec(self, command, timeout_sec):
                result = await self.execute(command, timeout_sec)
                return ExecResult(return_code=result.code, stdout=result.output)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            cfg = path / "config.toml"
            cfg.write_text(
                f"""[agent]
mode="review"
reviewer="second"
[models.main]
base_url="{url}/a/v1"
model="solver"
key_env="TEST_OF_MAIN"
extra={{reasoning_effort="high"}}
prices=[1,0.1,2]
[models.second]
base_url="{url}/b/v1/chat/completions"
model="critic"
key_env="TEST_OF_SECOND"
prices=[1,0.1,2]
""",
                "utf-8",
            )
            with patch.dict(
                os.environ,
                OPENFUSION_CONFIG=str(cfg),
                TEST_OF_MAIN="secret-main",
                TEST_OF_SECOND="secret-second",
            ):
                agent = OpenFusionAgent(logs_dir=path)
                ctx = AgentContext()
                env = Environment()

                async def execute():
                    await agent.setup(env)
                    await agent.run("Write hello.", env, ctx)

                asyncio.run(execute())
            self.assertEqual(env.value, "hello\n")
            self.assertEqual(calls[0][:2], ("/a/v1/chat/completions", "Bearer secret-main"))
            self.assertEqual(calls[0][2]["reasoning_effort"], "high")
            self.assertEqual(calls[-1][:2], ("/b/v1/chat/completions", "Bearer secret-second"))
            self.assertNotIn("tools", calls[-1][2])
            self.assertEqual(ctx.n_input_tokens, 400)
            self.assertAlmostEqual(ctx.cost_usd, 0.0003)
            self.assertEqual(ctx.model_usage["critic"].n_input_tokens, 100)
            raw = (path / "trajectory.json").read_text("utf-8")
            self.assertNotIn("secret-", raw)
            trace = Trajectory.model_validate_json(raw)
            from harbor.utils.trajectory_validator import validate_trajectory

            self.assertTrue(validate_trajectory(path / "trajectory.json"))
            self.assertEqual(trace.final_metrics.total_completion_tokens, 40)
