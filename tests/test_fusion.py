import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from openfusion import demo
from openfusion.cli import init
from openfusion.client import Client, usage
from openfusion.config import FusionError, load
from openfusion.engine import Result, Session, feedback


class ConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config.toml"
        self.path.write_text(
            """[models.main]
base_url = "https://api.host.invalid/custom/v1/"
model = "provider/solver"
key_env = "OPENFUSION_TEST_KEY"
extra = { reasoning_effort = "high" }
prices = [1,0.1,2]
""",
            "utf-8",
        )
        self.path.with_name(".env").write_text("OPENFUSION_TEST_KEY=local-secret\n", "utf-8")

    def test_init_preserves_config_and_env(self):
        before = self.path.read_bytes()
        with patch.dict(os.environ, OPENFUSION_CONFIG=str(self.path)):
            init()
        self.assertEqual(before, self.path.read_bytes())
        self.assertIn("local-secret", self.path.with_name(".env").read_text())

    def test_model(self):
        with patch.dict(os.environ, OPENFUSION_TEST_KEY="higher-priority"):
            m = load(self.path).models["main"]
            self.assertEqual(m.key, "higher-priority")
            self.assertNotIn(m.key, repr(m))
            self.assertEqual(m.endpoint, "https://api.host.invalid/custom/v1/chat/completions")
            self.assertEqual(replace(m, base_url=m.endpoint).endpoint, m.endpoint)
            self.assertAlmostEqual(
                usage(
                    m,
                    {"prompt_tokens": 100, "completion_tokens": 10, "prompt_cache_hit_tokens": 50},
                )["cost_usd"],
                75 / 1e6,
            )

    def test_bad_settings(self):
        raw = self.path.read_text()
        for invalid in (
            raw.replace("https:", "http:"),
            raw.replace("api.host", "name:pass@api.host"),
            raw + "\n[agent]\nexecutor='other'",
            raw + "\n[agent]\nmax_calls=0",
            raw + "\n[agent]\nmode='cascade'",
            raw.replace("reasoning_effort", "model"),
        ):
            self.path.write_text(invalid, "utf-8")
            with self.assertRaises(FusionError):
                load(self.path)

    def test_malformed_review(self):
        with self.assertRaises(FusionError):
            feedback("Looks fine")


class Runs(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.cfg = demo.config()

    async def test_cascade_and_trace(self):
        async with httpx.AsyncClient(transport=demo.transport()) as http:
            run = Session(self.cfg, Client(self.cfg, http), self.path)
            box = demo.MemorySandbox()
            await run.run("Write hello", box)
            self.assertEqual(box.value, "hello\n")
            self.assertEqual(run.writer, "expert")
            self.assertEqual(run.reviews, 2)
            self.assertEqual(run.trace.sum("prompt_tokens"), 800)
            doc = json.loads(run.trace.path.read_text("utf-8"))
            self.assertEqual(doc["extra"]["status"], "finished")
            self.assertEqual(doc["final_metrics"]["total_cached_tokens"], 400)
            self.assertNotIn("offline-token", str(doc))

    async def test_protocol_and_retry(self):
        seen = []

        def respond(req):
            seen.append(req)
            if len(seen) == 1:
                return httpx.Response(429, headers={"Retry-After": "0"})
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            client = Client(self.cfg, http)
            reply = await client.complete("expert", [{"role": "user", "content": "hello"}])
        self.assertEqual(reply.message["content"], "ok")
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0].headers["authorization"], "Bearer offline-token")
        self.assertEqual(str(seen[0].url), "https://expert.invalid/v1/chat/completions")
        self.assertEqual(json.loads(seen[0].content)["model"], "expert")
        self.assertEqual(reply.metrics, {})

    async def test_no_redirect_or_error_echo(self):
        for code in (302, 401):

            def respond(req, status=code):
                return httpx.Response(
                    status, headers={"Location": "https://untrusted.invalid"}, text="offline-token"
                )

            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
                with self.assertRaises(FusionError) as err:
                    await Client(self.cfg, http).complete("main", [])
                self.assertNotIn("offline-token", str(err.exception))
                self.assertIn(str(code), str(err.exception))

    def make_session(self, replies, **kwargs):
        seq = iter(replies)

        def respond(req):
            return httpx.Response(200, json={"choices": [{"message": next(seq)}]})

        cfg = replace(self.cfg, agent=replace(self.cfg.agent, **kwargs))
        http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        self.addAsyncCleanup(http.aclose)
        return Session(cfg, Client(cfg, http), self.path)

    async def test_no_unverified_completion(self):
        run = self.make_session([{"content": "finished offline-token"}], max_calls=1)
        with self.assertRaisesRegex(FusionError, "call limit"):
            await run.run("test", demo.MemorySandbox())
        self.assertNotIn("offline-token", run.trace.path.read_text("utf-8"))

    async def test_failed_command_handoff(self):
        run = self.make_session(
            [
                demo.tool("terminal", "bad"),
                demo.tool("verify", "cat answer.txt"),
                {"content": "done"},
                {"content": '{"verdict":"accept","feedback":"fine"}'},
            ],
            escalate_after=1,
        )
        await run.run("test", demo.MemorySandbox())
        self.assertEqual(run.writer, "expert")
        self.assertEqual(run.reviews, 1)

    async def test_single_verification_and_post_edit_reset(self):
        run = self.make_session(
            [
                demo.tool("verify", "cat answer.txt"),
                demo.tool("terminal", "printf hello > answer.txt"),
                {"content": "early"},
                demo.tool("verify", "cat answer.txt"),
                {"content": "done"},
            ],
            mode="single",
        )
        self.assertEqual(await run.run("test", demo.MemorySandbox()), "done")
        self.assertEqual(run.reviews, 0)

    async def test_no_reviewer_commands(self):
        run = self.make_session(
            [
                demo.tool("verify", "cat answer.txt"),
                {"content": "done"},
                demo.tool("terminal", "printf hello > answer.txt"),
            ]
        )
        box = demo.MemorySandbox()
        with self.assertRaisesRegex(FusionError, "Reviewer"):
            await run.run("test", box)
        self.assertEqual(box.value, "")

    async def test_stop_on_unmetered_budget(self):
        run = self.make_session([demo.tool("terminal", "bad")], max_cost_usd=1)
        box = AsyncMock()
        with self.assertRaisesRegex(FusionError, "Cost limit"):
            await run.run("test", box)
        box.execute.assert_not_awaited()

    async def test_timeout_is_feedback(self):
        run = self.make_session(
            [demo.tool("verify", "one"), demo.tool("verify", "two"), {"content": "ok"}],
            mode="single",
        )
        box = AsyncMock()
        box.execute.side_effect = [TimeoutError(), Result(0, "done")]
        await run.run("test", box)
        self.assertTrue(run.had_failure)
        self.assertIn("exit=124", run.evidence[0])

    async def test_smoke(self):
        replies = iter(
            [
                demo.tool("terminal", "write 42"),
                demo.tool("verify", "check"),
                {"content": "ok"},
                {"content": '{"verdict":"accept","feedback":"confirmed"}'},
            ]
        )

        def respond(req):
            return httpx.Response(200, json={"choices": [{"message": next(replies)}]})

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        with (
            patch("openfusion.demo.httpx.AsyncClient", return_value=client),
            patch("openfusion.demo.Path", return_value=self.path),
        ):
            await demo.smoke(self.cfg)
        self.assertEqual(len(list(self.path.glob("smoke-*/trajectory.json"))), 1)

    async def test_overspend_stops_before_command(self):
        def respond(req):
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": demo.tool("terminal", "bad")}],
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 1000, "cost": 1.5},
                },
            )

        cfg = replace(self.cfg, agent=replace(self.cfg.agent, max_cost_usd=1))
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            box = AsyncMock()
            run = Session(cfg, Client(cfg, http), self.path)
            with self.assertRaisesRegex(FusionError, "Cost limit"):
                await run.run("test", box)
            box.execute.assert_not_awaited()

    async def test_auto_short(self):
        run = self.make_session(
            [demo.tool("verify", "cat answer.txt"), {"content": "ok"}], mode="auto"
        )
        await run.run("test", demo.MemorySandbox())
        self.assertEqual(run.reviews, 0)
