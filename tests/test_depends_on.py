import belki_import

CARDS = """- [x] Part A
  id:: task-parta-aaaaaa
  project:: Orbit
- [ ] Part B
  id:: task-partb-bbbbbb
  project:: Orbit
- [ ] Merge both
  id:: task-merge-cccccc
  project:: Orbit
  depends_on:: task-parta-aaaaaa, task-partb-bbbbbb
- [ ] Single parent done
  id:: task-single-dddddd
  project:: Orbit
  depends_on:: task-parta-aaaaaa
- [ ] One typo one real
  id:: task-typo-eeeeee
  project:: Orbit
  depends_on:: task-nope-zzzzzz, task-partb-bbbbbb
- [ ] All typos
  id:: task-alltypo-ffffff
  project:: Orbit
  depends_on:: task-nope-zzzzzz,task-typo-eeeeee
"""


def _resolve(tmp_path):
    p = tmp_path / "2026-12.md"
    p.write_text(CARDS, encoding="utf-8")
    tasks, _skipped, _notes = belki_import.parse_data_file(str(p))
    notes = belki_import.annotate_dependencies(tasks)
    return {t["name"]: t for t in tasks}, notes


def test_multi_parent_blocks_until_all_done(tmp_path):
    by, _ = _resolve(tmp_path)
    assert by["Merge both"]["blocked_by"]["name"] == "Part B"


def test_single_parent_still_works(tmp_path):
    by, _ = _resolve(tmp_path)
    assert by["Single parent done"]["blocked_by"] is None


def test_missing_id_ignored_but_real_one_blocks(tmp_path):
    by, notes = _resolve(tmp_path)
    assert by["One typo one real"]["blocked_by"]["name"] == "Part B"
    assert any("task-nope-zzzzzz not found" in n for n in notes)


def test_parent_list_with_open_parent_blocks(tmp_path):
    by, _ = _resolve(tmp_path)
    # task-typo-eeeeee exists and is open, so it still blocks.
    assert by["All typos"]["blocked_by"]["name"] == "One typo one real"


def test_multi_parent_unblocks_when_all_done(tmp_path):
    p = tmp_path / "2026-12.md"
    p.write_text(CARDS.replace("- [ ] Part B", "- [x] Part B"), encoding="utf-8")
    tasks, _s, _n = belki_import.parse_data_file(str(p))
    belki_import.annotate_dependencies(tasks)
    by = {t["name"]: t for t in tasks}
    assert by["Merge both"]["blocked_by"] is None
