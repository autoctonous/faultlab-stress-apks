#!/usr/bin/env python3
"""project-test skill 使用的确定性覆盖与证据门禁。

本辅助程序不自行编写测试。它负责清点和审计持续维护的用例库，在不经过
shell 的情况下执行 argv，并且只依据经过验证的日志和结构化输出物接受结果。
"""

from __future__ import annotations

import argparse
import fnmatch
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

EXIT_FAIL = 1
EXIT_CONFIG = 2
EXIT_GAP = 3
EXIT_STALE = 4


class TestCtlError(RuntimeError):
    """测试配置或确定性执行器错误。"""


def _load_yaml_or_json(path: Path) -> Dict[str, Any]:
    raw = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        value = json.loads(raw)
    else:
        try:
            import yaml  # type: ignore
        except ImportError as exc:
            raise TestCtlError(
                "PyYAML is required for YAML plans; use the project Python environment"
            ) from exc
        value = yaml.safe_load(raw)
    if not isinstance(value, dict):
        raise TestCtlError("document root must be a mapping")
    return value


def load_plan(plan_arg: str) -> Tuple[Dict[str, Any], Path, Path]:
    plan_path = Path(plan_arg).expanduser().resolve()
    if not plan_path.is_file():
        raise TestCtlError("test plan not found: %s" % plan_path)
    plan = _load_yaml_or_json(plan_path)
    project = plan.get("project") or {}
    repo = (plan_path.parent / str(project.get("repo_root", "."))).resolve()
    if not (repo / ".git").exists():
        raise TestCtlError("project.repo_root is not a Git repository: %s" % repo)
    return plan, plan_path, repo


def _catalog_path(plan: Dict[str, Any], repo: Path) -> Path:
    raw = plan.get("case_library")
    if isinstance(raw, dict):
        raw = raw.get("path")
    if not raw:
        raise TestCtlError("case_library.path is required")
    path = Path(str(raw))
    return (repo / path).resolve() if not path.is_absolute() else path.resolve()


def load_catalog(
    plan: Dict[str, Any], plan_path: Path, repo: Path
) -> Tuple[Dict[str, Any], Path]:
    del plan_path
    path = _catalog_path(plan, repo)
    if not path.is_file():
        raise TestCtlError("dynamic case library not found: %s" % path)
    return _load_yaml_or_json(path), path


def _command_spec(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, list):
        return {"argv": raw}
    if isinstance(raw, dict):
        return raw
    raise TestCtlError("command must be an argv list or mapping")


def _case_map(catalog: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for case in catalog.get("cases") or []:
        if isinstance(case, dict) and case.get("id"):
            result[str(case["id"])] = case
    return result


def validate_documents(plan: Dict[str, Any], catalog: Dict[str, Any]) -> List[str]:
    issues: List[str] = []
    if plan.get("schema_version") != 2:
        issues.append("test plan schema_version must be 2")
    project = plan.get("project")
    if not isinstance(project, dict) or not project.get("id"):
        issues.append("project.id is required")

    requirements = plan.get("requirements") or {}
    if not isinstance(requirements, dict):
        issues.append("requirements must be a mapping")
        requirements = {}
    supported_requirements = {
        "binary",
        "environment",
        "path",
        "path_variable",
        "variable",
    }
    for name, value in requirements.items():
        if not isinstance(value, dict):
            issues.append("requirement %r must be a mapping" % name)
        elif value.get("kind") not in supported_requirements:
            issues.append("requirement %r has unsupported kind" % name)

    suites = plan.get("suites") or {}
    if not isinstance(suites, dict) or not suites:
        issues.append("suites must be a non-empty mapping")
        suites = {}
    for name, suite in suites.items():
        if not isinstance(suite, dict):
            issues.append("suite %r must be a mapping" % name)
            continue
        kind = suite.get("kind")
        if kind == "composite":
            includes = suite.get("includes")
            if not isinstance(includes, list) or not includes:
                issues.append("composite suite %r needs includes" % name)
            else:
                for child in includes:
                    if child not in suites:
                        issues.append("suite %r includes unknown suite %r" % (name, child))
            if suite.get("commands"):
                issues.append("composite suite %r must not have commands" % name)
        elif kind in {"static", "dynamic"}:
            commands = suite.get("commands")
            if not isinstance(commands, list) or not commands:
                issues.append("leaf suite %r needs commands" % name)
                continue
            for index, raw in enumerate(commands):
                try:
                    command = _command_spec(raw)
                except TestCtlError as exc:
                    issues.append("suite %r command %d: %s" % (name, index, exc))
                    continue
                issues.extend(_validate_command(command, "suite %r command %d" % (name, index)))
            for requirement in suite.get("requires") or []:
                if requirement not in requirements:
                    issues.append("suite %r has unknown requirement %r" % (name, requirement))
        else:
            issues.append("suite %r has invalid kind %r" % (name, kind))

    visiting: Set[str] = set()
    visited: Set[str] = set()

    def visit(name: str) -> None:
        if name in visiting:
            issues.append("suite include cycle at %r" % name)
            return
        if name in visited or name not in suites:
            return
        visiting.add(name)
        suite = suites[name]
        if isinstance(suite, dict):
            for child in suite.get("includes") or []:
                visit(str(child))
        visiting.remove(name)
        visited.add(name)

    for suite_name in suites:
        visit(str(suite_name))

    execution = plan.get("execution") or {}
    mandatory = execution.get("mandatory_static_target")
    if mandatory not in suites:
        issues.append("execution.mandatory_static_target must name a suite")
    elif suites[mandatory].get("kind") != "composite":
        issues.append("execution.mandatory_static_target must be composite")

    protected = ((plan.get("test_assets") or {}).get("protected_paths") or [])
    editable = ((plan.get("maintenance") or {}).get("editable_paths") or [])
    if not isinstance(protected, list) or not protected:
        issues.append("test_assets.protected_paths must be a non-empty list")
    if not isinstance(editable, list) or not editable:
        issues.append("maintenance.editable_paths must be a non-empty list")

    if catalog.get("schema_version") != 1:
        issues.append("case library schema_version must be 1")
    executors = catalog.get("executors") or {}
    if not isinstance(executors, dict) or not executors:
        issues.append("case library executors must be a non-empty mapping")
        executors = {}
    for name, executor in executors.items():
        if not isinstance(executor, dict):
            issues.append("executor %r must be a mapping" % name)
            continue
        command = executor.get("command")
        if not isinstance(command, dict):
            issues.append("executor %r needs command" % name)
        else:
            issues.extend(_validate_command(command, "executor %r command" % name))
        for requirement in executor.get("requires") or []:
            if requirement not in requirements:
                issues.append("executor %r has unknown requirement %r" % (name, requirement))

    cases = catalog.get("cases")
    if not isinstance(cases, list) or not cases:
        issues.append("case library cases must be a non-empty list")
        cases = []
    seen: Set[str] = set()
    features = plan.get("features") or {}
    required_case_fields = [
        "id",
        "title",
        "description",
        "features",
        "executor",
        "selector",
        "timeout_seconds",
        "requirements",
        "arrange",
        "act",
        "observe",
        "assert",
        "cleanup",
        "expected_outputs",
    ]
    for index, case in enumerate(cases):
        if not isinstance(case, dict):
            issues.append("case %d must be a mapping" % index)
            continue
        case_id = str(case.get("id") or "")
        for field in required_case_fields:
            value = case.get(field)
            empty_list_is_valid = field == "requirements" and value == []
            if (value is None or value == "" or value == []) and not empty_list_is_valid:
                issues.append("case %r needs %s" % (case_id or index, field))
        if case_id in seen:
            issues.append("duplicate case id %r" % case_id)
        seen.add(case_id)
        if case.get("executor") not in executors:
            issues.append("case %r has unknown executor %r" % (case_id, case.get("executor")))
        for feature in case.get("features") or []:
            if feature not in features:
                issues.append("case %r has unknown feature %r" % (case_id, feature))
        for requirement in case.get("requirements") or []:
            if requirement not in requirements:
                issues.append("case %r has unknown requirement %r" % (case_id, requirement))
        try:
            if float(case.get("timeout_seconds", 0)) <= 0:
                issues.append("case %r timeout_seconds must be positive" % case_id)
        except (TypeError, ValueError):
            issues.append("case %r timeout_seconds must be numeric" % case_id)

    case_ids = set(_case_map(catalog))
    if not isinstance(features, dict) or not features:
        issues.append("features must be a non-empty mapping")
        features = {}
    for name, feature in features.items():
        if not isinstance(feature, dict):
            issues.append("feature %r must be a mapping" % name)
            continue
        if not feature.get("paths"):
            issues.append("feature %r needs paths" % name)
        for case_id in feature.get("dynamic_cases") or []:
            if case_id not in case_ids:
                issues.append("feature %r references unknown case %r" % (name, case_id))
            elif name not in (_case_map(catalog)[case_id].get("features") or []):
                issues.append(
                    "feature %r references case %r without inverse mapping"
                    % (name, case_id)
                )
        if feature.get("dynamic_required", True) and not feature.get("dynamic_cases"):
            issues.append("feature %r requires dynamic_cases" % name)

    for case_id, case in _case_map(catalog).items():
        for feature_name in case.get("features") or []:
            feature = features.get(feature_name) or {}
            if case_id not in (feature.get("dynamic_cases") or []):
                issues.append(
                    "case %r references feature %r without inverse mapping"
                    % (case_id, feature_name)
                )

    inventory = plan.get("inventory") or []
    if not isinstance(inventory, list):
        issues.append("inventory must be a list")
    else:
        inventory_ids: Set[str] = set()
        for item in inventory:
            if not isinstance(item, dict):
                issues.append("inventory items must be mappings")
                continue
            item_id = str(item.get("id") or "")
            if not item_id:
                issues.append("inventory item needs id")
            if item_id in inventory_ids:
                issues.append("duplicate inventory id %r" % item_id)
            inventory_ids.add(item_id)
            if item.get("parser") not in {"pytest_collect", "nonempty_lines"}:
                issues.append("inventory %r has unsupported parser" % item_id)
            if not isinstance(item.get("argv"), list):
                issues.append("inventory %r needs argv" % item_id)
            executor = item.get("catalog_executor")
            if executor and executor not in executors:
                issues.append("inventory %r has unknown catalog_executor" % item_id)
    return issues


def _validate_command(command: Dict[str, Any], label: str) -> List[str]:
    issues: List[str] = []
    argv = command.get("argv")
    if not isinstance(argv, list) or not argv or not all(
        isinstance(item, (str, int, float)) for item in argv
    ):
        issues.append("%s needs a non-empty argv list" % label)
    evidence = command.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        issues.append("%s must declare evidence" % label)
    else:
        supported = {"file", "glob", "json", "json_schema", "junit", "log"}
        for index, check in enumerate(evidence):
            if not isinstance(check, dict) or check.get("type") not in supported:
                issues.append("%s evidence %d has unsupported type" % (label, index))
    return issues


def _git(repo: Path, args: Sequence[str], text: bool = False) -> Any:
    result = subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=text, check=False
    )
    if result.returncode != 0:
        error = result.stderr if text else result.stderr.decode("utf-8", "replace")
        raise TestCtlError("git %s failed: %s" % (" ".join(args), error.strip()))
    return result.stdout


def _parse_name_status(raw: bytes) -> List[Dict[str, str]]:
    tokens = raw.decode("utf-8", "surrogateescape").split("\0")
    records: List[Dict[str, str]] = []
    index = 0
    while index < len(tokens) and tokens[index]:
        status = tokens[index]
        index += 1
        if index >= len(tokens):
            break
        path = tokens[index]
        index += 1
        if status.startswith(("R", "C")) and index < len(tokens):
            path = tokens[index]
            index += 1
        records.append({"status": status[:1], "path": path})
    return records


def _changes(repo: Path, base: Optional[str] = None) -> List[Dict[str, str]]:
    ref = base or "HEAD"
    records = _parse_name_status(_git(repo, ["diff", "--name-status", "-z", ref]))
    tracked = {item["path"] for item in records}
    raw = _git(repo, ["ls-files", "--others", "--exclude-standard", "-z"])
    for path in raw.decode("utf-8", "surrogateescape").split("\0"):
        if path and path not in tracked:
            records.append({"status": "?", "path": path})
    return sorted(records, key=lambda item: item["path"])


def _all_files(repo: Path) -> List[Dict[str, str]]:
    raw = _git(repo, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"])
    return [
        {"status": "A", "path": path}
        for path in sorted(raw.decode("utf-8", "surrogateescape").split("\0"))
        if path
    ]


def _matches(path: str, patterns: Iterable[str]) -> bool:
    normalized = path.replace(os.sep, "/")
    for pattern in patterns:
        candidate = str(pattern).replace(os.sep, "/")
        if candidate.startswith("./"):
            candidate = candidate[2:]
        if fnmatch.fnmatchcase(normalized, candidate):
            return True
        while "**/" in candidate:
            candidate = candidate.replace("**/", "", 1)
            if fnmatch.fnmatchcase(normalized, candidate):
                return True
    return False


def _scope_digest(repo: Path, records: List[Dict[str, str]]) -> str:
    digest = hashlib.sha256()
    for record in sorted(records, key=lambda item: item["path"]):
        digest.update(record["status"].encode("utf-8"))
        digest.update(b"\0")
        digest.update(record["path"].encode("utf-8", "surrogateescape"))
        digest.update(b"\0")
        path = repo / record["path"]
        if path.is_file():
            digest.update(path.read_bytes())
        else:
            digest.update(b"<missing>")
        digest.update(b"\0")
    return digest.hexdigest()


def _select_scope(
    plan: Dict[str, Any], repo: Path, all_files: bool, feature: Optional[str], base: Optional[str]
) -> Tuple[str, List[Dict[str, str]]]:
    if all_files:
        return "all", _all_files(repo)
    if feature:
        definition = (plan.get("features") or {}).get(feature)
        if not isinstance(definition, dict):
            raise TestCtlError("unknown feature: %s" % feature)
        records = [
            item
            for item in _all_files(repo)
            if _matches(item["path"], definition.get("paths") or [])
        ]
        return "feature:%s" % feature, records
    return ("base:%s" % base if base else "working-tree"), _changes(repo, base)


def _coverage_data(
    plan: Dict[str, Any], catalog: Dict[str, Any], repo: Path,
    all_files: bool = False, feature: Optional[str] = None, base: Optional[str] = None,
) -> Dict[str, Any]:
    mode, records = _select_scope(plan, repo, all_files, feature, base)
    coverage = plan.get("coverage") or {}
    subject_patterns = coverage.get("subject_paths") or ["**"]
    ignore_patterns = coverage.get("ignore_paths") or []
    subjects = [
        item for item in records
        if _matches(item["path"], subject_patterns) and not _matches(item["path"], ignore_patterns)
    ]
    features = plan.get("features") or {}
    impacted: List[str] = []
    path_features: Dict[str, List[str]] = {}
    for item in subjects:
        names = [
            str(name)
            for name, definition in features.items()
            if isinstance(definition, dict)
            and _matches(item["path"], definition.get("paths") or [])
        ]
        path_features[item["path"]] = names
        for name in names:
            if name not in impacted:
                impacted.append(name)
    if feature and feature not in impacted:
        impacted.append(feature)

    cases = _case_map(catalog)
    selected_cases: List[str] = []
    gaps: List[str] = []
    unmapped = sorted(path for path, names in path_features.items() if not names)
    if unmapped:
        gaps.append("changed subject paths have no feature mapping")
    for name in impacted:
        definition = features[name]
        dynamic_ids = [str(value) for value in definition.get("dynamic_cases") or []]
        if definition.get("dynamic_required", True) and not dynamic_ids:
            gaps.append("feature %s has no dynamic cases" % name)
        for case_id in dynamic_ids:
            if case_id not in cases:
                gaps.append("feature %s references missing case %s" % (name, case_id))
            elif case_id not in selected_cases:
                selected_cases.append(case_id)
    if subjects and not impacted:
        gaps.append("scope has subject changes but no impacted feature")
    verdict = "GAP" if gaps else "COVERED"
    return {
        "schema_version": 1,
        "verdict": verdict,
        "scope": mode,
        "scope_digest": _scope_digest(repo, subjects),
        "changed_files": subjects,
        "path_features": path_features,
        "impacted_features": impacted,
        "mandatory_static_target": (plan.get("execution") or {}).get("mandatory_static_target"),
        "selected_dynamic_cases": selected_cases,
        "selected_executors": sorted(
            {
                str(cases[item]["executor"])
                for item in selected_cases
                if item in cases
            }
        ),
        "unmapped_files": unmapped,
        "gaps": gaps,
    }


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def command_validate(plan: Dict[str, Any], catalog: Dict[str, Any]) -> int:
    issues = validate_documents(plan, catalog)
    payload = {
        "status": "FAIL" if issues else "PASS",
        "issues": issues,
        "suite_count": len(plan.get("suites") or {}),
        "feature_count": len(plan.get("features") or {}),
        "dynamic_case_count": len(catalog.get("cases") or []),
        "executor_count": len(catalog.get("executors") or {}),
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return EXIT_CONFIG if issues else 0


def _expand_suite(plan: Dict[str, Any], name: str, stack: Optional[List[str]] = None) -> List[str]:
    suites = plan.get("suites") or {}
    if name not in suites:
        raise TestCtlError("unknown suite: %s" % name)
    stack = list(stack or [])
    if name in stack:
        raise TestCtlError("suite include cycle: %s" % " -> ".join(stack + [name]))
    suite = suites[name]
    if suite.get("kind") != "composite":
        return [name]
    result: List[str] = []
    for child in suite.get("includes") or []:
        for leaf in _expand_suite(plan, str(child), stack + [name]):
            if leaf not in result:
                result.append(leaf)
    return result


def command_list(plan: Dict[str, Any], catalog: Dict[str, Any]) -> int:
    payload = {
        "suites": {
            name: {
                "kind": suite.get("kind"),
                "description": suite.get("description"),
                "expanded": _expand_suite(plan, name),
            }
            for name, suite in (plan.get("suites") or {}).items()
        },
        "features": {
            name: {
                "description": feature.get("description"),
                "dynamic_cases": feature.get("dynamic_cases") or [],
            }
            for name, feature in (plan.get("features") or {}).items()
        },
        "cases": [
            {
                "id": case.get("id"),
                "title": case.get("title"),
                "features": case.get("features"),
                "executor": case.get("executor"),
            }
            for case in catalog.get("cases") or []
        ],
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def command_scope(
    plan: Dict[str, Any], repo: Path, all_files: bool, feature: Optional[str], base: Optional[str]
) -> int:
    mode, records = _select_scope(plan, repo, all_files, feature, base)
    payload = {
        "status": "NO_CHANGES" if not records else "READY",
        "scope": mode,
        "input_digest": _scope_digest(repo, records),
        "files": records,
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def command_audit(
    plan: Dict[str, Any], catalog: Dict[str, Any], repo: Path, all_files: bool,
    feature: Optional[str], base: Optional[str], report_dir: Optional[str],
) -> int:
    payload = _coverage_data(plan, catalog, repo, all_files, feature, base)
    if report_dir:
        path = Path(report_dir).expanduser().resolve() / "coverage.json"
        _write_json(path, payload)
        payload["artifact"] = str(path)
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return EXIT_GAP if payload["verdict"] == "GAP" else 0


def _variables(plan: Dict[str, Any], repo: Path, plan_path: Path) -> Dict[str, str]:
    values = {
        "python": sys.executable,
        "repo_root": str(repo),
        "plan_dir": str(plan_path.parent),
        "plan_path": str(plan_path),
    }
    for key, value in ((plan.get("execution") or {}).get("variables") or {}).items():
        values[str(key)] = str(value)
    return values


_TOKEN = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand(value: Any, variables: Dict[str, str]) -> str:
    text = str(value)

    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in variables:
            raise TestCtlError("unknown substitution {%s}" % key)
        return variables[key]

    previous = None
    for _ in range(4):
        if previous == text:
            break
        previous = text
        text = _TOKEN.sub(replace, text)
    return text


def _resolve_path(repo: Path, raw: str) -> Path:
    path = Path(raw).expanduser()
    return path.resolve() if path.is_absolute() else (repo / path).resolve()


def _run_process(
    argv: List[str], cwd: Path, env: Dict[str, str], timeout: float
) -> Tuple[int, str, float, bool]:
    started = time.monotonic()
    try:
        result = subprocess.run(
            argv,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return result.returncode, result.stdout, time.monotonic() - started, False
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or ""
        if isinstance(output, bytes):
            output = output.decode("utf-8", "replace")
        return 124, output, time.monotonic() - started, True


def _requirement_problem(
    definition: Dict[str, Any], variables: Dict[str, str], repo: Path
) -> Optional[str]:
    kind = definition.get("kind")
    if kind == "binary":
        value = _expand(definition.get("value", ""), variables)
        if not value or shutil.which(value) is None:
            return "binary not found: %s" % value
    elif kind == "environment":
        name = str(definition.get("name") or "")
        if not os.environ.get(name):
            return "environment variable missing: %s" % name
    elif kind == "variable":
        name = str(definition.get("name") or "")
        if not variables.get(name):
            return "runtime variable missing: %s" % name
    elif kind == "path_variable":
        name = str(definition.get("name") or "")
        value = variables.get(name)
        if not value:
            return "runtime path variable missing: %s" % name
        if not _resolve_path(repo, value).exists():
            return "runtime path does not exist: %s" % _resolve_path(repo, value)
    elif kind == "path":
        value = _expand(definition.get("value", ""), variables)
        if not _resolve_path(repo, value).exists():
            return "required path does not exist: %s" % _resolve_path(repo, value)
    return None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _artifact(path: Path) -> Dict[str, Any]:
    return {"path": str(path), "size": path.stat().st_size, "sha256": _sha256(path)}


def _json_lookup(value: Any, path: str) -> Any:
    current = value
    if not path:
        return current
    for token in path.split("."):
        match = re.fullmatch(r"([^\[]+)(?:\[(\d+)\])?", token)
        if not match:
            raise TestCtlError("unsupported JSON path: %s" % path)
        key, index = match.groups()
        if not isinstance(current, dict) or key not in current:
            raise KeyError(path)
        current = current[key]
        if index is not None:
            current = current[int(index)]
    return current


def _json_assertions(value: Any, assertions: List[Dict[str, Any]]) -> List[str]:
    failures: List[str] = []
    for assertion in assertions:
        path = str(assertion.get("path") or "")
        try:
            actual = _json_lookup(value, path)
        except (KeyError, IndexError, TypeError, TestCtlError):
            failures.append("JSON path missing: %s" % path)
            continue
        if "equals" in assertion and actual != assertion["equals"]:
            failures.append("%s expected %r, got %r" % (path, assertion["equals"], actual))
        if "in" in assertion and actual not in assertion["in"]:
            failures.append("%s value %r is not allowed" % (path, actual))
        if "min_items" in assertion:
            if not hasattr(actual, "__len__") or len(actual) < int(assertion["min_items"]):
                failures.append("%s has fewer than %s items" % (path, assertion["min_items"]))
        if "min_value" in assertion and float(actual) < float(assertion["min_value"]):
            failures.append("%s is below %s" % (path, assertion["min_value"]))
    return failures


def _junit_counts(root: ET.Element) -> Dict[str, int]:
    suites = [root] if root.tag == "testsuite" else list(root.findall(".//testsuite"))
    has_root_counts = all(
        root.get(name) is not None for name in ("tests", "failures", "errors")
    )
    if root.tag == "testsuites" and has_root_counts:
        suites = [root]
    return {
        key: sum(int(float(suite.get(key, "0"))) for suite in suites)
        for key in ("tests", "failures", "errors", "skipped")
    }


def _verify_evidence(
    checks: List[Dict[str, Any]], log_path: Path, variables: Dict[str, str], repo: Path
) -> Tuple[bool, List[Dict[str, Any]]]:
    records: List[Dict[str, Any]] = []
    all_passed = True
    for raw in checks:
        check = dict(raw)
        kind = str(check.get("type"))
        failures: List[str] = []
        artifacts: List[Dict[str, Any]] = []
        paths: List[Path] = []
        if kind == "log":
            paths = [log_path]
        elif kind == "glob":
            pattern = _expand(check.get("pattern", ""), variables)
            absolute = (
                str(_resolve_path(repo, pattern))
                if not Path(pattern).is_absolute()
                else pattern
            )
            paths = [
                Path(value).resolve()
                for value in sorted(glob.glob(absolute, recursive=True))
                if Path(value).is_file()
            ]
            if len(paths) < int(check.get("min_count", 1)):
                failures.append(
                    "glob matched %d files, need %s"
                    % (len(paths), check.get("min_count", 1))
                )
        else:
            raw_path = _expand(check.get("path", ""), variables)
            paths = [_resolve_path(repo, raw_path)]

        for path in paths:
            if not path.is_file():
                failures.append("missing output: %s" % path)
                continue
            minimum = int(check.get("min_bytes", 1))
            if path.stat().st_size < minimum:
                failures.append("output too small: %s" % path)
                continue
            artifacts.append(_artifact(path))

        if not failures and kind == "log":
            content = log_path.read_text(encoding="utf-8", errors="replace")
            for expected in check.get("contains") or []:
                if str(expected) not in content:
                    failures.append("log missing text %r" % expected)
            for pattern in check.get("regex") or []:
                if re.search(str(pattern), content, re.MULTILINE) is None:
                    failures.append("log missing regex %r" % pattern)
        elif not failures and kind in {"json", "json_schema"}:
            try:
                value = json.loads(paths[0].read_text(encoding="utf-8"))
                failures.extend(_json_assertions(value, check.get("assertions") or []))
                if kind == "json_schema":
                    schema_path = _resolve_path(repo, _expand(check.get("schema", ""), variables))
                    schema = json.loads(schema_path.read_text(encoding="utf-8"))
                    try:
                        import jsonschema  # type: ignore
                    except ImportError as exc:
                        raise TestCtlError(
                            "jsonschema is required for json_schema evidence"
                        ) from exc
                    jsonschema.validate(value, schema)
                    artifacts.append(_artifact(schema_path))
            except Exception as exc:  # artifact parsing errors are evidence failures
                failures.append("JSON evidence invalid: %s" % exc)
        elif not failures and kind == "junit":
            try:
                counts = _junit_counts(ET.parse(str(paths[0])).getroot())
                if counts["tests"] < int(check.get("min_tests", 1)):
                    failures.append("JUnit test count below minimum")
                if counts["failures"] or counts["errors"]:
                    failures.append("JUnit contains failures or errors: %s" % counts)
                if not check.get("allow_skips", False) and counts["skipped"]:
                    failures.append("JUnit contains forbidden skips: %s" % counts["skipped"])
            except (ET.ParseError, OSError, ValueError) as exc:
                failures.append("JUnit evidence invalid: %s" % exc)
        elif not failures and kind == "file":
            content = (
                paths[0].read_text(encoding="utf-8", errors="replace")
                if check.get("contains")
                else ""
            )
            for expected in check.get("contains") or []:
                if str(expected) not in content:
                    failures.append("file missing text %r" % expected)

        passed = not failures
        all_passed = all_passed and passed
        records.append(
            {
                "type": kind,
                "status": "PASS" if passed else "FAIL",
                "artifacts": artifacts,
                "failures": failures,
            }
        )
    return all_passed, records


def _tracked_files(repo: Path) -> List[str]:
    raw = _git(repo, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"])
    return [item for item in raw.decode("utf-8", "surrogateescape").split("\0") if item]


def _expand_patterns(repo: Path, patterns: List[str]) -> List[str]:
    return sorted(path for path in _tracked_files(repo) if _matches(path, patterns))


def _digest_paths(repo: Path, paths: List[str]) -> str:
    records = [{"status": "A", "path": path} for path in paths]
    return _scope_digest(repo, records)


def _working_tree_digest(repo: Path) -> str:
    return _scope_digest(repo, _changes(repo))


def _parse_runtime_vars(raw_values: List[str], variables: Dict[str, str]) -> None:
    for raw in raw_values:
        if "=" not in raw:
            raise TestCtlError("--var must be key=value: %s" % raw)
        key, value = raw.split("=", 1)
        if not key:
            raise TestCtlError("--var key must not be empty")
        variables[key] = value


def _normalize_path_variables(
    definitions: Dict[str, Any], variables: Dict[str, str], repo: Path
) -> None:
    for definition in definitions.values():
        if definition.get("kind") != "path_variable":
            continue
        name = str(definition.get("name") or "")
        if name and variables.get(name):
            variables[name] = str(_resolve_path(repo, variables[name]))


def _target_selection(
    plan: Dict[str, Any], catalog: Dict[str, Any], repo: Path, target: str,
    base: Optional[str], all_files: bool,
) -> Tuple[List[str], List[str], Optional[Dict[str, Any]]]:
    mandatory = str((plan.get("execution") or {}).get("mandatory_static_target"))
    cases = _case_map(catalog)
    if target == "static-full":
        return _expand_suite(plan, mandatory), [], None
    if target == "dynamic-all":
        return _expand_suite(plan, mandatory), list(cases), None
    if target.startswith("case:"):
        case_id = target.split(":", 1)[1]
        if case_id not in cases:
            raise TestCtlError("unknown dynamic case: %s" % case_id)
        return _expand_suite(plan, mandatory), [case_id], None
    if target.startswith("feature:"):
        name = target.split(":", 1)[1]
        feature = (plan.get("features") or {}).get(name)
        if not isinstance(feature, dict):
            raise TestCtlError("unknown feature: %s" % name)
        return (
            _expand_suite(plan, mandatory),
            [str(item) for item in feature.get("dynamic_cases") or []],
            None,
        )
    if target == "change":
        coverage = _coverage_data(plan, catalog, repo, all_files=all_files, base=base)
        return _expand_suite(plan, mandatory), coverage["selected_dynamic_cases"], coverage
    if target in (plan.get("suites") or {}):
        return _expand_suite(plan, target), [], None
    raise TestCtlError("unknown target: %s" % target)


def _execute_one(
    label: str, kind: str, command: Dict[str, Any], requirements: List[str],
    requirement_defs: Dict[str, Any], variables: Dict[str, str], repo: Path,
    artifact_dir: Path, number: int, dry_run: bool,
) -> Dict[str, Any]:
    local = dict(variables)
    local["artifact_dir"] = str(artifact_dir)
    local["command_index"] = str(number)
    missing: List[str] = []
    for name in requirements:
        problem = _requirement_problem(requirement_defs[name], local, repo)
        if problem:
            missing.append("%s: %s" % (name, problem))
    log_path = artifact_dir / ("%02d-%s.log" % (number, re.sub(r"[^A-Za-z0-9_.-]+", "-", label)))
    record: Dict[str, Any] = {
        "id": label,
        "kind": kind,
        "status": "PLANNED" if dry_run else "PASS",
        "missing_requirements": missing,
        "commands": [],
    }
    if missing:
        record.update({"status": "FAIL", "failure_type": "UNMET_REQUIREMENT"})
        return record
    argv = [_expand(value, local) for value in command["argv"]]
    cwd = _resolve_path(repo, _expand(command.get("cwd", "."), local))
    timeout = float(command.get("timeout_seconds", 300))
    command_record: Dict[str, Any] = {
        "argv": argv,
        "cwd": str(cwd),
        "timeout_seconds": timeout,
        "log": str(log_path),
        "evidence_contract": command.get("evidence") or [],
    }
    if dry_run:
        command_record["status"] = "PLANNED"
        record["commands"].append(command_record)
        return record
    env = os.environ.copy()
    for key, value in (command.get("env") or {}).items():
        env[str(key)] = _expand(value, local)
    returncode, output, duration, timed_out = _run_process(argv, cwd, env, timeout)
    log_path.write_text(output, encoding="utf-8")
    evidence_ok, evidence = _verify_evidence(command.get("evidence") or [], log_path, local, repo)
    skipped = sum(int(value) for value in re.findall(r"(\d+)\s+skipped", output))
    expected_codes = [int(value) for value in command.get("expected_exit_codes", [0])]
    failed_skip = bool(command.get("fail_on_skip", False) and skipped)
    passed = returncode in expected_codes and not timed_out and not failed_skip and evidence_ok
    command_record.update(
        {
            "status": "PASS" if passed else "FAIL",
            "returncode": returncode,
            "duration_seconds": round(duration, 3),
            "timed_out": timed_out,
            "skipped": skipped,
            "log_artifact": _artifact(log_path),
            "evidence": evidence,
            "output_tail": "" if passed else "\n".join(output.splitlines()[-30:]),
        }
    )
    record["commands"].append(command_record)
    if not passed:
        record["status"] = "FAIL"
        record["failure_type"] = "EVIDENCE_OR_COMMAND_FAILURE"
    return record


def command_run(
    plan: Dict[str, Any], catalog: Dict[str, Any], plan_path: Path, catalog_path: Path,
    repo: Path, target: str, runtime_vars: List[str], dry_run: bool,
    report_dir: Optional[str], base: Optional[str], all_files: bool,
) -> int:
    issues = validate_documents(plan, catalog)
    if issues:
        raise TestCtlError("invalid test documents: %s" % "; ".join(issues))
    project_id = str((plan.get("project") or {}).get("id"))
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    root = (
        Path(report_dir).expanduser().resolve()
        if report_dir
        else Path(tempfile.gettempdir()) / "project-test" / project_id / stamp
    )
    root.mkdir(parents=True, exist_ok=True)
    variables = _variables(plan, repo, plan_path)
    _parse_runtime_vars(runtime_vars, variables)
    _normalize_path_variables(plan.get("requirements") or {}, variables, repo)
    variables["artifact_dir"] = str(root)

    suites, case_ids, coverage = _target_selection(plan, catalog, repo, target, base, all_files)
    if coverage is not None:
        _write_json(root / "coverage.json", coverage)
        if coverage["verdict"] == "GAP":
            report = {
                "schema_version": 1,
                "project": project_id,
                "target": target,
                "verdict": "TEST_GAP",
                "coverage": coverage,
                "artifact_dir": str(root),
                "static_suites": suites,
                "dynamic_cases": case_ids,
                "results": [],
            }
            _write_json(root / "result.json", report)
            result_digest = _sha256(root / "result.json")
            _write_json(
                root / "manifest.json",
                {"result": str(root / "result.json"), "sha256": result_digest},
            )
            print(
                json.dumps(
                    {"verdict": "TEST_GAP", "report": str(root / "result.json")},
                    indent=2,
                )
            )
            return EXIT_GAP

    protected_patterns = [
        str(item)
        for item in ((plan.get("test_assets") or {}).get("protected_paths") or [])
    ]
    protected_before_paths = _expand_patterns(repo, protected_patterns)
    snapshot_before = {
        "working_tree_digest": _working_tree_digest(repo),
        "test_asset_digest": _digest_paths(repo, protected_before_paths),
        "plan_digest": _sha256(plan_path),
        "catalog_digest": _sha256(catalog_path),
    }
    definitions = plan.get("requirements") or {}
    records: List[Dict[str, Any]] = []
    number = 0
    for suite_name in suites:
        suite = plan["suites"][suite_name]
        for command_index, raw in enumerate(suite.get("commands") or [], 1):
            number += 1
            label = "%s-%d" % (suite_name, command_index)
            records.append(
                _execute_one(
                    label,
                    "static",
                    _command_spec(raw),
                    [str(x) for x in suite.get("requires") or []],
                    definitions, variables, repo, root, number, dry_run,
                )
            )
            if records[-1]["status"] == "FAIL":
                break

    cases = _case_map(catalog)
    executors = catalog.get("executors") or {}
    if not any(record["status"] == "FAIL" for record in records):
        for case_id in case_ids:
            number += 1
            case = cases[case_id]
            executor = executors[case["executor"]]
            command = dict(executor["command"])
            command["timeout_seconds"] = case.get(
                "timeout_seconds", command.get("timeout_seconds", 300)
            )
            local_variables = dict(variables)
            local_variables.update(
                {"case_id": case_id, "selector": str(case["selector"])}
            )
            requirements = list(
                dict.fromkeys(
                    [str(x) for x in executor.get("requires") or []]
                    + [str(x) for x in case.get("requirements") or []]
                )
            )
            record = _execute_one(
                case_id, "dynamic", command, requirements, definitions,
                local_variables, repo, root, number, dry_run,
            )
            record["selection"] = {
                "title": case.get("title"),
                "features": case.get("features"),
                "expected_outputs": case.get("expected_outputs"),
            }
            records.append(record)

    protected_after_paths = _expand_patterns(repo, protected_patterns)
    snapshot_after = {
        "working_tree_digest": _working_tree_digest(repo),
        "test_asset_digest": _digest_paths(repo, protected_after_paths),
    }
    stale_reasons: List[str] = []
    if snapshot_before["working_tree_digest"] != snapshot_after["working_tree_digest"]:
        stale_reasons.append("working tree changed during execution")
    if (
        snapshot_before["test_asset_digest"] != snapshot_after["test_asset_digest"]
        or protected_before_paths != protected_after_paths
    ):
        stale_reasons.append("protected test assets changed during execution")
    if dry_run:
        verdict = "PLANNED"
    elif stale_reasons:
        verdict = "STALE"
    elif any(record["status"] == "FAIL" for record in records):
        verdict = "FAIL"
    else:
        verdict = "PASS"
    counts = Counter(record["status"] for record in records)
    report = {
        "schema_version": 1,
        "project": project_id,
        "target": target,
        "verdict": verdict,
        "dry_run": dry_run,
        "coverage": coverage,
        "static_suites": suites,
        "dynamic_cases": case_ids,
        "started_snapshot": snapshot_before,
        "finished_snapshot": snapshot_after,
        "stale_reasons": stale_reasons,
        "counts": dict(counts),
        "results": records,
        "artifact_dir": str(root),
    }
    result_path = root / "result.json"
    _write_json(result_path, report)
    manifest_path = root / "manifest.json"
    _write_json(manifest_path, {"result": str(result_path), "sha256": _sha256(result_path)})
    print(
        json.dumps(
            {
                "verdict": verdict,
                "target": target,
                "static_suites": suites,
                "dynamic_cases": case_ids,
                "report": str(result_path),
                "manifest": str(manifest_path),
                "stale_reasons": stale_reasons,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return {"PASS": 0, "PLANNED": 0, "FAIL": EXIT_FAIL, "STALE": EXIT_STALE}[verdict]


def _parse_inventory(parser: str, output: str) -> Tuple[int, List[str]]:
    if parser == "nonempty_lines":
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        return len(lines), lines
    if parser == "pytest_collect":
        nodeids = [
            line.strip()
            for line in output.splitlines()
            if "::" in line and not line.startswith("<")
        ]
        match = re.search(r"(\d+) tests? collected", output)
        count = int(match.group(1)) if match else len(nodeids)
        return count, nodeids
    raise TestCtlError("unsupported inventory parser: %s" % parser)


def command_inventory(
    plan: Dict[str, Any], catalog: Dict[str, Any], plan_path: Path, repo: Path, check: bool
) -> int:
    variables = _variables(plan, repo, plan_path)
    cases = catalog.get("cases") or []
    records: List[Dict[str, Any]] = []
    failed = False
    for item in plan.get("inventory") or []:
        argv = [_expand(value, variables) for value in item["argv"]]
        cwd = _resolve_path(repo, _expand(item.get("cwd", "."), variables))
        returncode, output, duration, timed_out = _run_process(
            argv, cwd, os.environ.copy(), float(item.get("timeout_seconds", 120))
        )
        record: Dict[str, Any] = {
            "id": item["id"],
            "returncode": returncode,
            "duration_seconds": round(duration, 3),
            "timed_out": timed_out,
        }
        if returncode or timed_out:
            record.update({"status": "FAIL", "output_tail": "\n".join(output.splitlines()[-20:])})
            failed = True
            records.append(record)
            continue
        actual, nodeids = _parse_inventory(str(item["parser"]), output)
        record.update(
            {
                "status": "PASS",
                "actual_count": actual,
                "expected_count": item.get("expected_count"),
            }
        )
        expected_count = item.get("expected_count")
        if check and expected_count is not None and actual != int(expected_count):
            record["status"] = "DRIFT"
            failed = True
        executor = item.get("catalog_executor")
        if executor:
            selectors = [
                str(case.get("selector"))
                for case in cases
                if case.get("executor") == executor
            ]
            counts = Counter(selectors)
            collected = set(nodeids)
            selected = set(selectors)
            mapping = {
                "selected_count": len(selectors),
                "uncataloged": sorted(collected - selected),
                "unknown": sorted(selected - collected),
                "duplicates": sorted(selector for selector, count in counts.items() if count > 1),
            }
            record["catalog_mapping"] = mapping
            if check and any(mapping[key] for key in ("uncataloged", "unknown", "duplicates")):
                record["status"] = "DRIFT"
                failed = True
        records.append(record)
    print(json.dumps({"status": "FAIL" if failed else "PASS", "inventory": records}, indent=2))
    return EXIT_FAIL if failed else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="审计并执行以输出物为依据的项目测试")
    parser.add_argument("--config", required=True, help="仓库中的 test-plan.yaml")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("validate")
    commands.add_parser("list")
    scope = commands.add_parser("scope")
    _add_scope_args(scope)
    audit = commands.add_parser("audit")
    _add_scope_args(audit)
    audit.add_argument("--report-dir")
    inventory = commands.add_parser("inventory")
    inventory.add_argument("--check", action="store_true")
    run = commands.add_parser("run")
    run.add_argument("target", nargs="?")
    run.add_argument("--var", action="append", default=[])
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--report-dir")
    run.add_argument("--base")
    run.add_argument("--all", action="store_true", dest="all_files")
    return parser


def _add_scope_args(parser: argparse.ArgumentParser) -> None:
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--all", action="store_true", dest="all_files")
    selection.add_argument("--feature")
    selection.add_argument("--base")


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        plan, plan_path, repo = load_plan(args.config)
        catalog, catalog_path = load_catalog(plan, plan_path, repo)
        if args.command == "validate":
            return command_validate(plan, catalog)
        if args.command == "list":
            return command_list(plan, catalog)
        if args.command == "scope":
            return command_scope(plan, repo, args.all_files, args.feature, args.base)
        if args.command == "audit":
            return command_audit(
                plan, catalog, repo, args.all_files, args.feature, args.base, args.report_dir
            )
        if args.command == "inventory":
            return command_inventory(plan, catalog, plan_path, repo, args.check)
        if args.command == "run":
            target = args.target or str((plan.get("execution") or {}).get("default_target") or "")
            if not target:
                raise TestCtlError("no target and execution.default_target is unset")
            return command_run(
                plan, catalog, plan_path, catalog_path, repo, target, args.var,
                args.dry_run, args.report_dir, args.base, args.all_files,
            )
        raise TestCtlError("unknown command")
    except (TestCtlError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"status": "ERROR", "error": str(exc)}, indent=2), file=sys.stderr)
        return EXIT_CONFIG


if __name__ == "__main__":
    raise SystemExit(main())
