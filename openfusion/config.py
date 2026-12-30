"""Read explicit settings without exporting the keys to child processes."""

import math
import os
import re
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from urllib.parse import urlsplit


class FusionError(Exception):
    """A safe error message for the CLI and trial logs."""


@dataclass(frozen=True)
class Model:
    base_url: str
    model: str
    key_env: str
    key: str = field(repr=False)
    extra: dict = field(default_factory=dict)
    prices: tuple | None = None
    family: str = ""
    effort_map: dict = field(default_factory=dict)
    capabilities: tuple[int, ...] = ()
    cost_weight: int = 0

    @property
    def endpoint(self):
        url = self.base_url.rstrip("/")
        return url if url.endswith("/chat/completions") else url + "/chat/completions"


@dataclass(frozen=True)
class Settings:
    executor: str = "main"
    reviewer: str = "main"
    expert: str = ""
    mode: str = "fusion"
    effort: str = "high"
    probe_models: bool = False
    extra_critics: tuple[str, ...] = ()
    review_after: int = 3
    critique_after: int = 8
    escalate_after: int = 3
    max_reviews: int = 2
    max_calls: int = 80
    max_seconds: int = 1800
    command_timeout: int = 120
    request_timeout: int = 150
    retries: int = 2
    history_chars: int = 100000
    max_output_chars: int = 12000
    max_cost_usd: float | None = None


@dataclass(frozen=True)
class Config:
    models: dict[str, Model]
    agent: Settings


def config_path():
    return Path(os.getenv("OPENFUSION_CONFIG", "config.toml")).expanduser().resolve()


def read_env(path):
    env = {}
    if path.exists():
        for number, line in enumerate(path.read_text("utf-8-sig").splitlines(), 1):
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            name, sep, val = line.partition("=")
            if not sep or not re.fullmatch(r"[A-Za-z_]\w*", name.strip()):
                raise FusionError(f"Invalid .env entry at line {number}")
            val = val.strip()
            if len(val) >= 2 and val[0] in "\"'" and val[0] == val[-1]:
                val = val[1:-1]
            env[name.strip()] = val
    return env


def make_model(label, data, env):
    if not isinstance(data, dict) or data.keys() - {
        "base_url",
        "model",
        "key_env",
        "extra",
        "prices",
        "family",
        "effort_map",
        "capabilities",
        "cost_weight",
    }:
        raise FusionError(f"Unknown option in models.{label}. Put API keys in .env only.")
    if not all(
        isinstance(data.get(k), str) and data[k].strip() for k in ("base_url", "model", "key_env")
    ):
        raise FusionError(f"{label}: set base_url, model and key_env")
    url, name, var = (data[k].strip() for k in ("base_url", "model", "key_env"))
    try:
        parts = urlsplit(url)
        local = parts.hostname in {"localhost", "127.0.0.1", "::1"}
        valid = parts.hostname and (parts.scheme == "https" or (local and parts.scheme == "http"))
        if (
            not valid
            or parts.username is not None
            or parts.query
            or parts.fragment
            or parts.port == 0
            or "\\" in url
            or any(c.isspace() for c in url)
        ):
            raise ValueError
    except ValueError:
        raise FusionError(
            f"{label}: HTTPS required except localhost. No URL credentials or query."
        ) from None
    if parts.hostname.endswith(".example.com") or name.startswith("your-"):
        raise FusionError(f"{label}: replace example base_url and model in config.toml")
    key = os.getenv(var) or env.get(var, "")
    if not key or not key.isascii() or any(not 33 <= ord(c) <= 126 for c in key):
        raise FusionError(f"{label}: missing or invalid key in {var}")
    extra = data.get("extra", {})
    protected = {
        "model",
        "messages",
        "tools",
        "tool_choice",
        "stream",
        "models",
        "api_key",
        "headers",
        "base_url",
    }
    if not isinstance(extra, dict) or protected.intersection(extra):
        raise FusionError(f"{label}: invalid extra options or reserved request fields")
    prices = data.get("prices")
    if prices is not None and (
        not isinstance(prices, list)
        or len(prices) != 3
        or any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in prices)
    ):
        raise FusionError(f"{label}: prices must be three nonnegative numbers")
    family = data.get("family", "")
    if not isinstance(family, str):
        raise FusionError(f"{label}: family must be a string")
    mapping = data.get("effort_map", {})
    if (
        not isinstance(mapping, dict)
        or mapping.keys() - {"low", "medium", "high"}
        or not all(isinstance(v, str) and v.strip() for v in mapping.values())
    ):
        raise FusionError(f"{label}: invalid effort_map")
    caps = data.get("capabilities", [])
    if (
        not isinstance(caps, list)
        or len(caps) not in (0, 4)
        or any(type(v) is not int or not 1 <= v <= 5 for v in caps)
    ):
        raise FusionError(f"{label}: capabilities must contain four integers in 1..5")
    weight = data.get("cost_weight", 0)
    if type(weight) is not int or not 0 <= weight <= 10:
        raise FusionError(f"{label}: invalid relative cost weight")
    return Model(
        url,
        name,
        var,
        key,
        extra,
        tuple(prices) if prices else None,
        family.strip(),
        mapping,
        tuple(caps),
        weight,
    )


def load(path=None):
    path = Path(path) if path else config_path()
    try:
        raw = tomllib.loads(path.read_text("utf-8-sig"))
        env = read_env(path.with_name(".env"))
    except FileNotFoundError:
        raise FusionError("Missing configuration. Run 'python -m openfusion init' first.") from None
    except (ValueError, OSError):
        raise FusionError("Check config.toml and .env syntax, encoding and permissions.") from None
    if raw.keys() - {"agent", "models"} or not isinstance(raw.get("models"), dict):
        raise FusionError("Expected [models.main] and [agent] in config.toml")
    models = {k: make_model(k, v, env) for k, v in raw["models"].items()}
    try:
        if not isinstance(raw.get("agent", {}), dict):
            raise FusionError("Invalid [agent] section")
        options = dict(raw.get("agent", {}))
        more = options.pop("extra_critics", [])
        if not isinstance(more, list) or any(
            not isinstance(k, str) or k not in models for k in more
        ):
            raise FusionError("Invalid agent.extra_critics")
        a = Settings(**options, extra_critics=tuple(more))
    except TypeError:
        raise FusionError("Invalid [agent] option") from None
    for f in fields(a):
        v = getattr(a, f.name)
        if f.type is int and (
            type(v) is not int or v < (0 if f.name in {"retries", "max_reviews"} else 1)
        ):
            raise FusionError(f"Invalid agent.{f.name}")
        if f.type is str and type(v) is not str:
            raise FusionError(f"Expected string for agent.{f.name}")
    if (
        a.mode not in {"single", "auto", "review", "cascade", "fusion", "fusion_v2"}
        or a.history_chars < 4096
        or a.max_output_chars < 256
    ):
        raise FusionError("Check mode, history_chars (>=4096) and max_output_chars (>=256)")
    if a.mode == "cascade" and not a.expert:
        raise FusionError("cascade requires an expert")
    if a.effort not in {"standard", "high", "max"} or type(a.probe_models) is not bool:
        raise FusionError("Use standard, high or max and a boolean probe_models")
    if a.mode == "fusion":
        from .planner import policy

        policy()
    if a.mode == "fusion_v2" and a.critique_after < a.review_after:
        raise FusionError("critique_after must be at least review_after")
    if a.mode not in {"single", "fusion"} and (not a.reviewer or a.max_reviews == 0):
        raise FusionError("Enable a reviewer and max_reviews or choose single mode")
    if not a.executor or any(
        role not in models for role in (a.executor, a.reviewer, a.expert) if role
    ):
        raise FusionError("Role references undefined model alias")
    if a.max_cost_usd is not None and (
        type(a.max_cost_usd) not in (float, int)
        or not math.isfinite(a.max_cost_usd)
        or a.max_cost_usd <= 0
        or any(not m.prices for m in models.values())
    ):
        raise FusionError("max_cost_usd requires a positive amount and prices for every model")
    return Config(models, a)
