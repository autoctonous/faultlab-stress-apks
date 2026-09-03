"""Regression coverage for bounded, best-effort incident log snapshots."""

from unittest.mock import MagicMock

import pytest

from pat.adb import AdbError, AdbResult
from pat.dumpers.logcat import MAX_LOG_BYTES, capture


def result(text="", rc=0):
    return AdbResult(rc, text, "", 0.0)


def test_capture_scopes_to_pid_and_is_bounded(tmp_path):
    adb = MagicMock()
    adb.shell.return_value = result("09-03 10:00:00.000 123 124 I PAT: test\n")
    path = tmp_path / "incident.log"
    evidence = capture(adb, 123, path)
    assert evidence["logcat_status"] == "ok"
    assert evidence["logcat_file"] == path.name
    assert "PAT: test" in path.read_text()
    command, = adb.shell.call_args.args
    assert "--pid=123" in command
    assert "-t 500" in command and "-d" in command
    assert "-c" not in command.split()
    assert adb.shell.call_args.kwargs == {"check": False, "timeout": 8.0, "retries": 0}


@pytest.mark.parametrize("text", ["", "--------- beginning of main\n"])
def test_empty_snapshot_is_not_successful_records(tmp_path, text):
    adb = MagicMock()
    adb.shell.return_value = result(text)
    evidence = capture(adb, 123, tmp_path / "empty.log")
    assert evidence["logcat_status"] == "empty"
    assert evidence["logcat_file"] == "empty.log"


@pytest.mark.parametrize("raises", [False, True])
def test_failure_does_not_retry_without_pid_or_raise(tmp_path, raises):
    adb = MagicMock()
    if raises:
        adb.shell.side_effect = AdbError("device disconnected")
    else:
        adb.shell.return_value = result(rc=1)
    evidence = capture(adb, 123, tmp_path / "failed.log")
    assert evidence["logcat_status"] == "failed"
    assert evidence["logcat_file"] is None
    assert evidence["logcat_error"]
    assert adb.shell.call_count == 1
    assert not list(tmp_path.iterdir())


def test_oversized_output_retains_recent_tail(tmp_path):
    adb = MagicMock()
    adb.shell.return_value = result("old" * MAX_LOG_BYTES + "\nlatest event\n")
    path = tmp_path / "limited.log"
    evidence = capture(adb, 123, path)
    assert evidence["logcat_truncated"] is True
    assert path.read_text().endswith("latest event\n")
    assert path.stat().st_size < MAX_LOG_BYTES + 512


def test_write_failure_is_nonfatal(tmp_path):
    adb = MagicMock()
    adb.shell.return_value = result("one log line")
    evidence = capture(adb, 123, tmp_path / "missing" / "file.log")
    assert evidence["logcat_status"] == "failed"
    assert evidence["logcat_file"] is None
