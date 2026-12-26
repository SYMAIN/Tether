"""What Tether says: the briefing, reminders, end of day and replies.

main.py runs for real here; only its edges are replaced. Google Calendar is a
dict of events, Discord is a list of sent messages, the clock is set by hand,
and the log and ledger live in a temp folder so a test run can't mark a real
job as already sent.
"""

import asyncio
import copy
import datetime
import os
import types

import pytest

os.environ.setdefault("DISCORD_USER_ID", "1")

main = pytest.importorskip("main")


# --- the edges ---
class _Call:
    def __init__(self, run):
        self.execute = run


class FakeCalendar:
    """The Google Calendar calls main.py makes, over a dict of events."""

    def __init__(self):
        self.store = {}
        self.writes = []

    def add(self, *events):
        for e in events:
            self.store[e["id"]] = copy.deepcopy(e)

    def events(self):
        return self

    @staticmethod
    def _time(edge):
        t = datetime.datetime.fromisoformat(edge.get("dateTime") or edge["date"])
        return t if t.tzinfo else main.TORONTO_TZ.localize(t)

    def list(self, timeMin, timeMax=None, maxResults=250, **_):
        lo = datetime.datetime.fromisoformat(timeMin)
        hi = datetime.datetime.fromisoformat(timeMax) if timeMax else None
        # As Google documents it: timeMin bounds an event's end, timeMax its
        # start, both exclusive.
        hits = sorted(
            (
                e
                for e in self.store.values()
                if self._time(e["end"]) > lo
                and (hi is None or self._time(e["start"]) < hi)
            ),
            key=lambda e: self._time(e["start"]),
        )
        return _Call(lambda: {"items": copy.deepcopy(hits[:maxResults])})

    def get(self, calendarId, eventId):
        return _Call(lambda: copy.deepcopy(self.store[eventId]))

    def update(self, calendarId, eventId, body):
        def run():
            self.store[eventId] = copy.deepcopy(body)
            self.writes.append(eventId)
            return body

        return _Call(run)

    def delete(self, calendarId, eventId):
        return _Call(lambda: self.store.pop(eventId))


class FakeUser:
    def __init__(self):
        self.sent = []  # (text, card title) per Discord message
        self.failures = 0  # sends left to reject

    async def send(self, content=None, *, embed=None, view=None):
        if self.failures:
            self.failures -= 1
            raise RuntimeError("Discord said no")
        self.sent.append((content, embed.title if embed else None))


def at(day, hour, minute=0, second=0):
    return main.TORONTO_TZ.localize(
        datetime.datetime(2026, 12, day, hour, minute, second)
    )


@pytest.fixture
def tether(monkeypatch, tmp_path):
    t = types.SimpleNamespace(now=at(24, 9), calendar=FakeCalendar(), user=FakeUser())

    class Clock(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return t.now.astimezone(tz)

    async def fetch_user(_id):
        return t.user

    monkeypatch.setattr(main, "datetime", types.SimpleNamespace(
        datetime=Clock, date=datetime.date,
        timedelta=datetime.timedelta, timezone=datetime.timezone,
    ))
    monkeypatch.setattr(main, "get_service", lambda: t.calendar)
    monkeypatch.setattr(main, "bot", types.SimpleNamespace(fetch_user=fetch_user))
    monkeypatch.setattr(main, "LOG_FILE", str(tmp_path / "tether.log"))
    monkeypatch.setattr(main.ledger, "LOG_FILE", str(tmp_path / "tether.log"))
    monkeypatch.setattr(main.ledger, "DB_PATH", str(tmp_path / "ledger.db"))
    monkeypatch.setattr(main.ledger, "grade_line", lambda: None)
    main.ledger.init_db()
    for name, value in (
        ("unacknowledged_overdue", set()), ("nag_count", 0),
        ("task_nag_counts", {}), ("kept_today", set()),
    ):
        monkeypatch.setattr(main, name, value)
    return t


def task(name, due, short, priority="P3", text="", **meta):
    edge = {"dateTime": f"{due}T23:59:00-05:00"}
    body = f"\n\n{text}" if text else ""
    return {
        "id": short,
        "summary": f"⏰ {name} — DUE",
        "description": main.build_meta(short=short, priority=priority, **meta)
        + f"\nOriginally due: {due}{body}",
        "start": edge,
        "end": dict(edge),
    }


def all_day(name, first, after):
    return {"id": name, "summary": name, "start": {"date": first}, "end": {"date": after}}


FENCE = task("Paint the fence", "2026-12-23", "fence")  # overdue on the 24th
BANK = task("Call the bank", "2026-12-24", "bank")  # due that night
TAX = task("File the tax form", "2026-12-28", "tax", "P1")  # due Monday
GYM = {
    "id": "gym",
    "summary": "Gym",
    "start": {"dateTime": "2026-12-24T18:00:00-05:00"},
    "end": {"dateTime": "2026-12-24T19:00:00-05:00"},
}


# --- the 09:00 briefing ---
# On 2026-12-24 it said "Today: nothing on the calendar" between an overdue
# task and one due that night.
def briefing(t):
    asyncio.run(main.morning_briefing())
    return t.user.sent[-1][0].split("\n")


def test_briefing_makes_no_empty_calendar_claim_next_to_tasks(tether):
    tether.calendar.add(FENCE, BANK, TAX)
    assert briefing(tether) == [
        "☀️ Thursday, Dec 24",
        "Overdue: Paint the fence (fence)",
        "🎯 Focus: File the tax form (tax) — due Mon",
        "⏰ Also due tonight: Call the bank (bank)",
    ]


def test_briefing_with_only_an_overdue_task_makes_no_claim(tether):
    tether.calendar.add(FENCE)
    assert briefing(tether) == ["☀️ Thursday, Dec 24", "Overdue: Paint the fence (fence)"]


def test_briefing_with_only_an_upcoming_task_makes_no_claim(tether):
    tether.calendar.add(TAX)
    assert briefing(tether) == [
        "☀️ Thursday, Dec 24",
        "🎯 Focus: File the tax form (tax) — due Mon",
    ]


def test_briefing_on_an_empty_day_still_says_so(tether):
    assert briefing(tether) == ["☀️ Thursday, Dec 24", "Today: nothing on the calendar"]


def test_briefing_lists_timed_and_all_day_events(tether):
    tether.calendar.add(FENCE, GYM, all_day("Day off", "2026-12-24", "2026-12-25"))
    assert "Today: Day off, Gym 6–7pm" in briefing(tether)


def test_briefing_lists_a_multi_day_event_on_a_middle_day(tether):
    tether.calendar.add(all_day("Trip", "2026-12-23", "2026-12-26"))
    assert "Today: Trip" in briefing(tether)


def test_briefing_leaves_out_all_day_events_on_other_days(tether):
    # `end` is exclusive: an event ending on the 24th was over on the 23rd.
    tether.calendar.add(
        all_day("Ended", "2026-12-23", "2026-12-24"),
        all_day("Tomorrow", "2026-12-25", "2026-12-26"),
    )
    assert "Today: nothing on the calendar" in briefing(tether)


# --- the card's text stays on the event ---
# The midnight job and every push rebuilt the description without it. The next
# sync put it back, counted that as an edit and sent a DM about nothing.
NOTE = "Use the leftover green paint.\nBrushes are in the shed."


def description(t):
    return t.calendar.store["fence"]["description"]


def test_midnight_job_keeps_the_card_text(tether):
    tether.now = at(25, 0)
    tether.calendar.add(task("Paint the fence", "2026-12-23", "fence", text=NOTE))
    main.unacknowledged_overdue.add("fence")
    asyncio.run(main.midnight_nag_persist())
    assert "nag_ignored=1" in description(tether)
    assert description(tether).endswith(f"Originally due: 2026-12-23\n\n{NOTE}")


def test_push_keeps_the_card_text(tether):
    tether.calendar.add(task("Paint the fence", "2026-12-23", "fence", text=NOTE))
    [event] = main.get_overdue_tether_events()
    main.do_push(event, "rain", {"target_date": "2026-12-27", "explicit_when": True}, "")
    assert "pushes=1" in description(tether)
    assert description(tether).endswith(f"Originally due: 2026-12-23\n\n{NOTE}")


def test_push_count_update_keeps_the_card_text(tether):
    tether.calendar.add(task("Paint the fence", "2026-12-23", "fence", text=NOTE))
    main.update_event_meta("fence", 2)
    assert "pushes=2" in description(tether)
    assert description(tether).endswith(f"Originally due: 2026-12-23\n\n{NOTE}")


def test_hand_made_event_keeps_its_own_notes(tether):
    # No sync ever restores these: dropped once, they were gone.
    event = task("Paint the fence", "2026-12-23", "fence")
    event["description"] = "Ask the neighbour first."
    tether.calendar.add(event)
    main.unacknowledged_overdue.add("fence")
    asyncio.run(main.midnight_nag_persist())
    assert description(tether).endswith("Originally due: 2026-12-23\n\nAsk the neighbour first.")


def test_sync_after_midnight_has_nothing_to_report(tether, monkeypatch, tmp_path):
    (tmp_path / "Data").mkdir()
    (tmp_path / "Data" / "2026-12.md").write_text(
        "- [ ] Paint the fence\n  id:: task-fence-aaaaaa\n  priority:: P3\n"
        "  project:: Home\n  short:: fence\n  estimate:: 1\n  touches:: shed\n"
        "  done_when:: it is green\n  description:: Use the leftover green paint.\n",
        encoding="utf-8",
    )
    (tmp_path / "projects.md").write_text("- Home\n  status:: active\n", encoding="utf-8")
    monkeypatch.setattr(main.belki_import, "BELKI_PATH", str(tmp_path))
    tether.now = at(25, 0)
    tether.calendar.add(task(
        "Paint the fence", "2026-12-23", "fence", text="Use the leftover green paint.",
        belki_id="task-fence-aaaaaa", project="Home", estimate=1,
    ))
    main.unacknowledged_overdue.add("fence")
    asyncio.run(main.midnight_nag_persist())
    tether.user.sent.clear()
    tether.now = at(25, 0, 30)
    asyncio.run(main.dm_sync_result(*main.run_belki_sync()))
    assert tether.user.sent == []


# --- "all clear" only when it is ---
# Each of these looked at upcoming tasks or at overdue ones, never both.
LATE = task("Renew the permit", "2026-12-22", "permit")  # also overdue on the 24th


def end_of_day(t):
    t.now = at(24, 22)
    asyncio.run(main.eod_sweep())
    return [text for text, _ in t.user.sent]


def test_end_of_day_names_what_is_still_due_tonight(tether):
    tether.calendar.add(BANK, TAX)
    assert end_of_day(tether) == ["⏰ EOD — still due tonight: Call the bank (bank)"]


def test_end_of_day_is_clear_when_nothing_is_due_tonight(tether):
    tether.calendar.add(TAX)
    assert end_of_day(tether) == ["✅ EOD — nothing overdue, nothing due tonight."]


def test_end_of_day_leaves_overdue_tasks_to_the_reminders(tether):
    tether.calendar.add(FENCE, BANK)
    assert end_of_day(tether) == []


def test_due_date_question_finds_an_overdue_task(tether):
    tether.calendar.add(FENCE, TAX)
    assert main.do_query("fence") == "**[fence] Paint the fence** was due 2026-12-23 and is overdue."


def test_due_date_question_on_an_upcoming_task(tether):
    tether.calendar.add(FENCE, TAX)
    assert main.do_query("tax") == "**[tax] File the tax form** is due 2026-12-28."


def test_due_date_question_on_an_unknown_task(tether):
    tether.calendar.add(FENCE)
    assert main.do_query("piano") == "No scheduled task matching **piano**."


def test_finishing_a_task_mentions_the_overdue_one_that_is_left(tether):
    tether.calendar.add(FENCE, LATE)
    done = main.get_overdue_tether_events()[1]
    assert main.do_complete(done) == (
        "✅ **[fence] Paint the fence** done. "
        "Up next: **[permit] Renew the permit** — due 2026-12-22."
    )


def test_finishing_the_last_task_clears_the_queue(tether):
    tether.calendar.add(FENCE)
    [done] = main.get_overdue_tether_events()
    assert main.do_complete(done) == "✅ **[fence] Paint the fence** done. Queue is clear."


# --- reminder pace ---
# One round every 30 minutes was too many to act on.
@pytest.fixture
def nagging(tether, monkeypatch):
    tether.syncs = 0

    def sync():
        tether.syncs += 1
        return "", 0, 0, 0, main.belki_import.STATUS_OK

    monkeypatch.setattr(main, "run_belki_sync", sync)
    monkeypatch.setattr(main, "last_nag_at", None)
    return tether


def rounds(t, start, end):
    """Runs the 30-minute job from start to end; returns when a round went out."""
    times, t.now = [], start
    while t.now <= end:
        before = len(t.user.sent)
        asyncio.run(main.send_overdue_nag())
        if len(t.user.sent) > before:
            times.append(f"{t.now:%H:%M}")
        t.now += datetime.timedelta(minutes=30)
    return times


def test_two_quick_reminders_then_one_every_two_hours(nagging):
    nagging.calendar.add(FENCE)
    assert rounds(nagging, at(24, 9), at(24, 16)) == ["09:00", "09:30", "11:30", "13:30", "15:30"]


def test_overnight_reminders_stay_on_the_hour(nagging):
    nagging.calendar.add(FENCE)
    assert rounds(nagging, at(25, 0), at(25, 9, 30)) == [
        "00:00", "01:00", "03:00", "05:00", "07:00", "09:00",
    ]


def test_a_slow_sync_does_not_cost_a_round(nagging):
    nagging.calendar.add(FENCE)
    # The clock is read after the sync, so rounds are never exactly 2 h apart.
    for when in (at(24, 9, 0, 50), at(24, 9, 30, 50), at(24, 11, 30, 5)):
        nagging.now = when
        asyncio.run(main.send_overdue_nag())
    assert len(nagging.user.sent) == 3


def test_a_newly_overdue_task_does_not_wait_for_the_next_round(nagging):
    due = {"dateTime": "2026-12-24T10:10:00-05:00"}
    nagging.calendar.add(FENCE, {**task("Post the letter", "2026-12-24", "letter"), "start": due, "end": due})
    assert rounds(nagging, at(24, 9), at(24, 13)) == ["09:00", "09:30", "10:30", "12:30"]


def test_the_belki_sync_still_runs_every_30_minutes(nagging):
    nagging.calendar.add(FENCE)
    rounds(nagging, at(24, 9), at(24, 12))
    assert nagging.syncs == 7


def test_a_round_is_one_message_per_task(nagging):
    nagging.calendar.add(FENCE, task("Renew the permit", "2026-12-22", "permit", "P1"))
    asyncio.run(main.send_overdue_nag())
    (first, title1), (second, title2) = nagging.user.sent
    assert (title1, title2) == ("Renew the permit", "Paint the fence")
    assert first.startswith("📋") and second is None


def test_the_header_moves_on_if_the_first_card_fails(nagging):
    nagging.calendar.add(FENCE, task("Renew the permit", "2026-12-22", "permit", "P1"))
    nagging.user.failures = 1
    asyncio.run(main.send_overdue_nag())
    [(text, title)] = nagging.user.sent
    assert title == "Paint the fence" and text.startswith("📋")


def test_reminder_headers_do_not_name_a_wait_that_is_no_longer_true():
    assert "30 minutes" not in main.nag_summary_header(1)
    assert "An hour in" not in main.nag_summary_header(2)
