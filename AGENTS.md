# AGENTS.md - HansBrief

## Engineering Principles
1. **Minimalism**: Prefer deleting code over adding it. Avoid speculative abstractions, duplicate logic, and defensive bloat.
2. **Correctness**: Keep business logic clear, state explicit, and behavior predictable.
3. **Architecture**: Maintain a single source of truth, clear module boundaries, and explicit data flow. Do not keep unused historical compatibility shims.
4. **Product Experience**: Design for UX, DX, and AX simultaneously; follow platform conventions and keep interactions consistent.
5. **Agent-Friendly**: Favor explicit conventions, uniform patterns, and simple file layouts.
6. **Docs & Comments**: Do not write inline comments by default. Put non-obvious engineering contracts here. Keep `README.md` strictly end-user facing without internal implementation details.

## Module Boundaries
- `config.py` owns settings and engineering constants. `db.py` owns SQLite, migrations and search indexing. Keep HTTP routes and presentation out of storage.
- `rss.py` fetches and parses feeds. `sync.py` decides what enters the inbox. `fulltext.py` replaces article content. `opml.py` imports nested and exports flat subscriptions.
- `text_utils.py` owns URL normalization, HTML sanitization, language detection, text splitting and search tokenization. Resolve relative links before rendering and use no-referrer images.
- `edition.py` selects, reconciles (cross-batch event merge + basic-level theme consolidation), and writes inbox entries within `DAILY_LOOKBACK_HOURS` (24h) in feed-interleaved batches. `actions.py` translates individual articles. `llm.py` owns model calls and caching. `prompts.py` reads versioned files under `prompts/`.
- `scheduler.py` runs background tasks. `web.py` exposes FastAPI SSR pages and JSON APIs. `__main__.py` exposes the CLI. Keep templates in `templates/` and vendored Basecoat and app assets in `static/`.

## Explicit Contracts
- **Single source of truth**: `data/config.json` holds user settings and API keys only (mutations must go through `update_config()` so cached instances are never mutated in place); engineering parameters live as constants in `config.py`. `data/hansbrief.db` holds feeds, entries, `seen_uids`, editions, cache, and FTS index. Feed entry counts are always aggregated live from `entries`.
- **Entry lifecycle & dedup separation**: Both sync ingestion and edition generation share a unified 24-hour rolling window (`DAILY_LOOKBACK_HOURS = 24`, no initial 5-item cap). Sync-skipped items (duplicates and items older than 24h) are recorded only in `seen_uids(feed_id, entry_uid, seen_at)` and never enter `entries`, FTS, or auto-translation. `entries.status` is strictly `'inbox'` → `'briefed'` | `'archived'`.
- **Editorial commits**: Archive only explicit exclusions (rule, ad, repeat). Missing selections become one-sentence briefs. Global reconcile (`editorial_reconcile`) merges cross-batch events and locks themes (`<= 8`, folding singletons when `>= 5` stories) across write batches. Batch sizes never limit edition coverage. Clean generated text and validate references and nonempty summaries before caching. Editorial headlines belong to snapshots, never to article translations. Count distinct sources by feed ID. The write pass covers exactly the selected IDs. Update only inbox rows and roll back the whole edition on conflict.
- **FTS5**: Entry rowids equal entry IDs. Edition rowids are negated edition IDs. Migrate existing tokens within the schema transaction.
- **Retries**: Only a valid feed ends cold start. Commit refresh results only for the requested feed ID and URL, preserving edits made during the request. Ordinary sync wakes translation without resetting failure backoff. Model changes clear retries and invalidate pending failures from the previous configuration.
- **Fulltext contract**: Feeds default to `fetch_fulltext = 0`. When `fetch_fulltext = 1`, every refresh fetches fulltext for newly eligible entries concurrently (up to 4 requests per process across all feeds, manual requests and editions); when `0`, neither refresh nor edition generation fetches fulltext automatically (manual button always available). Save translations only if the source hash and HTML still match. Reindex from the current row in the same transaction.
- **Concurrency & state transitions**: `EditorialScheduler` uses an immutable `JobStatus` dataclass with atomic `_try_start` / `_advance` / `_finish` / `_fail` transitions (never blocking the FastAPI event loop). Drain worker threads before closing clients and the database. `sync.py` serializes refreshes per `(db_path, feed_id)`. `actions.translate_entry_full()` coalesces concurrent calls per `(db_path, entry_id)` via in-flight single-flight tracking exposed through `GET /api/entries/{id}/translation`.
- **Model routing & concurrency**: `_TRANSLATE_TASKS = {"translate_content", "translate_title"}` routes to `llm.translate` only when `base_url`, `model`, and `api_key` are all configured (otherwise falls back to `llm.general`). Dedicated `llm.translate` runs with bounded concurrency (`TRANSLATE_CHUNK_CONCURRENCY = 4`, `TRANSLATE_ARTICLE_CONCURRENCY = 2`); `llm.general` (including translation fallback) is serialized across all clients within each process, including connection tests.
- **LLM streaming & timeouts**: Requests default to `stream: true` with `_STREAM_READ_TIMEOUT = 600s` (`_TEST_READ_TIMEOUT = 120s` for `test_profile`). HTTP 400 explicitly rejecting `stream` falls back to non-streaming. Require `[DONE]` or a finish reason for SSE. Never cache incomplete responses.
- **Chinese entries**: `zh_full_translation` stores LLM translations of non-Simplified-Chinese entries (`language != 'zh'`, including Traditional Chinese `zh-Hant` and foreign languages); Simplified Chinese entries (`language == 'zh'`) never populate it and hide the translation tab/button.
- **UI invariants**:
  - 4 top nav tabs (`日报`, `文章`, `订阅`, `设置`) plus top-right search; automatic system light/dark theme; Swiss Editorial tokens (`--hb-space-*`, `--hb-text-*`, `--hb-accent` from logo) and flex `.hb-stack-*` gap utilities.
  - All user-facing errors, placeholders, toasts, and progress stages use unified Simplified Chinese (no raw English exceptions or Pydantic traces).
  - Single sticky grid TOC breakpoint: `1280px` across CSS, HTML, and JS.
  - Zero frontend CDN dependencies, zero `!important` in `static/app.css`, zero inline `style=` in `templates/`.
  - Zero frontend evidence/status pill badges; typography, whitespace, source names, and vertical timelines convey hierarchy and multi-source merges.
  - Strip explicit internal references such as `entry_id` and `edition_id` from generated prose. Preserve standalone issue numbers such as `#123`.
  - Edition snapshots always include `feed_titles`, `distinct_feed_count`, `article_count`, `signal_score`, and `confidence_score`.
- **Security**: Never print or commit API keys. Reuse masked keys only for the same HTTP origin, including connection tests. `data/`, `config.json`, and `docker-compose.yml` are gitignored.

## Commands
```bash
uv sync --dev
uv run pytest -v
uv run python -m hansbrief serve
uv run python -m hansbrief sync [--feed-id ID] [--force]
uv run python -m hansbrief feeds list | add <url>
uv run python -m hansbrief opml import <file> | export <file>
uv run python -m hansbrief edition [--sync]
uv run python -m hansbrief backup ./data/backup.db
```
