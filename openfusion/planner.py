"""One plan per user turn. Scores and profiles are local approximations, not provider telemetry."""

import re
import tomllib
from dataclasses import asdict, dataclass
from functools import lru_cache
from importlib.resources import files

from .config import FusionError

DIMENSIONS = ("reasoning", "coding", "debugging", "tools")
TIERS = ("standard", "high", "max")
PATTERNS = ("single", "cascade", "critique")
SIGNALS = (
    r"analy[sz]|deduc|infer|reason|derive|optimi[sz]|algorithm|constraint|calculat|reconstruct|determine|proof|compare|推理|推断|分析|优化|计算|算法|约束|推导",
    r"implement|refactor|write|build|function|code|script|module|class\b|migrat|generat|create|编写|实现|重构|代码|生成|迁移|开发",
    r"debug|fix|regression|repair|broken|reproduce|incorrect|bug\b|fail|diagnos|crash|patch|修复|修正|排查|故障|调试|复现|报错|错误",
    r"terminal|command|shell|file|docker|repository|pytest|validate|verify|tests?\b|run\b|/\w+/|文件|终端|命令|验证|测试|运行|仓库",
)


@lru_cache(maxsize=1)
def policy():
    try:
        table = tomllib.loads(
            files("openfusion").joinpath("templates", "policy-v1.toml").read_text("utf-8")
        )
        if table["version"] != 1 or tuple(table["dimensions"]) != DIMENSIONS:
            raise ValueError
        for tier in TIERS:
            weight = table[tier]["cost_weight"]
            if type(weight) is not int or weight < 0:
                raise ValueError
            previous = 20
            for threshold, pattern, *levels in table[tier]["rules"]:
                if (
                    type(threshold) is not int
                    or not 0 <= threshold < previous
                    or pattern not in PATTERNS
                ):
                    raise ValueError
                if tier == "standard" and pattern != "single":
                    raise ValueError
                if len(levels) != 3 or set(levels) - {"low", "medium", "high"}:
                    raise ValueError
                previous = threshold
            if previous != 0:
                raise ValueError
        return table
    except (KeyError, ValueError, TypeError, OSError) as exc:
        raise FusionError("Invalid Fusion routing policy v1") from exc


@dataclass(frozen=True)
class TurnPlan:
    pattern: str
    writer: str
    reviewers: tuple[str, ...]
    repair: str
    efforts: tuple[str, ...]
    signals: tuple[int, ...]
    demand: int
    tier: str
    rule: str
    fallback: str = ""
    kept: bool = False

    def record(self):
        return {
            **asdict(self),
            "signals": dict(zip(DIMENSIONS, self.signals, strict=True)),
            "efforts": dict(zip(("draft", "review", "repair"), self.efforts, strict=True)),
        }


def pool(cfg):
    a = cfg.agent
    return tuple(
        dict.fromkeys(k for k in (a.executor, a.reviewer, a.expert, *a.extra_critics) if k)
    )


def profile(cfg, alias):
    m = cfg.models[alias]
    expert = alias == cfg.agent.expert
    return (
        m.capabilities or ((5, 5, 5, 5) if expert else (3, 4, 3, 4)),
        m.cost_weight or (4 if expert else 1),
    )


def demand(task, recent):
    current = task.casefold()
    context = " ".join(t[-1500:] for t in recent[-3:]).casefold()
    counts = []
    for pattern in SIGNALS:
        matches = set(re.findall(pattern, current))
        value = min(3, len(matches))
        if context and re.search(pattern, context) and (value or len(task) < 120):
            value = min(3, value + 1)
        counts.append(value)
    # A long specification matters only alongside work signals.
    scope = int(len(current) >= 600) + int(len(current) >= 1800)
    if re.search(r"multi[- ]?(file|step)|across|end.to.end|多个文件|跨文件|多步|端到端", current):
        scope += 2
    return tuple(counts), sum(counts) + (scope if any(counts) else 0)


def route(
    cfg,
    task,
    *,
    recent=(),
    previous=None,
    unavailable=(),
    remaining=None,
    warm=False,
    history_chars=0,
):
    a = cfg.agent
    table = policy()[a.effort]
    signals, score = demand(task, recent)
    threshold, requested, *efforts = next(rule for rule in table["rules"] if score >= rule[0])
    rule = f"v1/{a.effort}/{threshold}/{requested}"
    excluded = set(unavailable)
    writers = list(dict.fromkeys(w for w in (a.executor, a.expert) if w))

    def ability(w):
        caps, _ = profile(cfg, w)
        return sum(x * y for x, y in zip(caps, signals, strict=True))

    def rank(w):
        return ability(w) - table["cost_weight"] * profile(cfg, w)[1]

    def family(w):
        m = cfg.models[w]
        return (m.family or m.model).strip().casefold()

    healthy = [w for w in writers if w not in excluded]
    if not healthy:
        raise FusionError("No healthy tool-capable model available")
    continuity = int(warm) + int(history_chars >= a.history_chars // 2)
    keep = bool(
        previous
        and previous.tier == a.effort
        and previous.writer in healthy
        and not previous.fallback
        and abs(previous.demand - score) <= 1 + continuity
        and sum(abs(x - y) for x, y in zip(previous.signals, signals, strict=True))
        <= 2 + 2 * continuity
    )
    if keep:
        requested = previous.pattern
        efforts = previous.efforts
        rule = previous.rule
    writer = previous.writer if keep else max(writers, key=rank)
    if requested == "cascade":
        writer = a.executor
    reviewers = []
    seen = {family(writer)}
    ids = {cfg.models[writer].model.casefold()}
    for name in pool(cfg):
        if family(name) not in seen and cfg.models[name].model.casefold() not in ids:
            reviewers.append(name)
            seen.add(family(name))
            ids.add(cfg.models[name].model.casefold())
    repair = ""
    reason = ""
    if requested == "single":
        reviewers = []
    elif requested == "cascade":
        repair = a.expert
        reviewers = reviewers[:1]
        if (
            not repair
            or not reviewers
            or repair == writer
            or cfg.models[repair].model.casefold() == cfg.models[writer].model.casefold()
            or family(repair) == family(writer)
            or ability(repair) <= ability(writer)
        ):
            reason = "no stronger repair model or independent judge"
    else:
        reviewers = reviewers[:3]
        if len(reviewers) < 2:
            reason = "fewer than two independent critics"
    if requested != "single" and (
        not a.max_reviews
        or (remaining if remaining is not None else a.max_calls) < len(reviewers) + 4
    ):
        reason = "insufficient review budget"
    missing = excluded.intersection([writer, *reviewers, repair])
    if missing:
        reason = "unavailable: " + ", ".join(sorted(missing))
    if reason:
        requested, writer, reviewers, repair = "single", max(healthy, key=rank), [], ""
        keep = False
    return TurnPlan(
        requested,
        writer,
        tuple(reviewers),
        repair,
        tuple(efforts),
        signals,
        score,
        a.effort,
        rule,
        reason,
        keep,
    )
