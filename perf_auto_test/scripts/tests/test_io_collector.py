from pathlib import Path
from unittest.mock import MagicMock

import pytest
from pat.adb import AdbError, AdbResult
from pat.collectors.storage_io import (
    IoRateCalculator,
    IoSample,
    parse_proc_io,
    sample,
)

FIXTURE = Path(__file__).parent / "fixtures" / "proc_pid_io.txt"


def _result(stdout: str, rc: int = 0) -> AdbResult:
    return AdbResult(rc, stdout, "", 0.0)


def _sample(ts: float, *, read: int, write: int, syscr: int = 0, syscw: int = 0) -> IoSample:
    return IoSample(ts, 42, 0, 0, syscr, syscw, read, write, 0)


def test_parse_proc_io_all_counters():
    parsed = parse_proc_io(FIXTURE.read_text(), pid=42, timestamp=1.0)
    assert parsed is not None
    assert parsed.pid == 42
    assert parsed.read_bytes == 1_048_576
    assert parsed.write_bytes == 2_097_152
    assert parsed.syscr == 8
    assert parsed.syscw == 16


@pytest.mark.parametrize("text", ["", "read_bytes: 1\n", "read_bytes: nope\n"])
def test_parse_proc_io_rejects_incomplete_or_bad_data(text):
    assert parse_proc_io(text) is None


def test_rate_calculator_reports_read_write_total_and_ops():
    calc = IoRateCalculator()
    assert calc.update(_sample(1.0, read=0, write=0, syscr=1, syscw=2)) is None
    rate = calc.update(
        _sample(3.0, read=2_097_152, write=4_194_304, syscr=5, syscw=10)
    )
    assert rate is not None
    assert rate.read_mb_s == pytest.approx(1.0)
    assert rate.write_mb_s == pytest.approx(2.0)
    assert rate.total_mb_s == pytest.approx(3.0)
    assert rate.read_ops_s == pytest.approx(2.0)
    assert rate.write_ops_s == pytest.approx(4.0)


def test_rate_calculator_rejects_pid_reuse_and_counter_reset():
    calc = IoRateCalculator()
    calc.update(_sample(1.0, read=100, write=100))
    reused = IoSample(2.0, 99, 0, 0, 0, 0, 200, 200, 0)
    assert calc.update(reused) is None
    assert calc.update(IoSample(3.0, 99, 0, 0, 0, 0, 10, 10, 0)) is None


def test_sample_reads_proc_io():
    adb = MagicMock()
    adb.shell.return_value = _result(FIXTURE.read_text())
    parsed = sample(adb, 42)
    assert parsed is not None
    assert parsed.pid == 42
    assert "/proc/42/io" in adb.shell.call_args.args[0]


def test_sample_retries_through_run_as_for_debuggable_app():
    adb = MagicMock()
    adb.shell.side_effect = [
        _result("", rc=1),
        _result(FIXTURE.read_text()),
    ]
    parsed = sample(adb, 42, "com.example.app")
    assert parsed is not None
    assert parsed.write_bytes == 2_097_152
    assert "run-as com.example.app" in adb.shell.call_args_list[1].args[0]


def test_sample_returns_none_on_adb_error():
    adb = MagicMock()
    adb.shell.side_effect = AdbError("denied")
    assert sample(adb, 42) is None
