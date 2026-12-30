"""Harbor external agent. No provider credentials are sent to the task environment."""

import httpx
from harbor.agents.base import BaseAgent
from harbor.agents.capabilities import AgentCapabilities
from harbor.models.agent.context import ModelUsage

from . import __version__
from .client import Client
from .config import load
from .engine import Result, Session


class HarborSandbox:
    def __init__(self, environment):
        self.environment = environment

    async def execute(self, command, timeout):
        result = await self.environment.exec(command=command, timeout_sec=timeout)
        return Result(
            result.return_code,
            (result.stdout or "") + ("\n" + result.stderr if result.stderr else ""),
        )


class OpenFusionAgent(BaseAgent):
    capabilities = AgentCapabilities(atif=True)

    @staticmethod
    def name():
        return "openfusion"

    def version(self):
        return __version__

    async def setup(self, environment):
        self.config = load()

    async def run(self, instruction, environment, context):
        async with httpx.AsyncClient(trust_env=False) as http:
            session = Session(self.config, Client(self.config, http), self.logs_dir)
            try:
                await session.run(instruction, HarborSandbox(environment))
            finally:
                trace = session.trace
                context.n_input_tokens = trace.sum("prompt_tokens")
                context.n_output_tokens = trace.sum("completion_tokens")
                context.n_cache_tokens = trace.sum("cached_tokens")
                context.cost_usd = trace.sum("cost_usd")
                context.metadata = {"openfusion": trace.body["extra"], "calls": trace.count}
                if trace.sum("prompt_tokens") is not None:
                    context.model_usage = {
                        name: ModelUsage(
                            n_input_tokens=m["prompt_tokens"],
                            n_output_tokens=m["completion_tokens"],
                            n_cache_tokens=m["cached_tokens"],
                            cost_usd=m["cost_usd"],
                        )
                        for name, m in trace.totals.items()
                    }
