# Rust Feasibility Study: Briefing Codebase

**Date:** 2026-11-18  
**Target:** Full conversion of `briefing` Python CLI to Rust  
**Scope:** Entire codebase (8,601 lines of Python)

---

## 1. Dependency Mapping Table

| Python Package | Purpose in Briefing | Rust Crate Equivalent | Notes |
|----------------|---------------------|----------------------|-------|
| `typer` | CLI framework with subcommands | `clap` (with derive feature) | Rust's clap is more mature; typer's Typer pattern maps directly to clap derives |
| `rich` | Rich text rendering for CLI | `crossterm`, `tui`, or `textplots` | No direct equivalent; would need `crossterm` + custom styling or `ratatui` for full TUI |
| `httpx` | Async HTTP client | `reqwest` (async) or `surf` | `reqwest` with async-runtime is closest match; both use tokio |
| `ddgs` | DuckDuckGo search | No Rust equivalent | Would need to implement DDG scraping or use `reqwest` directly; DDG has no official API |
| `pydantic` | Data validation/models | `serde` + `validator` | `serde` for serialization, `validator` crate for validation; different paradigm |
| `pyyaml` | YAML config parsing | `serde_yaml` | Direct mapping available |
| `platformdirs` | Platform-specific user directories | `directories` crate | Direct mapping available |
| `google-genai` | Google Gemini API | `google-apis-rs` or `reqwest` direct | No maintained Gemini client; would use raw HTTP API |
| `openai` | OpenAI-compatible API | No official; `openai-rs` or raw HTTP | Community crates exist; raw HTTP via `reqwest` is reliable |
| `dataclasses` | Data containers | `structopt`/`clap` derives, plain `struct` | Rust's native structs replace dataclasses |
| `typing` | Type hints | Built-in; `serde` attributes | Rust has static typing; no dynamic typing needed |
| `asyncio` | Async concurrency | `tokio` runtime | `tokio` is the de facto async runtime |
| `re` | Regular expressions | `regex` crate | Direct mapping |
| `hashlib` | SHA256 hashing | `sha2` crate | Direct mapping |
| `html` | HTML parsing | `html5grib` or `scraper` | Would need a new crate |
| `json` | JSON parsing | `serde_json` | Direct mapping |

---

## 2. Module-by-Module Complexity Analysis

| Module | Lines | Complexity | Key Challenges |
|--------|-------|------------|----------------|
| **cli.py** | 1,290 | **High** | Typer CLI with 15+ subcommands; rich help text; complex option interdependencies; status command with live service probing |
| **search.py** | 1,105 | **High** | DDG integration without Rust equivalent; complex rank scoring (BM25-style); multiple search providers; widening timelimit logic; token filtering |
| **inquiry.py** | 1,056 | **High** | Complex prompt engineering with dynamic fences; evidence source management; model integration; source fitting/cutting logic |
| **extract.py** | 588 | **Medium** | Complex regex patterns for boilerplate detection; markdown processing; sentence selection; word scoring |
| **fetch/api.py** | 360 | **Medium** | Firecrawl API client; JSONL logging; error classification per SPEC section 4; async HTTP with retries |
| **fetch/local.py** | 312 | **Medium** | Local Firecrawl client; search fallback; response normalization; scraping |
| **fetch/errors.py** | 291 | **Medium** | Complex error classification with 7 rows in SPEC table; multiple markers per class; body parsing |
| **fetch/router.py** | 179 | **Medium** | Routing policy; error-driven routing; method enumeration |
| **knowledge/base.py** | 51 | **Low** | Protocol trait definitions; data structures; control character stripping |
| **knowledge/wikipedia.py** | 116 | **Medium** | OpenSearch API + REST Summary; user agent; title matching |
| **knowledge/stackexchange.py** | 224 | **Medium** | Stack Exchange API; HTML-to-text conversion; backoff logic |
| **knowledge/route.py** | 85 | **Low** | Question routing logic |
| **config.py** | 436 | **Medium** | Pydantic models for YAML config; validation; nested configs |
| **synth.py** | 402 | **High** | Two LLM providers (Gemini/OpenAI); prompt templates; response cleaning; bearer token detection |
| **deliver.py** | 62 | **Low** | Subprocess execution for voice-tts; delivery model |
| **ui.py** | 339 | **Medium** | Rich panels, cards, progress displays; conditional rendering |
| **whitelist.py** | 128 | **Low** | File-based async store with locking; YAML persistence |
| **log.py** | 81 | **Low** | Logging with secret filtering |
| **briefing.py** | 303 | **Medium** | DedupStore with TTL; topic filtering; Gate logic with audio state |
| **ask.py** | 56 | **Low** | Thin wrapper around inquiry module |
| **research.py** | 58 | **Low** | Thin wrapper around inquiry module |
| **relevance.py** | 234 | **Medium** | Content selection; sentence ranking |
| **ui.py (badge)** | 40 | **Low** | Badge constants per SPEC |

**Total Lines:** ~8,601

---

## 3. Blocker Analysis

### Hard Blockers (Would Severely Complicate or Block Conversion)

| Blocker | Impact | Mitigation |
|---------|--------|------------|
| **No Rust DDG client** | Critical | DDG has no official API; scraping requires reverse engineering rate limits, anti-bot measures. Could use `reqwest` but fragile. |
| **Typer CLI ecosystem** | High | Typer generates shell completion, help, rich documentation. Would need to reimplement all manually with `clap`. |
| **Rich terminal output** | High | Rich provides colors, tables, progress bars, panels. Rust has `crossterm`/`ratatui` but different API; would lose exact formatting. |
| **Google-Gemini unofficial API** | Medium | No maintained Rust client; would need raw HTTP implementation. |
| **OpenAI unofficial Rust client** | Medium | Community crates are unmaintained; raw HTTP better but more code. |

### Medium Challenges

| Challenge | Impact | Mitigation |
|-----------|--------|------------|
| **Pydantic validation** | Medium | `serde` + `validator` work differently; would need schema migration. |
| **asyncio lifecycle management** | Medium | Rust requires explicit resource management; `Drop` traits handle cleanup differently. |
| **Async context managers** | Medium | Rust's `Drop` is RAII; `AsyncDrop` requires specific patterns. |
| **Dynamic typing in prompts** | Medium | String interpolation in prompts needs careful handling in static typing. |
| **JSONL logging** | Low | Simple with `serde_json`; line-delimited JSON standard. |

### Resource Management Concerns (from AUDIT.md)

- **A-009, A-010, A-016:** `SearchProviderChain`, `Searcher` lack `aclose()` - resource leak risk
- **A-011, A-012:** Knowledge adapters create new `httpx.AsyncClient` per request
- **These are actually advantages in Rust:** `Drop` trait ensures cleanup is deterministic

---

## 4. Effort Estimate

### Breakdown by Category

| Category | Estimated Person-Weeks | Rationale |
|----------|------------------------|-----------|
| **Core CLI (cli.py)** | 6-8 weeks | 15+ subcommands, option parsing, status probing, completion scripts |
| **Search Engine (search.py)** | 4-5 weeks | Replace `ddgs` with raw HTTP; implement rank scoring; provider chain |
| **Inquiry Engine (inquiry.py)** | 5-6 weeks | Prompt engineering, source management, model integration, cutting logic |
| **Extraction Pipeline (extract.py)** | 3-4 weeks | Regex-heavy processing, sentence selection, markdown cleaning |
| **Fetch Layer (fetch/*.py)** | 4-5 weeks | 4 modules, error classification, router policy |
| **Knowledge Adapters (knowledge/*.py)** | 3-4 weeks | 4 adapters, API integration, HTML processing |
| **Configuration (config.py)** | 2-3 weeks | Pydantic models → serde structs with validation |
| **LLM Integration (synth.py)** | 4-5 weeks | Two providers, prompt templates, response cleaning |
| **Supporting Modules (deliver, ui, whitelist, log, briefing, etc.)** | 4-6 weeks | Various concerns across modules |
| **Testing & Validation** | 3-4 weeks | Port 60+ test files; need property-based testing |
| **Build System & Packaging** | 1-2 weeks | Cargo.toml, clippy, tests, documentation |

### Total Estimate

**Minimum:** 41 person-weeks  
**With buffer:** 50-60 person-weeks

**Team Recommendation:** A single experienced Rust developer would need **3-4 months** for full conversion, assuming 40-hour weeks.

---

## 5. Recommendation

### **Don't Proceed** — Hybrid Approach Recommended

**Primary Recommendation: Hybrid (Rust core + Python glue)**

The analysis reveals that a full Rust conversion is **not feasible** within reasonable engineering effort for the following reasons:

1. **Ecosystem Gap - DuckDuckGo:** No Rust equivalent for `ddgs`. The entire search functionality would require fragile HTTP scraping with no guarantee of stability.

2. **Terminal UX:** The `rich` library provides a level of polish (colors, panels, progress bars) difficult to match exactly in Rust without significant additional work.

3. **LLM Integration:** Both Google-Gemini and OpenAI lack official Rust clients, requiring raw HTTP implementations that increase maintenance burden.

4. **Effort vs. Return:** At 50+ person-weeks, the cost far exceeds the benefits for a CLI tool. The code is already well-tested (768 passing tests).

### Alternative Hybrid Approach

| Component | Recommendation |
|-----------|----------------|
| **Core logic** (search, extraction, routing) | **Rust** - CPU-bound, benefits from zero-cost abstractions |
| **LLM calls** | **Python** - Use existing official clients |
| **Search (DDG)** | **Python** - Use mature `ddgs` library |
| **CLI interface** | **Python** - Keep typer for rapid iteration |
| **Terminal output** | **Python** - Keep rich for consistent UX |

### If Full Rust Conversion Was Desired

Consider a **stubbing approach**:
- Implement Rust core with clear FFI boundary
- Keep Python shim for ecosystem-dependent features
- Gradually migrate functionality

---

## 6. Key Technical Observations

### From AUDIT.md Analysis
The codebase has **known resource leak issues** (A-009, A-010, A-016) that would be **automatically fixed** in Rust due to its RAII pattern. However:
- These are non-critical (app runs and exits)
- Python's GC handles most cases in practice

### Testing Considerations
- 60+ test files with sophisticated fixtures
- Some tests use `respx` for HTTP mocking (would need `wiremock` or similar in Rust)
- Live tests marked with `@pytest.mark.live` (would need environment-based cfg)

### Dependencies Used (from pyproject.toml)
```
typer, rich, httpx, ddgs, pydantic, pyyaml, platformdirs,
google-genai (optional), openai (optional),
pytest, pytest-asyncio, respx, ruff (dev)
```

---

## 7. Conclusion

A full Rust conversion would:
- Require **50+ person-weeks** of effort
- Introduce **new risks** in the search and LLM layers
- Provide **marginal gains** for a CLI tool (performance is already adequate)
- Be **blocked** by lack of DDG Rust client

**Recommended path:** Use Rust for performance-critical components (extraction, scoring) via a Python extension, or accept Python as the right tool for this ecosystem-heavy application.