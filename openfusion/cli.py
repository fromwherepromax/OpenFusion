"""Local configuration and provider diagnostics."""

import argparse
import asyncio
import json
import sys
from dataclasses import replace
from importlib.resources import files

import httpx

from . import __version__, demo
from .client import Client
from .config import FusionError, config_path, load
from .engine import CRITIC, TOOLS, feedback
from .planner import TIERS, pool, route
from .routing import JUDGE, grade, select_plan


def init():
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    for target, source in ((path, "config.toml"), (path.with_name(".env"), "keys.example")):
        try:
            with target.open("x", encoding="utf-8") as f:
                f.write(files("openfusion").joinpath("templates", source).read_text("utf-8"))
            print("Created", target)
        except FileExistsError:
            print("Kept existing", target)


async def check(live):
    cfg = load()
    a = cfg.agent
    print(
        f"Config OK | mode={a.mode} | effort={a.effort} | executor={a.executor} | reviewer={a.reviewer or '-'} | expert={a.expert or '-'}"
    )
    for alias, m in cfg.models.items():
        print(f"  {alias}: {m.model}  key=set")
    if not live:
        print("Offline check only. Use check --live for a billable provider probe.")
        return
    async with httpx.AsyncClient(trust_env=False) as http:
        client = Client(cfg, http)
        jobs = [(a.executor, "tools")]
        if a.mode != "single":
            if a.mode == "fusion":
                blocked = await client.health(pool(cfg))
                if blocked:
                    raise FusionError(f"Availability check failed for {', '.join(blocked)}")
                if a.expert and a.expert != a.executor:
                    jobs.append((a.expert, "tools"))
                if a.effort != "standard":
                    if a.reviewer:
                        jobs.append((a.reviewer, "judge"))
                    jobs.extend((k, "review") for k in pool(cfg))
            elif a.mode == "fusion_v2":
                medium = select_plan(cfg, a.executor, 0, True, "")
                jobs.append((medium.reviewers[0], "judge"))
                complex_plan = select_plan(cfg, a.executor, a.critique_after, True, "")
                if complex_plan.pattern == "critique":
                    jobs.extend((alias, "review") for alias in complex_plan.reviewers)
            else:
                jobs.append((a.reviewer, "review"))
            if a.expert and a.expert != a.executor:
                jobs.append((a.expert, "tools"))
        for alias, role in dict.fromkeys(jobs):
            if role in ("review", "judge"):
                reply = await client.complete(
                    alias,
                    [
                        {"role": "system", "content": JUDGE if role == "judge" else CRITIC},
                        {
                            "role": "user",
                            "content": "Task: print OK. Evidence: stdout OK, exit 0. Summary: done.",
                        },
                    ],
                )
                parser = grade if role == "judge" else feedback
                parser(reply.message["content"])
            else:
                reply = await client.complete(
                    alias,
                    [
                        {
                            "role": "user",
                            "content": "This is a protocol check. Call verify with command 'echo OK' once, without other text.",
                        }
                    ],
                    TOOLS,
                )
                try:
                    fn = reply.message["tool_calls"][0]["function"]
                    if fn["name"] != "verify" or not isinstance(
                        json.loads(fn["arguments"])["command"], str
                    ):
                        raise ValueError
                except (KeyError, TypeError, ValueError, IndexError):
                    raise FusionError(f"{alias}: no valid verify tool call") from None
            if a.max_cost_usd is not None and "cost_usd" not in reply.metrics:
                raise FusionError(f"{alias}: missing token usage, cannot enforce budget")
            print(f"  {alias} {role} OK | usage={'yes' if reply.metrics else 'missing'}")


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="openfusion", description="OpenFusion terminal agent for Harbor"
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(required=True, dest="cmd")
    sub.add_parser("init", help="create config.toml and .env without overwriting files")
    preview = sub.add_parser("plan", help="preview a Fusion turn offline")
    preview.add_argument("task")
    preview.add_argument("--effort", choices=TIERS)
    preview.add_argument("--previous", action="append", default=[], help="earlier user prompt")
    probe = sub.add_parser(
        "check", help="validate local configuration and optionally probe model endpoints"
    )
    probe.add_argument(
        "--live", action="store_true", help="send billable test requests, never execute tools"
    )
    sub.add_parser("demo", help="run offline simulation, no keys or shell needed")
    sub.add_parser(
        "smoke", help="run a billable model loop on a tiny in-memory task without Docker"
    )
    args = parser.parse_args(argv)
    try:
        if args.cmd == "init":
            init()
        elif args.cmd == "plan":
            cfg = load()
            if args.effort:
                cfg = replace(cfg, agent=replace(cfg.agent, effort=args.effort))
            previous = None
            for index, prompt in enumerate(args.previous):
                previous = route(cfg, prompt, previous=previous, recent=args.previous[:index])
            plan = route(cfg, args.task, previous=previous, recent=args.previous)
            print(json.dumps(plan.record(), ensure_ascii=False, indent=2))
        elif args.cmd == "check":
            asyncio.run(check(args.live))
        elif args.cmd == "smoke":
            asyncio.run(demo.smoke(load()))
        else:
            asyncio.run(demo.run())
    except (FusionError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0
