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

Start with the main model. Enable the optional model blocks in [the template](../openfusion/templates/config.toml) and set the corresponding role aliases for separate endpoints. Modes include fusion, single, auto, review and cascade. All require a successful verify command after the last terminal action. The external grader determines task success.

In fusion mode, a short clean task can finish directly. After three commands or a failed command a read-only judge scores the draft from 1 to 5. Below 3, an available expert takes over. At eight commands or 2,400 task characters, two independent reviewers from different model families inspect the same evidence concurrently when available. The original writer receives the combined revision requests. Set the same `family` for related model variants. Without explicit family labels, the router uses model IDs. These are local heuristics inspired by [GitHub's public description](https://blog.github.com/ai-and-ml/copilot-fusion-1-among-coding-agents-at-one-third-the-cost/). See `extra.decisions` in the trace.

If retries for a transient failure are exhausted in fusion mode, an alternate judge from another family can step in. In a parallel review, the remaining critic's verdict still applies. The trace records unavailable reviewers under `extra.decisions`. A review stops with an error if all reviewers are unavailable or if any response is malformed. Authentication failures also stop the run.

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
