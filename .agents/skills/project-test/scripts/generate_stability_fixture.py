#!/usr/bin/env python3
"""生成符合当前结构的精简 SAT 报告，用于证据门禁自测。"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path.cwd()))

from sat.reporter import result as result_builder
from sat.reporter.html import write as write_html


def generate(output: Path) -> None:
    output = output.expanduser().resolve()
    incidents = output / "incidents"
    incidents.mkdir(parents=True, exist_ok=True)
    (output / "events_2026-09-06_12.csv").write_text(
        "# stability_auto_test/events/v1\n"
        "timestamp,event_type,process_name,pid,severity,summary\n"
        "2026-09-06 12:01:00.000,java_crash,com.example.fixture,1234,fatal,boom\n",
        encoding="utf-8",
    )
    (output / "lifecycle_2026-09-06_12.csv").write_text(
        "# stability_auto_test/lifecycle/v1\n"
        "timestamp,process_name,event,old_pid,new_pid,gap_sec\n"
        "2026-09-06 12:00:00.000,com.example.fixture,new,0,1234,0.0\n",
        encoding="utf-8",
    )
    (output / "logcat_2026-09-06_12.log").write_text(
        "09-06 12:01:00.000 E AndroidRuntime: FATAL EXCEPTION: main\n",
        encoding="utf-8",
    )
    incident = {
        "type": "java_crash",
        "process": "com.example.fixture",
        "pid": 1234,
        "triggered_at": "2026-09-06 12:01:00.000",
        "severity": "fatal",
        "summary": "java_crash: deterministic fixture failure",
        "evidence": {
            "source": "logcat",
            "dedup_count": 1,
            "top_frames": ["com.example.fixture.MainActivity.run(MainActivity.kt:42)"],
        },
    }
    (incidents / "java_crash_fixture.json").write_text(
        json.dumps(incident, indent=2), encoding="utf-8"
    )
    (incidents / "java_crash_fixture.txt").write_text(
        "FATAL EXCEPTION: main\nRuntimeException: fixture\n", encoding="utf-8"
    )
    started = datetime(2026, 9, 6, 12, 0, tzinfo=timezone.utc)
    report = result_builder.build(
        output_dir=output,
        package="com.example.fixture",
        started_at=started,
        ended_at=started + timedelta(minutes=5),
        device={
            "serial": "fixture-emulator",
            "android_version": "15",
            "sdk_int": 35,
            "cpu_cores": 8,
        },
        config_effective={"package": "com.example.fixture"},
        exit_code=0,
        exit_reason="duration_elapsed",
        bookmarks=[
            {"timestamp": "2026-09-06 12:00:30.000", "label": "fixture-start"}
        ],
        sample_failures={"logcat": 0, "dropbox": 0},
    )
    result_builder.write(report, output)
    write_html(report, output)
    print("Demo report fixture: %s" % output)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="生成符合当前结构的 SAT 测试夹具")
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    generate(Path(args.output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
