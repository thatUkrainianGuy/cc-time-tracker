"""Tests for cc_time_tracker.report — focused on sanitization behavior."""

import io
import json
from contextlib import redirect_stdout
from datetime import datetime, timezone

from cc_time_tracker.report import (
    aggregate_by_project,
    aggregate_by_day,
    export_csv,
)


def test_export_csv_neutralizes_formula_in_project():
    sessions = [{
        "event": "end",
        "project": "=HYPERLINK(\"http://x\")",
        "cwd": "/tmp",
        "session_id": "abc",
        "reason": "user_exit",
        "duration_seconds": 60,
        "timestamp_unix": 1742515200.0,
    }]
    buf = io.StringIO()
    with redirect_stdout(buf):
        export_csv(sessions)
    text = buf.getvalue()
    # Project field gets prefixed with ' so spreadsheets render it as text.
    # csv.writer wraps it in double quotes; the leading char inside is `'`.
    assert "\"'=HYPERLINK" in text


def test_export_csv_strips_ansi_from_cwd():
    sessions = [{
        "event": "end",
        "project": "p",
        "cwd": "\x1b[31m/tmp/evil\x1b[0m",
        "session_id": "abc",
        "reason": "ok",
        "duration_seconds": 30,
        "timestamp_unix": 1742515200.0,
    }]
    buf = io.StringIO()
    with redirect_stdout(buf):
        export_csv(sessions)
    text = buf.getvalue()
    assert "\x1b" not in text
    assert "/tmp/evil" in text


def test_export_csv_handles_commas_via_proper_quoting():
    """Old code replaced ',' with ';' — csv.writer should quote instead."""
    sessions = [{
        "event": "end",
        "project": "a,b,c",
        "cwd": "/tmp",
        "session_id": "abc",
        "reason": "ok",
        "duration_seconds": 10,
        "timestamp_unix": 1742515200.0,
    }]
    buf = io.StringIO()
    with redirect_stdout(buf):
        export_csv(sessions)
    text = buf.getvalue()
    # The project field must be properly quoted, not silently mutated.
    assert "\"a,b,c\"" in text


def test_aggregate_by_project_tolerates_bad_duration():
    """A poisoned duration_seconds (string) must not crash aggregation."""
    sessions = [
        {"project": "p", "duration_seconds": "garbage", "cwd": "/tmp"},
        {"project": "p", "duration_seconds": 60, "cwd": "/tmp"},
    ]
    result = aggregate_by_project(sessions)
    # Bad value coerces to 0; only the valid 60 contributes.
    assert result["p"]["total_seconds"] == 60.0
    assert result["p"]["session_count"] == 2


def test_aggregate_by_day_tolerates_bad_timestamp():
    """A poisoned timestamp_unix (string) must not crash aggregation."""
    sessions = [
        {"project": "p", "duration_seconds": 60, "timestamp_unix": "x"},
        {"project": "p", "duration_seconds": 60, "timestamp_unix": 1742515200.0},
    ]
    result = aggregate_by_day(sessions)
    # Bad ts coerces to 0 → falsy → record skipped. One day key remains.
    assert len(result) == 1


def test_merge_evicts_affected_session_ids_from_sync_cursor(tmp_path, monkeypatch):
    """Merging project records must remove their session_ids from the sync
    cursor, so the next sync re-pushes them under the new project name."""
    from cc_time_tracker import common, report, sync

    sessions_file = tmp_path / "sessions.jsonl"
    cursor_file = tmp_path / "sync-cursor.json"
    lock_file = tmp_path / ".lock"
    sessions_file.write_text(
        json.dumps({"event": "end", "session_id": "s1", "project": "old",
                    "duration_seconds": 100, "timestamp_unix": 1.0}) + "\n"
        + json.dumps({"event": "end", "session_id": "s2", "project": "old",
                      "duration_seconds": 200, "timestamp_unix": 2.0}) + "\n"
        + json.dumps({"event": "end", "session_id": "s3", "project": "keepme",
                      "duration_seconds": 50, "timestamp_unix": 3.0}) + "\n"
    )
    cursor_file.write_text(
        json.dumps({"pushed_events": ["s1|1.0", "s2|2.0", "s3|3.0"]})
    )

    monkeypatch.setattr(common, "LOCK_FILE", lock_file)
    monkeypatch.setattr(sync, "CURSOR_FILE", cursor_file)

    count = report.merge_project_sessions(sessions_file, "old", "new")
    assert count == 2

    cur = json.loads(cursor_file.read_text())
    assert cur["pushed_events"] == ["s3|3.0"]


def test_merge_tolerates_absent_sync_cursor(tmp_path, monkeypatch):
    """Merge must succeed even when no sync cursor exists yet."""
    from cc_time_tracker import common, report, sync

    sessions_file = tmp_path / "sessions.jsonl"
    cursor_file = tmp_path / "sync-cursor.json"  # never created
    lock_file = tmp_path / ".lock"
    sessions_file.write_text(
        json.dumps({"event": "end", "session_id": "s1", "project": "old",
                    "duration_seconds": 100, "timestamp_unix": 1.0}) + "\n"
    )

    monkeypatch.setattr(common, "LOCK_FILE", lock_file)
    monkeypatch.setattr(sync, "CURSOR_FILE", cursor_file)

    assert report.merge_project_sessions(sessions_file, "old", "new") == 1
    assert not cursor_file.exists()


# --- active sessions: idle mark, dead pid ---------------------------------

import importlib
import os
import subprocess
import time

from cc_time_tracker import report


def _dead_pid() -> int:
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


def _write_transcript(projects_dir, sid, cwd, timestamps):
    slug = "".join(c if c.isalnum() else "-" for c in cwd)
    d = projects_dir / slug
    d.mkdir(parents=True, exist_ok=True)
    with open(d / f"{sid}.jsonl", "w") as f:
        for t in timestamps:
            iso = datetime.fromtimestamp(t, timezone.utc).isoformat()
            f.write(json.dumps({"timestamp": iso}) + "\n")


def _active_output(active):
    buf = io.StringIO()
    with redirect_stdout(buf):
        report.print_active_sessions(active)
    return buf.getvalue()


def _rec(sid, start, pid=None):
    r = {"session_id": sid, "project": "p", "cwd": "/w/p", "timestamp_unix": start}
    if pid is not None:
        r["pid"] = pid
    return r


def test_active_idle_over_threshold(_isolated_projects_dir, monkeypatch):
    monkeypatch.setattr(report, "IDLE_WARN_SECONDS", 3600)
    now = time.time()
    start = now - 34 * 3600
    _write_transcript(_isolated_projects_dir, "s1", "/w/p", [start + 10, start + 70, start + 3610])
    out = _active_output([_rec("s1", start, os.getpid())])
    assert "idle 32h 59m" in out
    assert "16m 0s active" in out  # 60s + 3540s capped at 900s
    assert "process gone" not in out


def test_active_idle_under_threshold(_isolated_projects_dir, monkeypatch):
    monkeypatch.setattr(report, "IDLE_WARN_SECONDS", 3600)
    now = time.time()
    _write_transcript(_isolated_projects_dir, "s1", "/w/p", [now - 600, now - 300])
    out = _active_output([_rec("s1", now - 900, os.getpid())])
    assert "idle" not in out
    assert "last activity 5m" in out


def test_active_missing_transcript_shows_elapsed_only():
    out = _active_output([_rec("nope", time.time() - 7200)])
    assert "elapsed" in out
    assert "idle" not in out and "active" not in out.split("elapsed", 1)[1]


def test_idle_warn_env_override_and_clamp(monkeypatch):
    try:
        monkeypatch.setenv("CC_TIME_IDLE_WARN", "120")
        assert importlib.reload(report).IDLE_WARN_SECONDS == 120
        monkeypatch.setenv("CC_TIME_IDLE_WARN", "-5")
        assert importlib.reload(report).IDLE_WARN_SECONDS == 1
        monkeypatch.setenv("CC_TIME_IDLE_WARN", "junk")
        assert importlib.reload(report).IDLE_WARN_SECONDS == 3600
    finally:
        monkeypatch.delenv("CC_TIME_IDLE_WARN")
        importlib.reload(report)


def test_dead_pid_marked_and_listed_as_orphan():
    start = time.time() - 600
    dead = _rec("dead1", start, _dead_pid())
    alive = _rec("live1", start, os.getpid())
    assert "process gone, no end recorded" in _active_output([dead])

    records = [dict(r, event="start") for r in (dead, alive)]
    buf = io.StringIO()
    with redirect_stdout(buf):
        report.print_orphans(records, [dead, alive])
    out = buf.getvalue()
    assert "dead1" in out and "live1" not in out
