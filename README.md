# GrantRadar

**English** · [Español](./README.es.md)

An agentic system that finds public and private grants a Spanish nonprofit can actually apply for, works out their real deadlines, and emails a short, ranked list every morning.

It runs unattended every night on an ARM64 server in Oracle Cloud, using only free-tier LLM APIs.

**It is not region-agnostic.** It is built for a nonprofit in Castilla-La Mancha, one of Spain's 17 autonomous communities, and using it elsewhere means [changing code](#what-is-tied-to-castilla-la-mancha).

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
5. **Deliver.** An email and a small web panel, sorted by urgency, where a person has the last word.

## What is tied to Castilla-La Mancha

The project was written for one region and has only been run there.

| | What |
|---|---|
| **Not tied to the region** | BDNS, the national registry, where calls from every administration are published; BOE, the state gazette; web search; the LLM cascade; email and panel |
| **Tied, but set in YAML** | Organisation profile and territory, BDNS region codes, foundations to watch, search queries, and whether the regional gazette is read at all |
| **Tied in the code** | The regional gazette: DOCM is Castilla-La Mancha's, and each region publishes its own in its own format. Also the regional public holidays used to count working days, the list of other regions' websites to ignore, and two lines of the LLM prompt that name the region |

Changing only the YAML is not enough for another region: working days would be counted with the wrong public holidays, and its official websites would be thrown away as foreign.

## Engineering highlights

- **Resilient LLM cascade on free tiers.** Gemini, Groq and Gemma, plus an optional self-hosted model, behind one interface and [configured in YAML](src/grant_radar/config/gate.yaml). Each provider has its own batch size, timeout and token budget. Retries, `retry-after`, oversized requests and exhausted daily quotas are handled separately, under a hard time limit. Whatever is left unjudged is retried in the morning.
- **The model does not get to invent dates.** It may only point at text or interpret it, and the result is accepted only if the amount and unit are literally in the source. The arithmetic is deterministic code.
- **Deterministic first.** Anything a registry field or a rule can answer never reaches a model. That keeps the system cheap, testable and explainable.
- **Failures are visible.** If the models go down, the email still goes out, says how many calls were left unjudged and when they will be retried.
- **Privacy by design.** The nonprofit's own documents never leave the machine, and [a test](tests/unit/test_rgpd_invariant.py) checks that its identity never appears in web search queries.
- **Tested.** More than 1,200 tests, which pass with no network access. A separate golden set runs against the real models, for when the prompt changes.

## Tech stack

Python 3.12 · asyncio · FastAPI · htmx · Pydantic · SQLite (WAL, FTS5) · APScheduler · httpx · structlog · Docker Compose · pytest · respx · Ruff · mypy · uv

## Quick start

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/jgilar/GrantRadar.git && cd GrantRadar
cp .env.example .env    # add your own API keys and SMTP settings
cp src/grant_radar/config/ong_profile.example.yaml src/grant_radar/config/ong_profile.yaml
cp src/grant_radar/config/tracker.example.yaml src/grant_radar/config/tracker.yaml
uv sync --extra dev
uv run grant-radar init-db

uv run grant-radar crawl --source bdns     # read-only: prints what it finds
uv run grant-radar run-once --dry-run      # full pipeline: saves and sends nothing
uv run grant-radar serve --port 8000       # web panel
```

The two copied YAML files describe the organisation and stay out of version control. The examples use a fictional one.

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
| `corpus/`, `drafter/` | Local document index and draft generation (off by default) |

All under `src/grant_radar/`. Deployment and operations are documented in the [Spanish README](./README.es.md), and design decisions in [`docs/`](./docs).

## License

[MIT](./LICENSE) © Juan Gil Aragonés
