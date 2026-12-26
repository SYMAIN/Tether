# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

**Set up once** (a venv, because `requirements.txt` pins the versions the VM runs; on Linux/macOS it's `.venv/bin/python`):
```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt -r requirements-dev.txt
```

**Run locally (dev/auth):**
```bash
.venv/Scripts/python main.py
```

**Run in Docker (production):**
```bash
docker-compose up --build -d
docker-compose logs -f tether
```

**Stop:**
```bash
docker-compose down
```

**Deploy to a cloud VM (Oracle Always Free):** see `DEPLOYMENT.md`.

**TEST_MODE** (fires all scheduled jobs 2 minutes after startup):
```
TEST_MODE=true  # set in .env
```

**Tests:**
```bash
.venv/Scripts/python -m pytest tests
```

## Architecture

Core bot in `main.py`; task lifecycle history in `ledger.py` (SQLite at `LEDGER_DB`, default `data/ledger.db`); Belki task import in `belki_import.py`. Google Calendar remains the scheduling source of truth — the ledger only records history (created/completed/pushed/kept/deleted/nag-ignored) for retrospective stats.

**Belki import** (`belki_import.py`, `@Tether sync belki [project]` + auto-sync at startup, every 30 min via the nag cycle, and 09:00):
Reads monthly task files from `BELKI_PATH/Data/YYYY-MM.md` (Obsidian vault mount, read-only). Tasks are checkbox blocks with indented `key:: value` fields; only tasks with `project::` are importable. `estimate::` is integer evenings; a task without one fills its whole week, and a future `due::` is kept as a fixed date. Sync is bidirectional: a task marked `- [x]` in Belki auto-completes and deletes its matching ⏰ calendar event (name match) — for **every** project in the queue — so finishing work in Belki is enough, no separate `@Tether completed` needed.

The task-card parser recognises a fixed key set (`_KNOWN_TASK_KEYS`: `estimate`/`est`, `due`, `project`, `description`, `id`, `priority`, `depends_on`, `status`, plus Belki's own `created`/`labels`/`completed`).

**Task short names** (`short::`, added 2026-10-06): optional override field. Every task gets a unique short handle (displayed as `[handle]` in task lines): if `short::` is present, use it; else for Belki tasks, derive from the middle segment of the `id::` (e.g. `task-endcard1-4h7m2q` → `endcard1`); ad-hoc Discord-only tasks have no handle. The handle is stored in `[TETHER_META]` as `short=`. Sync warns if two open cards share a handle. Any command accepts a handle as a target (`push endcard1 because ...`, `done [endcard1]`); exact handle match wins before title/project word matching. `short_names.py` provides pure helper functions for derivation and validation.

**Task dependencies** (`depends_on::`, added 2026-09-05): names one other task's `id::` as a prerequisite. `annotate_dependencies()` resolves this once per sync against the full cross-file task list and sets `t["blocked_by"]` to the prerequisite's dict while it's still open (not `- [x]`). A blocked task is invisible to both `allocate_evenings()`'s evening math (its evenings don't count as spendable, so a project isn't allocated capacity it can't use) and `importable()` (it's never scheduled) until the prerequisite is checked off — at which point the next sync picks it up automatically, no manual due:: juggling required. Blocked tasks are reported as `⛔ [project] name — waiting on "parent"` lines in the sync reply rather than silently vanishing from the queue. `depends_on::` naming itself or an id absent from every `Data/*.md` file is cleared and surfaced as a parser note instead of blocking forever. Deliberately single-hop only — the prerequisite's own `depends_on::` is never followed, so a mutual cycle (A on B, B on A) blocks both permanently; not detected, an accepted limitation given this is a scheduling guard, not a dependency graph. If `depends_on::` is added to a task *after* it was already imported (already has a ⏰ event), `sync()` clears that event too, via the same `delete_deadline` path `status:: parked` uses (added 2026-09-13, alongside the first real `depends_on::` pairing — `importable()`/`allocate_evenings()` only ever stop a *new* import, they never reach back and un-schedule an existing event, so without this a dependency added mid-flight would silently do nothing). Any **other** indented `key::` under an *open* task — e.g. a typo'd `deadline::` for `due::` — is surfaced as a "Parser notes (read, but ignored)" line in the sync reply instead of silently dropped (`_unknown_key_note`, added 2026-09-02 after `deadline:: 2026-09-12` looked applied but did nothing on 2026-09-01). Gated to open tasks so a typo on a closed card never nags forever, and suppressed inside a wrapped `description::` value (tracked via `last_field_key`) so quoted prose like this paragraph doesn't trip it. `parse_data_file`/`load_tasks` return a third value `notes`, kept separate from `skipped` (genuine parse failures) so "couldn't parse" stays honest.

**Task dismissal** (`status:: parked`, added 2026-09-13): marks a task Simon has deliberately abandoned but not done — the gap `complete` can't cover without corrupting the completion history, and that push/`keep` can't cover permanently since both only postpone nagging rather than stop it. Like a `depends_on::`-blocked task, a parked one is excluded from `allocate_evenings()`'s evening math and `importable()`'s scheduling, and reported as a `🅿️ [project] name — parked` line in the sync reply. Unlike a blocked task, `sync()` also actively clears an already-imported ⏰ event for a task that becomes parked mid-flight — matched by name against the current queue, same as the completion loop — via a new `delete_deadline` callback (`main.delete_calendar_event`, wired once in `run_belki_sync()`) so an already-nagging task actually stops. This records `deleted` in the ledger (through `delete_calendar_event` itself), never `completed`, so a parked task never counts as finished work. Removing `status:: parked` (or checking the task `- [x]`) lets the next sync pick it back up like any other task. Unrelated to `projects.md`'s own `status::` field (project-level `active`/non-`active` gating) — same key name, different card type and scope.

**Project-deadline scheduling** (replaced the single sticky `active_project` on 2026-07-30):
Several projects run at once. `BELKI_PATH/projects.md` is a registry of `- <name>` bullets with `due::` and `status::` fields (an entry only counts if it carries at least one — the file's own header uses markdown bullets to document the fields). Each week's `EVENINGS_PER_WEEK` evenings are split across projects by **deadline pressure**: a project's required rate is its open evenings over the weeks left until `due::`, apportioned by largest-remainder, capped at what it actually has left, with the remainder going round-robin to undeadlined projects longest-untouched-first. A slice smaller than the project's next task is rounded up to a spendable size — otherwise that project imports nothing every week while still consuming its share.

The split is **computed once and pinned** for the week (`allocation:<sunday>` in ledger state, holding both `alloc` and `spent`). Spend is recorded at import, never re-derived from the calendar: completing a task deletes its event, so a queue-derived figure would drop and immediately hand the freed evening to the next task. That treadmill is what made per-task due dates meaningless. Finishing early leaves the week clear; a new week (or an explicit `sync belki <name>`, which hands the whole week to one project) recomputes.

Known gap (deferred 2026-09-02): if the reconcile pass moves a task's `due::` out to a later week, the evenings it held stay counted in this week's pinned `spent` until the Sunday recompute — the week runs short in the meantime. A `sync belki --repin` command to force a mid-week recompute was considered and rejected as too much surface for a rare, self-healing case. The preferred fix if it recurs: decrement that project's pinned `spent` by the task's estimate at the point reconcile moves it out (not the completion treadmill — an explicit reschedule genuinely frees the evenings). Belki task `task-repinwk1-7h3nkz`.

**Per-evening due dates** (`_evening_due`, 2026-12-21): a packed task is due on its own evening, not the bucket's Sunday — tasks are laid end to end from the week's first open evening (Monday, or tomorrow mid-week), one evening per `estimate::`, capped at Sunday. Before this every task was due Sunday 23:59, so nothing nagged Mon–Sat and the whole unfinished week went overdue at once on Monday. `weekly_section()` and `@Tether next` also include overdue events now: `get_tether_deadlines()` starts at now, so they used to say "queue is empty" while the nag loop was still chasing overdue tasks.

A `due::` reconcile that reverses a same-day "due today" alert says so explicitly (`🔄 ... due moved to X — reverses today's due-today alert, that one's now stale`) instead of reading as a routine update — added 2026-09-13 after `task-postg2ap-3hnvkz` was told "due today" at 09:00 by `morning_briefing()`, then had its `due::` edited via `/update` and got silently moved to a date a week out at 20:00 the same day, with nothing connecting the two DMs. Detected by comparing the reconciled event's *current* due date (`cur_due`) against `today` — if they match, the event was due today right up until this edit.

Every imported event is stamped with the Belki task's `id::` as `belki_id` in `[TETHER_META]`. On each sync, any active-project task whose `id::` already matches a tracked event is reconciled by id (not name): a rename, a `description::` edit, or a due date that's newly gone fixed updates that event in place (`update_deadline_content`) instead of leaving the old event orphaned and importing a duplicate under the new name. A tracked `belki_id` that no longer appears anywhere in Belki (deleted outright, not checked off) is never auto-removed — just flagged in the sync reply for manual review, since a missing line is too ambiguous a signal to delete on.

Events created before `belki_id` tracking existed (pre-2026-07-07) carry no id at all, so the id lookup can never find them. Before the id-reconcile pass, a backfill step name-matches any such legacy event against a currently-untracked task's current title and stamps its `belki_id`/`estimate` in place — closing the gap prospectively for the *next* edit. It cannot recover an event that's already orphaned (title no longer matches anything current) — those need manual cleanup.

**Request flow:**
1. Discord `on_message` fires when bot is `@mentioned`
2. `parse_intent_with_fallback()` sends the message to Gemini to produce a structured JSON command (schema defined in `INTENT_PARSER_PROMPT`)
3. High-confidence intents with known actions (`push`, `complete`, `keep`, `next`, `query`, `list`) are handled directly in Python
4. Everything else passes to a stateful Gemini chat session (`get_scheduler_chat`) which has tool access to the calendar functions

**Two separate Gemini roles:**
- **Intent parser** — stateless, one-shot call, returns structured JSON. Uses `INTENT_PARSER_PROMPT` (defined inline in `main.py`).
- **Scheduler session** — stateful multi-turn chat, has function-calling tools, uses `agent.md` as its system prompt.

**State in Calendar event descriptions:**
Tasks store metadata in a `[TETHER_META]` block embedded in the Google Calendar event description. `parse_meta()` / `build_meta()` handle serialization. Fields: `pushes`, `created_at`, `last_modified`, `origin`, `nag_ignored`, `last_push_reason`, plus `estimate`, `belki_id`, `project`, `priority` and `short` on Belki-imported events. Below the block come an `Originally due:` line and the card's text; to change the block, use `restamp()`, which keeps both. Events predating a field carry none; the reconcile pass in `belki_import.sync()` stamps `belki_id`/`project`/`priority` onto them in place (`needs_id` / `needs_project` / `priority_changed`) the first time their title still matches a live Belki task.

**Nag loop** (`send_overdue_nag`, runs every 30 min):
- **Pace** (`_nag_round_due`, 2026-12-26): every run syncs Belki, but only some send a round of reminders — the first two (`NAG_QUICK_ROUNDS`), then one every two hours (`NAG_GAP`). A task that hasn't been in a round yet goes out on the next run. The count restarts at midnight and when the process starts.
- Tracks `unacknowledged_overdue` (in-memory set of event IDs) across the session
- `midnight_nag_persist()` writes `nag_ignored` counts back into calendar metadata at midnight and resets the counter
- Nag pressure itself is priority-blind: every overdue event nags at the same cadence regardless of `priority_score` — that score only affects ranking (e.g. the morning briefing's "next up" pick), never whether/how loud something nags.
- Nothing in the nag/sync path calls Gemini — `run_belki_sync()` is pure Python (file parsing + calendar CRUD). Only reactive `@Tether` messages and the scheduler chat touch the Gemini API, so nag frequency cannot exhaust its quota.
- **Quiet hours** (2026-08-12): between `NIGHT_START_HOUR`/`NIGHT_END_HOUR` (23:00-08:00 Toronto, `main.py`) a round only goes out on the top of the hour.
- **`keep` actually suppresses nagging now.** Before 2026-08-11, `handle_keep()` discarded the event from `unacknowledged_overdue`, but `send_overdue_nag()` unconditionally re-added every currently-overdue event on its very next cycle — so the discard was wiped out within 30 minutes and push/complete were the only things that ever stopped the nagging, despite `keep` existing specifically to be a third option. Fixed with `kept_today` (in-memory set): `send_overdue_nag()` skips re-adding any event in it, `handle_keep()` adds to it, and `midnight_nag_persist()` (plus `on_ready()` on a fresh process start) clears it — so a kept task goes quiet for the rest of the day and resumes normal pressure tomorrow if still unresolved, rather than either nagging forever or going silent permanently.
- **Nag embeds with buttons** (added 2026-10-06): a round is one message per overdue task (up to 10, the rest in one text line), each an embed; the round's header is the text of the first one. Each embed shows priority, due date, project, and pressure; includes persistent `Done` / `Keep` / `Push` buttons. Buttons are registered via `TaskActionButton` in `bot.add_dynamic_items` on startup and persist across restarts. Only `DISCORD_USER_ID` may press buttons. Buttons and text commands (`@Tether done`, `@Tether keep`, `@Tether push`) share the same handlers (`do_complete`, `do_keep`, `do_push`).

**Priority engine** (`priority_score`, `rank_deadlines`, `priority_reason`):
Scores tasks by `days_until - (weight * 2) - (pushes * 1.5)`. For Belki-imported tasks, `weight` comes from the task's own `priority::` tag (`ledger.belki_priority_weight`, P1=4 .. P4=1) — the user's explicit call on urgency, which takes precedence. Only ad-hoc (non-Belki) tasks, which carry no `priority::`, fall back to `weight = infer_complexity(title)` (keyword-guessed from three keyword lists in `ledger.py`). Before 2026-08-11, Belki's `priority::` was parsed on import and silently discarded — every task's urgency was keyword-guessed from its title regardless of its actual tag, so e.g. a P4 task whose title happened to contain "build"/"project"/"app"/etc. outranked a P2 task that didn't.

**Model fallback chain:** `gemini-2.5-flash → gemini-2.5-flash-lite → gemini-3.8-flash` (`gemini-2.0-flash` was retired 2026-11-15). `gemini-2.5-pro` was dropped 2026-08-11 after Google returned `404 NOT_FOUND` ("no longer available to new users") for it — since it led the list, every call hit that 404 on the very first attempt. `parse_intent_with_fallback`/`send_with_fallback` used to only retry on a fixed allowlist of error substrings (`503`/`429`/`RESOURCE_EXHAUSTED`/etc.), which didn't include `404`/`NOT_FOUND`, so the failure was fatal on the spot instead of falling through to a working model — this is what broke `@Tether` commands (including pushes) until fixed. Both now retry on any exception across the whole model list, matching the pattern already used by the push-date-picker Gemini call.

## Environment Variables

```env
GEMINI_API_KEY=
DISCORD_BOT_TOKEN=
DISCORD_USER_ID=
MORNING_BRIEFING_ENABLED=true   # optional, defaults true
TEST_MODE=false                 # optional, defaults false
EVENINGS_PER_WEEK=7             # optional, weekly capacity split across projects
BELKI_PATH=/app/belki           # optional, Belki vault mount
LEDGER_DB=data/ledger.db        # optional, SQLite ledger path
```

## Required Files (not in git)

- `.env` — environment variables
- `credentials.json` — Google OAuth2 desktop app credentials
- `token.json` — OAuth2 token (generated on first local run; mounted into Docker)

## Scheduled Jobs (production schedule, America/Toronto)

| Job | Schedule |
|-----|----------|
| `send_overdue_nag` | Every 30 min |
| `midnight_nag_persist` | 00:00 daily |
| `run_morning_jobs` | 09:00 Mon–Sat |
| `run_sunday_morning` | Sunday 09:00 (the briefing plus the week ahead) |
| `upcoming_heads_up_job` | 18:00 daily |
| `eod_sweep` | 22:00 daily |
| `weekly_queue_summary` | Sunday 09:00, only when `MORNING_BRIEFING_ENABLED=false` |

## Key Invariants

- Tether-managed events always have the `⏰` prefix (`DEADLINE_PREFIX`). Fixed user events must never be touched.
- Pushes require a reason (`push_reason` must be non-null) — `validate_push_command` enforces this. The reason's *content* is never judged (deliberately — see `apply_push_runway_cap`'s docstring for why text-similarity/AI-graded excuse checks were rejected). Instead, repeated pushes on the same task buy less runway each time, content-blind: push 1 is unrestricted, push 2 caps at `today+3` days, push 3+ caps at `today+1` day (`PUSH_RUNWAY_CAP_DAYS`/`PUSH_RUNWAY_FLOOR_DAYS`, applied in `handle_push_with_reason` after `resolve_push_date`). Pushing is never blocked outright — only `complete`/`delete` are hard actions — consistent with "missed deadlines are never auto-moved."
- Midnight `T00:00:00` times are hard-overridden to `T23:59:00` in `create_calendar_event` to prevent Gemini from assigning midnight deadlines.
- `pending_clarifications` dict tracks users mid-clarification flow; their next message bypasses the intent parser and routes directly to the scheduler session.
