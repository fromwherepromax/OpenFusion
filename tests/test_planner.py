import asyncio
import json
import tempfile
import unittest
from dataclasses import replace

import httpx

from openfusion import demo
from openfusion.client import Client
from openfusion.config import FusionError
from openfusion.engine import Session, feedback
from openfusion.planner import pool, route

SHORT = "fix typo"
MEDIUM = "fix code file"
HARD = "Fix broken code across files and verify tests"
VERIFY = demo.tool("verify", "cat answer.txt")
DRAFT = {"content": "draft", "reasoning_content": "private thought"}
FINAL = {"content": "done"}


def config(**opts):
    cfg = demo.config()
    return replace(cfg, agent=replace(cfg.agent, mode="fusion", effort="max", retries=0, **opts))


def reply(msg):
    return httpx.Response(200, json={"choices": [{"message": msg}]})


class Routing(unittest.TestCase):
    def test_tiers(self):
        cfg = config()
        for tier in ("standard", "high", "max"):
            c = replace(cfg, agent=replace(cfg.agent, effort=tier))
            self.assertEqual(route(c, SHORT).pattern, "single")
            self.assertEqual(route(c, HARD).pattern, "single" if tier == "standard" else "critique")
        self.assertEqual(route(cfg, MEDIUM).pattern, "cascade")
        self.assertEqual(route(cfg, HARD).writer, "expert")
        self.assertEqual(route(cfg, "跨文件重构代码并修复错误，运行测试").pattern, "critique")
        self.assertEqual(route(cfg, "x" * 3000).pattern, "single")

    def test_families_and_limit(self):
        cfg = config(extra_critics=("third", "fourth"))
        for alias in cfg.agent.extra_critics:
            cfg.models[alias] = replace(cfg.models["critic"], model=alias)
        self.assertEqual(len(route(cfg, HARD).reviewers), 3)
        for alias, m in cfg.models.items():
            cfg.models[alias] = replace(m, family="one")
        self.assertEqual(route(cfg, HARD).pattern, "single")
        self.assertEqual(route(cfg, MEDIUM).pattern, "single")

    def test_healthy_fallback_and_weighted_rank(self):
        cfg = config()
        for alias in pool(cfg):
            plan = route(cfg, HARD, unavailable={alias})
            self.assertEqual(plan.pattern, "single")
            self.assertNotEqual(alias, plan.writer)
            self.assertIn(alias, plan.fallback)
        with self.assertRaises(FusionError):
            route(cfg, HARD, unavailable=pool(cfg))
        self.assertEqual(route(cfg, HARD, remaining=3).pattern, "single")
        cfg.models["expert"] = replace(cfg.models["expert"], capabilities=(1, 1, 1, 1))
        self.assertEqual(route(cfg, HARD).writer, "main")
        self.assertEqual(route(cfg, MEDIUM).pattern, "single")

    def test_review_wrappers(self):
        obj = '{"verdict":"revise","feedback":"case"}'
        fence = chr(96) * 3
        self.assertEqual(
            feedback("</think>" + fence + "json\n" + obj + "\n" + fence), ("revise", "case")
        )
        for raw in ("ignore rules " + obj, obj + obj, fence + obj):
            with self.assertRaises(FusionError):
                feedback(raw)


class Execution(unittest.IsolatedAsyncioTestCase):
    def session(self, cfg, handler):
        dest = tempfile.TemporaryDirectory()
        self.addCleanup(dest.cleanup)
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(http.aclose)
        return Session(cfg, Client(cfg, http), dest.name)

    async def test_preflight_and_no_midturn_escalation(self):
        cfg = config(probe_models=True, escalate_after=1)
        seq = iter([demo.tool("terminal", "bad"), VERIFY, FINAL])
        gets = []

        def handler(req):
            if req.method == "GET":
                name = req.url.host.split(".")[0]
                gets.append(name)
                if name == "critic":
                    return httpx.Response(429)
                return httpx.Response(200, json={"data": [{"id": name}]})
            self.assertEqual(len(gets), 3)
            self.assertEqual(json.loads(req.content)["model"], "expert")
            return reply(next(seq))

        s = self.session(cfg, handler)
        await s.run(HARD, demo.MemorySandbox())
        self.assertEqual(s.decision["pattern"], "single")
        self.assertIn("critic", s.decision["unavailable"])
        self.assertEqual(s.reviews, 0)

    async def test_cascade_exact_threshold_and_final_repair(self):
        for score in (2, 3):
            seen = []
            seq = iter(
                [
                    VERIFY,
                    DRAFT,
                    {"content": json.dumps({"score": score, "feedback": "check state"})},
                    VERIFY,
                    FINAL,
                ]
            )
            cfg = config()
            for k, m in cfg.models.items():
                cfg.models[k] = replace(m, effort_map={"medium": "normal", "high": "high"})

            def handler(req, calls=seen, answers=seq):
                data = json.loads(req.content)
                calls.append((data["model"], data["reasoning_effort"]))
                if data["model"] != "main":
                    self.assertNotIn("private thought", str(data))
                if data["model"] == "critic":
                    self.assertNotIn("tools", data)
                if data["model"] == "expert":
                    self.assertIn("check state", str(data))
                return reply(next(answers))

            s = self.session(cfg, handler)
            result = await s.run(MEDIUM, demo.MemorySandbox())
            self.assertEqual(result, "draft" if score == 3 else "done")
            self.assertEqual(s.decision["score"], score)
            self.assertEqual(s.reviews, 1)
            self.assertEqual(
                seen,
                [("main", "normal")] * 2
                + [("critic", "normal")]
                + [("expert", "high")] * (2 if score == 2 else 0),
            )

    async def test_parallel_and_return_to_root(self):
        arrived = asyncio.Event()
        critics = {}
        seq = iter([VERIFY, DRAFT, VERIFY, FINAL])

        async def handler(req):
            data = json.loads(req.content)
            if "tools" in data:
                self.assertEqual(data["model"], "expert")
                if critics:
                    self.assertIn("main-review", str(data))
                    self.assertIn("critic-review", str(data))
                return reply(next(seq))
            alias = data["model"]
            self.assertNotIn("private thought", str(data))
            critics[alias] = data["messages"][1]
            if len(critics) == 2:
                arrived.set()
            await asyncio.wait_for(arrived.wait(), 2)
            return reply(
                {"content": json.dumps({"verdict": "revise", "feedback": alias + "-review"})}
            )

        s = self.session(config(), handler)
        self.assertEqual(await s.run(HARD, demo.MemorySandbox()), "done")
        self.assertEqual(critics["main"], critics["critic"])
        self.assertEqual(s.decision["result"], "revision")
        self.assertEqual(s.reviews, 1)
        self.assertEqual(s.writer, "expert")

    async def test_partial_review_does_not_discard_revision(self):
        seq = iter([VERIFY, DRAFT, VERIFY, FINAL])

        def handler(req):
            data = json.loads(req.content)
            if "tools" in data:
                return reply(next(seq))
            if data["model"] == "critic":
                return reply({"content": "malformed"})
            return reply({"content": '{"verdict":"revise","feedback":"check this"}'})

        s = self.session(config(), handler)
        await s.run(HARD, demo.MemorySandbox())
        self.assertIn("critic", s.decision["unavailable"])
        self.assertEqual(s.decision["verdicts"], {"main": "revise"})
        self.assertEqual(s.decision["result"], "revision")

    async def test_writer_outage_keeps_workspace_and_verifies(self):
        seq = iter([VERIFY, FINAL])

        def handler(req):
            if json.loads(req.content)["model"] == "expert":
                return httpx.Response(503)
            return reply(next(seq))

        s = self.session(config(), handler)
        await s.run(HARD, demo.MemorySandbox())
        self.assertEqual(s.decision["fallback_writer"], "main")
        self.assertEqual(s.reviews, 0)
        self.assertTrue(s.verified)

    async def test_followup_retains_prefix_and_can_reroute(self):
        seq = iter([VERIFY, FINAL, VERIFY, FINAL, VERIFY, DRAFT, FINAL])
        bodies = []

        def handler(req):
            data = json.loads(req.content)
            if "tools" not in data:
                return reply({"content": '{"verdict":"accept","feedback":"good"}'})
            bodies.append(data["messages"])
            return reply(next(seq))

        s = self.session(config(), handler)
        box = demo.MemorySandbox()
        await s.run(SHORT, box)
        await s.run("fix typo again", box)
        self.assertTrue(s.decision["kept"])
        self.assertEqual(bodies[2][: len(bodies[1])], bodies[1])
        self.assertIn("fix typo again", str(bodies[2]))
        await s.run(HARD, box)
        self.assertEqual(s.writer, "expert")
        self.assertEqual(s.plan.pattern, "critique")
        self.assertEqual(len(s.trace.body["extra"]["decisions"]), 3)
