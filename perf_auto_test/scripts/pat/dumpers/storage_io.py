"""Evidence capture for storage-I/O threshold incidents."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Dict, List, Optional

from ..adb import Adb, AdbError
from ..alerting import AlertEvent
from ..collectors.storage_io import parse_proc_io
from ..discovery import Process
from ..utils import safe_filename, safe_ts, utc_now_iso
from .logcat import capture as capture_logcat

log = logging.getLogger(__name__)


def _open_file_targets(text: str, *, limit: int = 25) -> List[str]:
    targets: List[str] = []
    for line in text.splitlines():
        line = line.strip()
        if " -> " in line:
            targets.append(line.split(" -> ", 1)[1])
        if len(targets) >= limit:
            break
    return targets


def run(
    adb: Adb,
    process: Process,
    alert: AlertEvent,
    incidents_dir: Path,
) -> Optional[Dict]:
    incidents_dir.mkdir(parents=True, exist_ok=True)
    triggered_iso = utc_now_iso()
    base_name = (
        f"io_{safe_ts(triggered_iso)}_{safe_filename(process.name)}_pid{process.pid}"
    )
    raw_path = incidents_dir / f"{base_name}.txt"
    incident_path = incidents_dir / f"{base_name}.json"
    logcat_evidence = capture_logcat(adb, process.pid, incidents_dir / f"{base_name}.log")

    io_text = ""
    fd_text = ""
    capture_source: Optional[str] = None
    capture_error: Optional[str] = None
    try:
        result = adb.shell(
            f"cat /proc/{process.pid}/io 2>/dev/null", check=False, timeout=5.0,
        )
        if result.returncode == 0:
            io_text = result.stdout or ""
            capture_source = "adb_shell"
        else:
            capture_error = f"/proc io rc={result.returncode}"
    except AdbError as exc:
        capture_error = f"/proc io capture failed: {exc}"

    package = process.name.split(":", 1)[0]
    if not io_text:
        try:
            result = adb.shell(
                f"run-as {package} cat /proc/{process.pid}/io 2>/dev/null",
                check=False,
                timeout=5.0,
            )
            if result.returncode == 0 and result.stdout:
                io_text = result.stdout
                capture_source = "run_as"
                capture_error = None
            elif capture_error is None:
                capture_error = f"run-as /proc io rc={result.returncode}"
        except AdbError as exc:
            if capture_error is None:
                capture_error = f"run-as /proc io capture failed: {exc}"

    try:
        result = adb.shell(
            f"ls -l /proc/{process.pid}/fd 2>/dev/null", check=False, timeout=5.0,
        )
        if result.returncode == 0:
            fd_text = result.stdout or ""
    except AdbError:
        pass
    if not fd_text:
        try:
            result = adb.shell(
                f"run-as {package} ls -l /proc/{process.pid}/fd 2>/dev/null",
                check=False,
                timeout=5.0,
            )
            if result.returncode == 0:
                fd_text = result.stdout or ""
        except AdbError:
            pass

    raw_path.write_text(
        "# /proc/<pid>/io\n" + io_text + "\n# /proc/<pid>/fd\n" + fd_text,
        encoding="utf-8",
    )
    counters = parse_proc_io(io_text, pid=process.pid) if io_text else None
    counter_dict = None
    if counters is not None:
        counter_dict = {
            "rchar": counters.rchar,
            "wchar": counters.wchar,
            "syscr": counters.syscr,
            "syscw": counters.syscw,
            "read_bytes": counters.read_bytes,
            "write_bytes": counters.write_bytes,
            "cancelled_write_bytes": counters.cancelled_write_bytes,
        }

    incident = {
        "type": "io_threshold",
        "process": process.name,
        "pid": process.pid,
        "triggered_at": triggered_iso,
        "threshold": {
            "metric": alert.metric,
            "value": alert.threshold_value,
            "sustain_sec": alert.sustain_sec,
            "cooldown_sec": alert.cooldown_sec,
        },
        "observed": {
            "value_at_trigger": alert.value_at_trigger,
            "duration_above_sec": alert.duration_above_sec,
            "peak": alert.peak,
        },
        "evidence": {
            **logcat_evidence,
            "raw_file": raw_path.name,
            "capture_source": capture_source,
            "capture_error": capture_error,
            "counters": counter_dict,
            "open_file_targets": _open_file_targets(fd_text),
        },
    }
    incident_path.write_text(json.dumps(incident, indent=2), encoding="utf-8")
    log.info("storage I/O dump written: %s", incident_path.name)
    return incident
