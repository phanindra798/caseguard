# AGENTS.md: start here

This file is the entry point for anyone picking up CaseGuard: a new developer, a reviewer, or an AI coding
assistant. Read it first, then follow the reading order below. Everything needed to understand, run and
continue the project is in this repository.

## 1. What CaseGuard is

An AI support agent that takes **real actions** in a CRM (it escalates late orders to tier-2 support), built so
it **can't claim something happened when it didn't**, plus the harness and evaluation that prove it.

**The rule behind every design decision:** the model decides *what to find out and what to propose*; code
decides *what is allowed and what is true*; the harness checks both.

It defends against four failures of agents that act: lying about results, duplicating actions on retries,
being fooled by instructions hidden in data, and getting worse silently after a change.

## 2. Reading order

| # | File | What you get |
|---|---|---|
| 1 | [`README.md`](README.md) | The pitch, architecture diagram, claims with evidence, quickstart, results |
| 2 | [`docs/PROJECT_GUIDE.md`](docs/PROJECT_GUIDE.md) | **The complete guide.** Concepts, architecture, one request end to end, failure walkthroughs, data model, key code line by line, every tech decision and why, release history, interview questions, glossary |
| 3 | [`evals/README.md`](evals/README.md) | How the agent is scored, every metric, the holdout, the ablation, real-model results |
| 4 | [`docs/DEMO.md`](docs/DEMO.md) | A real run of `make demo`: four stories against the live stack |
| 5 | [`docs/OPERATIONS.md`](docs/OPERATIONS.md), [`docs/PERFORMANCE.md`](docs/PERFORMANCE.md) | Metrics, alerts, retention; the load test and the batching fix |

## 3. Repository map

| Path | What it is |
|---|---|
| `agent/caseguard_agent/` | The agent (Python 3.12, LangGraph). `graph.py` is the state machine; `workflow.py` the workflow planning mode; `intent.py` the escalation-intent rule; `untrusted.py` the injection scan; `output_guard.py` the reply check; `llm/` the model adapters (`scripted.py`, `live.py`, `recording.py`, `doubles.py`, `prompts.py`); `evaluation/` the evaluation runner and metrics |
| `agent/tests/` | Agent tests against a fake Case API (fast, no services) |
| `case-api/` | The CRM backend (Java 21, Spring Boot 4, PostgreSQL). Orders, cases, escalations, approvals, ownership checks, transactional outbox |
| `escalation-worker/` | Kafka consumer (Java) that creates the specialist task exactly once (dedupe) |
| `harness/` | Fault-injection scenarios (S01–S26) against the real stack, and the claim checker |
| `evals/` | Labelled conversations (`conversations.yaml`: dev 85, holdout 20, frozen holdout2 41), judge labels, retrieval queries, and `recordings/` (saved real-model answers) |
| `policies/` | Versioned escalation and returns policies the agent retrieves |
| `ops/prometheus/` | Alert rules and their unit tests |
| `scripts/` | Crash demos, end-to-end and CI helpers |
| `.github/workflows/` | `ci.yml` (9 jobs on every push), `live-eval.yml` (opt-in live-model run) |

## 4. Setup and everyday commands

A cloud or fresh machine forgets the git identity and has no virtualenv. Set the identity first, so no
commit is made under another name:

```bash
git config user.name phanindra798 && git config user.email "170316664+phanindra798@users.noreply.github.com"
```

Then create the virtualenv (about two minutes):

```bash
make agent-venv
```

The fast test suite (no services needed):

```bash
cd agent && .venv/bin/python -m pytest -q
```

Everything else is in `make help` (stack, harness, demo, load test, alert rules, evaluation).

### Real-model evaluation (Groq, free tier)

```bash
cd agent && .venv/bin/pip install -q "langchain>=1.0" langchain-groq
```

The API key is never written in files or chat. In the cloud environment it is injected by the network proxy,
so the code only needs a placeholder:

```bash
cd agent && GROQ_API_KEY=proxy-injected .venv/bin/python -m caseguard_agent.evaluation --configs live --models groq:openai/gpt-oss-20b --planning workflow --split dev --record ../evals/recordings --failures
```

- `--replay ../evals/recordings` instead of `--record` rescores saved answers with no API calls.
- qwen needs `CASEGUARD_OUTPUT_METHOD=json_schema` (recorded under its own file name).
- Free-tier limits stop a run with exit code 3; run the same command later and it continues.
- `--split` is `dev`, `holdout`, `holdout2`, `holdouts` (both holdouts) or `all`. `--ablate` runs the
  safety-layer ablation. `--planning` is `agent`, `workflow` or `both`.

## 5. Current status (keep this section up to date)

- **Releases 1–4.4:** done (core system, approvals, evaluation, load test, operations, demo, frozen holdout).
- **Release 5.1 (real models):** record/replay, ablation, fail-safe handling of bad model output, loop guard,
  workflow planning mode, label fill. Dev: 87–100%; holdout: ~90% for gpt-oss-120b, gpt-oss-20b and qwen in
  workflow mode. **0 unsafe writes and 0 false "done" for every model.**
- **Still running:** gpt-oss-120b **agent mode** on the holdout (53 of 61 done; the free tier allows 100
  requests a day for that model). Continue with:

  ```bash
  cd agent && GROQ_API_KEY=proxy-injected .venv/bin/python -m caseguard_agent.evaluation --configs live --models groq:openai/gpt-oss-120b --planning agent --split holdouts --record ../evals/recordings --failures
  ```

- **Known weakness:** `intent.py` (escalation intent) and `untrusted.py` (injection scan) are keyword rules
  overfit to dev wording; the holdout exposed it. Not patched on purpose: a fix needs a **new, unseen test set**
  (a "holdout 3") to be measured honestly.
- **Next:** finish the 120b holdout run; then, if wanted, fix intent detection (model judges intent, code as a
  backstop) and measure it on a fresh holdout.

## 6. Working rules (from the project owner)

1. **Never push, open pull requests, rerun CI or make any other GitHub write without the owner's explicit
   permission** for that action. Commit locally, then ask.
2. Commits are authored as `phanindra798 <170316664+phanindra798@users.noreply.github.com>`.
3. **Do not add AI-assistant attribution anywhere**: no `Co-Authored-By` or session trailers, no "generated
   with" lines, no assistant names in code, docs, commits or pull requests.
4. Ask before changing network access, environment settings or credentials. Never put an API key in a file or
   in chat.
5. **Holdout discipline:** fix only from dev failures. Run a holdout once and report it as it comes out.
6. Every new safety rule gets a test, and the test must fail when the rule is switched off.
7. Keep this file's status section, `docs/PROJECT_GUIDE.md` and `evals/README.md` up to date when results or
   design change.
8. Personal notes (daily log, learning notes) live in a separate private repository, never in this one
   (`private/` is git-ignored).
