# GrantRadar

**English** · [Español](./README.es.md)

[![tests](https://github.com/jgilar/GrantRadar/actions/workflows/tests.yml/badge.svg)](https://github.com/jgilar/GrantRadar/actions/workflows/tests.yml)

A system that finds public and private grants a Spanish nonprofit can actually apply for, works out their real deadlines, and emails them every morning, most urgent first.

It runs unattended every night on an ARM64 server in Oracle Cloud, using only free-tier LLM APIs.

Built for a nonprofit in Castilla-La Mancha, one of Spain's 17 autonomous communities.

> The code, comments and docs are in Spanish: the domain is Spanish administrative law, and so are its sources and its users.

## The problem

Thousands of grant calls are published in Spain every year, across a national registry, state and regional gazettes, and the websites of private foundations. Most are not for nonprofits, or not for this region, or are already closed. Deadlines are often written as *"15 working days from the day after publication"*, without a date. One person cannot read all of it every day, and missing a deadline means missing the funding.

## How it works

```mermaid
flowchart LR
  A["BDNS<br/>national registry API"] --> P
  B["BOE and DOCM<br/>state and regional gazettes"] --> P
  C["Watchers<br/>private foundations"] --> P
  D["Web search<br/>unknown funders"] --> P
  P["Pre-filter<br/>rules, no LLM"] --> G["LLM gate<br/>batched, structured verdicts"]
  G --> DL["Deadline resolver"]
  DL --> DB[("SQLite")]
  DB --> E["Daily email"]
  DB --> W["Web panel"]
  W -- "accept, discard, fix a date" --> DB
```

1. **Discover.** Each source is read according to what it is: an API for the registry, daily indexes for the gazettes, change detection for foundation websites, and web search only for funders nobody has listed yet.
2. **Filter cheaply.** Plain rules drop what is objectively out: other regions, past years, blocked domains, unrelated topics.
3. **Judge.** An LLM returns a structured verdict per call: is it an open call, can a nonprofit apply, does the territory match, how well does it fit. Borderline cases get a second, deeper pass.
4. **Date it.** Deadlines come from the registry, the gazette or the terms document, using Spanish working-day rules. Dates that are only a lower bound are labelled as such and rechecked every night.
5. **Deliver.** An email sorted by urgency, and a small web panel where a person has the last word.

## Engineering highlights

- **Resilient LLM cascade on free tiers.** Gemini, Groq and Gemma, plus an optional self-hosted model, behind one interface and [configured in YAML](src/grant_radar/config/gate.yaml). Each provider has its own batch size, timeout and token budget. Retries, `retry-after`, oversized requests and exhausted daily quotas are handled separately, under a hard time limit. Whatever is left unjudged is retried in the morning.
- **Dates are computed by code, not by the model.** When the rules cannot read a deadline, a model may point at the sentence or interpret a registry field, but its answer is only accepted if the quote or the amount is literally in the source, and the date is then recomputed by deterministic code. A date the model gives on its own is used only when no other source has one, and is shown as unconfirmed.
- **Deterministic first.** Anything a registry field or a rule can answer never reaches a model. That keeps the system cheap, testable and explainable.
- **Failures are visible.** If the models go down, the email still goes out, says how many calls were left unjudged and when they will be retried.
- **Private documents stay local.** The nonprofit's own documents never leave the machine, and [a test](tests/unit/test_rgpd_invariant.py) checks that its identity appears neither in web search queries nor in the prompts sent to the model providers, which only get an unnamed profile: region, topics and amount range.
- **Tested.** More than 1,200 tests that run offline: the suite itself blocks outbound connections and ignores proxy settings. CI runs them on every push. A separate golden set runs against the real models, for when the prompt changes.

## Maintenance

The history starts on the day the repository was published: the first commit is the whole system as it was running, with the fixes below already in it. Later commits are smaller maintenance changes.

A review of the nightly results in December 2026 found three problems, each fixed with tests that reproduce it:

- **The LLM fallback failed on most nights.** The backup model had been retired by its provider, and batches sized for the primary model did not fit the others. The provider is now chosen before the batch is cut, and each kind of error gets its own response: retry, split the batch, park the provider or drop it.
- **Calls left unjudged were never looked at again.** They are now retried the same morning and the following night, and the email says how many are pending.
- **Some deadlines were wrong.** The registry sometimes splits a deadline across two fields and only one was read, and approximate dates were never rechecked. Both fields are read now, and approximate dates are rechecked every night.

Built with AI coding assistants. I set the requirements, decide what gets changed and verify the results against the tests and the live system.

## Tech stack

Python 3.12 · asyncio · FastAPI · htmx · Pydantic · SQLite (WAL, FTS5) · APScheduler · httpx · structlog · Docker Compose · pytest · respx · Ruff · uv · GitHub Actions

## Quick start

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/jgilar/GrantRadar.git && cd GrantRadar
cp .env.example .env    # add your own API keys and SMTP settings
cp src/grant_radar/config/ong_profile.example.yaml src/grant_radar/config/ong_profile.yaml
cp src/grant_radar/config/tracker.example.yaml src/grant_radar/config/tracker.yaml
cp src/grant_radar/config/sources.example.yaml src/grant_radar/config/sources.yaml
uv sync --extra dev
uv run grant-radar init-db

uv run grant-radar crawl --source bdns     # read-only: prints what it finds
uv run grant-radar run-once --dry-run      # full pipeline: saves and sends nothing (needs an LLM API key)
uv run grant-radar serve --port 8000       # web panel
```

The three copied YAML files describe the organisation (its profile, the calls it applies to every year and its web searches) and stay out of version control. The examples use a fictional one.

```bash
uv run pytest tests/ -q
uv run ruff check src/ tests/
```

## Project layout

| Path | What it does |
|---|---|
| `crawler/` | Registry, gazettes, foundation watchers and web search |
| `gate/` | Pre-filter, batching and structured verdicts |
| `enrichment/` | Provider-agnostic LLM cascade |
| `deadline/` | Deadline extraction and working-day arithmetic |
| `notifier/`, `api/` | Email and web panel |
| `scheduler/` | Nightly jobs |
| `corpus/`, `drafter/` | Local document index and draft generation (experimental: tested only against a mocked model, never used in production, off) |

All under `src/grant_radar/`. The reasoning behind each part is in [docs/arquitectura.md](docs/arquitectura.md), and deployment and operations in [docs/despliegue.md](docs/despliegue.md), both in Spanish.

## Scope

Built for one region and only run there. The national sources (BDNS and BOE), the LLM cascade, the email and the panel do not depend on it, and the organisation profile, search queries and foundations to watch are set in YAML. The regional gazette crawler and the regional public holidays used to count working days are in code, so another region needs code changes.

## License

[MIT](./LICENSE) © Juan Gil Aragonés
