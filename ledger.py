"""
ledger.py — persistent task lifecycle history for Tether.

Every calendar mutation in main.py records a row here through deterministic
Python hooks (never LLM-initiated). The read side powers the weekly
retrospective. A broken ledger must never break the bot: all writes swallow
exceptions and log to tether.log instead of raising.

Run `python ledger.py` to print the retrospective as a smoke test.
"""

import datetime
import json
import os
import re
import sqlite3
import time

import pytz

from display import fmt_times, short_title

TORONTO_TZ = pytz.timezone("America/Toronto")
DEADLINE_PREFIX = "⏰"
DB_PATH = os.environ.get("LEDGER_DB", "data/ledger.db")
LOG_FILE = "tether.log"

# --- SHARED TASK HELPERS (single home; main.py and test_jobs.py import these) ---
COMPLEXITY_HIGH = [
    "exam",
    "final",
    "midterm",
    "thesis",
    "dissertation",
    "project",
    "build",
    "app",
    "bot",
    "feature",
    "system",
    "redesign",
    "research",
]
COMPLEXITY_MED = [
    "report",
    "essay",
    "assignment",
    "lab",
    "presentation",
    "study",
    "review",
    "analysis",
    "proposal",
]
COMPLEXITY_LOW = [
    "email",
    "reply",
    "read",
    "watch",
    "call",
    "meeting",
    "form",
    "submit",
]


def infer_complexity(task_title: str) -> int:
    title = (task_title or "").lower()
    if any(w in title for w in COMPLEXITY_HIGH):
        return 3
    if any(w in title for w in COMPLEXITY_MED):
        return 2
    return 1


def complexity_label(score: int) -> str:
    return {3: "high complexity", 2: "medium complexity", 1: "quick task"}.get(
        score, "unknown"
    )


# P1 (most urgent) .. P4 (least urgent), on the same 1-4 scale priority_score
# multiplies by 2 — same range infer_complexity() produces, so a Belki-tagged
# priority and a keyword-guessed complexity are comparable magnitudes.
BELKI_PRIORITY_WEIGHT = {"P1": 4, "P2": 3, "P3": 2, "P4": 1}


def belki_priority_weight(priority: str | None) -> int | None:
    """Weight for a Belki priority:: tag, or None if the task doesn't carry one.

    A task the user explicitly tagged P4 must not out-rank one tagged P2 just
    because its title happens to contain a complexity keyword ("build" is on
    COMPLEXITY_HIGH regardless of whether the task is actually late-stage
    infra). Callers use this in place of infer_complexity() whenever it
    returns non-None; ad-hoc, non-Belki tasks carry no priority:: and keep
    falling back to the keyword guess.
    """
    return BELKI_PRIORITY_WEIGHT.get((priority or "").strip().upper())


def clean_name(summary: str) -> str:
    return (summary or "").replace(DEADLINE_PREFIX, "").replace("— DUE", "").strip()


# --- DB ---
_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    action      TEXT NOT NULL,
    event_id    TEXT,
    task_name   TEXT,
    complexity  INTEGER,
    due_date    TEXT,
    new_date    TEXT,
    reason      TEXT,
    origin      TEXT,
    extra       TEXT
);
CREATE INDEX IF NOT EXISTS idx_te_name ON task_events(task_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_te_action_ts ON task_events(action, ts);
CREATE TABLE IF NOT EXISTS state (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


def _log(entry: str):
    try:
        timestamp = datetime.datetime.now(TORONTO_TZ).strftime("%Y-%m-%d %H:%M")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{timestamp}] {entry}\n")
    except Exception:
        pass


def _connect() -> sqlite3.Connection:
    return sqlite3.connect(DB_PATH, timeout=5)


def init_db():
    parent = os.path.dirname(DB_PATH)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with _connect() as conn:
        conn.executescript(_SCHEMA)


# --- WRITE SIDE ---
# Session-bump reconciliation: the scheduler session has no "move event" tool,
# so it bumps a task by delete + create. We remember recent deletes by task
# name and convert a matching create into a single 'pushed' row.
_recent_deletes: dict[str, tuple[int, str, float]] = {}
_BUMP_WINDOW_SECONDS = 180


def record(
    action: str,
    *,
    event_id=None,
    task_name=None,
    due_date=None,
    new_date=None,
    reason=None,
    origin=None,
    extra: dict | None = None,
    ts_override: str | None = None,
) -> int | None:
    try:
        ts = ts_override or datetime.datetime.now(TORONTO_TZ).isoformat(
            timespec="seconds"
        )
        complexity = infer_complexity(task_name) if task_name else None
        with _connect() as conn:
            cur = conn.execute(
                "INSERT INTO task_events "
                "(ts, action, event_id, task_name, complexity, due_date, new_date, reason, origin, extra) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    ts,
                    action,
                    event_id,
                    task_name,
                    complexity,
                    due_date,
                    new_date,
                    reason,
                    origin,
                    json.dumps(extra) if extra else None,
                ),
            )
            return cur.lastrowid
    except Exception as e:
        _log(f"[LEDGER] record({action}) failed: {e}")
        return None


def _event_fields(event: dict) -> tuple[str | None, str, str | None]:
    name = clean_name(event.get("summary", ""))
    due = (event.get("start", {}) or {}).get("dateTime", "")[:10] or None
    return event.get("id"), name, due


def record_created(event: dict, origin="normal", estimate=None, project=None):
    eid, name, due = _event_fields(event)
    hit = _recent_deletes.pop(name.lower(), None) if name else None
    if hit:
        row_id, old_due, t0 = hit
        if time.monotonic() - t0 <= _BUMP_WINDOW_SECONDS and due:
            try:
                with _connect() as conn:
                    conn.execute(
                        "UPDATE task_events "
                        "SET action='pushed', due_date=?, new_date=?, origin='session_bump' "
                        "WHERE id=?",
                        (old_due, due, row_id),
                    )
                return
            except Exception as e:
                _log(f"[LEDGER] session-bump reconcile failed: {e}")
    extra = {}
    if estimate is not None:
        extra["estimate"] = estimate
    if project:
        extra["project"] = project
    record(
        "created",
        event_id=eid,
        task_name=name,
        due_date=due,
        origin=origin,
        extra=extra or None,
    )


def record_deleted(event: dict):
    eid, name, due = _event_fields(event)
    row_id = record("deleted", event_id=eid, task_name=name, due_date=due)
    if row_id and name:
        now = time.monotonic()
        for k in [
            k
            for k, (_, _, t) in _recent_deletes.items()
            if now - t > _BUMP_WINDOW_SECONDS
        ]:
            _recent_deletes.pop(k, None)
        _recent_deletes[name.lower()] = (row_id, due, now)


def record_pushed(event: dict, new_date: str, reason: str, origin: str, old_due=None):
    eid, name, due = _event_fields(event)
    record(
        "pushed",
        event_id=eid,
        task_name=name,
        due_date=old_due or due,
        new_date=new_date,
        reason=reason,
        origin=origin,
    )


_META_LINE_RE = {
    "project": re.compile(r"^project=(.+)$", re.M),
    "estimate": re.compile(r"^estimate=(\d+)$", re.M),
}


def _meta_field(event: dict, key: str):
    """Reads one [TETHER_META] field straight off the event description.

    ledger.py deliberately doesn't import main.parse_meta — the ledger must
    stay importable on its own (`python ledger.py` is the smoke test).
    """
    m = _META_LINE_RE[key].search(event.get("description", "") or "")
    return m.group(1).strip() if m else None


def record_completed(event: dict):
    # Carry project and estimate onto the completed row. Without them a
    # completion can't be attributed, and velocity() — which is what makes
    # project deadlines forecastable against real output rather than against
    # a task list that churns every session — has nothing to measure.
    extra = {}
    project = _meta_field(event, "project")
    estimate = _meta_field(event, "estimate")
    if project:
        extra["project"] = project
    if estimate:
        extra["estimate"] = int(estimate)
    eid, name, due = _event_fields(event)
    record("completed", event_id=eid, task_name=name, due_date=due, extra=extra or None)


def record_kept(event: dict):
    eid, name, due = _event_fields(event)
    record("kept", event_id=eid, task_name=name, due_date=due)


def record_nag_ignored(event: dict, count: int):
    eid, name, due = _event_fields(event)
    record(
        "nag_ignored",
        event_id=eid,
        task_name=name,
        due_date=due,
        origin="midnight",
        extra={"nag_count": count},
    )


def backfill_from_events(events: list, parse_meta) -> int:
    """One-time seed from existing calendar metadata. No-op unless the table is empty.

    Push dates are unrecoverable from TETHER_META, so only 'created' rows are
    written (origin='backfill', prior_pushes in extra); slip/on-time stats
    exclude backfill rows.
    """
    try:
        with _connect() as conn:
            if conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0]:
                return 0
    except Exception as e:
        _log(f"[LEDGER] backfill precheck failed: {e}")
        return 0
    inserted = 0
    seen = set()
    for e in events:
        eid, name, due = _event_fields(e)
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        meta = parse_meta(e)
        created_at = meta.get("created_at", "")
        ts = f"{created_at}T00:00:00" if created_at else None
        row = record(
            "created",
            event_id=eid,
            task_name=name,
            due_date=due,
            origin="backfill",
            extra={"prior_pushes": meta.get("pushes", 0)},
            ts_override=ts,
        )
        if row:
            inserted += 1
    return inserted


# --- STATE (single-active-project etc.) ---
def get_state(key: str, default=None):
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT value FROM state WHERE key=?", (key,)
            ).fetchone()
            return row[0] if row else default
    except Exception as e:
        _log(f"[LEDGER] get_state({key}) failed: {e}")
        return default


def set_state(key: str, value: str):
    try:
        with _connect() as conn:
            conn.execute(
                "INSERT INTO state (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
    except Exception as e:
        _log(f"[LEDGER] set_state({key}) failed: {e}")


# --- READ SIDE ---
def _cutoff(days: int) -> str:
    return (
        datetime.datetime.now(TORONTO_TZ) - datetime.timedelta(days=days)
    ).isoformat(timespec="seconds")


def push_count(task_name: str) -> int:
    try:
        with _connect() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM task_events "
                "WHERE action='pushed' AND task_name=? COLLATE NOCASE",
                (task_name,),
            ).fetchone()[0]
    except Exception:
        return 0


def completed_names() -> set:
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT lower(task_name) FROM task_events "
                "WHERE action='completed' AND task_name IS NOT NULL"
            ).fetchall()
            return {r[0] for r in rows}
    except Exception:
        return set()


def _project_rows(actions: tuple, days: int) -> list:
    """(ts, extra-dict) for rows in the window that carry a project tag."""
    marks = ",".join("?" * len(actions))
    try:
        with _connect() as conn:
            rows = conn.execute(
                f"SELECT ts, extra FROM task_events WHERE action IN ({marks}) "
                "AND extra IS NOT NULL AND ts >= ?",
                (*actions, _cutoff(days)),
            ).fetchall()
    except Exception:
        return []
    out = []
    for ts, extra in rows:
        try:
            out.append((ts, json.loads(extra)))
        except Exception:
            continue
    return out


def velocity(project: str, days: int = 28) -> float:
    """Evenings of work completed per week for a project.

    Measured, not projected. This is the whole point of tracking it: summing
    the estimates still open forecasts nothing when every session adds cards,
    so the deadline sets the stakes and this sets the rate. A completion with
    no estimate recorded counts as one evening.
    """
    total = 0
    for _, extra in _project_rows(("completed",), days):
        if (extra.get("project") or "").lower() == (project or "").lower():
            total += extra.get("estimate") or 1
    return round(total / (days / 7.0), 2)


def days_since_activity(project: str, days: int = 180):
    """Days since this project last moved, or None if it never has."""
    newest = None
    for ts, extra in _project_rows(("completed", "created", "pushed"), days):
        if (extra.get("project") or "").lower() == (project or "").lower():
            if newest is None or ts > newest:
                newest = ts
    if newest is None:
        return None
    try:
        then = datetime.datetime.fromisoformat(newest)
    except ValueError:
        return None
    now = datetime.datetime.now(TORONTO_TZ)
    if then.tzinfo is None:
        then = TORONTO_TZ.localize(then)
    return max((now - then).days, 0)


def weekly_counts(days: int = 7) -> dict:
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT action, COUNT(*) FROM task_events "
                "WHERE ts >= ? AND origin IS NOT 'backfill' GROUP BY action",
                (_cutoff(days),),
            ).fetchall()
            return dict(rows)
    except Exception:
        return {}


def avg_slip_days(complexity: int | None = None, days: int = 90) -> float | None:
    try:
        q = (
            "SELECT AVG(julianday(new_date) - julianday(due_date)) FROM task_events "
            "WHERE action='pushed' AND origin IS NOT 'backfill' "
            "AND new_date IS NOT NULL AND due_date IS NOT NULL AND ts >= ?"
        )
        params: list = [_cutoff(days)]
        if complexity is not None:
            q += " AND complexity=?"
            params.append(complexity)
        with _connect() as conn:
            val = conn.execute(q, params).fetchone()[0]
            return round(val, 1) if val is not None else None
    except Exception:
        return None


def on_time_rate(days: int = 30) -> tuple[int, int] | None:
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT ts, due_date FROM task_events "
                "WHERE action='completed' AND origin IS NOT 'backfill' "
                "AND due_date IS NOT NULL AND ts >= ?",
                (_cutoff(days),),
            ).fetchall()
    except Exception:
        return None
    if not rows:
        return None
    on_time = sum(1 for ts, due in rows if ts[:10] <= due)
    return on_time, len(rows)


def _is_open(conn: sqlite3.Connection, task_name: str) -> bool:
    row = conn.execute(
        "SELECT MAX(CASE WHEN action='created' THEN id END), "
        "MAX(CASE WHEN action IN ('completed','deleted') THEN id END) "
        "FROM task_events WHERE task_name=? COLLATE NOCASE",
        (task_name,),
    ).fetchone()
    last_created, last_closed = row
    if last_closed is None:
        return True
    return last_created is not None and last_created > last_closed


def most_pushed_open_task(days: int = 90) -> tuple[str, int] | None:
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT task_name, COUNT(*) AS c FROM task_events "
                "WHERE action='pushed' AND ts >= ? AND task_name IS NOT NULL "
                "GROUP BY task_name COLLATE NOCASE ORDER BY c DESC",
                (_cutoff(days),),
            ).fetchall()
            for name, count in rows:
                if _is_open(conn, name):
                    return name, count
    except Exception:
        pass
    return None


def _normalize_reason(reason: str) -> str:
    r = re.sub(r"[^\w\s]", "", (reason or "").lower())
    return re.sub(r"\s+", " ", r).strip()


def recurring_reasons(min_count: int = 3, days: int = 90) -> list[tuple[str, str, int]]:
    """(task_name, reason, count) for tasks pushed min_count+ times citing the same reason."""
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT task_name, reason FROM task_events "
                "WHERE action='pushed' AND ts >= ? "
                "AND task_name IS NOT NULL AND reason IS NOT NULL",
                (_cutoff(days),),
            ).fetchall()
    except Exception:
        return []
    counts: dict[tuple[str, str], list] = {}
    for name, reason in rows:
        norm = _normalize_reason(reason)
        if not norm:
            continue
        key = (name.lower(), norm)
        entry = counts.setdefault(key, [name, reason, 0])
        entry[2] += 1
    return [
        (name, reason, c) for (name, reason, c) in counts.values() if c >= min_count
    ]


def push_clusters(days: int = 30) -> dict[int, int]:
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT complexity, COUNT(*) FROM task_events "
                "WHERE action='pushed' AND ts >= ? AND complexity IS NOT NULL "
                "GROUP BY complexity",
                (_cutoff(days),),
            ).fetchall()
            return dict(rows)
    except Exception:
        return {}


def retro_lines(min_rows: int = 5) -> list[str]:
    """Deterministic stats block for the weekly summary."""
    try:
        with _connect() as conn:
            total = conn.execute(
                "SELECT COUNT(*) FROM task_events WHERE origin IS NOT 'backfill'"
            ).fetchone()[0]
    except Exception as e:
        _log(f"[LEDGER] retro failed: {e}")
        return []
    if total < min_rows:
        # Silence, not "not enough data yet": a line that says nothing is one
        # more line to read past every Sunday.
        return []

    lines = []
    wc = weekly_counts(7)
    lines.append(
        f"Last 7 days: {wc.get('created', 0)} added, "
        f"{wc.get('completed', 0)} done, {wc.get('pushed', 0)} push(es)"
    )
    rate = on_time_rate(30)
    if rate:
        on, tot = rate
        lines.append(f"On time: {round(100 * on / tot)}% over 30 days ({on} of {tot})")
    for name, reason, count in recurring_reasons():
        lines.append(
            f'💬 {short_title(name)} pushed {fmt_times(count)} for "{reason}" — park it?'
        )
    return lines


if __name__ == "__main__":
    init_db()
    print("\n".join(retro_lines()))


# --- GLOBAL GRADE ---
# One running score (0-100) replayed from task_events, so nothing extra is
# stored and existing history counts from day one. Pushes and ignored-nag
# days chip it down; completions earn it back; every day it drifts a little
# toward GRADE_BASELINE so an old bad week fades instead of pinning an F
# forever. Reporting only — never feeds scheduling or nag cadence.
GRADE_BASELINE = 80.0
GRADE_DRIFT = 0.05          # fraction of the gap to baseline closed per day
# Every increment below was halved 2026-11-21 (Simon: "the grade moves too
# fast"). Replayed against the VM ledger (138 rows, Jul-Nov): biggest 7-day
# swing +15/-24 -> +9/-15, largest one-day move 15 -> 7.6, weeks moving 8+
# points 36 of 108 -> 6, mean unchanged (82). Halving only the completion
# gain was rejected: it dropped the mean to 74 and left the swings as large.
GRADE_PUSH_BASE = 1.5       # nth push on the same task costs base * n ...
GRADE_PUSH_MAX = 4.5        # ... capped here
GRADE_NAG_DAY = 1.0         # per task per day its nags went ignored
GRADE_NAG_DAY_CAP = 3.0     # total ignored-nag cost in one day
GRADE_COMPLETE = 1.5
GRADE_ON_TIME_BONUS = 0.5

_LETTERS = [(93, "A"), (90, "A-"), (87, "B+"), (83, "B"), (80, "B-"),
            (77, "C+"), (73, "C"), (70, "C-"), (67, "D+"), (60, "D")]


def grade_letter(score: float) -> str:
    for floor, letter in _LETTERS:
        if score >= floor:
            return letter
    return "F"


def replay_grade(rows: list[tuple], as_of: datetime.date) -> float:
    """rows: (ts, action, task_name, due_date) in ts order. Pure."""
    score = GRADE_BASELINE
    if not rows:
        return score
    pushes: dict[str, int] = {}
    by_day: dict[str, list] = {}
    for r in rows:
        by_day.setdefault(r[0][:10], []).append(r)
    day = datetime.date.fromisoformat(rows[0][0][:10])
    while day <= as_of:
        score += (GRADE_BASELINE - score) * GRADE_DRIFT
        nag_cost = 0.0
        for ts, action, name, due in by_day.get(day.isoformat(), []):
            key = (name or "").lower()
            if action == "pushed":
                pushes[key] = pushes.get(key, 0) + 1
                score -= min(GRADE_PUSH_BASE * pushes[key], GRADE_PUSH_MAX)
            elif action == "nag_ignored":
                nag_cost += GRADE_NAG_DAY
            elif action == "completed":
                gain = GRADE_COMPLETE + (
                    GRADE_ON_TIME_BONUS if due and ts[:10] <= due else 0
                )
                # Gains shrink as the score nears 100 (full value at the
                # baseline, nothing at 100). Tuned 2026-11-08 against the VM
                # ledger: flat +4/+2 sat at 100 for 51 of 125 days, so a
                # normal week of completions erased every push and nag.
                score += gain * max(0.0, (100 - score) / (100 - GRADE_BASELINE))
                pushes.pop(key, None)
        score -= min(nag_cost, GRADE_NAG_DAY_CAP)
        score = max(0.0, min(100.0, score))
        day += datetime.timedelta(days=1)
    return score


def _grade_rows() -> list[tuple]:
    with _connect() as conn:
        return conn.execute(
            "SELECT ts, action, task_name, due_date FROM task_events "
            "WHERE action IN ('pushed','nag_ignored','completed') "
            "AND origin IS NOT 'backfill' ORDER BY ts"
        ).fetchall()


def format_grade_line(
    now: float, week_ago: float, pushes: int, nags: int, done: int
) -> str:
    """`🎓 B- (81), down 4 this week — 3 pushes, 2 days of ignored nags, 4 done`.

    Pure and separate from grade_line() so the wording can be tested without
    a database, a clock or a replay window. "down 4" rather than "▼4": the
    arrow needs a legend, the words don't.
    """
    delta = round(now) - round(week_ago)
    change = f"up {delta}" if delta > 0 else f"down {-delta}" if delta < 0 else "no change"
    return (
        f"🎓 {grade_letter(now)} ({round(now)}), {change} this week — "
        f"{pushes} push{'es' if pushes != 1 else ''}, "
        f"{nags} day{'s' if nags != 1 else ''} of ignored nags, {done} done"
    )


def grade_line() -> str | None:
    try:
        rows = _grade_rows()
    except Exception as e:
        _log(f"[LEDGER] grade failed: {e}")
        return None
    today = datetime.datetime.now(TORONTO_TZ).date()
    now = replay_grade(rows, today)
    week_ago = replay_grade(rows, today - datetime.timedelta(days=7))
    since = (today - datetime.timedelta(days=6)).isoformat()
    recent = [r for r in rows if r[0][:10] >= since]
    n = {a: sum(1 for r in recent if r[1] == a) for a in ("pushed", "nag_ignored", "completed")}
    return format_grade_line(now, week_ago, n["pushed"], n["nag_ignored"], n["completed"])
