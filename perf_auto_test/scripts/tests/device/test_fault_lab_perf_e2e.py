"""One real-device run covering every perf_auto_test output path.

The run deliberately creates a second app process plus deterministic CPU,
Java-heap and physical storage-write pressure.  Assertions use report.json as
the authority and also verify the derived CSV, incident evidence and HTML.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import jsonschema
import pytest

from .conftest import FAULT_PACKAGE, Device, trigger, wait_json

pytestmark = pytest.mark.perf_e2e

SCRIPTS_DIR = Path(__file__).resolve().parents[2]
SCHEMA_PATH = SCRIPTS_DIR / "schemas" / "report.schema.json"


def test_fault_lab_covers_cpu_memory_io_multiprocess_and_reports(
    device: Device,
    fault_lab,
    tmp_path: Path,
):
    output = tmp_path / "fault-lab-perf"

    # Keep :remote alive before discovery so process filtering/lifecycle and
    # per-process collection are exercised from the beginning of the run.
    trigger(device, "PERF_REMOTE_PROCESS", duration_sec=60)

    command = [
        sys.executable, "-m", "pat",
        "--package", FAULT_PACKAGE,
        "--device", device.serial,
        "--duration", "40s",
        "--output", str(output),
        "--cpu-interval", "1",
        "--mem-interval", "1",
        "--io-interval", "1",
        "--rescan-interval", "1",
        "--status-interval", "1",
        "--cpu-threshold-percent", "5",
        "--cpu-sustain-sec", "2",
        "--cpu-cooldown-sec", "120",
        "--mem-threshold-pss-mb", "64",
        "--mem-sustain-sec", "2",
        "--mem-cooldown-sec", "120",
        "--io-threshold-mb-s", "0.05",
        "--io-sustain-sec", "1",
        "--io-cooldown-sec", "120",
        "--no-heap-dumps",
    ]
    process = subprocess.Popen(
        command,
        cwd=SCRIPTS_DIR,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        status = wait_json(
            output / "status.json",
            lambda value: len(value.get("processes", [])) >= 2,
            timeout=30,
        )
        assert set(status.get("dump_counts", {})) == {"cpu", "mem", "io"}

        trigger(device, "PERF_CPU_LOAD", duration_sec=22, workers=2)
        trigger(device, "PERF_JAVA_HEAP_LOAD", size_mb=64)
        trigger(device, "PERF_STORAGE_WRITE_LOAD", duration_sec=22, rate_mb_s=8)
        trigger(device, "PERF_REMOTE_CPU_LOAD", duration_sec=18, workers=1)

        stdout, stderr = process.communicate(timeout=150)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)

    assert process.returncode == 0, stdout + stderr
    report = json.loads((output / "report.json").read_text(encoding="utf-8"))
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.validate(report, schema)
    assert report["schema_version"] == "1.1"

    by_name = {item["name"]: item for item in report["processes"]}
    assert FAULT_PACKAGE in by_name
    assert f"{FAULT_PACKAGE}:remote" in by_name
    main = by_name[FAULT_PACKAGE]
    for metric in ("cpu_pct", "mem_pss_mb", "io_total_mb_s"):
        assert main["stats"][metric]["samples"] > 0, metric
    assert main["sample_failures"]["io"] == 0

    incident_types = {item["type"] for item in report["incidents"]}
    assert {"cpu_threshold", "mem_threshold", "io_threshold"} <= incident_types
    for incident in report["incidents"]:
        evidence = incident["evidence"]
        assert evidence["logcat_status"] in {"ok", "empty"}, evidence
        log_path = output / "incidents" / evidence["logcat_file"]
        assert log_path.suffix == ".log"
        assert log_path.stat().st_size > 0

    for kind in ("cpu", "mem", "io", "lifecycle"):
        names = report["data_files"][kind]
        assert names, kind
        assert all((output / name).stat().st_size > 0 for name in names)

    io_incident = next(
        item for item in report["incidents"] if item["type"] == "io_threshold"
    )
    io_raw = output / "incidents" / io_incident["evidence"]["raw_file"]
    assert io_raw.stat().st_size > 0
    assert io_incident["evidence"]["capture_source"] in {"adb_shell", "run_as"}

    html = (output / "report.html").read_text(encoding="utf-8")
    assert "Storage I/O" in html
    assert "io_threshold" in html
    assert "logcat" in html
    assert all(incident["evidence"]["logcat_file"] in html for incident in report["incidents"])
