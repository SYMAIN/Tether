"""Daily 6 PM countdown: every deadline from tonight through 7 days out."""

import datetime

from display import upcoming_heads_up

TUE = datetime.date(2026, 12, 1)
D = lambda n: TUE + datetime.timedelta(days=n)


def test_counts_down_and_groups_by_day():
    msg = upcoming_heads_up([(D(5), "Pilot job sources (jobsrc)"), (D(1), "Measure MoTeC (motec)"),
                             (D(5), "Coach goal (coach)")], TUE)
    lines = msg.splitlines()
    assert lines[0] == "📅 **Coming up:** 3 tasks due in the next 7 days."
    assert lines[1] == "• tomorrow: Measure MoTeC (motec)"
    assert lines[2] == "• Sun (5 days): Pilot job sources (jobsrc), Coach goal (coach)"


def test_tonight_and_singular():
    msg = upcoming_heads_up([(TUE, "Tonight task")], TUE)
    assert "1 task due in the next 7 days" in msg
    assert "• tonight: Tonight task" in msg


def test_ignores_overdue_and_beyond_window():
    assert upcoming_heads_up([(D(-1), "Old"), (D(8), "Later")], TUE) is None


def test_includes_day_seven():
    assert "Next Tue" not in (upcoming_heads_up([(D(7), "Edge")], TUE) or "")
    assert "Tue (7 days): Edge" in upcoming_heads_up([(D(7), "Edge")], TUE)


def test_none_when_empty():
    assert upcoming_heads_up([], TUE) is None
