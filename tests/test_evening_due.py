import datetime as dt

from belki_import import _evening_due

SUN = dt.date(2026, 12, 27)  # week Mon 12-21 .. Sun 12-27


def test_first_task_due_first_evening():
    # Imported Sunday 12-20: the week starts Monday.
    assert _evening_due(SUN, 0, 1, dt.date(2026, 12, 20)) == dt.date(2026, 12, 21)


def test_tasks_stack_one_evening_each():
    today = dt.date(2026, 12, 20)
    assert _evening_due(SUN, 1, 1, today) == dt.date(2026, 12, 22)
    assert _evening_due(SUN, 2, 2, today) == dt.date(2026, 12, 24)


def test_midweek_import_starts_tomorrow():
    assert _evening_due(SUN, 0, 1, dt.date(2026, 12, 23)) == dt.date(2026, 12, 24)


def test_never_past_sunday():
    assert _evening_due(SUN, 5, 4, dt.date(2026, 12, 20)) == SUN
    assert _evening_due(SUN, 0, 3, dt.date(2026, 12, 26)) == SUN


def test_future_week_starts_its_monday():
    assert _evening_due(dt.date(2027, 1, 3), 0, 1, dt.date(2026, 12, 20)) == dt.date(2026, 12, 28)
