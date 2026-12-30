"""ATIF v1.8 trace writer. API headers and local configuration never enter the trace."""

import json
from pathlib import Path
from uuid import uuid4

from . import __version__


class Trace:
    def __init__(self, config, directory, tools):
        self.config = config
        self.path = Path(directory) / "trajectory.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.steps = []
        self.totals = {}
        self.count = 0
        self.cost = 0.0
        self.body = {
            "schema_version": "ATIF-v1.8",
            "session_id": uuid4().hex,
            "agent": {
                "name": "openfusion",
                "version": __version__,
                "model_name": config.models[config.agent.executor].model,
                "tool_definitions": tools,
            },
            "steps": self.steps,
            "extra": {"mode": config.agent.mode, "status": "running"},
        }

    def step(self, source, message, **details):
        entry = dict(step_id=len(self.steps) + 1, source=source, message=message, **details)
        self.steps.append(entry)
        return entry

    def record(self, alias, role, reply):
        m = self.config.models[alias]
        self.count += 1
        usage = reply.metrics
        self.cost += usage.get("cost_usd", 0.0)
        totals = self.totals.setdefault(
            m.model,
            {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "cost_usd": 0.0},
        )
        for k in totals:
            totals[k] = totals[k] + usage[k] if k in usage and totals[k] is not None else None
        return self.step(
            "agent",
            reply.message["content"],
            model_name=m.model,
            metrics=usage,
            extra={"role": role, "alias": alias, "reported_model": reply.reported_model},
        )

    def sum(self, key):
        values = [m[key] for m in self.totals.values()]
        return sum(values) if values and None not in values else None

    def save(self, status="running"):
        self.body["extra"]["status"] = status
        self.body["final_metrics"] = {"total_steps": len(self.steps)}
        for k in ("prompt_tokens", "completion_tokens", "cached_tokens", "cost_usd"):
            v = self.sum(k)
            if v is not None:
                self.body["final_metrics"]["total_" + k] = v
        # Redact even if a proxy echoes a bearer token in a completion.
        data = json.dumps(self.body, ensure_ascii=False, indent=2)
        for key in sorted({m.key for m in self.config.models.values()}, key=len, reverse=True):
            if len(key) >= 6:
                data = data.replace(json.dumps(key, ensure_ascii=False)[1:-1], "[REDACTED]")
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(data, "utf-8")
        tmp.replace(self.path)
