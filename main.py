import os
import time
import asyncio
import json
import datetime
import random
import discord
import pytz
import re
from google import genai
from google.genai import types
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

import belki_import
import display
import ledger
from ledger import clean_name, infer_complexity, complexity_label, belki_priority_weight
from short_names import derive_short, normalize_query, button_custom_id

# --- CONFIG ---
SCOPES = ["https://www.googleapis.com/auth/calendar"]
DEADLINE_PREFIX = "⏰"
TORONTO_TZ = pytz.timezone("America/Toronto")
DISCORD_USER_ID = int(os.environ.get("DISCORD_USER_ID"))
LOG_FILE = "tether.log"

# gemini-2.5-pro dropped 2026-08-11: Google now returns 404 NOT_FOUND
# ("no longer available to new users") for it. Since it always led this
# list, every fallback loop hit that 404 on the very first attempt — see
# the broadened except below for why that used to be fatal instead of
# falling through to flash.
MODELS = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    # gemini-2.0-flash dropped 2026-11-15: 404 "no longer available". It was
    # the last entry, so its 404 was the only error that ever got logged,
    # masking why the earlier models failed.
    "gemini-3.8-flash",
]

CONFIDENCE_THRESHOLD = 0.7
LOG_RETENTION_DAYS = 30
MORNING_BRIEFING_ENABLED = (
    os.environ.get("MORNING_BRIEFING_ENABLED", "true").lower() == "true"
)
TEST_MODE = os.environ.get("TEST_MODE", "false").lower() == "true"

# --- NAG STATE (in-memory, per session) ---
unacknowledged_overdue: set[str] = set()
nag_count: int = 0
task_nag_counts: dict[str, int] = {}
last_nag_at: datetime.datetime | None = None
# Event IDs "kept" today — send_overdue_nag skips them until midnight_nag_persist
# clears this, so `keep` actually suppresses nagging instead of being silently
# re-added on the very next cycle (see the 2026-08-11 decision on this).
kept_today: set[str] = set()
_started: bool = False


# --- META ---
def parse_meta(event: dict) -> dict:
    desc = event.get("description", "") or ""
    meta = {
        "pushes": 0,
        "created_at": "",
        "last_modified": "",
        "origin": "normal",
        "nag_ignored": 0,
        "last_push_reason": "",
    }
    match = re.search(r"\[TETHER_META\](.*?)(\[|$)", desc, re.DOTALL)
    if not match:
        return meta
    # Only real meta keys (lowercase/underscore, `=` immediately after). The
    # block has no closing tag, so the regex above can over-capture into an
    # appended `Originally due:` line and the task description — and a
    # description that's one long line with an `=` in it (a JS/TS snippet,
    # say) used to land as a bogus key here, then blow up build_meta(**meta)
    # on the next reconcile. Guarding the key shape drops that noise.
    for line in match.group(1).strip().splitlines():
        m = re.match(r"([a-z_]+)=(.*)$", line)
        if m:
            meta[m.group(1)] = m.group(2).strip()
    meta["pushes"] = int(meta.get("pushes", 0))
    meta["nag_ignored"] = int(meta.get("nag_ignored", 0))
    return meta


def build_meta(
    pushes=0,
    created_at=None,
    last_modified=None,
    origin="normal",
    nag_ignored=0,
    last_push_reason="",
    estimate="",
    belki_id="",
    project="",
    priority="",
    short="",
    **_ignored,  # tolerate a stray key from a previously-corrupted meta block
                 # rather than raising mid-reconcile (parse_meta now filters,
                 # but events written before that fix may still carry one)
) -> str:
    today = datetime.datetime.now(TORONTO_TZ).strftime("%Y-%m-%d")
    meta = (
        f"[TETHER_META]\n"
        f"pushes={pushes}\n"
        f"created_at={created_at or today}\n"
        f"last_modified={last_modified or today}\n"
        f"origin={origin}\n"
        f"nag_ignored={nag_ignored}\n"
        f"last_push_reason={last_push_reason}\n"
    )
    if estimate not in ("", None):
        meta += f"estimate={estimate}\n"
    if belki_id not in ("", None):
        meta += f"belki_id={belki_id}\n"
    # The queue spans several projects at once, so an event has to say which
    # one it belongs to — for grouping in the summaries, and so completing it
    # can be attributed to that project's velocity.
    if project not in ("", None):
        meta += f"project={project}\n"
    # Belki's own priority:: tag (P1-P4) — used by priority_score() in place
    # of the keyword-guessed complexity so a user-tagged P4 can't out-rank a
    # P2 just because its title happens to match a complexity keyword.
    if priority not in ("", None):
        meta += f"priority={priority}\n"
    # Optional Belki short:: override for the [handle] shown in DMs. Absent →
    # the handle is derived from belki_id at display time (event_short()).
    if short not in ("", None):
        meta += f"short={short}\n"
    return meta


def restamp(event: dict, meta: dict, due: str) -> str:
    """The event's description with a new [TETHER_META] block and its text kept.

    The Belki card's text sits below the "Originally due:" line. The midnight job
    and every push used to rebuild the description without it, so the next sync
    put it back, counted that as an edit and sent a DM about nothing. A hand-made
    ⏰ event has no such line: its whole description is the text, and no sync
    would ever restore it (fixed 2026-12-26).
    """
    desc = event.get("description") or ""
    m = re.search(r"Originally due: (\d{4}-\d{2}-\d{2})(.*)", desc, re.DOTALL)
    if m:
        due, text = m.groups()
    else:
        text = f"\n\n{desc}" if desc and "[TETHER_META]" not in desc else ""
    return f"{build_meta(**meta)}\nOriginally due: {due}{text}"


def log(entry: str):
    # encoding is explicit everywhere in this file: the log carries the emoji
    # from every DM (⏰ 📅 ✅ 🔧), so on a host whose default isn't UTF-8 —
    # Windows is cp1252 — both writing and reading it raise. The container is
    # UTF-8 so this never bites in production, only when running locally.
    timestamp = datetime.datetime.now(TORONTO_TZ).strftime("%Y-%m-%d %H:%M")
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"[{timestamp}] {entry}\n")


def trim_log():
    if not os.path.exists(LOG_FILE):
        return
    cutoff = (
        datetime.datetime.now(TORONTO_TZ) - datetime.timedelta(days=LOG_RETENTION_DAYS)
    ).strftime("%Y-%m-%d")
    with open(LOG_FILE, "r", encoding="utf-8") as f:
        lines = f.readlines()
    kept = [l for l in lines if not l.startswith("[") or l[1:11] >= cutoff]
    with open(LOG_FILE, "w", encoding="utf-8") as f:
        f.writelines(kept)


# --- CALENDAR SETUP ---
def get_calendar_service():
    creds = None
    if os.path.exists("token.json"):
        creds = Credentials.from_authorized_user_file("token.json", SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
            with open("token.json", "w", encoding="utf-8") as token:
                token.write(creds.to_json())
        else:
            raise Exception("No valid credentials.")
    return build("calendar", "v3", credentials=creds)


_service = None
_service_built_at = 0.0
# The cached httplib2 connection goes stale on the idle VM (every call then
# raises [Errno 32] Broken pipe). Only run_belki_sync had a retry, so reactive
# commands like "next task?" failed until the next nag cycle reset it. Rebuilding
# after a short TTL covers every caller; the nag/briefing cadence is far longer
# than this, so each job still gets a fresh connection.
SERVICE_TTL_SECONDS = 120


def get_service():
    # Lazy init: module-level init crashed the bot before Discord connected
    # when credentials were missing, and cached a service that outlived token
    # expiry (see 462dded).
    global _service, _service_built_at
    if _service is None or time.time() - _service_built_at > SERVICE_TTL_SECONDS:
        _service = get_calendar_service()
        _service_built_at = time.time()
    return _service


ledger.init_db()


# --- CALENDAR TOOLS ---
def _insert_deadline(
    summary: str,
    start_time: str,
    end_time: str,
    origin: str = "normal",
    estimate: int | None = None,
    body_text: str | None = None,
    project: str | None = None,
    belki_id: str | None = None,
    priority: str | None = None,
    short: str | None = None,
):
    """Internal insert used by both the Gemini tool and the Belki import."""
    # Hard override: Gemini sometimes passes midnight — force to 23:59
    if "T00:00:00" in start_time:
        date_part = start_time[:10]
        start_time = f"{date_part}T23:59:00"
        end_time = f"{date_part}T23:59:00"
    meta = build_meta(
        origin=origin,
        estimate=estimate if estimate is not None else "",
        belki_id=belki_id or "",
        project=project or "",
        priority=priority or "",
        short=short or "",
    )
    due_date = start_time[:10]
    description = f"{meta}\nOriginally due: {due_date}"
    if body_text:
        description += f"\n\n{body_text}"
    event = {
        "summary": summary,
        "description": description,
        "start": {"dateTime": start_time, "timeZone": "America/Toronto"},
        "end": {"dateTime": end_time, "timeZone": "America/Toronto"},
        "colorId": "5",
    }
    created = get_service().events().insert(calendarId="primary", body=event).execute()
    ledger.record_created(created, origin=origin, estimate=estimate, project=project)
    return created


def create_calendar_event(
    summary: str, start_time: str, end_time: str, origin: str = "normal"
):
    """Creates a calendar event. Times must be ISO format (YYYY-MM-DDTHH:MM:SS)."""
    return _insert_deadline(summary, start_time, end_time, origin=origin)


def update_event_meta(event_id: str, pushes: int):
    """Increments push count and updates last_modified on a Tether event."""
    event = get_service().events().get(calendarId="primary", eventId=event_id).execute()
    meta = parse_meta(event)
    meta["pushes"] = pushes
    meta["last_modified"] = datetime.datetime.now(TORONTO_TZ).strftime("%Y-%m-%d")
    event["description"] = restamp(event, meta, event["start"]["dateTime"][:10])
    get_service().events().update(
        calendarId="primary", eventId=event_id, body=event
    ).execute()
    return {"status": "updated", "pushes": pushes}


def update_deadline_content(
    event_id: str,
    summary: str,
    due_date: str,
    body_text: str | None,
    estimate: int | None,
    belki_id: str | None = None,
    project: str | None = None,
    priority: str | None = None,
    short: str | None = None,
):
    """Updates title/description/due date of a belki-tracked event in place.

    Used when a Belki task is renamed or edited rather than recreated, so the
    same calendar event (and its push history / belki_id) carries forward
    instead of leaving an orphaned event behind and importing a duplicate.

    belki_id: stamps the id when the event doesn't already carry one — used
    to backfill legacy (pre-belki_id) events so future edits can reconcile
    against them instead of orphaning. parse_meta() already preserves an
    existing belki_id line through the round-trip; this only matters for
    events that don't have one yet.
    """
    event = get_service().events().get(calendarId="primary", eventId=event_id).execute()
    meta = parse_meta(event)
    desc = event.get("description", "") or ""
    orig_match = re.search(r"Originally due: (\d{4}-\d{2}-\d{2})", desc)
    original_due = orig_match.group(1) if orig_match else due_date

    meta["last_modified"] = datetime.datetime.now(TORONTO_TZ).strftime("%Y-%m-%d")
    if estimate is not None:
        meta["estimate"] = estimate
    if belki_id:
        meta["belki_id"] = belki_id
    if project:
        meta["project"] = project
    if priority:
        meta["priority"] = priority
    # Unconditional (unlike the fields above): reconcile calls this when a
    # card's short:: was *removed*, and an empty value is how build_meta drops
    # the line so the handle falls back to the derived one.
    meta["short"] = short or ""

    description = build_meta(**meta)
    description += f"\nOriginally due: {original_due}"
    if body_text:
        description += f"\n\n{body_text}"

    event["summary"] = summary
    event["description"] = description
    event["start"] = {"dateTime": f"{due_date}T23:59:00", "timeZone": "America/Toronto"}
    event["end"] = {"dateTime": f"{due_date}T23:59:00", "timeZone": "America/Toronto"}
    get_service().events().update(
        calendarId="primary", eventId=event_id, body=event
    ).execute()
    return {"status": "updated", "event_id": event_id}


def delete_calendar_event(event_id: str):
    """Deletes a calendar event by its event ID."""
    try:
        event = get_service().events().get(calendarId="primary", eventId=event_id).execute()
    except Exception:
        event = None
    get_service().events().delete(calendarId="primary", eventId=event_id).execute()
    if event:
        ledger.record_deleted(event)
    return {"status": "deleted", "event_id": event_id}


def list_upcoming_events(max_results: int = 20):
    """Returns upcoming events to check the queue and find free slots."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    result = (
        get_service().events()
        .list(
            calendarId="primary",
            timeMin=now,
            maxResults=max_results,
            singleEvents=True,
            orderBy="startTime",
            timeZone="America/Toronto",
        )
        .execute()
    )
    return result.get("items", [])


TETHER_DEADLINE_WINDOW_DAYS = 400


def get_tether_deadlines():
    """Returns Tether-managed ⏰ deadline events from now out to
    TETHER_DEADLINE_WINDOW_DAYS.

    Paginated over the whole window rather than taking the first 50 upcoming
    events: the calendar carries a daily recurring event, so `singleEvents`
    expansion buries every Tether deadline more than ~6 weeks out past a
    50-event cap. When that happened, the queue-derived dedup in
    belki_import.sync() (both the name lookup and the belki_id lookup are
    built from this list) never saw the event, so a Belki task with a far
    `due::` — e.g. 2026-12-01 — re-imported on every 30-min nag cycle,
    piling up duplicates (fixed 2026-09-02; task-oracin87 hit exactly this).

    Residual gap: a Belki `due::` more than TETHER_DEADLINE_WINDOW_DAYS out
    is still invisible here and would loop the same way. 400 days keeps the
    per-sync cost to ~2 pages against the recurring-event volume.
    """
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    horizon = (now_utc + datetime.timedelta(days=TETHER_DEADLINE_WINDOW_DAYS)).isoformat()
    items = []
    page_token = None
    while True:
        params = dict(
            calendarId="primary",
            timeMin=now_utc.isoformat(),
            timeMax=horizon,
            maxResults=250,
            singleEvents=True,
            orderBy="startTime",
            timeZone="America/Toronto",
        )
        if page_token:
            params["pageToken"] = page_token
        result = get_service().events().list(**params).execute()
        items.extend(result.get("items", []))
        page_token = result.get("nextPageToken")
        if not page_token:
            break
    return [
        e for e in items if e.get("summary", "").startswith(DEADLINE_PREFIX)
    ]


def get_events_in_window(hours_from_now: int):
    """Returns Tether deadlines within the next N hours."""
    now = datetime.datetime.now(TORONTO_TZ)
    cutoff = now + datetime.timedelta(hours=hours_from_now)
    deadlines = []
    for e in get_tether_deadlines():
        start_str = e.get("start", {}).get("dateTime")
        if not start_str:
            continue
        start = datetime.datetime.fromisoformat(start_str)
        if start.tzinfo is None:
            start = TORONTO_TZ.localize(start)
        if now <= start <= cutoff:
            deadlines.append(e)
    return deadlines


def get_overdue_tether_events():
    """Returns all past-due Tether deadlines using pagination to avoid maxResults crowding."""
    now_utc = datetime.datetime.now(datetime.timezone.utc).isoformat()
    forty_five_days_ago = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=45)
    ).isoformat()
    all_items = []
    page_token = None
    while True:
        params = dict(
            calendarId="primary",
            timeMin=forty_five_days_ago,
            timeMax=now_utc,
            maxResults=250,
            singleEvents=True,
            orderBy="startTime",
        )
        if page_token:
            params["pageToken"] = page_token
        result = get_service().events().list(**params).execute()
        all_items.extend(result.get("items", []))
        page_token = result.get("nextPageToken")
        if not page_token:
            break
    overdue = []
    for e in all_items:
        if not e.get("summary", "").startswith(DEADLINE_PREFIX):
            continue
        if e.get("end", {}).get("dateTime"):
            overdue.append(e)
    return overdue


def complete_task(event_id: str):
    """Marks a Tether deadline as done and signals the queue to advance."""
    try:
        event = get_service().events().get(calendarId="primary", eventId=event_id).execute()
    except Exception:
        event = None
    get_service().events().delete(calendarId="primary", eventId=event_id).execute()
    if event:
        ledger.record_completed(event)
    remaining = get_tether_deadlines()
    return {
        "status": "completed",
        "event_id": event_id,
        "remaining_queue": [
            {"id": e["id"], "summary": e["summary"], "due": e["start"]["dateTime"]}
            for e in remaining
        ],
    }


def task_matches(query: str, event: dict) -> bool:
    name = (
        event.get("summary", "")
        .replace(DEADLINE_PREFIX, "")
        .replace("— DUE", "")
        .strip()
        .lower()
    )
    # Also match against the project tag, so a task can be referenced by its
    # project ("push job search ...") and not only by words that literally
    # appear in the title. The project name isn't in the summary — it lives
    # in the [TETHER_META] block — so a user who thinks of a task by which
    # project it belongs to otherwise gets "no task matching" every time.
    project = (parse_meta(event).get("project") or "").strip().lower()
    haystack = f"{name} {project}".strip()
    q = query.lower().strip()
    if not q:
        # An empty query must never match — all() over zero words is
        # vacuously true and would match every event.
        return False
    return q == name or all(
        re.search(r"\b" + re.escape(word) + r"\b", haystack) for word in q.split()
    )


def event_short(event: dict) -> str | None:
    meta = parse_meta(event)
    return derive_short(meta.get("belki_id"), meta.get("short"))


def task_label(event: dict) -> str:
    """`[endcard1] End card: …` — the handle Simon can type back verbatim."""
    name = clean_name(event.get("summary", ""))
    short = event_short(event)
    return f"[{short}] {name}" if short else name


def resolve_task(query: str, events: list[dict]) -> list[dict]:
    # Exact short-name hit wins outright: the whole point of a handle is that
    # it names one task even when a project has 17 open cards and the
    # project-word match below would return "Multiple matches".
    q = normalize_query(query)
    exact = [e for e in events if q and event_short(e) == q]
    if exact:
        return exact
    return [e for e in events if task_matches(query, e)]


# --- PRIORITY ENGINE ---
# Complexity keyword lists and infer_complexity/complexity_label/clean_name
# live in ledger.py (shared with test_jobs.py).
# Multiplier on the urgency weight in priority_score (raised 2 -> 5 on
# 2026-10-06): at ×2 an overdue P4 (days_until clamps to 0) still out-ranked a
# P2 due in 6 days, since 0 - 1*2 beats 6 - 3*2. At ×5 a P2 (weight 3)
# out-ranks a P4 (weight 1) unless the P4 is due ~10+ days sooner. Lower score
# is more urgent — rank_deadlines sorts ascending, and that stays.
PRIORITY_WEIGHT_FACTOR = 5


def priority_score(event: dict) -> float:
    today = datetime.datetime.now(TORONTO_TZ).date()
    meta = parse_meta(event)
    pushes = meta["pushes"]
    due_str = event.get("start", {}).get("dateTime", "")[:10]
    try:
        due_date = datetime.date.fromisoformat(due_str)
        days_until = max((due_date - today).days, 0)
    except ValueError:
        days_until = 999
    # A Belki priority:: tag is the user's own call on urgency and takes
    # precedence over the keyword-guessed complexity — otherwise a P4 task
    # whose title happens to contain "build"/"project"/etc. ranks as urgent
    # as a P2, which is exactly backwards. Ad-hoc (non-Belki) tasks carry no
    # priority:: and keep using the keyword guess.
    weight = belki_priority_weight(meta.get("priority"))
    if weight is None:
        name = (
            event.get("summary", "")
            .replace(DEADLINE_PREFIX, "")
            .replace("— DUE", "")
            .strip()
        )
        weight = infer_complexity(name)
    return days_until - (weight * PRIORITY_WEIGHT_FACTOR) - (pushes * 1.5)


def rank_deadlines(deadlines: list) -> list:
    return sorted(deadlines, key=priority_score)


def priority_reason(event: dict) -> str:
    today = datetime.datetime.now(TORONTO_TZ).date()
    meta = parse_meta(event)
    pushes = meta["pushes"]
    due_str = event.get("start", {}).get("dateTime", "")[:10]
    try:
        due_date = datetime.date.fromisoformat(due_str)
        days_until = (due_date - today).days
    except ValueError:
        days_until = 999
    weight = belki_priority_weight(meta.get("priority"))
    if weight is not None:
        label = f"priority {meta['priority'].strip().upper()}"
    else:
        complexity = infer_complexity(
            event.get("summary", "")
            .replace(DEADLINE_PREFIX, "")
            .replace("— DUE", "")
            .strip()
        )
        label = complexity_label(complexity)
    parts = []
    if days_until <= 2:
        parts.append("due very soon")
    elif days_until <= 7:
        parts.append(f"due in {days_until} days")
    else:
        parts.append(f"due {due_str}")
    parts.append(label)
    if pushes > 0:
        parts.append(f"pushed {pushes}×")
    return ", ".join(parts)


# --- NAG WORDING ENGINE ---
# Each tier is a pool, not a single line — a task stuck at the top tier for
# hours (the normal case once pushes/ignores climb past 6) used to repeat the
# exact same sentence every 30 minutes. random.choice() keeps the pressure
# but stops the wording from going numb. Tone stays confrontational, never
# encouraging, per the "accountability over motivation" decision — vary the
# words, not the attitude.
_NAG_TIER_0 = [
    "⚠️ **{name}** wasn't completed{orig_str}. Keep or push back? (`@Tether push {ref} because <reason>` — I'll pick the date)",
    "⚠️ **{name}** is now overdue{orig_str}. Tell me it's staying or tell me why it's moving. (`@Tether push {ref} because <reason>`)",
    "⚠️ **{name}** — the date passed. Keep or push back?",
]

_NAG_TIER_LOW = [
    "⚠️ **{name}** is still sitting there{orig_str}.{reason_str} You haven't responded. Keep or push back?",
    "⚠️ **{name}** — no response yet{orig_str}.{reason_str} Still your call: keep it or push it.",
    "⚠️ **{name}** hasn't moved{orig_str}.{reason_str} Say something — keep or push back?",
]

_NAG_TIER_MID = [
    "🔴 **{name}** — this has slipped {pushes} time(s) and you've ignored {ignored} reminder(s){orig_str}.{reason_str} What's actually blocking you? Keep or push back.",
    "🔴 **{name}** — {ignored} reminder(s) in and still nothing{orig_str}.{reason_str} What's the actual holdup? Keep or push back.",
    "🔴 **{name}** — {pushes} slip(s), {ignored} ignored{orig_str}.{reason_str} Something's blocking this. Name it or move it.",
    "🔴 **{name}** — the silence is its own answer{orig_str}.{reason_str} What's blocking you? Keep or push back.",
]

_NAG_TIER_HIGH = [
    "🔴 **{name}** — still here. Still overdue. You've deferred this {pushes} times{orig_str}.{reason_str} Either commit to a date or delete it. Don't ghost me.",
    "🔴 **{name}** — {pushes} deferrals and counting{orig_str}.{reason_str} Commit to a real date or kill it. Don't just let it sit.",
    "🔴 **{name}** — this is the same conversation as last time{orig_str}.{reason_str} Pick one: do it, push it with a reason, or delete it.",
    "🔴 **{name}** — still unresolved{orig_str}.{reason_str} I'm not going to stop asking. Give me a date or give me a reason it's dead.",
]

_NAG_TIER_MAX = [
    "🚨 **{name}** — {pushes} pushes. {ignored} ignored reminders{orig_str}.{reason_str} This task has been rotting. You either do it tonight or you tell me why. I'm not stopping.",
    "🚨 **{name}** — {ignored} ignored reminders and {pushes} pushes{orig_str}.{reason_str} This isn't going away because you're not answering. Tonight, or tell me why.",
    "🚨 **{name}** — {ignored} reminder(s) deep{orig_str}.{reason_str} You can't outlast me on this one specifically. Do it or push it with a real reason.",
    "🚨 **{name}** — rotting at {ignored} ignored, {pushes} pushed{orig_str}.{reason_str} Silence isn't an answer I accept. Tonight or a reason.",
    "🚨 **{name}** — this has been sitting for {ignored} reminder(s) straight{orig_str}.{reason_str} Either it happens tonight or you tell me what's actually stopping it.",
]


def nag_message(event: dict, session_nag_count: int) -> str:
    meta = parse_meta(event)
    pushes = meta["pushes"]
    nag_ignored = meta.get("nag_ignored", 0)
    name = task_label(event)
    desc = event.get("description", "") or ""
    orig_match = re.search(r"Originally due: (\d{4}-\d{2}-\d{2})", desc)
    orig_str = (
        f" (originally due {orig_match.group(1)})" if orig_match and pushes > 0 else ""
    )
    last_reason = meta.get("last_push_reason", "")
    reason_str = f' Last reason: "{last_reason}".' if last_reason else ""
    ignored = nag_ignored + session_nag_count
    total_pressure = pushes + ignored

    if total_pressure == 0:
        pool = _NAG_TIER_0
    elif total_pressure <= 2:
        pool = _NAG_TIER_LOW
    elif total_pressure <= 4:
        pool = _NAG_TIER_MID
    elif total_pressure <= 6:
        pool = _NAG_TIER_HIGH
    else:
        pool = _NAG_TIER_MAX

    template = random.choice(pool)
    ref = event_short(event) or clean_name(event.get("summary", ""))
    return template.format(
        name=name, ref=ref, orig_str=orig_str, reason_str=reason_str, pushes=pushes, ignored=ignored
    )


_NAG_HEADER_MAX = [
    "📋 **Reminder #{n}. You can't outlast me.**\n",
    "📋 **Reminder #{n}. Still here.**\n",
    "📋 **Reminder #{n}. This isn't going away.**\n",
    "📋 **#{n}. Same list, still unresolved.**\n",
    "📋 **Reminder #{n}. Answer or resolve it.**\n",
]


def nag_summary_header(nag_count: int) -> str:
    if nag_count == 0:
        return "📋 **Overdue tasks — respond to each one.**\n"
    elif nag_count == 1:
        return "📋 **Still waiting on these. No response yet.**\n"
    elif nag_count == 2:
        return "📋 **Over two hours in. These are still unacknowledged.**\n"
    else:
        return random.choice(_NAG_HEADER_MAX).format(n=nag_count + 1)


# --- INTENT PARSER ---
# Pin v1beta: system_instruction / function-calling tools are rejected on the
# SDK's newer default (v1) with 400 "Developer instruction is not enabled".
gemini_client = genai.Client(
    api_key=os.environ.get("GEMINI_API_KEY"),
    http_options=types.HttpOptions(api_version="v1beta"),
)

with open("agent.md", "r", encoding="utf-8") as f:
    AGENT_INSTRUCTIONS = f.read()

INTENT_PARSER_PROMPT = f"""You are an intent parser for a personal scheduling agent called Tether.
Convert the user's message into a structured JSON command. Output ONLY the JSON object — no preamble, no markdown fences.

Schema:
{{
  "action": "schedule" | "push" | "complete" | "delete" | "list" | "next" | "query" | "keep" | "sync" | "clarify",
  "task_title": string | null,
  "urgency": "normal" | "asap",
  "target_date": "YYYY-MM-DD" | null,
  "delta_days": integer | null,
  "push_reason": string | null,
  "confidence": float (0.0–1.0),
  "needs_clarification": boolean,
  "clarification_question": string | null
}}

Rules:
- action "schedule": user wants to add a task with a deadline
- action "push": user wants to delay a task. push_reason is the key field. target_date is optional — capture it if the user provides one, otherwise leave null and Tether will pick a date automatically
- action "complete": user says they finished something
- action "delete": user wants to remove a task without marking it complete
- action "query": user asks about an existing task's deadline
- action "next": user asks what to work on next
- action "list": user wants to see the queue
- action "keep": user says keep, it's staying, I'll do it — acknowledges an overdue task without pushing
- action "sync": user asks to sync/import tasks from Belki (e.g. "sync belki"). task_title = the project name if the user names one, else null
- action "clarify": ONLY when you cannot determine action or task with confidence >= {CONFIDENCE_THRESHOLD}
- task_title: if the user writes a short handle like "endcard1" or "[endcard1]", return it verbatim as task_title (without brackets)
- push_reason: extract any reason or explanation the user gives for pushing — from "because <reason>", "since <reason>", or any explanation in the message. null if no reason given
- urgency "asap": only if user says urgent / ASAP / emergency
- target_date: nearest future date matching what the user said (e.g. "by Friday" → next Friday as YYYY-MM-DD, "before July" → last day of June as YYYY-MM-DD, "before [month]" → last day of the prior month); null if not given
- delta_days: for push only; null otherwise
- needs_clarification: true if confidence < {CONFIDENCE_THRESHOLD} OR action is ambiguous
- clarification_question: single concise question to resolve ambiguity
- Current date: {{date}}
"""


def build_intent_prompt() -> str:
    today = datetime.datetime.now(TORONTO_TZ).strftime("%A, %B %d, %Y")
    return INTENT_PARSER_PROMPT.replace("{date}", today)


def parse_intent(user_message: str, model: str) -> dict:
    response = gemini_client.models.generate_content(
        model=model,
        config=types.GenerateContentConfig(system_instruction=build_intent_prompt()),
        contents=user_message,
    )
    raw = (
        response.text.strip()
        .removeprefix("```json")
        .removeprefix("```")
        .removesuffix("```")
        .strip()
    )
    return json.loads(raw)


def parse_intent_with_fallback(user_message: str) -> tuple[dict, str]:
    # Try every model before giving up — a hardcoded allowlist of "retryable"
    # error substrings missed 404/NOT_FOUND when Google deprecated
    # gemini-2.5-pro (2026-08-11), so the very first model's failure was
    # treated as fatal instead of falling through to a working one. Matches
    # the bare except already used for the deadline-picker call below.
    last_error = None
    for model in MODELS:
        try:
            return parse_intent(user_message, model), model
        except Exception as e:
            log(f"[INTENT] {model} failed: {str(e)[:300]}")
            last_error = e
            continue
    raise last_error or Exception(
        "All models are currently unavailable. Please try again later."
    )


# --- SCHEDULER SESSION ---
def get_next_sunday(from_date):
    days_ahead = (6 - from_date.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7
    return from_date + datetime.timedelta(days=days_ahead)


def get_scheduler_chat(model=None):
    today = datetime.datetime.now(TORONTO_TZ)
    next_sunday = get_next_sunday(today)
    date_context = (
        f"## CURRENT DATE (MANDATORY — USE THIS, IGNORE TRAINING DATA)\n"
        f"Today: {today.strftime('%A, %B %d, %Y')}\n"
        f"Next Sunday: {next_sunday.strftime('%B %d, %Y')}\n"
        f"Default deadline ISO: {next_sunday.strftime('%Y-%m-%d')}T23:59:00\n\n"
    )
    return gemini_client.chats.create(
        model=model or MODELS[0],
        config=types.GenerateContentConfig(
            system_instruction=date_context + AGENT_INSTRUCTIONS,
            tools=[
                create_calendar_event,
                delete_calendar_event,
                list_upcoming_events,
                update_event_meta,
                complete_task,
            ],
        ),
    )


user_sessions: dict = {}
user_model_index: dict = {}
user_fallback_time: dict[int, float] = {}
pending_clarifications: dict[int, str] = {}
FALLBACK_COOLDOWN = 300


def get_or_create_session(user_id: int):
    if user_id not in user_sessions:
        user_sessions[user_id] = get_scheduler_chat(MODELS[0])
        user_model_index[user_id] = 0
    return user_sessions[user_id]


def send_with_fallback(chat, user_id: int, message_content: str):
    current_index = user_model_index.get(user_id, 0)
    if current_index > 0:
        elapsed = time.time() - user_fallback_time.get(user_id, 0)
        if elapsed > FALLBACK_COOLDOWN:
            current_index = 0
            user_model_index[user_id] = 0
            user_fallback_time.pop(user_id, None)
    # See parse_intent_with_fallback: try every remaining model rather than
    # gating on a fixed list of "retryable" error substrings, which missed
    # 404/NOT_FOUND on gemini-2.5-pro's deprecation.
    last_error = None
    for i in range(current_index, len(MODELS)):
        try:
            if i != current_index:
                chat = get_scheduler_chat(MODELS[i])
                user_sessions[user_id] = chat
                user_model_index[user_id] = i
                if user_id not in user_fallback_time:
                    user_fallback_time[user_id] = time.time()
            response = chat.send_message(message_content)
            return response, MODELS[i]
        except Exception as e:
            log(f"[SCHEDULER] {MODELS[i]} failed: {str(e)[:300]}")
            last_error = e
            continue
    raise last_error or Exception(
        "All models are currently unavailable. Please try again later."
    )


def extract_reply(response, chat) -> str:
    text_parts = [
        part.text
        for part in response.candidates[0].content.parts
        if hasattr(part, "text") and part.text
    ]
    return "".join(text_parts) if text_parts else "Done."


# --- DISCORD BOT ---
DISCORD_MESSAGE_LIMIT = 2000  # hard cap on a single Discord message

intents = discord.Intents.default()
intents.message_content = True
bot = discord.Client(intents=intents)


def chunk_message(message: str, limit: int = DISCORD_MESSAGE_LIMIT) -> list[str]:
    """Splits a DM on line boundaries, hard-slicing only an over-long line.

    Discord hard-rejects anything over 2000 chars, and a raise here loses the
    whole message (the caller's job is already half-done by then) — so the
    message does have to be cut. Cutting at a fixed character offset instead of
    a newline split words in half ("...the re" / "st of the...") and landed
    mid-markdown, which is how "`@Tether push oracin87`" arrived as
    "`@Tether push ora" plus an unclosed backtick.
    """
    chunks: list[str] = []
    current = ""
    for line in (message or "").split("\n"):
        if len(line) > limit:
            # One line too long to ever fit: flush what's pending, then slice
            # it, keeping a short tail as the buffer for the next lines.
            if current:
                chunks.append(current)
                current = ""
            for i in range(0, len(line), limit):
                piece = line[i : i + limit]
                if len(piece) == limit:
                    chunks.append(piece)
                else:
                    current = piece
            continue
        candidate = line if not current else f"{current}\n{line}"
        if len(candidate) <= limit:
            current = candidate
        else:
            chunks.append(current)
            current = line
    if current:
        chunks.append(current)
    return chunks


async def dm_user(message: str):
    user = await bot.fetch_user(DISCORD_USER_ID)
    for chunk in chunk_message(message):
        await user.send(chunk)
    log(f"[DM] {message[:200]}")


# --- NAG BUTTONS ---
# One embed per overdue task with Done / Keep / Push buttons (2026-10-06).
# DynamicItem + a templated custom_id makes every button persistent: after a
# restart (frequent - see tether.log) bot.add_dynamic_items re-binds old
# buttons by parsing the event id out of custom_id, no per-message state.
NAG_EMBED_CAP = 10


def _fetch_live_event(event_id: str) -> dict | None:
    try:
        e = get_service().events().get(calendarId="primary", eventId=event_id).execute()
    except Exception:
        return None
    return None if e.get("status") == "cancelled" else e


async def _guard(interaction: discord.Interaction) -> bool:
    if interaction.user.id != DISCORD_USER_ID:
        await interaction.response.send_message("Not your queue.", ephemeral=True)
        return False
    return True


class PushReasonModal(discord.ui.Modal, title="Push task"):
    reason = discord.ui.TextInput(label="Why are you pushing it?", required=True, max_length=300)
    when = discord.ui.TextInput(
        label="New date (optional)", required=False, placeholder="Friday / 2026-10-12",
        max_length=40,
    )

    def __init__(self, event_id: str):
        super().__init__()
        self.event_id = event_id

    async def on_submit(self, interaction: discord.Interaction):
        # The live fetch + do_push are blocking Google calls (can exceed the 3s
        # interaction deadline), so acknowledge first and reply via followup.
        # Defence in depth: the button already guarded, but a modal submit is
        # its own interaction. _guard sends the one initial response on reject.
        if not await _guard(interaction):
            return
        await interaction.response.defer()
        try:
            e = _fetch_live_event(self.event_id)
            if not e:
                await interaction.followup.send("Already handled.")
                return
            reason = str(self.reason.value).strip()
            when = str(self.when.value).strip()
            # resolve_push_date reads the raw text for date hints, same as a typed
            # "push X to Friday because ..." - so feed it an equivalent sentence.
            content = f"push {clean_name(e['summary'])}" + (f" to {when}" if when else "") + f" because {reason}"
            target_date = None
            try:
                target_date = datetime.date.fromisoformat(when).isoformat() if when else None
            except ValueError:
                pass
            command = {"action": "push", "task_title": clean_name(e["summary"]),
                       "push_reason": reason, "target_date": target_date,
                       "explicit_when": bool(when)}
            await interaction.followup.send(do_push(e, reason, command, content))
        except Exception as ex:
            log(f"[BUTTON] push failed: {ex}")
            await interaction.followup.send("Something went wrong — try the text command.")


class TaskActionButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"tether:(?P<action>done|keep|push):(?P<eid>[A-Za-z0-9_-]+)",
):
    _STYLE = {
        "done": ("✅ Done", discord.ButtonStyle.success),
        "keep": ("📌 Keep", discord.ButtonStyle.secondary),
        "push": ("⏩ Push", discord.ButtonStyle.primary),
    }

    def __init__(self, action: str, event_id: str):
        label, style = self._STYLE[action]
        super().__init__(discord.ui.Button(
            label=label, style=style, custom_id=button_custom_id(action, event_id),
        ))
        self.action = action
        self.event_id = event_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"], match["eid"])

    async def callback(self, interaction: discord.Interaction):
        if not await _guard(interaction):
            return
        if self.action == "push":
            # The modal must be the first response; it re-checks liveness on submit.
            await interaction.response.send_modal(PushReasonModal(self.event_id))
            return
        # Live fetch + do_complete/do_keep hit Google (blocking) - defer so the
        # 3s interaction window can't expire, then answer via followup.
        await interaction.response.defer()
        # After defer() an unhandled error leaves Discord showing "thinking..."
        # forever, so always close the loop with a followup.
        try:
            e = _fetch_live_event(self.event_id)
            if not e:
                await interaction.followup.send("Already handled.")
                return
            reply = do_complete(e) if self.action == "done" else do_keep(e)
            await interaction.followup.send(reply)
        except Exception as ex:
            log(f"[BUTTON] {self.action} failed: {ex}")
            await interaction.followup.send("Something went wrong — try the text command.")


def nag_view(event_id: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for action in ("done", "keep", "push"):
        view.add_item(TaskActionButton(action, event_id))
    return view


def build_nag_embed(e: dict, session_nag_count: int) -> discord.Embed:
    meta = parse_meta(e)
    name = clean_name(e.get("summary", ""))
    short = event_short(e)
    pushes = meta["pushes"]
    ignored = meta.get("nag_ignored", 0) + session_nag_count
    pressure = pushes + ignored
    # The title already carries the full name; the nag line only needs a
    # short reference so the embed doesn't print the name twice.
    text = nag_message(e, session_nag_count).replace(
        f"**{task_label(e)}**", f"**{short}**" if short else "**This**", 1
    )
    color = (
        0xE74C3C if pressure > 6 else 0xE67E22 if pressure > 2
        else 0xF1C40F if pressure else 0x95A5A6
    )
    embed = discord.Embed(title=name[:256], description=text[:4096], color=color)

    due_raw = e["start"].get("dateTime") or e["start"].get("date", "")
    due_str = due_raw[:10]
    try:
        due = datetime.date.fromisoformat(due_raw[:10])
        late = (datetime.datetime.now(TORONTO_TZ).date() - due).days
        due_str = f"{due:%b} {due.day}"
        if late > 0:
            due_str += f" · {late}d late"
    except ValueError:
        pass
    embed.add_field(name="Due", value=due_str)
    embed.add_field(name="Project", value=str(meta.get("project") or "—")[:1024])
    embed.add_field(name="Priority", value=str(meta.get("priority") or "—")[:1024])
    footer = f"{pushes} push{'es' if pushes != 1 else ''} · {ignored} ignored"
    if short:
        footer = f"{short} · {footer}"
    embed.set_footer(text=footer)
    return embed


# --- NAG LOOP ---
# The job runs every 30 min around the clock because the Belki sync rides on
# it; these only decide which runs also send a reminder: two quick ones, then
# one every two hours. One per run was too many to act on (2026-12-26).
# 23:00-08:00 Toronto, only on the hour.
NAG_QUICK_ROUNDS = 2
NAG_GAP = datetime.timedelta(hours=2)
NIGHT_START_HOUR = 23
NIGHT_END_HOUR = 8


def _in_quiet_hours(now: datetime.datetime) -> bool:
    return now.hour >= NIGHT_START_HOUR or now.hour < NIGHT_END_HOUR


def _nag_round_due(now: datetime.datetime, pending: list[dict]) -> bool:
    """Whether this run sends a reminder round.

    The pace only spaces out repeats: a task that hasn't been in a round yet
    goes out on the next run.
    """
    if _in_quiet_hours(now) and now.minute >= 30:
        return False
    if nag_count < NAG_QUICK_ROUNDS or last_nag_at is None:
        return True
    if any(e["id"] not in task_nag_counts for e in pending):
        return True
    # `now` is read after the sync, so a slow one makes the gap look short. Runs
    # are 30 min apart, so five minutes of slack can't let a round out early.
    return now - last_nag_at >= NAG_GAP - datetime.timedelta(minutes=5)


async def send_overdue_nag():
    global nag_count, unacknowledged_overdue, task_nag_counts, last_nag_at
    # Reconcile against Belki first: without this, a task marked done there
    # keeps getting nagged for up to a day (until the next scheduled/manual
    # sync) because this loop only ever looked at the calendar directly.
    # Running it every cycle caps that staleness at 30 minutes. This always
    # runs — only the reminder itself is paced.
    try:
        await dm_sync_result(*run_belki_sync())
    except Exception as e:
        log(f"[SYNC] nag-cycle Belki sync failed: {e}")

    current_overdue = get_overdue_tether_events()
    current_ids = {e["id"] for e in current_overdue}
    unacknowledged_overdue = unacknowledged_overdue & current_ids
    for e in current_overdue:
        # A "keep" today means the user has already acknowledged this task is
        # staying — don't re-add it to the nag set until midnight_nag_persist
        # clears kept_today. Without this, keep's discard() below is undone on
        # the very next cycle and push/complete become the only things that
        # ever actually stop the nagging.
        if e["id"] in kept_today:
            continue
        unacknowledged_overdue.add(e["id"])
    if not unacknowledged_overdue:
        return
    event_map = {e["id"]: e for e in current_overdue}
    pending = [event_map[eid] for eid in unacknowledged_overdue if eid in event_map]
    if not pending:
        return

    now = datetime.datetime.now(TORONTO_TZ)
    if not _nag_round_due(now, pending):
        return

    # Every send below is isolated: one failed DM (Discord 4xx, transient
    # network) must not abort the cycle, and the nag accounting (counts,
    # nag_count) must not depend on whether a send landed - otherwise a
    # persistently failing send would freeze escalation for these tasks.
    user = None
    try:
        user = await bot.fetch_user(DISCORD_USER_ID)
    except Exception as ex:
        log(f"[NAG] fetch_user failed: {ex}")
    # Rides on the first card that lands, not in a message of its own.
    header = nag_summary_header(nag_count).strip()
    # priority_score: LOWER = more urgent (rank_deadlines sorts ascending).
    ranked = sorted(pending, key=priority_score)
    for e in ranked[:NAG_EMBED_CAP]:
        eid = e["id"]
        try:
            if user is None:
                raise RuntimeError("no user handle")
            await user.send(
                content=header,
                embed=build_nag_embed(e, task_nag_counts.get(eid, 0)),
                view=nag_view(eid),
            )
            header = None
        except Exception as ex:
            log(f"[NAG] embed send failed for {eid}: {ex}")
        task_nag_counts[eid] = task_nag_counts.get(eid, 0) + 1
    rest = ranked[NAG_EMBED_CAP:]
    if rest:
        # Discord rejects messages over 2000 chars; cap the joined list below
        # that and mark the cut so a long backlog can't kill the overflow DM.
        overflow_cap = 1900
        names = ", ".join(task_label(e) for e in rest)
        if len(names) > overflow_cap:
            names = names[:overflow_cap].rsplit(", ", 1)[0] + ", …"
        try:
            await dm_user(f"...and {len(rest)} more: " + names)
        except Exception as ex:
            log(f"[NAG] overflow send failed: {ex}")
        for e in rest:
            task_nag_counts[e["id"]] = task_nag_counts.get(e["id"], 0) + 1
    nag_count += 1
    last_nag_at = now
    log(f"[NAG #{nag_count}] {len(pending)} unacknowledged tasks")


async def midnight_nag_persist():
    global nag_count, unacknowledged_overdue, task_nag_counts, kept_today
    trim_log()
    if not unacknowledged_overdue:
        nag_count = 0
        task_nag_counts.clear()
        kept_today.clear()
        return
    current_overdue = get_overdue_tether_events()
    event_map = {e["id"]: e for e in current_overdue}
    for eid in list(unacknowledged_overdue):
        if eid not in event_map:
            continue
        event = get_service().events().get(calendarId="primary", eventId=eid).execute()
        meta = parse_meta(event)
        meta["nag_ignored"] = meta.get("nag_ignored", 0) + 1
        meta["last_modified"] = datetime.datetime.now(TORONTO_TZ).strftime("%Y-%m-%d")
        event["description"] = restamp(event, meta, event["start"]["dateTime"][:10])
        get_service().events().update(calendarId="primary", eventId=eid, body=event).execute()
        ledger.record_nag_ignored(event, nag_count)
        log(f"[MIDNIGHT] incremented nag_ignored on {event.get('summary')}")
    nag_count = 0
    task_nag_counts.clear()
    kept_today.clear()
    await dm_user(
        f"🌙 Midnight check-in: {len(unacknowledged_overdue)} task(s) still unacknowledged. "
        f"They'll be waiting when you're back."
    )


# --- SCHEDULED JOBS ---
def _due_date(event: dict) -> datetime.date | None:
    try:
        return datetime.date.fromisoformat(event["start"]["dateTime"][:10])
    except (KeyError, TypeError, ValueError):
        return None


def _brief_label(event: dict) -> str:
    """`Fix ability-spam (abilqueu)` — short title plus the handle to type back.

    The handle matters more than the title does: it's the token Simon replies
    with, so it survives the shortening.
    """
    project = (parse_meta(event).get("project") or "").strip() or None
    name = display.short_title(clean_name(event.get("summary", "")), project)
    short = event_short(event)
    return f"{name} ({short})" if short else name


def _brief_event(event: dict) -> str:
    """`Church 2:30–3:30pm`, `Gym 6–7pm` — a fixed event on today's line."""
    summary = event.get("summary", "")
    start = (event.get("start", {}) or {}).get("dateTime", "")[11:16]
    if not start:
        return summary
    end = (event.get("end", {}) or {}).get("dateTime", "")[11:16] or start
    start_label = display.fmt_time(start)
    end_label = display.fmt_time(end)
    # Say the meridiem once when both ends share it ("6–7pm", not "6pm–7pm").
    if end_label[-2:] in ("am", "pm") and start_label.endswith(end_label[-2:]):
        start_label = start_label[:-2]
    return f"{summary} {start_label}–{end_label}"


def _is_today(event: dict, today: datetime.date) -> bool:
    """A timed event starting today, or an all-day one that covers today."""
    start = event.get("start", {}) or {}
    if start.get("dateTime"):
        return start["dateTime"].startswith(today.isoformat())
    # All-day events carry `date` instead of `dateTime`, and `end` is exclusive.
    first, after = start.get("date"), (event.get("end", {}) or {}).get("date")
    return bool(first and after) and first <= today.isoformat() < after


async def morning_briefing(weekly: bool = False):
    """One DM: what's late, what's on today, what to do tonight.

    Replaces three separate messages (overdue list, deadline warnings, morning
    header) that each restated a piece of the same picture at 09:00. `weekly`
    appends the week's deadline list and the ledger's retro, and is what
    Sunday's job sends.
    """
    today = datetime.datetime.now(TORONTO_TZ).date()
    lines = [f"☀️ {today:%A}, {today:%b} {today.day}"]

    overdue = get_overdue_tether_events()
    if overdue:
        lines.append("Overdue: " + ", ".join(_brief_label(e) for e in overdue))

    deadlines = get_tether_deadlines()
    # Tether's own ⏰ events are listed below as work, not as calendar entries —
    # an event whose summary merely starts with the prefix is the queue talking
    # to itself.
    today_events = [
        e
        for e in list_upcoming_events(20)
        if not e.get("summary", "").startswith(DEADLINE_PREFIX)
        and _is_today(e, today)
    ]
    if today_events:
        lines.append("Today: " + ", ".join(_brief_event(e) for e in today_events))
    elif not overdue and not deadlines:
        # Only when it's true of the tasks as well: this line skips ⏰ events, so
        # next to an overdue one it read as "you have nothing to do" (2026-12-24).
        lines.append("Today: nothing on the calendar")

    focus = rank_deadlines(deadlines)[0] if deadlines else None
    if focus:
        due = _due_date(focus)
        when = display.fmt_date(due, today) if due else "soon"
        lines.append(f"🎯 Focus: {_brief_label(focus)} — due {when}")

    # The old deadline_warning() DM fired separately for everything due in the
    # next 24h; folding it in here is the point of the rewrite — one message
    # that says the same thing, next to the task it's about.
    also: dict[datetime.date, list] = {}
    for e in deadlines:
        if e is focus:
            continue
        due = _due_date(e)
        if due in (today, today + datetime.timedelta(days=1)):
            also.setdefault(due, []).append(e)
    for due in sorted(also):
        lines.append(
            f"⏰ Also due {display.fmt_date(due, today)}: "
            + ", ".join(_brief_label(e) for e in also[due])
        )

    if weekly:
        lines.append("")
        lines.extend(weekly_section())
    grade = ledger.grade_line()
    if grade:
        lines.append("")
        lines.append(grade)
    if weekly:
        lines.extend(ledger.retro_lines())

    await dm_user("\n".join(lines))
    # already_ran_today() dedups these jobs by searching the log for these
    # exact words, and the header above no longer contains them — without
    # these lines the briefing would resend on every restart.
    log("[JOB] Morning briefing sent")
    if weekly:
        log("[JOB] Weekly Queue sent")


def weekly_section() -> list[str]:
    """The week's deadlines, grouped by date and project, one line each.

    Sorted by date rather than by priority_score: this is the "what does the
    week look like" view, and the focus pick above already answers "what now".
    """
    # Overdue events too: get_tether_deadlines() starts at now, so without
    # them this said "queue is empty" while the nag loop chased overdue tasks.
    deadlines = get_overdue_tether_events() + get_tether_deadlines()
    if not deadlines:
        return ["Coming up: queue is empty."]
    today = datetime.datetime.now(TORONTO_TZ).date()

    groups: dict[tuple[str, str], list] = {}
    for e in deadlines:
        due = (e.get("start", {}) or {}).get("dateTime", "")[:10]
        if not due:
            continue
        project = (parse_meta(e).get("project") or "").strip()
        groups.setdefault((due, project), []).append(e)
    if not groups:
        return ["Coming up: queue is empty."]

    lines = ["Coming up"]
    for due, project in sorted(groups):
        events = groups[(due, project)]
        date_label = due
        try:
            date_label = display.fmt_date(datetime.date.fromisoformat(due), today)
        except ValueError:
            pass
        # Four cards from one project landing the same day is one fact about
        # the week, not four lines saying "and another one".
        if len(events) > 1:
            label = f"{len(events)} {project} tasks" if project else f"{len(events)} tasks"
            lines.append(f"• {date_label} — {label}")
            continue
        e = events[0]
        meta = parse_meta(e)
        line = (
            f"• {date_label} — "
            f"{display.short_title(clean_name(e.get('summary', '')), project or None)}"
        )
        short = event_short(e)
        if short:
            line += f" ({short})"
        if meta["pushes"] > 0:
            line += f", pushed {display.fmt_times(meta['pushes'])}"
        if (meta.get("priority") or "").strip().upper() == "P1":
            line += " ⚠️ P1"
        lines.append(line)
    return lines


async def eod_sweep():
    """22:00: what is still due tonight. Overdue tasks are left to the nag loop."""
    overdue = get_overdue_tether_events()
    if not overdue:
        # Tasks are due at 23:59, so at 22:00 "nothing overdue" says nothing
        # about tonight.
        today = datetime.datetime.now(TORONTO_TZ).date()
        tonight = [e for e in get_tether_deadlines() if _due_date(e) == today]
        if tonight:
            await dm_user(
                "⏰ EOD — still due tonight: " + ", ".join(_brief_label(e) for e in tonight)
            )
        else:
            await dm_user("✅ EOD — nothing overdue, nothing due tonight.")
    log(f"[EOD] {len(overdue)} overdue at EOD")


async def deadline_warning():
    upcoming = get_events_in_window(hours_from_now=24)
    today = datetime.datetime.now(TORONTO_TZ).date()
    for e in upcoming:
        name = task_label(e)
        start = datetime.datetime.fromisoformat(e["start"]["dateTime"])
        if start.tzinfo is None:
            start = TORONTO_TZ.localize(start)
        due = e["start"]["dateTime"][11:16]
        when = "today" if start.date() == today else "tomorrow"
        await dm_user(f"⏰ **Heads up:** {name} is due {when} at {due}.")


async def weekly_queue_summary():
    """Sunday's queue review — the fallback job when MORNING_BRIEFING_ENABLED
    is false (otherwise the Sunday briefing carries this same section).

    The per-project "N ev open · due X ⚠️ AT RISK" block is gone: `ev` isn't a
    unit Simon reads, and the deadline pressure it restated is already the
    first line of weekly_section().
    """
    lines = list(weekly_section())
    grade = ledger.grade_line()
    lines.append("")
    if grade:
        lines.append(grade)
    lines.extend(ledger.retro_lines())
    await dm_user("\n".join(lines))
    log("[JOB] Weekly Queue sent")


async def upcoming_heads_up_job():
    """Daily 6 PM: one DM counting down every deadline due in the next 7 days."""
    if already_ran_today("Coming-up heads-up"):
        return
    today = datetime.datetime.now(TORONTO_TZ).date()
    items = [(d, _brief_label(e)) for e in get_tether_deadlines() if (d := _due_date(e))]
    msg = display.upcoming_heads_up(items, today)
    if msg:
        await dm_user(msg)
    log("[JOB] Coming-up heads-up sent" if msg else "[JOB] Coming-up heads-up: nothing due")


def already_ran_today(keyword: str) -> bool:
    today = datetime.datetime.now(TORONTO_TZ).strftime("%Y-%m-%d")
    if not os.path.exists(LOG_FILE):
        return False
    with open(LOG_FILE, "r", encoding="utf-8") as f:
        for line in f:
            if today in line and keyword in line:
                return True
    return False


def run_belki_sync(project_override: str = None) -> tuple[str, int, int, int, str]:
    global _service
    # Overdue events are included so a task finished late in Belki still
    # gets auto-completed and cleared, not just on-time ones.
    try:
        all_events = get_tether_deadlines() + get_overdue_tether_events()
    except OSError as e:
        # get_service() caches an httplib2 connection for the life of the
        # process and nothing ever reset it, so once the socket went stale on
        # the idle VM every call raised [Errno 32] Broken pipe — three whole
        # nag cycles skipped Belki reconciliation this way. Drop the cached
        # service and try once more. No file I/O in scope, so OSError here is
        # unambiguously a dead socket.
        log(f"[SYNC] stale calendar connection ({e}) — reinitializing service, retrying")
        _service = None
        all_events = get_tether_deadlines() + get_overdue_tether_events()
    return belki_import.sync(
        all_events,
        _insert_deadline,
        complete_deadline=complete_task,
        update_deadline=update_deadline_content,
        delete_deadline=delete_calendar_event,
        project_override=project_override,
    )


def scheduled_sync_digest(text: str) -> str:
    """Strips status noise from an *automatic* sync DM (manual `sync belki`
    still gets the full report). Blocked/parked listings, description-only
    reconciles and the "nothing new to schedule" line restate standing state
    every cycle and went unread; only real changes are worth a ping."""
    kept = []
    for line in text.split("\n"):
        s = line.strip()
        if (
            s.startswith(("⛔ [", "🅿️ ["))
            or (s.startswith("🔄") and s.endswith("— description updated"))
            or s.startswith("Nothing new to schedule")
        ):
            continue
        kept.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()


async def dm_sync_result(
    text: str, imported: int, completed: int, reconciled: int, status: str
):
    """DMs a scheduled sync's result, but only when it's worth saying.

    Activity — an import, an auto-completion, a reconcile — always reports.
    A *degraded* sync reports at most once a day: it's a standing condition
    rather than an event, and this runs every 30 minutes. Silence on a
    healthy no-op is deliberate (restarts must not DM "nothing to import"),
    but silence on a broken one is what hid a week-long outage after the VM
    cutover — active_project was empty, every cycle returned zeros, and
    nothing distinguished that from a quiet day.
    """
    if imported or completed or reconciled:
        digest = scheduled_sync_digest(text)
        if digest:
            await dm_user(digest)
    elif status in belki_import.DEGRADED_STATUSES and not already_ran_today(
        "[SYNC-DEGRADED]"
    ):
        log(f"[SYNC-DEGRADED] {status}")
        await dm_user(
            f"⚠️ Belki sync is degraded (`{status}`) — nothing is being imported "
            f"or reconciled.\n{text}"
        )


async def run_morning_jobs():
    if already_ran_today("Morning briefing"):
        return
    await morning_briefing()
    try:
        await dm_sync_result(*run_belki_sync())
    except Exception as e:
        log(f"[SYNC] morning Belki sync failed: {e}")


async def run_sunday_morning():
    if already_ran_today("Morning briefing"):
        return
    await morning_briefing(weekly=True)
    try:
        await dm_sync_result(*run_belki_sync())
    except Exception as e:
        log(f"[SYNC] morning Belki sync failed: {e}")


# --- PUSH VALIDATION ---
def validate_push_command(command: dict) -> tuple[bool, str]:
    if not command.get("push_reason"):
        return (
            False,
            "❌ Push rejected — you need to include a reason. Example: `@Tether push youtube video because I need to film first`",
        )
    return True, ""


def pick_push_date(
    task_name: str, push_reason: str, current_queue: list, original_message: str = ""
) -> tuple[str, bool]:
    today = datetime.datetime.now(TORONTO_TZ).strftime("%A, %B %d, %Y")
    queue_summary = (
        "\n".join(
            f"- {e.get('summary','').replace(DEADLINE_PREFIX,'').replace('— DUE','').strip()} "
            f"due {e.get('start',{}).get('dateTime','')[:10]}"
            for e in current_queue[:10]
        )
        or "Queue is empty."
    )
    message_context = (
        f"Full user message: {original_message}\n" if original_message else ""
    )
    prompt = (
        f"Today is {today}.\n"
        f"Task: {task_name}\n"
        f"Reason for pushing: {push_reason}\n"
        f"{message_context}"
        f"Current queue:\n{queue_summary}\n\n"
        f"Pick a realistic new deadline for this task. "
        f"IMPORTANT: if the user's message mentions a timeframe (e.g. 'a week or 2', 'a few days', 'next month'), "
        f"honour the longer end of that range. Do not pick a date shorter than what they implied. "
        f"Do not pile deadlines on top of each other unless unavoidable. "
        f"Respond with ONLY a date in YYYY-MM-DD format. No explanation."
    )
    for model in MODELS:
        try:
            response = gemini_client.models.generate_content(
                model=model, contents=prompt
            )
            raw = response.text.strip()
            datetime.date.fromisoformat(raw)
            return raw, False
        except Exception:
            continue
    fallback = datetime.datetime.now(TORONTO_TZ) + datetime.timedelta(days=7)
    return fallback.strftime("%Y-%m-%d"), True


def next_available_date(from_date, deadlines, need, exclude_event_id=None) -> str:
    """from_date itself, if its week has room for `need` more evenings; otherwise
    the next Sunday-anchored week that does.

    Weeks are capacity buckets keyed by their ending Sunday (belki_import.week_usage),
    but a task doesn't need to land ON that Sunday to fit in the bucket — only a
    week that's already full needs to spill into the following week's Sunday.
    """
    others = [e for e in deadlines if e.get("id") != exclude_event_id]
    usage = belki_import.week_usage(others)
    bucket = from_date + datetime.timedelta(days=(6 - from_date.weekday()) % 7)
    used = usage.get(bucket.isoformat(), 0)
    if used == 0 or used + need <= belki_import.EVENINGS_PER_WEEK:
        return from_date.isoformat()
    d = bucket + datetime.timedelta(days=7)
    while True:
        used = usage.get(d.isoformat(), 0)
        if used == 0 or used + need <= belki_import.EVENINGS_PER_WEEK:
            return d.isoformat()
        d += datetime.timedelta(days=7)


def resolve_push_date(
    command: dict, event: dict, meta: dict, name: str, push_reason: str,
    current_queue: list, content: str,
) -> tuple[str, bool]:
    """Deterministic push-date precedence: explicit timeframe > estimate arithmetic > AI fallback.

    Returns (date, ai_defaulted) matching pick_push_date's contract; the flag is
    only True when every model failed and the hardcoded 7-day fallback was used.
    """
    today = datetime.datetime.now(TORONTO_TZ).date()

    target = command.get("target_date")
    if target:
        try:
            if datetime.date.fromisoformat(target) > today:
                return target, False
        except ValueError:
            pass
    delta = command.get("delta_days")
    if delta:
        try:
            delta = int(delta)
            if delta > 0:
                return (today + datetime.timedelta(days=delta)).isoformat(), False
        except (TypeError, ValueError):
            pass

    # Belki estimates are integer evenings; 1 evening ≈ 1 calendar day of runway
    # A user-typed date that wasn't ISO (e.g. "Friday" from the Push modal) must
    # reach the AI picker, which reads it from `content` — estimate arithmetic
    # would silently override it.
    estimate = meta.get("estimate")
    if estimate and not command.get("explicit_when"):
        try:
            est = int(estimate)
            candidate = today + datetime.timedelta(days=est)
            return next_available_date(
                candidate, current_queue, est, exclude_event_id=event.get("id")
            ), False
        except (TypeError, ValueError):
            pass

    return pick_push_date(name, push_reason, current_queue, original_message=content)


# Repeated pushes on the same task buy less runway each time — content-blind
# by design, so there's nothing in the stated reason to reword around (text-
# similarity or AI-graded "is this excuse good enough" checks were both
# rejected: a reworded excuse defeats the former, and grading excuse quality
# is exactly the kind of subjective, arguable judgment call the priority
# engine is deliberately kept free of — see Decisions.md, "Gemini decides
# what the user meant, never what happens"). First push is unrestricted;
# each push after that is capped at a shrinking ceiling that bottoms out at
# PUSH_RUNWAY_FLOOR_DAYS rather than blocking pushes outright — missed
# deadlines are still never auto-moved or forbidden, just increasingly
# expensive to keep deferring.
PUSH_RUNWAY_CAP_DAYS = {1: 3}  # prior pushes on this task -> max days out allowed
PUSH_RUNWAY_FLOOR_DAYS = 1  # prior pushes >= 2 use this floor


def apply_push_runway_cap(
    date_str: str, prior_pushes: int, today: datetime.date
) -> tuple[str, bool]:
    """Clamps a resolved push date against the shrinking-runway ceiling.

    prior_pushes is the count *before* this push (meta["pushes"] at
    resolution time) -- 0 means this is the first push and is left
    untouched. Only ever shrinks the date; never pushes it further out than
    what was already resolved.
    """
    if prior_pushes < 1:
        return date_str, False
    cap_days = PUSH_RUNWAY_CAP_DAYS.get(prior_pushes, PUSH_RUNWAY_FLOOR_DAYS)
    cap_date = today + datetime.timedelta(days=cap_days)
    try:
        resolved = datetime.date.fromisoformat(date_str)
    except ValueError:
        return date_str, False
    if resolved > cap_date:
        return cap_date.isoformat(), True
    return date_str, False


async def handle_push_with_reason(command: dict, content: str, message):
    task_title = command.get("task_title") or ""
    push_reason = command.get("push_reason", "")
    all_tasks = get_overdue_tether_events() + get_tether_deadlines()
    matches = resolve_task(task_title, all_tasks)
    if not matches:
        await message.reply(
            f"No task matching **{task_title}** found.", mention_author=False
        )
        return
    if len(matches) > 1:
        names = ", ".join(task_label(e) for e in matches)
        await message.reply(
            f"Multiple matches: {names}. Be more specific.", mention_author=False
        )
        return
    await message.reply(do_push(matches[0], push_reason, command, content), mention_author=False)


def do_push(e: dict, push_reason: str, command: dict, content: str) -> str:
    """Push one resolved event. Shared by the text `push` command and the Push button."""
    event_id = e["id"]
    meta = parse_meta(e)
    old_due = e["start"]["dateTime"][:10]
    name = clean_name(e["summary"])

    current_queue = get_tether_deadlines()
    target_date, date_fallback = resolve_push_date(
        command, e, meta, name, push_reason, current_queue, content
    )
    today = datetime.datetime.now(TORONTO_TZ).date()
    target_date, runway_capped = apply_push_runway_cap(target_date, meta["pushes"], today)

    new_start = f"{target_date}T23:59:00"
    e["start"] = {"dateTime": new_start, "timeZone": "America/Toronto"}
    e["end"] = {"dateTime": new_start, "timeZone": "America/Toronto"}

    meta["pushes"] = meta["pushes"] + 1
    meta["last_modified"] = datetime.datetime.now(TORONTO_TZ).strftime("%Y-%m-%d")
    meta["last_push_reason"] = push_reason
    e["description"] = restamp(e, meta, old_due)

    get_service().events().update(calendarId="primary", eventId=event_id, body=e).execute()
    ledger.record_pushed(e, target_date, push_reason, "user_push", old_due=old_due)
    unacknowledged_overdue.discard(event_id)
    task_nag_counts.pop(event_id, None)

    fallback_note = f" _(AI unavailable — defaulted to {target_date})_" if date_fallback else ""
    cap_note = (
        f" _(runway capped — push #{meta['pushes']} on this task can't buy more than that)_"
        if runway_capped
        else ""
    )
    log(
        f"[PUSH] {name} → {target_date} | reason: {push_reason} | pushes: {meta['pushes']}"
        + (" | runway capped" if runway_capped else "")
    )
    return (
        f"📅 **{task_label(e)}** pushed to **{target_date}**. Reason logged: _{push_reason}_. "
        f"Push #{meta['pushes']}.{fallback_note}{cap_note}"
    )


async def handle_keep(command: dict, message):
    task_title = command.get("task_title") or ""
    all_tasks = get_overdue_tether_events() + get_tether_deadlines()
    matches = resolve_task(task_title, all_tasks)
    if not matches:
        await message.reply(
            f"No task matching **{task_title}** found.", mention_author=False
        )
        return
    await message.reply(do_keep(matches[0]), mention_author=False)


def do_keep(e: dict) -> str:
    """Acknowledge one resolved event without changing it. Returns the reply text."""
    event_id = e["id"]
    unacknowledged_overdue.discard(event_id)
    # Without this, send_overdue_nag's next cycle re-adds event_id straight
    # back into unacknowledged_overdue and the discard above is meaningless —
    # push/complete become the only things that ever stop the nagging.
    # Cleared at midnight so an unresolved task still resumes pressure the
    # next day rather than going silent forever.
    kept_today.add(event_id)
    ledger.record_kept(e)
    log(f"[KEEP] {clean_name(e['summary'])} acknowledged, suppressed until midnight")
    return f"✅ Got it — **{task_label(e)}** stays. I won't nag about it again today."


def do_complete(e: dict) -> str:
    """Complete (delete) one resolved event. Returns the reply text."""
    get_service().events().delete(calendarId="primary", eventId=e["id"]).execute()
    ledger.record_completed(e)
    unacknowledged_overdue.discard(e["id"])
    task_nag_counts.pop(e["id"], None)
    log(f"[COMPLETE] {clean_name(e['summary'])}")
    remaining = get_overdue_tether_events() + get_tether_deadlines()
    if remaining:
        nxt = rank_deadlines(remaining)[0]
        return (
            f"✅ **{task_label(e)}** done. Up next: **{task_label(nxt)}** — "
            f"due {nxt['start']['dateTime'][:10]}."
        )
    return f"✅ **{task_label(e)}** done. Queue is clear."


def do_query(task_title: str) -> str:
    """Answers "when is X due?", for overdue tasks too. Returns the reply text."""
    overdue = get_overdue_tether_events()
    matches = resolve_task(task_title, overdue + get_tether_deadlines())
    if not matches:
        return f"No scheduled task matching **{task_title}**."
    e = matches[0]
    due = e["start"]["dateTime"][:10]
    if e in overdue:
        return f"**{task_label(e)}** was due {due} and is overdue."
    return f"**{task_label(e)}** is due {due}."


@bot.event
async def on_ready():
    global nag_count, unacknowledged_overdue, task_nag_counts, _started
    if _started:
        # on_ready fires on every gateway reconnect, not just the first connect.
        # Without this guard, each reconnect stacks a new AsyncIOScheduler on top
        # of the still-running one, so jobs fire multiple times per cron tick.
        return
    _started = True
    # Re-bind nag buttons from earlier messages (they outlive the process).
    bot.add_dynamic_items(TaskActionButton)

    nag_count = 0
    unacknowledged_overdue = set()
    task_nag_counts.clear()
    kept_today.clear()

    await asyncio.sleep(3)  # Give Discord state time to settle

    print(f"Tether is online as {bot.user}")

    try:
        backfilled = ledger.backfill_from_events(
            get_tether_deadlines() + get_overdue_tether_events(), parse_meta
        )
        if backfilled:
            log(f"[LEDGER] backfilled {backfilled} existing task(s)")
    except Exception as e:
        log(f"[LEDGER] backfill failed: {e}")

    # Startup Belki sync: pick up tasks written to the vault since the last
    # run, and clear anything marked done there. Silent unless something
    # actually happened — restarts must not DM "no active project" /
    # "nothing to import" noise.
    try:
        result = run_belki_sync()
        log(
            f"[SYNC] startup: imported={result[1]} completed={result[2]} "
            f"reconciled={result[3]} status={result[4]}"
        )
        await dm_sync_result(*result)
    except Exception as e:
        log(f"[SYNC] startup Belki sync failed: {e}")

    scheduler = AsyncIOScheduler(timezone=TORONTO_TZ)

    if TEST_MODE:
        print("TEST MODE — all jobs fire in 2 minutes")
        fire_at = datetime.datetime.now(TORONTO_TZ) + datetime.timedelta(minutes=2)
        jobs = [send_overdue_nag, eod_sweep, weekly_queue_summary, upcoming_heads_up_job]
        if MORNING_BRIEFING_ENABLED:
            jobs.append(run_morning_jobs)
        for job in jobs:
            scheduler.add_job(job, "date", run_date=fire_at, misfire_grace_time=60)
    else:
        scheduler.add_job(
            send_overdue_nag,
            CronTrigger(minute="*/30", timezone=TORONTO_TZ),
            misfire_grace_time=None,
            coalesce=True,
        )
        scheduler.add_job(
            midnight_nag_persist,
            CronTrigger(hour=0, minute=0, timezone=TORONTO_TZ),
            misfire_grace_time=None,
            coalesce=True,
        )
        if MORNING_BRIEFING_ENABLED:
            scheduler.add_job(
                run_morning_jobs,
                CronTrigger(day_of_week="mon-sat", hour=9, minute=0, timezone=TORONTO_TZ),
                misfire_grace_time=None,
                coalesce=True,
            )
            scheduler.add_job(
                run_sunday_morning,
                CronTrigger(day_of_week="sun", hour=9, minute=0, timezone=TORONTO_TZ),
                misfire_grace_time=None,
                coalesce=True,
            )
        else:
            scheduler.add_job(
                weekly_queue_summary,
                CronTrigger(day_of_week="sun", hour=9, minute=0, timezone=TORONTO_TZ),
                misfire_grace_time=None,
                coalesce=True,
            )
        scheduler.add_job(
            upcoming_heads_up_job,
            CronTrigger(hour=18, minute=0, timezone=TORONTO_TZ),
            misfire_grace_time=None,
            coalesce=True,
        )
        scheduler.add_job(
            eod_sweep,
            CronTrigger(hour=22, minute=0, timezone=TORONTO_TZ),
            misfire_grace_time=None,
            coalesce=True,
        )
        await send_overdue_nag()

        now = datetime.datetime.now(TORONTO_TZ)
        if now.hour >= 9:
            is_sunday = now.weekday() == 6
            if MORNING_BRIEFING_ENABLED:
                if is_sunday:
                    await run_sunday_morning()
                else:
                    await run_morning_jobs()
            elif is_sunday and not already_ran_today("Weekly Queue"):
                await weekly_queue_summary()
        if now.hour >= 22 and not already_ran_today("EOD"):
            await eod_sweep()

    scheduler.start()


@bot.event
async def on_message(message):
    if message.author == bot.user:
        return
    if bot.user not in message.mentions:
        return

    content = (
        message.content.replace(f"<@{bot.user.id}>", "")
        .replace(f"<@!{bot.user.id}>", "")
        .strip()
    )
    if not content:
        return

    user_id = message.author.id

    async with message.channel.typing():
        try:
            # If user is responding to a clarification, route directly to scheduler session
            if user_id in pending_clarifications:
                pending_clarifications.pop(user_id)
                chat = get_or_create_session(user_id)
                today = datetime.datetime.now(TORONTO_TZ)
                next_sunday = get_next_sunday(today)
                follow_up_prompt = (
                    f"[DATE] Today is {today.strftime('%A, %B %d, %Y')}. "
                    f"Next Sunday is {next_sunday.strftime('%B %d, %Y')} — use {next_sunday.strftime('%Y-%m-%d')}T23:59:00 as the default deadline.\n\n"
                    f"User follow-up: {content}"
                )
                response, _ = send_with_fallback(chat, user_id, follow_up_prompt)
                reply = extract_reply(response, chat)
                log(f"[CLARIFICATION REPLY to {message.author}] {reply[:200]}")
                for i in range(0, len(reply), 2000):
                    await message.reply(reply[i : i + 2000], mention_author=False)
                return

            command, _ = parse_intent_with_fallback(content)
            log(f"[INTENT] {message.author}: {json.dumps(command)}")

            if command.get("needs_clarification"):
                pending_clarifications[user_id] = content
                question = command.get("clarification_question", "Could you clarify?")
                await message.reply(f"❓ {question}", mention_author=False)
                return

            # --- KEEP ---
            if command.get("action") == "keep":
                await handle_keep(command, message)
                return

            # --- SYNC (Belki import) ---
            if command.get("action") == "sync":
                text, imported, completed, reconciled, status = run_belki_sync(
                    command.get("task_title")
                )
                log(
                    f"[SYNC] imported={imported} completed={completed} "
                    f"reconciled={reconciled} status={status} | {text[:200]}"
                )
                for i in range(0, len(text), 2000):
                    await message.reply(text[i : i + 2000], mention_author=False)
                return

            # --- PUSH ---
            if command.get("action") == "push":
                is_valid, error_msg = validate_push_command(command)
                if not is_valid:
                    await message.reply(error_msg, mention_author=False)
                    return
                await handle_push_with_reason(command, content, message)
                return

            # --- NEXT ---
            if command.get("action") == "next":
                deadlines = get_overdue_tether_events() + get_tether_deadlines()
                if not deadlines:
                    await message.reply(
                        "Queue is empty. Nothing to work on.", mention_author=False
                    )
                    return
                top = rank_deadlines(deadlines)[0]
                name = task_label(top)
                reason = priority_reason(top)
                await message.reply(f"🔴 **{name}** — {reason}.", mention_author=False)
                return

            # --- COMPLETE ---
            if command.get("action") == "complete":
                task_title = command.get("task_title") or ""
                deadlines = get_tether_deadlines()
                overdue = get_overdue_tether_events()
                all_tasks = overdue + deadlines
                matches = resolve_task(task_title, all_tasks)
                if not matches:
                    await message.reply(
                        f"No scheduled task matching **{task_title}**.",
                        mention_author=False,
                    )
                    return
                if len(matches) > 1:
                    names = ", ".join(task_label(e) for e in matches)
                    await message.reply(
                        f"Multiple matches: {names}. Be more specific.",
                        mention_author=False,
                    )
                    return
                e = matches[0]
                await message.reply(do_complete(e), mention_author=False)
                return

            # --- QUERY ---
            if command.get("action") == "query":
                await message.reply(
                    do_query(command.get("task_title") or ""), mention_author=False
                )
                return

            # --- PASS TO SCHEDULER SESSION ---
            chat = get_or_create_session(user_id)
            today = datetime.datetime.now(TORONTO_TZ)
            next_sunday = get_next_sunday(today)
            scheduler_prompt = (
                f"[DATE] Today is {today.strftime('%A, %B %d, %Y')}. "
                f"Next Sunday is {next_sunday.strftime('%B %d, %Y')} — use {next_sunday.strftime('%Y-%m-%d')}T23:59:00 as the default deadline.\n\n"
                f"[PARSED INTENT] {json.dumps(command)}\n\nOriginal message: {content}"
            )
            response, _ = send_with_fallback(chat, user_id, scheduler_prompt)
            reply = extract_reply(response, chat)

            # If scheduler responded with a question, flag user as pending clarification
            if reply.strip().endswith("?"):
                pending_clarifications[user_id] = content

            log(f"[REPLY to {message.author}] {reply[:200]}")
            for i in range(0, len(reply), 2000):
                await message.reply(reply[i : i + 2000], mention_author=False)

        except Exception as e:
            print(f"ERROR: {e}")
            await message.reply(
                "⚠️ Tether hit an upstream connection issue.", mention_author=False
            )


if __name__ == "__main__":
    bot.run(os.environ.get("DISCORD_BOT_TOKEN"))
