import belki_import

CARD = """- [ ] End card thing
  id:: task-endcard1-4h7m2q
  project:: Tiffy's Classroom
  priority:: P4
- [ ] Replay probe
  id:: task-1hs4mvme-qxfpw0
  short:: replay
  project:: ACC Race Engineer
- [ ] Another end card
  id:: task-endcard1-zzzzzz
  project:: Tiffy's Classroom
"""


def _parse(tmp_path):
    p = tmp_path / "2026-10.md"
    p.write_text(CARD, encoding="utf-8")
    return belki_import.parse_data_file(str(p))


def test_short_field_parsed_and_not_flagged_unknown(tmp_path):
    tasks, _skipped, notes = _parse(tmp_path)
    by_name = {t["name"]: t for t in tasks}
    assert by_name["Replay probe"]["short"] == "replay"
    assert by_name["End card thing"]["short"] is None
    assert not any("short" in n and "unknown" in n.lower() for n in notes)


def test_short_collision_notes(tmp_path):
    tasks, _s, _n = _parse(tmp_path)
    notes = belki_import.short_name_collision_notes(tasks)
    assert len(notes) == 1
    assert '"endcard1"' in notes[0]
    assert "End card thing" in notes[0] and "Another end card" in notes[0]


def test_collision_ignores_done_tasks(tmp_path):
    tasks, _s, _n = _parse(tmp_path)
    tasks[2]["done"] = True
    assert belki_import.short_name_collision_notes(tasks) == []


UPDATE_CARD = """- [ ] Card with progress notes
  id:: task-updnote1-abc123
  project:: Tether
  update:: 2026-10-18 verified on device; next step
    is the merge, see deadline:: notes in the PR
"""


def test_update_field_not_flagged_unknown(tmp_path):
    p = tmp_path / "2026-10.md"
    p.write_text(UPDATE_CARD, encoding="utf-8")
    tasks, _skipped, notes = belki_import.parse_data_file(str(p))
    assert len(tasks) == 1
    assert notes == []


def test_touches_and_done_when_not_flagged_unknown(tmp_path):
    # /update writes both on every new card.
    p = tmp_path / "2026-12.md"
    p.write_text(
        "- [ ] Paint the fence\n  project:: Home\n  estimate:: 1\n"
        "  touches:: shed\n  done_when:: it is green\n  deadline:: 2026-12-30\n",
        encoding="utf-8",
    )
    _tasks, _skipped, notes = belki_import.parse_data_file(str(p))
    # The typo is still caught; only the two real fields go quiet.
    assert len(notes) == 1 and "deadline::" in notes[0]
