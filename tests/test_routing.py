import asyncio
import json
import tempfile
import unittest
from dataclasses import replace

import httpx

from openfusion import demo
from openfusion.client import Client, ProviderUnavailable
from openfusion.config import FusionError
from openfusion.engine import Session
from openfusion.routing import grade, select_plan


def config(**opts):
    cfg = demo.config()
    return replace(cfg, agent=replace(cfg.agent, mode="fusion_v2", **opts))


class Plans(unittest.TestCase):
    def test_short_medium_long(self):
        cfg = config()
        self.assertEqual(select_plan(cfg, "main", 2, False, "test").pattern, "single")
        self.assertEqual(select_plan(cfg, "main", 2, True, "test").pattern, "judge")
        self.assertEqual(select_plan(cfg, "main", 4, False, "test").pattern, "judge")
        self.assertEqual(select_plan(cfg, "main", 8, False, "test").reviewers, ("critic", "expert"))
        self.assertEqual(
            select_plan(cfg, "expert", 1, False, "x" * 2400).reviewers, ("critic", "main")
        )

    def test_family_dedup(self):
        cfg = config()
        for alias in ("main", "expert"):
            cfg.models[alias] = replace(cfg.models[alias], family="same")
        plan = select_plan(cfg, "main", 20, False, "")
        self.assertEqual(plan.pattern, "judge")
        self.assertEqual(plan.reviewers, ("critic",))

    def test_score_validation(self):
        for score in (0, 6, 3.2, True, "4"):
            with self.assertRaises(FusionError):
                grade(json.dumps({"score": score, "feedback": "ok"}))


class FusionRounds(unittest.IsolatedAsyncioTestCase):
    def session(self, cfg, responder):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        http = httpx.AsyncClient(transport=httpx.MockTransport(responder))
        self.addAsyncCleanup(http.aclose)
        return Session(cfg, Client(cfg, http), tmp.name)

    async def test_score_routes(self):
        for score in (2, 3):
            calls = []

            def respond(req, current=score, history=calls):
                body = json.loads(req.content)
                history.append(body["model"])
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "message": {
                                    "content": json.dumps(
                                        {"score": current, "feedback": "Please check line endings"}
                                    )
                                }
                            }
                        ]
                    },
                )

            s = self.session(config(review_after=1), respond)
            s.task = "test"
            s.commands = 1
            self.assertEqual(await s.approve("draft"), score >= 3)
            self.assertEqual(s.writer, "expert" if score < 3 else "main")
            self.assertEqual(calls, ["critic"])

    async def test_independent_parallel_critics_keep_writer(self):
        entered = asyncio.Event()
        by_model = {}

        async def respond(req):
            body = json.loads(req.content)
            self.assertNotIn("tools", body)
            alias = body["model"]
            by_model[alias] = body["messages"]
            if len(by_model) == 2:
                entered.set()
            await asyncio.wait_for(entered.wait(), timeout=3)
            msg = json.dumps({"verdict": "revise", "feedback": alias + "-issue"})
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": msg}}],
                    "usage": {"prompt_tokens": 130, "completion_tokens": 15},
                },
            )

        s = self.session(config(), respond)
        s.task = "original"
        s.commands = 9
        s.verified = True
        self.assertFalse(await s.approve("draft"))
        self.assertEqual(s.writer, "main")
        self.assertFalse(s.verified)
        self.assertEqual(by_model["critic"][1], by_model["expert"][1])
        self.assertNotEqual(by_model["critic"][0], by_model["expert"][0])
        self.assertEqual(s.trace.count, 2)
        self.assertEqual(s.trace.sum("prompt_tokens"), 260)
        for alias in ("critic", "expert"):
            self.assertIn(alias + "-issue", s.history()[-1]["content"])

    async def test_no_partial_round_on_insufficient_calls(self):
        def no_request(req):
            raise AssertionError("unexpected request")

        s = self.session(config(max_calls=1), no_request)
        s.task = "test"
        s.commands = 8
        with self.assertRaisesRegex(FusionError, "limit"):
            await s.approve("draft")

    async def test_judge_outage_uses_another_family(self):
        def respond(req):
            alias = json.loads(req.content)["model"]
            if alias == "critic":
                raise httpx.ReadTimeout("simulated")
            self.assertEqual(alias, "expert")
            msg = json.dumps({"score": 4, "feedback": "ok"})
            return httpx.Response(200, json={"choices": [{"message": {"content": msg}}]})

        s = self.session(config(retries=0), respond)
        s.commands = 4
        s.task = "test"
        self.assertTrue(await s.approve("draft"))
        d = s.trace.body["extra"]["decisions"][0]
        self.assertEqual(d["reviewers"], ["critic", "expert"])
        self.assertIn("critic", d["unavailable"])
        self.assertEqual(d["score"], 4)

    async def test_unavailable_critic_does_not_hide_other_verdict(self):
        for verdict in ("accept", "revise"):

            def respond(req, result=verdict):
                if json.loads(req.content)["model"] == "critic":
                    return httpx.Response(503)
                msg = json.dumps({"verdict": result, "feedback": "check"})
                return httpx.Response(200, json={"choices": [{"message": {"content": msg}}]})

            s = self.session(config(retries=0), respond)
            s.commands = 8
            s.task = "test"
            self.assertEqual(await s.approve("draft"), verdict == "accept")
            d = s.trace.body["extra"]["decisions"][0]
            self.assertEqual(d["result"], verdict)
            self.assertIn("critic", d["unavailable"])

    async def test_all_reviewers_down_stop(self):
        for count in (4, 8):
            s = self.session(config(retries=0), lambda req: httpx.Response(429))
            s.commands = count
            s.task = "test"
            with self.assertRaises(ProviderUnavailable):
                await s.approve("draft")
            d = s.trace.body["extra"]["decisions"][0]
            self.assertEqual(d["result"], "unavailable")
            self.assertEqual(set(d["unavailable"]), {"critic", "expert"})

    async def test_permanent_error_or_invalid_response_does_not_bypass_review(self):
        for code in (401, 200):

            def respond(req, status=code):
                valid = json.dumps({"verdict": "accept", "feedback": "good"})
                if json.loads(req.content)["model"] == "critic":
                    return httpx.Response(status, json={"choices": [{"message": {"content": "?"}}]})
                return httpx.Response(200, json={"choices": [{"message": {"content": valid}}]})

            s = self.session(config(retries=0), respond)
            s.commands = 8
            s.task = "test"
            with self.assertRaises(FusionError):
                await s.approve("draft")
