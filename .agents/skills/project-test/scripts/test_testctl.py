#!/usr/bin/env python3
"""project-test 覆盖与证据门禁的行为自测。"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import testctl  # noqa: E402
from build_wheel_isolated import _ignore_names  # noqa: E402


def _valid_documents() -> tuple[dict, dict]:
    evidence = [{"type": "log", "contains": ["ok"]}]
    plan = {
        "schema_version": 2,
        "project": {"id": "fixture", "repo_root": "."},
        "case_library": {"path": "cases.json"},
        "execution": {
            "default_target": "change",
            "mandatory_static_target": "static-full",
        },
        "coverage": {"subject_paths": ["src/**"], "ignore_paths": []},
        "test_assets": {"protected_paths": ["tests/**", "cases.json"]},
        "maintenance": {"editable_paths": ["tests/**", "cases.json"]},
        "requirements": {},
        "inventory": [],
        "suites": {
            "static-leaf": {
                "kind": "static",
                "commands": [
                    {"argv": [sys.executable, "-c", "print('ok')"], "evidence": evidence}
                ],
            },
            "static-full": {"kind": "composite", "includes": ["static-leaf"]},
        },
        "features": {
            "core": {
                "description": "core",
                "paths": ["src/**"],
                "dynamic_cases": ["CASE-001"],
            }
        },
    }
    catalog = {
        "schema_version": 1,
        "executors": {
            "sim": {
                "requires": [],
                "command": {
                    "argv": [sys.executable, "-c", "print('ok')"],
                    "evidence": evidence,
                },
            }
        },
        "cases": [
            {
                "id": "CASE-001",
                "title": "case",
                "description": "description",
                "features": ["core"],
                "executor": "sim",
                "selector": "selector",
                "timeout_seconds": 10,
                "requirements": [],
                "arrange": "arrange",
                "act": "act",
                "observe": "observe",
                "assert": "assert",
                "cleanup": "cleanup",
                "expected_outputs": ["output"],
            }
        ],
    }
    return plan, catalog


class SimplifiedChineseDescriptionTests(unittest.TestCase):
    def test_all_human_readable_descriptions_use_simplified_chinese(self) -> None:
        repo = Path(__file__).resolve().parents[4]

        def assert_chinese(value: str, label: str) -> None:
            self.assertTrue(
                any("\u4e00" <= character <= "\u9fff" for character in value),
                "%s 必须包含简体中文：%r" % (label, value),
            )

        plan = testctl._load_yaml_or_json(repo / "test-plan.yaml")
        catalog = testctl._load_yaml_or_json(repo / "test_cases/dynamic-cases.yaml")
        metadata = testctl._load_yaml_or_json(
            repo / ".agents/skills/project-test/agents/openai.yaml"
        )

        for section in ("suites", "features"):
            for item_id, item in plan[section].items():
                assert_chinese(item["description"], "%s.%s.description" % (section, item_id))

        prose_fields = ("title", "description", "arrange", "act", "observe", "assert", "cleanup")
        for case in catalog["cases"]:
            for field in prose_fields:
                assert_chinese(case[field], "%s.%s" % (case["id"], field))
            for index, output in enumerate(case["expected_outputs"]):
                assert_chinese(output, "%s.expected_outputs[%d]" % (case["id"], index))

        for key, value in metadata["interface"].items():
            assert_chinese(value, "interface.%s" % key)

        markdown_files = [
            repo / ".agents/skills/project-test/SKILL.md",
            *sorted((repo / ".agents/skills/project-test/references").glob("*.md")),
        ]
        for path in markdown_files:
            in_fence = False
            for line_number, raw_line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), start=1
            ):
                line = raw_line.strip()
                if line.startswith("```"):
                    in_fence = not in_fence
                    continue
                if in_fence or not line or line == "---" or line.startswith("name:"):
                    continue
                if any(character.isascii() and character.isalpha() for character in line):
                    assert_chinese(line, "%s:%d" % (path, line_number))


class IsolatedWheelTests(unittest.TestCase):
    def test_build_directories_are_ignored(self) -> None:
        ignored = _ignore_names("unused", ["build", "dist", "src"])
        self.assertEqual({"build", "dist"}, ignored)

    def test_python_cache_files_are_ignored(self) -> None:
        ignored = _ignore_names(
            "unused", ["module.pyc", "module.py", "__pycache__"]
        )
        self.assertEqual({"module.pyc", "__pycache__"}, ignored)

    def test_egg_info_is_ignored(self) -> None:
        ignored = _ignore_names("unused", ["pkg.egg-info", "pyproject.toml"])
        self.assertEqual({"pkg.egg-info"}, ignored)


class PatternTests(unittest.TestCase):
    def test_recursive_glob_matches_direct_file(self) -> None:
        self.assertTrue(testctl._matches("tests/test_api.py", ["tests/**/*.py"]))

    def test_recursive_glob_matches_nested_file(self) -> None:
        self.assertTrue(testctl._matches("tests/device/test_api.py", ["tests/**/*.py"]))

    def test_recursive_glob_rejects_other_root(self) -> None:
        self.assertFalse(testctl._matches("src/test_api.py", ["tests/**/*.py"]))

    def test_specific_wildcard_matches(self) -> None:
        self.assertTrue(testctl._matches("src/test_cli.py", ["src/test_*.py"]))

    def test_multiple_patterns_match_any(self) -> None:
        self.assertTrue(testctl._matches("b/file.txt", ["a/**", "b/**"]))

    def test_dot_directory_pattern_keeps_leading_dot(self) -> None:
        self.assertTrue(
            testctl._matches(
                ".agents/skills/project-test/SKILL.md",
                [".agents/skills/project-test/**"],
            )
        )


class ValidationTests(unittest.TestCase):
    def test_valid_documents_pass(self) -> None:
        plan, catalog = _valid_documents()
        self.assertEqual([], testctl.validate_documents(plan, catalog))

    def test_empty_case_requirements_are_valid(self) -> None:
        plan, catalog = _valid_documents()
        self.assertNotIn(
            "case 'CASE-001' needs requirements",
            testctl.validate_documents(plan, catalog),
        )

    def test_plan_schema_version_is_checked(self) -> None:
        plan, catalog = _valid_documents()
        plan["schema_version"] = 1
        self.assertIn(
            "test plan schema_version must be 2",
            testctl.validate_documents(plan, catalog),
        )

    def test_command_without_evidence_is_rejected(self) -> None:
        plan, catalog = _valid_documents()
        del plan["suites"]["static-leaf"]["commands"][0]["evidence"]
        issues = testctl.validate_documents(plan, catalog)
        self.assertTrue(any("must declare evidence" in issue for issue in issues))

    def test_shell_string_command_is_rejected(self) -> None:
        plan, catalog = _valid_documents()
        plan["suites"]["static-leaf"]["commands"][0]["argv"] = "echo ok"
        issues = testctl.validate_documents(plan, catalog)
        self.assertTrue(any("argv list" in issue for issue in issues))

    def test_composite_cycle_is_rejected(self) -> None:
        plan, catalog = _valid_documents()
        plan["suites"]["static-full"]["includes"] = ["static-full"]
        issues = testctl.validate_documents(plan, catalog)
        self.assertTrue(any("cycle" in issue for issue in issues))

    def test_missing_case_field_is_rejected(self) -> None:
        plan, catalog = _valid_documents()
        del catalog["cases"][0]["cleanup"]
        issues = testctl.validate_documents(plan, catalog)
        self.assertIn("case 'CASE-001' needs cleanup", issues)

    def test_duplicate_case_id_is_rejected(self) -> None:
        plan, catalog = _valid_documents()
        catalog["cases"].append(copy.deepcopy(catalog["cases"][0]))
        issues = testctl.validate_documents(plan, catalog)
        self.assertIn("duplicate case id 'CASE-001'", issues)

    def test_unknown_case_executor_is_rejected(self) -> None:
        plan, catalog = _valid_documents()
        catalog["cases"][0]["executor"] = "missing"
        issues = testctl.validate_documents(plan, catalog)
        self.assertTrue(any("unknown executor" in issue for issue in issues))

    def test_missing_inverse_feature_mapping_is_rejected(self) -> None:
        plan, catalog = _valid_documents()
        catalog["cases"][0]["features"] = []
        issues = testctl.validate_documents(plan, catalog)
        self.assertTrue(any("without inverse mapping" in issue for issue in issues))

    def test_feature_without_required_dynamic_case_is_rejected(self) -> None:
        plan, catalog = _valid_documents()
        plan["features"]["core"]["dynamic_cases"] = []
        issues = testctl.validate_documents(plan, catalog)
        self.assertIn("feature 'core' requires dynamic_cases", issues)

    def test_unknown_requirement_is_rejected(self) -> None:
        plan, catalog = _valid_documents()
        catalog["executors"]["sim"]["requires"] = ["device"]
        issues = testctl.validate_documents(plan, catalog)
        self.assertTrue(any("unknown requirement" in issue for issue in issues))

    def test_bad_inventory_parser_is_rejected(self) -> None:
        plan, catalog = _valid_documents()
        plan["inventory"] = [{"id": "bad", "argv": ["x"], "parser": "magic"}]
        issues = testctl.validate_documents(plan, catalog)
        self.assertIn("inventory 'bad' has unsupported parser", issues)


class GitFixture(unittest.TestCase):
    def git(self, repo: Path, *args: str) -> None:
        subprocess.run(
            ["git", *args], cwd=repo, check=True, capture_output=True, text=True
        )

    def make_repo(self, root: Path) -> Path:
        repo = root / "repo"
        repo.mkdir()
        self.git(repo, "init", "-q")
        self.git(repo, "config", "user.email", "test@example.invalid")
        self.git(repo, "config", "user.name", "project-test")
        (repo / "src").mkdir()
        (repo / "tests").mkdir()
        (repo / "src" / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
        (repo / "tests" / "protected.txt").write_text("before\n", encoding="utf-8")
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-q", "-m", "fixture")
        return repo


class ScopeCoverageTests(GitFixture):
    def test_scope_digest_includes_status(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / "same.txt").write_text("same", encoding="utf-8")
            modified = testctl._scope_digest(repo, [{"status": "M", "path": "same.txt"}])
            added = testctl._scope_digest(repo, [{"status": "A", "path": "same.txt"}])
            self.assertNotEqual(modified, added)

    def test_working_tree_includes_untracked_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self.make_repo(Path(directory))
            (repo / "src" / "new.py").write_text("NEW = 1\n", encoding="utf-8")
            self.assertIn("src/new.py", [item["path"] for item in testctl._changes(repo)])

    def test_mapped_change_selects_feature_case(self) -> None:
        plan, catalog = _valid_documents()
        with tempfile.TemporaryDirectory() as directory:
            repo = self.make_repo(Path(directory))
            (repo / "src" / "core.py").write_text("VALUE = 2\n", encoding="utf-8")
            report = testctl._coverage_data(plan, catalog, repo)
            self.assertEqual("COVERED", report["verdict"])
            self.assertEqual(["CASE-001"], report["selected_dynamic_cases"])

    def test_unmapped_change_is_gap(self) -> None:
        plan, catalog = _valid_documents()
        plan["coverage"]["subject_paths"] = ["src/**", "other/**"]
        with tempfile.TemporaryDirectory() as directory:
            repo = self.make_repo(Path(directory))
            (repo / "other").mkdir()
            (repo / "other" / "new.py").write_text("NEW = 1\n", encoding="utf-8")
            report = testctl._coverage_data(plan, catalog, repo)
            self.assertEqual("GAP", report["verdict"])
            self.assertEqual(["other/new.py"], report["unmapped_files"])

    def test_ignored_change_is_not_a_subject(self) -> None:
        plan, catalog = _valid_documents()
        plan["coverage"]["ignore_paths"] = ["src/generated/**"]
        with tempfile.TemporaryDirectory() as directory:
            repo = self.make_repo(Path(directory))
            (repo / "src" / "generated").mkdir()
            (repo / "src" / "generated" / "x.py").write_text("x\n", encoding="utf-8")
            report = testctl._coverage_data(plan, catalog, repo)
            self.assertEqual([], report["changed_files"])
            self.assertEqual("COVERED", report["verdict"])

    def test_explicit_feature_selects_case_without_diff(self) -> None:
        plan, catalog = _valid_documents()
        with tempfile.TemporaryDirectory() as directory:
            repo = self.make_repo(Path(directory))
            report = testctl._coverage_data(plan, catalog, repo, feature="core")
            self.assertEqual(["core"], report["impacted_features"])
            self.assertEqual(["CASE-001"], report["selected_dynamic_cases"])


class EvidenceTests(unittest.TestCase):
    def verify(self, checks: list[dict], root: Path) -> tuple[bool, list[dict]]:
        log = root / "command.log"
        if not log.exists():
            log.write_text("ok\n", encoding="utf-8")
        return testctl._verify_evidence(
            checks, log, {"artifact_dir": str(root)}, root
        )

    def test_log_contains_passes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            passed, _ = self.verify([{"type": "log", "contains": ["ok"]}], Path(directory))
            self.assertTrue(passed)

    def test_log_regex_failure_is_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            passed, records = self.verify([{"type": "log", "regex": ["missing"]}], Path(directory))
            self.assertFalse(passed)
            self.assertIn("log missing regex", records[0]["failures"][0])

    def test_missing_file_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            passed, records = self.verify(
                [{"type": "file", "path": "missing.txt"}], Path(directory)
            )
            self.assertFalse(passed)
            self.assertIn("missing output", records[0]["failures"][0])

    def test_empty_file_fails_minimum_size(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "empty.txt").write_text("", encoding="utf-8")
            passed, _ = self.verify([{"type": "file", "path": "empty.txt"}], root)
            self.assertFalse(passed)

    def test_glob_minimum_count_is_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "one.csv").write_text("a\n1\n", encoding="utf-8")
            passed, _ = self.verify(
                [{"type": "glob", "pattern": "*.csv", "min_count": 2}], root
            )
            self.assertFalse(passed)

    def test_json_semantic_assertions_pass(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "report.json").write_text(
                json.dumps({"verdict": "PASS", "items": [1, 2]}), encoding="utf-8"
            )
            checks = [{
                "type": "json",
                "path": "report.json",
                "assertions": [
                    {"path": "verdict", "equals": "PASS"},
                    {"path": "items", "min_items": 2},
                ],
            }]
            passed, _ = self.verify(checks, root)
            self.assertTrue(passed)

    def test_json_wrong_value_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "report.json").write_text('{"verdict":"FAIL"}', encoding="utf-8")
            passed, _ = self.verify(
                [
                    {
                        "type": "json",
                        "path": "report.json",
                        "assertions": [{"path": "verdict", "equals": "PASS"}],
                    }
                ],
                root,
            )
            self.assertFalse(passed)

    def test_junit_passes_with_nonzero_tests(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "junit.xml").write_text(
                '<testsuite tests="1" failures="0" errors="0" skipped="0"/>',
                encoding="utf-8",
            )
            passed, _ = self.verify([{"type": "junit", "path": "junit.xml"}], root)
            self.assertTrue(passed)

    def test_junit_failure_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "junit.xml").write_text(
                '<testsuite tests="1" failures="1" errors="0" skipped="0"/>',
                encoding="utf-8",
            )
            passed, _ = self.verify([{"type": "junit", "path": "junit.xml"}], root)
            self.assertFalse(passed)

    def test_junit_skip_fails_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "junit.xml").write_text(
                '<testsuite tests="1" failures="0" errors="0" skipped="1"/>',
                encoding="utf-8",
            )
            passed, _ = self.verify([{"type": "junit", "path": "junit.xml"}], root)
            self.assertFalse(passed)

    def test_artifact_has_size_and_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "value.txt"
            path.write_text("evidence\n", encoding="utf-8")
            artifact = testctl._artifact(path)
            self.assertEqual(9, artifact["size"])
            self.assertEqual(64, len(artifact["sha256"]))


class TargetAndInventoryTests(unittest.TestCase):
    def test_path_variables_are_normalized_to_repository(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            target = repo / "app.apk"
            target.write_bytes(b"apk")
            variables = {"apk": "app.apk"}
            definitions = {"apk": {"kind": "path_variable", "name": "apk"}}
            testctl._normalize_path_variables(definitions, variables, repo)
            self.assertEqual(str(target.resolve()), variables["apk"])

    def test_static_target_has_no_dynamic_cases(self) -> None:
        plan, catalog = _valid_documents()
        suites, cases, coverage = testctl._target_selection(
            plan, catalog, Path("."), "static-full", None, False
        )
        self.assertEqual(["static-leaf"], suites)
        self.assertEqual([], cases)
        self.assertIsNone(coverage)

    def test_case_target_includes_mandatory_static(self) -> None:
        plan, catalog = _valid_documents()
        suites, cases, _ = testctl._target_selection(
            plan, catalog, Path("."), "case:CASE-001", None, False
        )
        self.assertEqual(["static-leaf"], suites)
        self.assertEqual(["CASE-001"], cases)

    def test_feature_target_includes_mandatory_static(self) -> None:
        plan, catalog = _valid_documents()
        suites, cases, _ = testctl._target_selection(
            plan, catalog, Path("."), "feature:core", None, False
        )
        self.assertEqual(["static-leaf"], suites)
        self.assertEqual(["CASE-001"], cases)

    def test_dynamic_all_selects_every_case(self) -> None:
        plan, catalog = _valid_documents()
        _, cases, _ = testctl._target_selection(
            plan, catalog, Path("."), "dynamic-all", None, False
        )
        self.assertEqual(["CASE-001"], cases)

    def test_unknown_case_target_errors(self) -> None:
        plan, catalog = _valid_documents()
        with self.assertRaises(testctl.TestCtlError):
            testctl._target_selection(
                plan, catalog, Path("."), "case:MISSING", None, False
            )

    def test_pytest_inventory_parses_nodeids(self) -> None:
        output = "tests/test_x.py::test_a\ntests/test_x.py::test_b\n\n2 tests collected\n"
        count, nodeids = testctl._parse_inventory("pytest_collect", output)
        self.assertEqual(2, count)
        self.assertEqual(2, len(nodeids))

    def test_nonempty_inventory_ignores_blank_lines(self) -> None:
        count, lines = testctl._parse_inventory("nonempty_lines", "a\n\n b \n")
        self.assertEqual(2, count)
        self.assertEqual(["a", "b"], lines)


class DemoWorkflowTests(GitFixture):
    def write_documents(self, repo: Path, plan: dict, catalog: dict) -> tuple[Path, Path]:
        plan_path = repo / "test-plan.json"
        catalog_path = repo / "cases.json"
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
        return plan_path, catalog_path

    def test_zero_exit_without_required_output_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = self.make_repo(root)
            artifact_dir = root / "artifacts"
            artifact_dir.mkdir()
            command = {
                "argv": [sys.executable, "-c", "pass"],
                "evidence": [{"type": "json", "path": "{artifact_dir}/missing.json"}],
            }
            record = testctl._execute_one(
                "zero-output",
                "dynamic",
                command,
                [],
                {},
                {"artifact_dir": str(artifact_dir)},
                repo,
                artifact_dir,
                1,
                False,
            )
            self.assertEqual("FAIL", record["status"])
            failures = record["commands"][0]["evidence"][0]["failures"]
            self.assertTrue(any("missing output" in item for item in failures))

    def test_gap_becomes_covered_after_case_is_added(self) -> None:
        plan, catalog = _valid_documents()
        with tempfile.TemporaryDirectory() as directory:
            repo = self.make_repo(Path(directory))
            (repo / "src" / "core.py").write_text("VALUE = 2\n", encoding="utf-8")
            plan["features"]["core"]["dynamic_cases"] = []
            catalog["cases"] = []
            before = testctl._coverage_data(plan, catalog, repo)
            self.assertEqual("GAP", before["verdict"])
            _, maintained_catalog = _valid_documents()
            plan["features"]["core"]["dynamic_cases"] = ["CASE-001"]
            after = testctl._coverage_data(plan, maintained_catalog, repo)
            self.assertEqual("COVERED", after["verdict"])
            self.assertEqual(["CASE-001"], after["selected_dynamic_cases"])

    def test_feature_run_orders_static_before_dynamic_and_passes(self) -> None:
        plan, catalog = _valid_documents()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = self.make_repo(root)
            artifact_dir = root / "artifacts"
            writer = (
                "import json,sys; "
                "open(sys.argv[1],'w',encoding='utf-8').write(json.dumps({'verdict':'PASS'})); "
                "print('ok')"
            )
            static_command = {
                "argv": [sys.executable, "-c", writer, "{artifact_dir}/static.json"],
                "evidence": [
                    {
                        "type": "json",
                        "path": "{artifact_dir}/static.json",
                        "assertions": [{"path": "verdict", "equals": "PASS"}],
                    }
                ],
            }
            dynamic_command = {
                "argv": [sys.executable, "-c", writer, "{artifact_dir}/dynamic.json"],
                "evidence": [
                    {
                        "type": "json",
                        "path": "{artifact_dir}/dynamic.json",
                        "assertions": [{"path": "verdict", "equals": "PASS"}],
                    }
                ],
            }
            plan["suites"]["static-leaf"]["commands"] = [static_command]
            catalog["executors"]["sim"]["command"] = dynamic_command
            plan_path, catalog_path = self.write_documents(repo, plan, catalog)
            with contextlib.redirect_stdout(io.StringIO()):
                code = testctl.command_run(
                    plan,
                    catalog,
                    plan_path,
                    catalog_path,
                    repo,
                    "feature:core",
                    [],
                    False,
                    str(artifact_dir),
                    None,
                    False,
                )
            self.assertEqual(0, code)
            result = json.loads((artifact_dir / "result.json").read_text(encoding="utf-8"))
            self.assertEqual("PASS", result["verdict"])
            self.assertEqual("static-leaf-1", result["results"][0]["id"])
            self.assertEqual("CASE-001", result["results"][1]["id"])
            self.assertEqual("static", result["results"][0]["kind"])
            self.assertEqual("dynamic", result["results"][1]["kind"])

    def test_missing_requirement_prevents_command_execution(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = self.make_repo(root)
            artifact_dir = root / "artifacts"
            artifact_dir.mkdir()
            marker = root / "ran.txt"
            command = {
                "argv": [sys.executable, "-c", "open(r'%s','w').write('ran')" % marker],
                "evidence": [{"type": "log"}],
            }
            record = testctl._execute_one(
                "needs-device",
                "dynamic",
                command,
                ["device"],
                {"device": {"kind": "variable", "name": "device"}},
                {},
                repo,
                artifact_dir,
                1,
                False,
            )
            self.assertEqual("FAIL", record["status"])
            self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
