"""`python ledger.py snapshot`, which scripts/backup_ledger.ps1 runs on the VM."""

import os
import pathlib
import sqlite3
import subprocess
import sys

import ledger

REPO = pathlib.Path(__file__).resolve().parent.parent


def test_snapshot_command_writes_a_complete_copy_and_nothing_else(tmp_path, monkeypatch):
    db = tmp_path / "ledger.db"
    monkeypatch.setattr(ledger, "DB_PATH", str(db))
    ledger.init_db()
    ledger.set_state("active_project", "Home")

    out = subprocess.run(
        [sys.executable, "ledger.py", "snapshot"],
        cwd=REPO, env={**os.environ, "LEDGER_DB": str(db)}, capture_output=True, check=True,
    ).stdout

    # A stray print would land in front of the header and ruin the file.
    assert out.startswith(b"SQLite format 3\0")
    copy = tmp_path / "copy.db"
    copy.write_bytes(out)
    conn = sqlite3.connect(copy)
    assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    assert conn.execute("SELECT value FROM state WHERE key = 'active_project'").fetchall() == [("Home",)]
    conn.close()
