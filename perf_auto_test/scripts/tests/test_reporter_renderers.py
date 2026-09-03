"""Tests for markdown and html renderers."""

from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from pat.reporter import html as html_mod
from pat.reporter import markdown as md_mod
from pat.reporter import result as result_mod
from pat.storage import (
    CPU_COLUMNS,
    CPU_SCHEMA_TAG,
    IO_COLUMNS,
    IO_SCHEMA_TAG,
    LIFECYCLE_COLUMNS,
    LIFECYCLE_SCHEMA_TAG,
    MEM_COLUMNS,
    MEM_SCHEMA_TAG,
    CsvStreamWriter,
)


def _utc(year=2026, month=5, day=15, hour=10, minute=0, second=0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


@pytest.fixture
def populated(tmp_path: Path) -> tuple:
    """Build a synthetic run dir and the built result."""
    clk = _utc()
    cpu = CsvStreamWriter(tmp_path, "cpu", CPU_COLUMNS, CPU_SCHEMA_TAG, clock=lambda: clk)
    mem = CsvStreamWriter(tmp_path, "mem", MEM_COLUMNS, MEM_SCHEMA_TAG, clock=lambda: clk)
    io = CsvStreamWriter(tmp_path, "io", IO_COLUMNS, IO_SCHEMA_TAG, clock=lambda: clk)
    life = CsvStreamWriter(tmp_path, "lifecycle", LIFECYCLE_COLUMNS, LIFECYCLE_SCHEMA_TAG, clock=lambda: clk)
    life.write_row({"timestamp": _iso(_utc()), "process_name": "com.foo",
                    "event": "new", "old_pid": 0, "new_pid": 100, "gap_sec": 0.0})
    life.write_row({"timestamp": _iso(_utc(minute=5)), "process_name": "com.foo",
                    "event": "restart", "old_pid": 100, "new_pid": 101, "gap_sec": 0.0})
    for i in range(5):
        cpu.write_row({"timestamp": _iso(_utc(minute=i)), "process_name": "com.foo",
                       "pid": 100, "cpu_pct": 90.0 if i < 2 else 5.0})
        mem.write_row({"timestamp": _iso(_utc(minute=i)), "process_name": "com.foo",
                       "pid": 100, "pss_mb": 600.0 if i < 2 else 150.0,
                       "java_heap_mb": 50, "native_heap_mb": 60, "graphics_mb": 100,
                       "code_mb": 80, "stack_mb": 10})
        io.write_row({"timestamp": _iso(_utc(minute=i)), "process_name": "com.foo",
                      "pid": 100, "read_mb_s": i * 0.5, "write_mb_s": i * 2.0,
                      "total_mb_s": i * 2.5, "read_ops_s": 2, "write_ops_s": 4})
    cpu.close()
    mem.close()
    io.close()
    life.close()

    incidents_dir = tmp_path / "incidents"
    incidents_dir.mkdir()
    import json
    (incidents_dir / "cpu_2026-05-15T10-01-00.000Z_com.foo_pid100.json").write_text(json.dumps({
        "type": "cpu_threshold", "process": "com.foo", "pid": 100,
        "triggered_at": _iso(_utc(minute=1)),
        "threshold": {"metric": "cpu_pct", "value": 80, "sustain_sec": 60, "cooldown_sec": 300},
        "observed": {"value_at_trigger": 90.0, "duration_above_sec": 60.0, "peak": 95.0},
        "evidence": {
            "raw_file": "cpu_..._pid100.txt",
            "top_threads": [{"tid": 101, "name": "GLThread-21", "cpu_pct": 70.0}],
            "top_threads_count": 5,
        },
    }))
    (incidents_dir / "heap_2026-05-15T10-02-00.000Z_com.foo_pid100.json").write_text(json.dumps({
        "type": "mem_threshold", "process": "com.foo", "pid": 100,
        "triggered_at": _iso(_utc(minute=2)),
        "threshold": {"metric": "mem_pss_mb", "value": 500, "sustain_sec": 120, "cooldown_sec": 600},
        "observed": {"value_at_trigger": 600.0, "duration_above_sec": 120.0, "peak": 650.0},
        "evidence": {
            "heap_status": "fallback",
            "fallback_reason": "non-debuggable",
            "hprof_file": None, "hprof_size_bytes": 0,
            "meminfo_file": "heap_..._.meminfo.txt",
            "meminfo_parsed_file": "heap_..._.meminfo.json",
            "top_categories": [{"name": "Graphics", "pss_mb": 200.0}],
        },
    }))
    (incidents_dir / "io_2026-05-15T10-03-00.000Z_com.foo_pid100.json").write_text(json.dumps({
        "type": "io_threshold", "process": "com.foo", "pid": 100,
        "triggered_at": _iso(_utc(minute=3)),
        "threshold": {"metric": "io_total_mb_s", "value": 5, "sustain_sec": 30,
                      "cooldown_sec": 300},
        "observed": {"value_at_trigger": 7.5, "duration_above_sec": 30.0, "peak": 10.0},
        "evidence": {"raw_file": "io_...txt", "capture_error": None,
                     "counters": {"read_bytes": 1024, "write_bytes": 2048,
                                  "syscr": 2, "syscw": 4},
                     "open_file_targets": ["/data/user/0/com.foo/files/data.db"]},
    }))

    result = result_mod.build(
        output_dir=tmp_path, package="com.foo",
        started_at=_utc(), ended_at=_utc(minute=10),
        device={"serial": "ABC", "android_version": "12", "sdk_int": 31, "cpu_cores": 8},
        config_effective={"thresholds": {"cpu": {"percent": 80}, "mem": {"pss_mb": 500}}},
        exit_code=1, exit_reason="alerts_fired",
    )
    return tmp_path, result


# -----------------------------------------------------------------------------
# Markdown
# -----------------------------------------------------------------------------

class TestMarkdown:
    def test_has_all_sections(self, populated):
        _, result = populated
        md = md_mod.render(result)
        for header in ("# Perf Report", "## Run", "## Discovered Processes",
                       "## Stats per Process", "## Incidents",
                       "## Lifecycle Events", "## Bookmarks", "## Files"):
            assert header in md, f"missing section: {header}"

    def test_run_metadata_shown(self, populated):
        _, result = populated
        md = md_mod.render(result)
        assert "com.foo" in md
        assert "ABC" in md
        assert "Android=12" in md
        assert "Exit code" in md

    def test_incident_ids_present(self, populated):
        _, result = populated
        md = md_mod.render(result)
        assert "incident-001" in md
        assert "incident-002" in md
        assert "incident-003" in md

    def test_top_thread_name_in_incident_detail(self, populated):
        _, result = populated
        md = md_mod.render(result)
        # AI should be able to grep for the suspect thread.
        assert "GLThread-21" in md

    def test_heap_fallback_reason_in_incident_detail(self, populated):
        _, result = populated
        md = md_mod.render(result)
        assert "non-debuggable" in md
        assert "fallback" in md

    def test_storage_io_present_in_both_reports(self, populated):
        tmp_path, result = populated
        md = md_mod.render(result)
        html = html_mod.render(result, tmp_path)
        assert "Storage I/O total" in md
        assert "Storage I/O stats" in html
        assert "Storage I\\u002fO (MB\\u002fs)" in html
        assert "io_threshold" in html
        assert "/data/user/0/com.foo/files/data.db" in html

    def test_lifecycle_restart_event_shown(self, populated):
        _, result = populated
        md = md_mod.render(result)
        assert "restart" in md.lower()

    def test_empty_result_renders_without_crash(self, tmp_path):
        result = result_mod.build(
            output_dir=tmp_path, package="com.empty",
            started_at=_utc(), ended_at=_utc(minute=1),
            device={"serial": "X", "android_version": "10", "sdk_int": 29, "cpu_cons": 4},
            config_effective={}, exit_code=2, exit_reason="setup_failed",
        )
        md = md_mod.render(result)
        assert "## Run" in md
        assert "(no processes)" in md

    def test_write_produces_file(self, populated):
        tmp_path, result = populated
        path = md_mod.write(result, tmp_path)
        assert path.name == "summary.md"
        assert path.exists()
        assert "Perf Report" in path.read_text(encoding="utf-8")


# -----------------------------------------------------------------------------
# HTML
# -----------------------------------------------------------------------------

class TestHtml:
    def test_render_produces_html(self, populated):
        tmp_path, result = populated
        html = html_mod.render(result, tmp_path)
        assert "<html" in html.lower()
        # Plotly CDN reference is present
        assert "plotly" in html.lower()

    def test_render_contains_process_name(self, populated):
        tmp_path, result = populated
        html = html_mod.render(result, tmp_path)
        assert "com.foo" in html

    def test_render_with_empty_run_does_not_crash(self, tmp_path):
        result = result_mod.build(
            output_dir=tmp_path, package="com.empty",
            started_at=_utc(), ended_at=_utc(minute=1),
            device={"serial": "X", "android_version": "10", "sdk_int": 29, "cpu_cores": 4},
            config_effective={}, exit_code=0, exit_reason="duration_elapsed",
        )
        html = html_mod.render(result, tmp_path)
        assert "<html" in html.lower()

    def test_render_warns_when_storage_io_is_unavailable(self, populated):
        tmp_path, result = populated
        degraded = copy.deepcopy(result)
        degraded["incidents"] = []
        for process in degraded["processes"]:
            process["stats"]["io_read_mb_s"] = None
            process["stats"]["io_write_mb_s"] = None
            process["stats"]["io_total_mb_s"] = None
            process["sample_failures"]["io"] = 7
        html = html_mod.render(degraded, tmp_path)
        assert "存储 I/O 数据不可用" in html
        assert "0 / 7" in html

    def test_write_produces_file(self, populated):
        tmp_path, result = populated
        path = html_mod.write(result, tmp_path)
        assert path.name == "report.html"
        assert path.exists()
        assert path.stat().st_size > 1000  # Plotly bundle reference + chart data


class TestBrowserCommentRegressions:
    def test_timeline_separates_clickable_alerts_from_read_only_events(self, populated):
        _, result = populated
        # Input order must not determine chronological order within either group.
        result["incidents"].reverse()
        result["lifecycle_events"].reverse()
        result["bookmarks"] = [{"timestamp": _iso(_utc()), "label": "scenario started"}]
        html = html_mod._build_timeline(result)
        sections = re.split(r'<div class="timeline-group" ', html)[1:]
        assert len(sections) == 3
        alerts, processes, bookmarks = sections
        assert 'id="timeline-incident-events"' in alerts
        assert 'aria-labelledby="timeline-incident-heading"' in alerts
        assert "点击查看现场" in alerts and "Click to view evidence" in alerts
        assert alerts.count('<button type="button" class="timeline-event incident"') == 3
        assert alerts.count('data-jump-incident=') == 3
        assert 'id="timeline-process-events"' in processes
        assert 'aria-labelledby="timeline-process-heading"' in processes
        assert "仅展示 · 不可点击" in processes
        assert processes.count('<div class="timeline-event"') == 2
        for section in (processes, bookmarks):
            assert '<button' not in section
            assert 'data-popover=' not in section
            assert 'data-jump-incident=' not in section
            assert 'tabindex=' not in section
        assert 'id="timeline-bookmark-events"' in bookmarks
        assert "scenario started" in bookmarks
        for section in sections:
            times = re.findall(r'class="event-time mono">([^<]+)</span>', section)
            assert times == sorted(times)

    @pytest.mark.parametrize("has_alerts,has_processes", [(False, False), (False, True),
                                                           (True, False), (True, True)])
    def test_timeline_keeps_empty_groups_explicit(self, populated, has_alerts, has_processes):
        _, result = populated
        if not has_alerts:
            result["incidents"] = []
        if not has_processes:
            result["lifecycle_events"] = []
        result["bookmarks"] = []
        html = html_mod._build_timeline(result)
        assert 'id="timeline-incident-events"' in html
        assert 'id="timeline-process-events"' in html
        assert 'id="timeline-bookmark-events"' not in html
        assert html.count('class="timeline-empty"') == 2 - has_alerts - has_processes

    def test_threshold_colors_precision_intervals_and_percentile_help(self, populated):
        root, result = populated
        result["run"]["config_effective"].update(
            cpu_interval_sec=1.25, mem_interval_sec=5.5,
            cpu_threshold_percent=5, mem_threshold_pss_mb=80, io_threshold_mb_s=0.05,
        )
        html = html_mod.render(result, root)
        for kind in ("cpu", "mem", "io"):
            assert f'class="chip red cnt-link" data-filter-type="{kind}_threshold"' in html
        assert "采样间隔 1.25 s" in html
        assert "采样间隔 5.5 s" in html
        assert "阈值 0.05 MB/s" in html
        assert 'table.tbl td.v-red' in html
        assert '<td class="r v-red">' in html
        for percentile in (50, 90, 95):
            assert html.count(f'data-popover="help-p{percentile}"') == 2
            assert f'data-popover-id="help-p{percentile}"' in html
        assert "也叫中位数" in html

    def test_dense_timeline_keeps_every_event_readable(self, populated):
        _, result = populated
        template = result["incidents"][0]
        result["run"]["duration_sec"] = 3600
        result["incidents"] = [dict(template, id=f"incident-{i:03d}") for i in range(100)]
        result["bookmarks"] = [{"timestamp": template["triggered_at"], "label": "<script>unsafe</script>"}]
        html = html_mod._build_timeline(result)
        assert html.count('class="timeline-event incident"') == 100
        assert 'class="rail-cluster"' in html
        counts = [int(c) for c in re.findall(r'data-count="(\d+)"', html)]
        assert sum(counts) == 103  # 100 incidents + 2 lifecycle + bookmark
        assert not re.search(r'<text[^>]*>incident-', html)
        assert '&lt;script&gt;unsafe&lt;/script&gt;' in html
        assert '<script>unsafe</script>' not in html
        assert 'max-height: 340px' in html_mod._CSS

    def test_chart_legend_is_outside_plot_and_process_groups_are_shared(self, populated):
        root, result = populated
        remote = copy.deepcopy(result["processes"][0])
        remote["name"] = "com.foo:remote"
        result["processes"].append(remote)
        for kind, columns, schema in (("cpu", CPU_COLUMNS, CPU_SCHEMA_TAG),
                                       ("mem", MEM_COLUMNS, MEM_SCHEMA_TAG),
                                       ("io", IO_COLUMNS, IO_SCHEMA_TAG)):
            writer = CsvStreamWriter(root, kind, columns, schema, clock=lambda: _utc())
            row = {c: 1 for c in columns}
            row.update(timestamp=_iso(_utc()), process_name=remote["name"], pid=102)
            writer.write_row(row)
            writer.close()
        html = html_mod._build_charts(result, root)
        start = re.search(r'Plotly.newPlot\(\s*"perf-chart",\s*', html).end()
        decoder = json.JSONDecoder()
        traces, end = decoder.raw_decode(html[start:])
        layout, _ = decoder.raw_decode(html[start + end:].lstrip().lstrip(',').lstrip())
        assert layout["showlegend"] is False
        assert layout["margin"]["b"] >= 50
        assert all("legendgrouptitle" not in t for t in traces)
        for name in ("com.foo", "com.foo:remote"):
            lines = [t for t in traces if t.get("mode") == "lines" and t["legendgroup"] == name]
            assert len(lines) == 5  # CPU + memory + total/read/write I/O
        assert html.count('class="chart-process"') == 2
        assert html.count("Storage I/O · line styles") == 1
        assert html.index('class="chart-key"') > html.index('Plotly.newPlot(')
        assert "Plotly.restyle" in html and 'aria-pressed="true"' in html

    def test_chart_key_javascript_toggles_only_matching_process(self, populated):
        node = shutil.which("node")
        if not node:
            pytest.skip("Node is required for the chart-key JavaScript unit test")
        root, result = populated
        html = html_mod._build_charts(result, root)
        script = re.findall(r"<script>(.*?)</script>", html, re.S)[-1]
        harness = r'''
const assert = require('node:assert/strict');
const vm = require('node:vm');
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const calls = [];
let clicked, jumped;
const attrs = {'data-chart-process': 'com.foo', 'aria-pressed': 'true'};
const button = {getAttribute:k=>attrs[k], setAttribute:(k,v)=>attrs[k]=v,
                addEventListener:(event, fn)=>button[event]=fn};
const el = {data:[{legendgroup:'com.foo'}, {legendgroup:'com.other'},
                  {legendgroup:'com.foo'}, {legendgroup:'com.foo'}],
            on:(event, fn)=>clicked=fn};
vm.runInNewContext(input.script, {
  document:{getElementById:()=>el, querySelectorAll:()=>[button]},
  Plotly:{restyle:(target, update, indices)=>calls.push({target, update, indices})},
  window:{jumpToIncident:id=>jumped=id}
});
button.click();
assert.equal(attrs['aria-pressed'], 'false');
assert.equal(calls[0].update.visible, false);
assert.equal(JSON.stringify(calls[0].indices), '[0,2,3]');
button.click();
assert.equal(attrs['aria-pressed'], 'true');
assert.equal(calls[1].update.visible, true);
clicked({points:[{customdata:'incident-001'}]});
assert.equal(jumped, 'incident-001');
'''
        completed = subprocess.run([node, "-e", harness], input=json.dumps({"script": script}),
                                   text=True, capture_output=True)
        assert completed.returncode == 0, completed.stderr

    @pytest.mark.parametrize("kind", ["cpu", "mem", "io"])
    def test_new_log_links_and_old_report_unavailable_state(self, populated, kind):
        _, result = populated
        incident = next(i for i in result["incidents"] if i["type"] == f"{kind}_threshold")
        render = getattr(html_mod, f"_build_incident_detail_{kind}")
        assert "此报告未采集现场日志" in render(incident)
        incident["evidence"].update(logcat_file="capture.log", logcat_status="ok")
        assert 'href="incidents/capture.log"' in render(incident)
        incident["evidence"].update(logcat_file=None, logcat_status="failed", logcat_error="<error>")
        html = render(incident)
        assert "日志采集失败" in html and "&lt;error&gt;" in html
        assert 'href="incidents/None"' not in html
