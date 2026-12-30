# OpenFusion

[中文说明](../README.md)

OpenFusion is a configurable external [Harbor agent](https://docs.harborframework.com/agents/custom-agents). A single writer operates the task sandbox. A separate model call reviews recent evidence without access to tools. An optional expert can take over after repeated failures or a revision request. Routing is rule-based. No benchmark score is claimed.

## Quick start

Use Python 3.12 for the pinned Harbor integration. In a fresh checkout on Linux or macOS, run the following from the project root.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[bench,dev]'
openfusion init
openfusion demo
python -m unittest discover -s tests -v
```

The demo uses scripted replies and an in-memory environment. It never executes model commands on the host. The test suite also includes a loopback HTTP test using Harbor's context and trajectory classes.

## Configuration

Edit the generated `config.toml` and `.env`. Supply your provider's base URL including any version prefix, model identifier and the name of the environment variable containing your API key. Environment variables take priority over the sibling .env file. To use a different config file, set `OPENFUSION_CONFIG` to its absolute path.

Use an HTTPS OpenAI-compatible Chat Completions endpoint with Bearer authentication and non-streaming responses. Loopback HTTP is accepted for local inference. The executor and expert need function calling. The reviewer must produce a JSON verdict. Model-specific request parameters go in `extra`. To restrict runs to open weights, pin each model and disable upstream cross-model fallback. OpenFusion cannot certify a remote provider's weights.

Use `mode = "fusion"` and choose `effort = "standard"`, `"high"` or `"max"`. The router makes one plan before each user request, including the whole tool loop. A Harbor trial starts a fresh session. Repeated calls to the same `Session.run` in one workspace consider recent prompts and prefer a stable root and workflow when demand is similar.

- Standard uses only Single. A single writer executes, verifies and submits.
- High and Max also allow Cascade. The efficient writer drafts and a read-only judge scores 1 to 5. A score of 3 or higher accepts the draft. Otherwise the stronger model repairs and verifies it.
- Critique uses two or three independent readers from other families in parallel. The original writer incorporates their feedback. Reviewers have no tools. The writer must verify again after changes.
- Use `openfusion plan --effort max "Refactor across files and run tests"` for an offline preview. Add repeated `--previous` prompts for conversation context.
- Configure `executor` and `expert` as tool-capable models, plus `reviewer` and optional `extra_critics = ["fourth"]`. Set the same `family` for related variants. The router uses the model ID by default. Model blocks accept `capabilities = [3, 4, 3, 4]` for reasoning, coding, debugging and tools, with each value in 1 to 5. The default expert profile is all fives. Relative `cost_weight` defaults to 4 for the expert and 1 otherwise. These profiles are local assumptions.
- For compatible APIs, set `effort_map = { low = "low", medium = "medium", high = "high" }` in each model block to translate role effort into `reasoning_effort`. Without a matching map entry the existing provider options remain unchanged.
- With `probe_models = true` the router checks the provider catalog once per endpoint and credential per turn. Disable this for incomplete catalogs. Unsupported catalogs fall back to recent request failures. If a planned model is unavailable, the router chooses one healthy writer. Valid feedback survives partial outages. The ATIF trace records decisions and fallbacks under `extra.decisions`.
- Use `fusion_v2` to reproduce the earlier command-based routing rules. The legacy single, auto, review and cascade modes remain available. The scored cascade is part of Fusion High and Max.

The [decision table](../openfusion/templates/policy-v1.toml) is a local implementation of the [documented workflows](https://docs.github.com/en/copilot/concepts/models/copilot-fusion) and [engineering overview](https://blog.github.com/ai-and-ml/copilot-fusion-1-among-coding-agents-at-one-third-the-cost/). GitHub's exact thresholds, trained ranker, capability profiles and internal health signals are unavailable. All submissions require a successful local verify command. The external grader determines task success.

```sh
openfusion check
# The next two commands send real, billable requests.
openfusion check --live
openfusion smoke
```

The live check probes tool calls and reviewer formatting. Smoke runs a tiny virtual task with a maximum of ten model turns, excluding transport retries. Neither requires Docker.

## Run a task

Start a Docker engine with Linux containers and configure your API first. The following command incurs model usage.

```sh
export OPENFUSION_CONFIG="$PWD/config.toml"
harbor run -p examples/greeting -a openfusion.harbor_agent:OpenFusionAgent -n 1 -k 1
```

Use a supported GPU-capable backend for the [full benchmark](https://www.tbench.ai/run). No result is automatically submitted. Check the [official submission policy](https://github.com/harbor-framework/terminal-bench/blob/main/leaderboard/SUBMIT.md) before planning leaderboard participation.

## Operations

Prices are USD per million uncached input, cached input and output tokens in that order. The optional cost limit is per trial and checked after responses, so use provider-side hard limits. Unreported usage and network retries can affect actual charges. Inspect generated ATIF logs before sharing. Never expose credentials, host folders or a Docker socket to an untrusted task.
