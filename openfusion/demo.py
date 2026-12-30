"""Offline end-to-end simulation, without network access or subprocesses."""

import json
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import httpx

from .client import Client
from .config import Config, FusionError, Model, Settings
from .engine import Result, Session


class MemorySandbox:
    def __init__(self):
        self.value = ""

    async def execute(self, command, timeout):
        if command in ("printf hello > answer.txt", "printf 'hello\\n' > answer.txt"):
            self.value = "hello\n" if "\\n" in command else "hello"
            return Result(0, "")
        if command == "cat answer.txt":
            return Result(0, self.value)
        if command == 'test "$(wc -l < answer.txt)" -eq 1 && grep -qx hello answer.txt':
            return Result(int(self.value != "hello\n"), "")
        return Result(127, "Unsupported demo command")


def tool(name, command):
    return {
        "content": "",
        "tool_calls": [
            {
                "type": "function",
                "id": uuid4().hex,
                "function": {"name": name, "arguments": json.dumps({"command": command})},
            }
        ],
    }


def transport(*, scored=False):
    replies = iter(
        [
            tool("terminal", "printf hello > answer.txt"),
            tool("verify", "cat answer.txt"),
            {"content": "Wrote the greeting."},
            {
                "content": (
                    '{"score":2,"feedback":"The trailing newline is missing."}'
                    if scored
                    else '{"verdict":"revise","feedback":"The trailing newline is missing."}'
                )
            },
            tool("terminal", "printf 'hello\\n' > answer.txt"),
            tool("verify", 'test "$(wc -l < answer.txt)" -eq 1 && grep -qx hello answer.txt'),
            {"content": "Verified the greeting and its trailing newline."},
            {"content": '{"verdict":"accept","feedback":"Content and line count verified."}'},
        ]
    )

    def respond(req):
        body = json.loads(req.content)
        msg = next(replies)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": msg}],
                "model": body["model"],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                    "prompt_tokens_details": {"cached_tokens": 50},
                },
            },
        )

    return httpx.MockTransport(respond)


def config():
    return Config(
        {
            k: Model(f"https://{k}.invalid/v1", k, "DEMO", "offline-token")
            for k in ("main", "critic", "expert")
        },
        Settings(mode="cascade", reviewer="critic", expert="expert"),
    )


async def run():
    dest = Path("runs") / ("demo-" + uuid4().hex[:10])
    cfg = config()
    cfg = replace(cfg, agent=replace(cfg.agent, mode="fusion", effort="max"))
    box = MemorySandbox()
    async with httpx.AsyncClient(transport=transport(scored=True), trust_env=False) as http:
        session = Session(cfg, Client(cfg, http), dest)
        answer = await session.run(
            "Write hello followed by a newline to file answer.txt and verify.", box
        )
    if box.value != "hello\n":
        raise RuntimeError("Demo verification failed")
    print("Offline demo | no external requests | simulated sandbox")
    print(
        f"Fusion {cfg.agent.effort} | {session.plan.pattern} | judge score {session.decision['score']}/5"
    )
    for step in session.trace.steps:
        if step["source"] == "agent":
            label = step["extra"]["role"]
            actions = [c["function_name"] for c in step.get("tool_calls", [])]
            print(f"  {label:10}  {', '.join(actions) or step['message']}")
    print(answer)
    print(f"Trace: {session.trace.path}")


class SmokeSandbox:
    """Small deterministic command language, never evaluated by a host shell."""

    def __init__(self):
        self.answer = None

    async def execute(self, command, timeout):
        words = command.split()
        if len(words) == 2 and words[0] == "write" and words[1].isdigit():
            self.answer = words[1]
            return Result(0, "stored")
        if words == ["check"]:
            return Result(int(self.answer != "42"), f"current={self.answer}")
        return Result(2, "Only write INTEGER and check are available")


async def smoke(cfg):
    cfg = replace(
        cfg,
        agent=replace(
            cfg.agent,
            max_calls=min(cfg.agent.max_calls, 10),
            max_seconds=min(cfg.agent.max_seconds, 300),
            review_after=1,
        ),
    )
    dest = Path("runs") / ("smoke-" + uuid4().hex[:10])
    print(f"Live smoke test | up to {cfg.agent.max_calls} model turns | {dest}", flush=True)
    box = SmokeSandbox()
    async with httpx.AsyncClient(trust_env=False) as http:
        session = Session(cfg, Client(cfg, http), dest)
        await session.run(
            "Analyze the constraints and calculate 6 times 7. This is a virtual sandbox with exactly two commands. "
            "Use terminal with command 'write INTEGER' replacing INTEGER by the answer. "
            "Then use verify with the literal command 'check' to test correctness. "
            "Do not use other commands. Finish with a short summary.",
            box,
        )
    if box.answer != "42":
        raise FusionError("Virtual task failed")
    print(
        f"Smoke OK | {session.trace.count} calls | {session.reviews} reviews | {session.trace.path}"
    )
