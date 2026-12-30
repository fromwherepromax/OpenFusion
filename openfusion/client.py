"""Non-streaming OpenAI-compatible transport with bounded transient retries."""

import asyncio
import json
import math
import time
from dataclasses import dataclass

import httpx

from .config import FusionError


class ProviderUnavailable(FusionError):
    """A transient failure persisted after all transport attempts."""


@dataclass
class Reply:
    message: dict
    metrics: dict
    reported_model: str


def usage(model, raw):
    if not isinstance(raw, dict) or "prompt_tokens" not in raw or "completion_tokens" not in raw:
        return {}
    details = raw.get("prompt_tokens_details") or {}
    p = raw["prompt_tokens"]
    o = raw["completion_tokens"]
    c = details.get("cached_tokens", raw.get("prompt_cache_hit_tokens", 0))
    if not all(type(x) is int and x >= 0 for x in (p, o, c)) or c > p:
        raise FusionError("Invalid usage counters")
    result = {"prompt_tokens": p, "completion_tokens": o, "cached_tokens": c}
    if model.prices:
        uncached, cached, output = model.prices
        result["cost_usd"] = ((p - c) * uncached + c * cached + o * output) / 1_000_000
    elif type(raw.get("cost")) in (int, float) and math.isfinite(raw["cost"]) and raw["cost"] >= 0:
        result["cost_usd"] = raw["cost"]
    return result


def parse_reply(model, obj):
    try:
        choice = obj["choices"][0]
        if choice.get("finish_reason") in {"length", "content_filter"}:
            raise FusionError("Provider truncated or filtered a response. Check model settings.")
        data = choice["message"]
        content = data.get("content") or ""
        if not isinstance(content, str):
            raise TypeError
        msg = {"role": "assistant", "content": content}
        if isinstance(data.get("reasoning_content"), str):
            msg["reasoning_content"] = data["reasoning_content"]
        calls = data.get("tool_calls") or []
        if not isinstance(calls, list) or len(calls) > 16:
            raise TypeError
        if calls:
            normalized = []
            ids = set()
            for call in calls:
                func = call["function"]
                call_id = call["id"]
                if (
                    not all(
                        isinstance(v, str) and v for v in (call_id, func["name"], func["arguments"])
                    )
                    or call_id in ids
                ):
                    raise ValueError
                ids.add(call_id)
                normalized.append(
                    {
                        "type": "function",
                        "id": call_id,
                        "function": {"name": func["name"], "arguments": func["arguments"]},
                    }
                )
            msg["tool_calls"] = normalized
        elif not content.strip():
            raise ValueError
        return Reply(msg, usage(model, obj.get("usage")), str(obj.get("model") or model.model))
    except (TypeError, KeyError, AttributeError, ValueError, IndexError):
        raise FusionError(
            "Invalid Chat Completions response. Check model and tool support."
        ) from None


class Client:
    def __init__(self, config, http):
        self.config = config
        self.http = http
        self.cooldown = {}

    async def health(self, aliases):
        """One authenticated catalog query per endpoint/key, with no task data."""
        unavailable = {
            k: "recent provider failure"
            for k in aliases
            if self.cooldown.get(k, 0) > time.monotonic()
        }
        if not self.config.agent.probe_models:
            return unavailable
        groups = {}
        for alias in aliases:
            m = self.config.models[alias]
            url = m.endpoint.removesuffix("/chat/completions") + "/models"
            groups.setdefault((url, m.key), []).append(alias)

        async def probe(url, key, names):
            try:
                async with asyncio.timeout(6):
                    response = await self.http.get(
                        url,
                        headers={"Authorization": "Bearer " + key},
                        timeout=5,
                        follow_redirects=False,
                    )
                if response.status_code in (404, 405, 501):
                    return
                if not response.is_success:
                    reason = f"catalog HTTP {response.status_code}"
                else:
                    available = {m["id"] for m in response.json()["data"]}
                    for alias in names:
                        if self.config.models[alias].model not in available:
                            unavailable[alias] = "model absent from catalog"
                    return
            except (httpx.RequestError, TimeoutError):
                reason = "catalog unavailable"
            except (ValueError, TypeError, KeyError):
                reason = "invalid catalog"
            for alias in names:
                unavailable[alias] = reason

        await asyncio.gather(*(probe(url, key, names) for (url, key), names in groups.items()))
        return unavailable

    async def complete(self, alias, messages, tools=None, *, effort=None):
        model = self.config.models[alias]
        settings = self.config.agent
        body = dict(model.extra, model=model.model, messages=messages, stream=False)
        if effort in model.effort_map:
            body["reasoning_effort"] = model.effort_map[effort]
        if tools:
            body["tools"] = tools
        try:
            content = json.dumps(body, allow_nan=False, ensure_ascii=False).encode()
        except (TypeError, ValueError):
            raise FusionError("Check extra parameters: only JSON values are supported.") from None
        for attempt in range(settings.retries + 1):
            delay = 2 ** min(attempt, 4)
            try:
                response = await self.http.post(
                    model.endpoint,
                    headers={
                        "Authorization": "Bearer " + model.key,
                        "Content-Type": "application/json",
                    },
                    content=content,
                    timeout=settings.request_timeout,
                    follow_redirects=False,
                )
            except httpx.RequestError:
                error = "Connection error or timeout"
            else:
                if response.is_success:
                    try:
                        data = response.json()
                    except ValueError:
                        raise FusionError(f"{alias}: expected JSON. Check base_url.") from None
                    return parse_reply(model, data)
                error = f"HTTP {response.status_code}"
                if response.status_code in (401, 403, 404) and settings.mode == "fusion":
                    self.cooldown[alias] = time.monotonic() + 60
                    raise ProviderUnavailable(f"{alias}: {error}")
                if response.status_code not in (408, 429, 500, 502, 503, 504):
                    raise FusionError(
                        f"{alias}: {error}. Check endpoint, permissions and request options."
                    )
                retry = response.headers.get("retry-after", "")
                if retry.isdigit():
                    delay = min(int(retry), 60)
            if attempt == settings.retries:
                self.cooldown[alias] = time.monotonic() + 60
                raise ProviderUnavailable(f"{alias}: {error} after {attempt + 1} attempts")
            await asyncio.sleep(delay)
