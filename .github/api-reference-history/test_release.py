#!/usr/bin/env python3
"""End-to-end rehearsal tests for the API-reference release tool."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True

from release_navigation import snapshot_api_tab


NEW_VERSION = "v01.40.05"
SECOND_NEW_VERSION = "v01.40.06"
RETIRED_VERSION = "v01.39.00"
LANGUAGES = ("en", "es", "fr")


def command(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=cwd, text=True, capture_output=True)


class ReleaseRehearsalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.source = Path(__file__).resolve().parents[2]
        cls.temporary = tempfile.TemporaryDirectory()
        cls.suite_root = Path(cls.temporary.name)
        cls.baseline = cls.suite_root / "baseline"
        shutil.copytree(
            cls.source,
            cls.baseline,
            ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"),
        )
        cls.git(cls.baseline, "init", "-q")
        cls.git(cls.baseline, "config", "user.name", "Release Test")
        cls.git(cls.baseline, "config", "user.email", "release-test@example.invalid")
        cls.git(cls.baseline, "add", ".")
        cls.git(cls.baseline, "commit", "-qm", "baseline")
        inventory = json.loads(
            (cls.baseline / ".github/api-reference-history/urls.json").read_text()
        )
        for index, sha in enumerate(inventory["generated_from"]):
            cls.git(
                cls.baseline,
                "fetch",
                "-q",
                str(cls.source),
                f"{sha}:refs/tags/history-origin-{index}",
            )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.temporary.cleanup()

    @classmethod
    def git(cls, cwd: Path, *args: str) -> str:
        result = command(["git", *args], cwd)
        if result.returncode != 0:
            raise AssertionError(result.stderr or result.stdout)
        return result.stdout.strip()

    def clone_case(self, name: str) -> Path:
        target = self.suite_root / name
        result = command(
            ["git", "clone", "-q", "--no-local", str(self.baseline), str(target)],
            self.suite_root,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.git(target, "config", "user.name", "Release Test")
        self.git(target, "config", "user.email", "release-test@example.invalid")
        return target

    def make_specs(
        self,
        case: Path,
        name: str,
        version: str = NEW_VERSION,
    ) -> dict[str, Path]:
        destination = self.suite_root / f"{name}-specs"
        destination.mkdir()
        result: dict[str, Path] = {}
        names = {"en": "openapi.json", "es": "openapi.es.json", "fr": "openapi.fr.json"}
        for language in LANGUAGES:
            data = json.loads((case / "api-reference" / names[language]).read_text())
            data["info"]["version"] = version[1:]
            path = destination / f"{language}.json"
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            result[language] = path
        return result

    def run_release(
        self,
        case: Path,
        specs: dict[str, Path],
        *extra: str,
        version: str = NEW_VERSION,
    ) -> subprocess.CompletedProcess[str]:
        script = case / ".github/api-reference-history/release.py"
        args = [
            "python3",
            str(script),
            "--version",
            version,
        ]
        for language in LANGUAGES:
            args.extend(["--spec", f"{language}={specs[language]}"])
        args.extend(extra)
        return command(args, case)

    def tree_fingerprint(self, case: Path) -> str:
        digest = hashlib.sha256()
        for path in sorted(case.rglob("*")):
            if not path.is_file() or ".git" in path.parts:
                continue
            digest.update(path.relative_to(case).as_posix().encode())
            digest.update(path.read_bytes())
        return digest.hexdigest()

    def tracked_tree_fingerprint(self, case: Path) -> str:
        digest = hashlib.sha256()
        tracked = self.git(case, "ls-files", "-z").split("\0")
        for relative in sorted(path for path in tracked if path):
            digest.update(relative.encode())
            digest.update((case / relative).read_bytes())
        return digest.hexdigest()

    def page_values(self, value):
        if isinstance(value, str):
            yield value
        elif isinstance(value, list):
            for item in value:
                yield from self.page_values(item)
        elif isinstance(value, dict) and "pages" in value:
            yield from self.page_values(value["pages"])

    def navigation_api_pages(self, case: Path, language: str, index: int) -> list[str]:
        docs = json.loads((case / "docs.json").read_text())
        block = next(
            item for item in docs["navigation"]["languages"]
            if item["language"] == language
        )
        prefix = f"{'' if language == 'en' else language + '/'}api-reference/"
        candidates = []
        for tab in block["versions"][index]["tabs"]:
            pages = [
                page for page in self.page_values(tab.get("groups", []))
                if page.startswith(prefix)
            ]
            if pages:
                candidates.append(pages)
        self.assertEqual(len(candidates), 1)
        return candidates[0]

    def snapshot_navigation_pages(
        self, case: Path, language: str, version: str
    ) -> list[str]:
        locale = Path() if language == "en" else Path(language)
        base = case / locale / "api-reference" / version
        prefix = f"{'' if language == 'en' else language + '/'}api-reference/{version}/"
        return sorted(
            prefix + path.relative_to(base).with_suffix("").as_posix()
            for path in base.rglob("*.mdx")
        )

    def update_first_navigation(
        self,
        case: Path,
        old_suffix: str,
        new_page: str | None,
    ) -> None:
        docs_path = case / "docs.json"
        docs = json.loads(docs_path.read_text())
        for block in docs["navigation"]["languages"]:
            language = block["language"]
            prefix = f"{'' if language == 'en' else language + '/'}api-reference/"
            replaced = False

            def visit(value) -> None:
                nonlocal replaced
                if not isinstance(value, list):
                    return
                for index, item in enumerate(list(value)):
                    if isinstance(item, str) and item.endswith(old_suffix):
                        replaced = True
                        if new_page is None:
                            value.pop(index)
                        else:
                            value.insert(index + 1, prefix + new_page)
                        return
                    if isinstance(item, dict):
                        visit(item.get("pages", []))
                        if replaced:
                            return

            for tab in block["versions"][0]["tabs"]:
                visit(tab.get("groups", []))
                if replaced:
                    break
            self.assertTrue(replaced, f"navigation page not found for {language}: {old_suffix}")
        docs_path.write_text(json.dumps(docs, ensure_ascii=False, indent=2) + "\n")

    def assert_fail_closed(
        self,
        case: Path,
        specs: dict[str, Path],
        expected_message: str,
    ) -> None:
        before = self.tree_fingerprint(case)
        result = self.run_release(case, specs)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(expected_message, result.stderr)
        self.assertEqual(self.tree_fingerprint(case), before)

    def test_end_to_end_release(self) -> None:
        case = self.clone_case("success")
        specs = self.make_specs(case, "success")
        head_sha = self.git(case, "rev-parse", "HEAD")

        result = self.run_release(case, specs)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        docs = json.loads((case / "docs.json").read_text())
        labels = [
            "v1.40.5 (latest)",
            "v1.40.4",
            "v1.40.2",
            "v1.40.1",
            "v1.40.0",
            "v1.39.1",
        ]
        for language in docs["navigation"]["languages"]:
            self.assertEqual([item["version"] for item in language["versions"]], labels)

        for language in LANGUAGES:
            locale = Path() if language == "en" else Path(language)
            folder = case / locale / "api-reference" / NEW_VERSION
            stubs = sorted(folder.rglob("*.mdx"))
            self.assertEqual(len(stubs), 124)
            for stub in stubs:
                text = stub.read_text()
                self.assertEqual(text.count("noindex: true"), 1)
                self.assertTrue(text.endswith("---"))
                self.assertFalse(text.endswith("---\n"))
                suffix = "" if language == "en" else f".{language}"
                self.assertIn(
                    f"/api-reference/{NEW_VERSION}/openapi-{NEW_VERSION}{suffix}.json",
                    text,
                )
            self.assertFalse((case / locale / "api-reference" / RETIRED_VERSION).exists())

        stable_names = {"en": "openapi.json", "es": "openapi.es.json", "fr": "openapi.fr.json"}
        for language in LANGUAGES:
            expected_spec = json.loads(specs[language].read_text())
            suffix = "" if language == "en" else f".{language}"
            stable_spec = json.loads(
                (case / "api-reference" / stable_names[language]).read_text()
            )
            snapshot_spec = json.loads(
                (
                    case
                    / "api-reference"
                    / NEW_VERSION
                    / f"openapi-{NEW_VERSION}{suffix}.json"
                ).read_text()
            )
            self.assertEqual(stable_spec, expected_spec)
            self.assertEqual(snapshot_spec, expected_spec)
            self.assertEqual(stable_spec["info"]["version"], NEW_VERSION[1:])
            self.assertEqual(snapshot_spec["info"]["version"], NEW_VERSION[1:])

        specs_on_disk = [
            path for path in case.rglob("openapi*.json")
            if ".git" not in path.parts
        ]
        self.assertEqual(len(specs_on_disk), 21)

        rules = {rule["source"]: rule for rule in docs["redirects"]}
        inventory = json.loads(
            (case / ".github/api-reference-history/urls.json").read_text()
        )
        retired_entries = [
            entry for entry in inventory["entries"]
            if f"/{RETIRED_VERSION}/" in f"/{entry['path']}"
        ]
        self.assertEqual(len(retired_entries), 375)
        self.assertTrue(all(entry["origin_sha"] == head_sha for entry in retired_entries))
        for language in LANGUAGES:
            prefix = "" if language == "en" else f"{language}/"
            page_prefix = f"{prefix}api-reference/{RETIRED_VERSION}/"
            groups = {
                entry["path"].removeprefix(page_prefix).split("/", 1)[0]
                for entry in retired_entries
                if entry["kind"] == "page" and entry["path"].startswith(page_prefix)
            }
            self.assertTrue(groups)
            for group in groups:
                source = f"/{prefix}api-reference/{RETIRED_VERSION}/{group}/:slug*"
                destination = f"/{prefix}api-reference/{group}/:slug*"
                self.assertEqual(rules[source]["destination"], destination)

        suffixes = {"en": "", "es": ".es", "fr": ".fr"}
        for language in LANGUAGES:
            locale = Path() if language == "en" else Path(language)
            changelog = (case / locale / "guides/api-changelog.mdx").read_text()
            expected = (
                "https://raw.githubusercontent.com/Firma-esign/firma-docs/"
                f"{head_sha}/api-reference/{RETIRED_VERSION}/"
                f"openapi-{RETIRED_VERSION}{suffixes[language]}.json"
            )
            self.assertIn(expected, changelog)

        checker = command(
            ["python3", ".github/api-reference-history/check_redirects.py"], case
        )
        self.assertEqual(checker.returncode, 0, checker.stdout + checker.stderr)
        self.assertIn("PASS:", checker.stdout)

    def test_dry_run_changes_nothing(self) -> None:
        case = self.clone_case("dry-run")
        specs = self.make_specs(case, "dry-run")
        before = self.tree_fingerprint(case)
        result = self.run_release(case, specs, "--dry-run")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("DRY RUN: no files changed", result.stdout)
        self.assertEqual(self.tree_fingerprint(case), before)

    def test_new_operation_without_stub_is_fail_closed(self) -> None:
        case = self.clone_case("missing-stub")
        specs = self.make_specs(case, "missing-stub")
        data = json.loads(specs["en"].read_text())
        data["paths"]["/__release-test-missing"] = {
            "get": {"responses": {"200": {"description": "ok"}}}
        }
        specs["en"].write_text(json.dumps(data, indent=2) + "\n")
        self.assert_fail_closed(case, specs, "new English operation has no stable stub")

    def test_stub_whose_operation_is_gone_is_fail_closed(self) -> None:
        case = self.clone_case("missing-operation")
        specs = self.make_specs(case, "missing-operation")
        data = json.loads(specs["en"].read_text())
        del data["paths"]["/templates"]["get"]
        specs["en"].write_text(json.dumps(data, indent=2) + "\n")
        self.assert_fail_closed(
            case,
            specs,
            "stable English stub points at an operation absent from the new spec",
        )

    def test_wrong_info_version_is_fail_closed(self) -> None:
        case = self.clone_case("wrong-version")
        specs = self.make_specs(case, "wrong-version")
        data = json.loads(specs["fr"].read_text())
        data["info"]["version"] = "01.40.04"
        specs["fr"].write_text(json.dumps(data, indent=2) + "\n")
        self.assert_fail_closed(case, specs, "fr spec info.version")

    def test_dirty_worktree_is_fail_closed(self) -> None:
        case = self.clone_case("dirty")
        specs = self.make_specs(case, "dirty")
        (case / "dirty-marker.txt").write_text("dirty\n")
        self.assert_fail_closed(case, specs, "worktree is not clean")

    def test_missing_old_only_mapping_is_fail_closed(self) -> None:
        case = self.clone_case("missing-old-only")
        specs = self.make_specs(case, "missing-old-only")
        stub = case / "api-reference" / RETIRED_VERSION / "retired-only/missing-map.mdx"
        stub.parent.mkdir(parents=True)
        stub.write_text(
            "---\n"
            "noindex: true\n"
            f"openapi: /api-reference/{RETIRED_VERSION}/openapi-{RETIRED_VERSION}.json get /templates\n"
            "---"
        )
        self.git(case, "add", str(stub.relative_to(case)))
        self.git(case, "commit", "-qm", "add retired-only rehearsal stub")
        self.assert_fail_closed(
            case,
            specs,
            "retired en slug is missing from state old_only_slugs: retired-only/missing-map",
        )

    def test_stable_stub_body_is_fail_closed_and_tree_unchanged(self) -> None:
        case = self.clone_case("stub-body")
        stub = case / "api-reference/templates/list-templates.mdx"
        stub.write_text(stub.read_text() + "\nbody content after frontmatter\n")
        self.git(case, "add", str(stub.relative_to(case)))
        self.git(case, "commit", "-qm", "prepare malformed stable stub")
        specs = self.make_specs(case, "stub-body")
        self.assert_fail_closed(case, specs, "stub must contain one openapi line and end with ---")
        self.assertEqual(self.git(case, "status", "--porcelain"), "")

    def test_post_write_checker_failure_restores_exact_tree(self) -> None:
        case = self.clone_case("post-checker-rollback")
        checker = case / ".github/api-reference-history/check_redirects.py"
        text = checker.read_text()
        needle = "def main() -> int:\n"
        injected = (
            needle
            + "    release_root = Path(__file__).resolve().parents[2]\n"
            + f"    if (release_root / 'api-reference' / '{NEW_VERSION}').exists():\n"
            + "        print('FAIL (injected post-write checker failure)')\n"
            + "        return 1\n"
        )
        self.assertIn(needle, text)
        checker.write_text(text.replace(needle, injected, 1))
        self.git(case, "add", str(checker.relative_to(case)))
        self.git(case, "commit", "-qm", "inject post-write checker failure")
        specs = self.make_specs(case, "post-checker-rollback")
        before = self.tree_fingerprint(case)

        result = self.run_release(case, specs)

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("restored the tree", result.stderr)
        self.assertEqual(self.git(case, "status", "--porcelain"), "")
        self.assertEqual(self.tree_fingerprint(case), before)

    def test_mid_apply_failure_restores_touched_paths_and_preserves_raced_file(self) -> None:
        case = self.clone_case("mid-apply-rollback")
        release = case / ".github/api-reference-history/release.py"
        text = release.read_text()
        needle = "        for path, content in planned_writes.items():\n"
        injected = (
            needle
            + "            injected = root / 'api-reference' / "
            + f"'{NEW_VERSION}' / 'openapi-{NEW_VERSION}.json'\n"
            + "            if path == injected:\n"
            + "                path.parent.mkdir(parents=True, exist_ok=True)\n"
            + "                path.write_bytes(b'unrelated raced file\\n')\n"
        )
        self.assertIn(needle, text)
        release.write_text(text.replace(needle, injected, 1))
        self.git(case, "add", str(release.relative_to(case)))
        self.git(case, "commit", "-qm", "inject mid-apply raced-file failure")

        raced_relative = f"api-reference/{NEW_VERSION}/openapi-{NEW_VERSION}.json"
        exclude = case / ".git/info/exclude"
        exclude.write_text(exclude.read_text() + f"\n/{raced_relative}\n")
        specs = self.make_specs(case, "mid-apply-rollback")
        before = self.tracked_tree_fingerprint(case)

        result = self.run_release(case, specs)

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("planned created path appeared during apply", result.stderr)
        self.assertIn("restored the tree", result.stderr)
        self.assertEqual((case / raced_relative).read_bytes(), b"unrelated raced file\n")
        self.assertEqual(self.git(case, "status", "--porcelain"), "")
        self.assertEqual(self.tracked_tree_fingerprint(case), before)

    def test_endpoint_addition_keeps_previous_snapshot_navigation(self) -> None:
        case = self.clone_case("endpoint-addition")
        specs = self.make_specs(case, "endpoint-addition")
        for language in LANGUAGES:
            data = json.loads(specs[language].read_text())
            data["paths"]["/__release-test-added"] = {
                "get": {"responses": {"200": {"description": "ok"}}}
            }
            specs[language].write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            locale = Path() if language == "en" else Path(language)
            suffix = "" if language == "en" else f".{language}"
            stub = case / locale / "api-reference/workspaces/release-test-added.mdx"
            stub.write_text(
                "---\n"
                "title: Release test added endpoint\n"
                f"openapi: /api-reference/openapi{suffix}.json get /__release-test-added\n"
                "---"
            )
        self.update_first_navigation(
            case,
            "workspaces/list-workspaces",
            "workspaces/release-test-added",
        )
        self.git(case, "add", "docs.json", "api-reference", "es/api-reference", "fr/api-reference")
        self.git(case, "commit", "-qm", "prepare endpoint addition")
        expected_previous = {
            language: self.snapshot_navigation_pages(case, language, "v01.40.04")
            for language in LANGUAGES
        }

        result = self.run_release(case, specs)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for language in LANGUAGES:
            self.assertEqual(
                sorted(self.navigation_api_pages(case, language, 1)),
                expected_previous[language],
            )

    def test_endpoint_removal_keeps_previous_snapshot_navigation(self) -> None:
        case = self.clone_case("endpoint-removal")
        specs = self.make_specs(case, "endpoint-removal")
        for language in LANGUAGES:
            data = json.loads(specs[language].read_text())
            del data["paths"]["/templates"]["get"]
            specs[language].write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            locale = Path() if language == "en" else Path(language)
            (case / locale / "api-reference/templates/list-templates.mdx").unlink()
        self.update_first_navigation(case, "templates/list-templates", None)
        state_path = case / ".github/api-reference-history/state.json"
        state = json.loads(state_path.read_text())
        state["old_only_slugs"]["templates/list-templates"] = {
            "en": "/api-reference/templates/create-template",
            "es": "/es/api-reference/templates/create-template",
            "fr": "/fr/api-reference/templates/create-template",
        }
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
        self.git(case, "add", "-A")
        self.git(case, "commit", "-qm", "prepare endpoint removal")
        expected_previous = {
            language: self.snapshot_navigation_pages(case, language, "v01.40.04")
            for language in LANGUAGES
        }

        result = self.run_release(case, specs)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for language in LANGUAGES:
            previous_pages = sorted(self.navigation_api_pages(case, language, 1))
            self.assertEqual(previous_pages, expected_previous[language])
            self.assertTrue(
                any(page.endswith("templates/list-templates") for page in previous_pages)
            )

    def test_added_then_removed_endpoint_survives_second_release_navigation(self) -> None:
        case = self.clone_case("two-release-endpoint-removal")
        slug = "workspaces/release-test-transient"
        operation = "/__release-test-transient"

        first_specs = self.make_specs(case, "two-release-first")
        for language in LANGUAGES:
            data = json.loads(first_specs[language].read_text())
            data["paths"][operation] = {
                "get": {"responses": {"200": {"description": "ok"}}}
            }
            first_specs[language].write_text(
                json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            )
            locale = Path() if language == "en" else Path(language)
            suffix = "" if language == "en" else f".{language}"
            stub = case / locale / f"api-reference/{slug}.mdx"
            stub.write_text(
                "---\n"
                "title: Transient release test endpoint\n"
                f"openapi: /api-reference/openapi{suffix}.json get {operation}\n"
                "---"
            )
        self.update_first_navigation(
            case,
            "workspaces/list-workspaces",
            slug,
        )
        self.git(case, "add", "docs.json", "api-reference", "es/api-reference", "fr/api-reference")
        self.git(case, "commit", "-qm", "prepare transient endpoint addition")

        first_result = self.run_release(case, first_specs)
        self.assertEqual(first_result.returncode, 0, first_result.stdout + first_result.stderr)
        expected_order: dict[str, list[str]] = {}
        for language in LANGUAGES:
            locale_prefix = "" if language == "en" else f"{language}/"
            stable_prefix = f"{locale_prefix}api-reference/"
            versioned_prefix = f"{stable_prefix}{NEW_VERSION}/"
            expected_order[language] = [
                versioned_prefix + page.removeprefix(stable_prefix)
                for page in self.navigation_api_pages(case, language, 0)
            ]
        self.git(case, "add", "-A")
        self.git(case, "commit", "-qm", "generate first transient endpoint release")

        second_specs = self.make_specs(
            case,
            "two-release-second",
            SECOND_NEW_VERSION,
        )
        for language in LANGUAGES:
            data = json.loads(second_specs[language].read_text())
            del data["paths"][operation]
            second_specs[language].write_text(
                json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            )
            locale = Path() if language == "en" else Path(language)
            (case / locale / f"api-reference/{slug}.mdx").unlink()
        self.update_first_navigation(case, slug, None)
        self.git(case, "add", "-A")
        self.git(case, "commit", "-qm", "prepare transient endpoint removal")

        expected_snapshot = {
            language: self.snapshot_navigation_pages(case, language, NEW_VERSION)
            for language in LANGUAGES
        }
        second_result = self.run_release(
            case,
            second_specs,
            version=SECOND_NEW_VERSION,
        )

        self.assertEqual(
            second_result.returncode,
            0,
            second_result.stdout + second_result.stderr,
        )
        for language in LANGUAGES:
            previous_pages = self.navigation_api_pages(case, language, 1)
            self.assertEqual(previous_pages, expected_order[language])
            self.assertEqual(sorted(previous_pages), expected_snapshot[language])
            self.assertTrue(any(page.endswith(slug) for page in previous_pages))

        checker = command(
            ["python3", ".github/api-reference-history/check_redirects.py"], case
        )
        self.assertEqual(checker.returncode, 0, checker.stdout + checker.stderr)
        self.assertIn("PASS:", checker.stdout)


class SweepUrlComparisonTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        path = Path(__file__).resolve().parent / "sweep.py"
        spec = importlib.util.spec_from_file_location("api_reference_history_sweep", path)
        if spec is None or spec.loader is None:
            raise AssertionError("cannot load sweep.py")
        cls.sweep = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.sweep)

    def test_redirect_to_another_host_fails_absolute_url_comparison(self) -> None:
        responses = [
            (302, "https://wrong.example/api-reference/templates/list-templates"),
            (200, None),
        ]
        with mock.patch.object(self.sweep, "request_status", side_effect=responses):
            _, error = self.sweep.sweep_one(
                "https://preview.example:443",
                "/api-reference/v01.38.00/templates/list-templates",
                "/api-reference/templates/list-templates",
                False,
            )
        self.assertIsNotNone(error)
        self.assertIn("wrong final page", error)
        self.assertIn("wrong.example", error)
        self.assertIn("preview.example", error)


class SnapshotNavigationTest(unittest.TestCase):
    def test_snapshot_only_groups_and_pages_append_alphabetically(self) -> None:
        versions = [
            {
                "tabs": [
                    {
                        "tab": "API reference",
                        "groups": [
                            {
                                "group": "Endpoints",
                                "pages": [
                                    {
                                        "group": "Known",
                                        "pages": [
                                            "api-reference/known/second",
                                            "api-reference/known/first",
                                        ],
                                    }
                                ],
                            }
                        ],
                    }
                ]
            }
        ]
        desired = {
            "known/second",
            "known/first",
            "known/snapshot-only-z",
            "known/snapshot-only-a",
            "unseen-z/page-z",
            "unseen-a/page-z",
            "unseen-a/page-a",
        }

        tab = snapshot_api_tab(versions, "en", NEW_VERSION, desired)

        folders = tab["groups"][0]["pages"]
        self.assertEqual(
            [folder["group"] for folder in folders],
            ["Known", "Unseen A", "Unseen Z"],
        )
        self.assertEqual(
            folders[0]["pages"],
            [
                f"api-reference/{NEW_VERSION}/known/second",
                f"api-reference/{NEW_VERSION}/known/first",
                f"api-reference/{NEW_VERSION}/known/snapshot-only-a",
                f"api-reference/{NEW_VERSION}/known/snapshot-only-z",
            ],
        )
        self.assertEqual(
            folders[1]["pages"],
            [
                f"api-reference/{NEW_VERSION}/unseen-a/page-a",
                f"api-reference/{NEW_VERSION}/unseen-a/page-z",
            ],
        )


# ---------------------------------------------------------------------------------------------
# Notary signing release gate (main repository plan Phase 111: api-33-compat-release, api-34-release-failclosed).
# The pins below are the owner-approved v1.46.0 changelog and webhook text, hardcoded on purpose: a page that loses
# a claim, copies English into a translation, links a versioned or bare path, or mis-scopes a notary webhook fails,
# and so does a main-repository OpenAPI document that loses the notary contract. The main repository's
# `public/openapi.json` is read from FIRMA_MAIN_REPO; an unset variable or a missing file is a failure, never a skip.
# ---------------------------------------------------------------------------------------------

NOTARY_RELEASE_HEADING = "## v1.46.0"
NOTARY_PREVIOUS_HEADING = "## v1.45.0"
NOTARY_MIGRATION_HEADINGS = {
    "en": "### Migrating from v1.45.0 to v1.46.0",
    "es": "### Migración de v1.45.0 a v1.46.0",
    "fr": "### Migration de v1.45.0 vers v1.46.0",
}
NOTARY_RELEASE_VERSION = "01.46.00"
NOTARY_ENTRY_MIN_CHARS = 2500
NOTARY_EVENTS_HEADINGS = {
    "en": "### Notary Events",
    "es": "### Eventos de notaría",
    "fr": "### Événements notariaux",
}
NOTARY_WEBHOOK_EVENTS = (
    "notary.activated",
    "notary.certificate.expiring",
    "notary.certificate.expired",
    "signing_request.notary.signed",
    "signing_request.notary.failed",
    "signing_request.notary.paused",
)
NOTARY_COMPANY_ONLY_EVENTS = NOTARY_WEBHOOK_EVENTS[:3]
NOTARY_REQUEST_SCOPED_EVENTS = NOTARY_WEBHOOK_EVENTS[3:]
NOTARY_WEBHOOK_ROW_KEYS = {
    "notary.activated": "`company_id`, `roster_id`, `status`, `fee_status`, `expires_on`",
    "notary.certificate.expiring": "`company_id`, `roster_id`, `days_remaining`",
    "notary.certificate.expired": "`company_id`, `roster_id`",
    "signing_request.notary.signed": (
        "`request_id`, `workspace_id`, `recipient_id`, `safe_fingerprint`, `final_sealed_sha256`"
    ),
    "signing_request.notary.failed": "`request_id`, `workspace_id`, `recipient_id`, `failed_at`",
    "signing_request.notary.paused": "`request_id`, `workspace_id`, `recipient_id`, `paused_at`, `reason`",
}
NOTARY_WEBHOOK_PAYLOAD_KEYS = {
    "NotaryActivatedWebhookData": [
        "company_id",
        "expires_on",
        "fee_status",
        "roster_id",
        "status",
    ],
    "NotaryCertificateExpiredWebhookData": [
        "company_id",
        "roster_id",
    ],
    "NotaryCertificateExpiringWebhookData": [
        "company_id",
        "days_remaining",
        "roster_id",
    ],
    "SigningRequestNotaryFailedWebhookData": [
        "failed_at",
        "recipient_id",
        "request_id",
        "workspace_id",
    ],
    "SigningRequestNotaryPausedWebhookData": [
        "paused_at",
        "reason",
        "recipient_id",
        "request_id",
        "workspace_id",
    ],
    "SigningRequestNotarySignedWebhookData": [
        "final_sealed_sha256",
        "recipient_id",
        "request_id",
        "safe_fingerprint",
        "workspace_id",
    ],
}
NOTARY_SCOPE_PHRASES = {
    "en": {
        "company_only": "Company-wide webhooks only, never a workspace webhook",
        "request": "Company-wide webhooks and the request's workspace webhooks, never another workspace",
    },
    "es": {
        "company_only": "Solo webhooks de toda la empresa, nunca un webhook de espacio de trabajo",
        "request": (
            "Webhooks de toda la empresa y del espacio de trabajo de la solicitud, nunca de otro espacio de trabajo"
        ),
    },
    "fr": {
        "company_only": "Webhooks à l'échelle de l'entreprise uniquement, jamais un webhook d'espace de travail",
        "request": (
            "Webhooks à l'échelle de l'entreprise et webhooks de l'espace de travail de la demande, "
            "jamais ceux d'un autre espace de travail"
        ),
    },
}
NOTARY_DOC_PINS = {
 "en": {
  "changelog": [
   "This release is additive within current API version 1. Use the lowercase designation `notary` with `notary_id`; a case variant returns `400`. Ordinary recipient shapes remain unchanged.",
   "Only a notary row carries `signing_url`, and that URL always uses the dedicated origin `https://notary.firma.dev/notary/sign/...`.",
   "Use `notary_status` as the authoritative notarization status. The signing request's `status` remains independently derived as before.",
   "Call `POST /signing-requests/{id}/replace-notary` only after the request is sent. Send the exact body `{notary_id, idempotency_key}`; the idempotency key is the `idempotency_key` body field.",
   "Replacement returns `409 NOTARY_AUTHORIZATION_EXISTS` after the notary attempt is authorized, after signing starts, after it is signed, or after it fails.",
   "The merged package is the complete signed package with its completion certificate. The notarized instrument is the notarized document alone. For a request with more than one document, also send `document_id`, one of the `documents[].document_id` values of `GET /signing-requests/{id}`; without it the answer is `400 VALIDATION_ERROR`.",
   "Select a notary download with `artifact`, handle `409 NOTARIZATION_PENDING`, and send `document_id` with `notarized_instrument` for a request with more than one document.",
   "A selected artifact that is not yet bound returns `409 NOTARIZATION_PENDING`.",
   "When company notary signing is off, Firma.dev refuses create, resend, assign, and reactivate operations, as well as adding a notary to or sending a signing request. Unassigning a notary and reducing access continue, as do reads, settings, suspension, removal, cancellation, decline, replacement, and completion of already sent work.",
   "When the platform switch `notary_signing_enabled` is off, enabling, preparing, authorizing, and starting a new notarization attempt are refused. An attempt that has not started signing is voided, while an attempt that has started signing finishes normally. Status, cancellation, decline, downloads, and replacement remain available, and this switch does not refuse sending a notary request.",
   "`signing_request.notary.failed`, and `signing_request.notary.paused`",
   "`notary_status_reason` is `null` unless `notary_status` is `paused`, and the API never returns the notary's own account reasons to the sender.",
   "An unpaid notary fee settles within a minute after credits arrive and is retried daily.",
   "`notary_suspended`",
   "`notary_not_ready`",
   "`notary_account_replaced`",
   "`This notary's account was replaced. Use 'Replace notary' to hand the request to their new account.` Only in this case may replacement name the same notary, which selects the notary's new account. Existing signers do not sign again.",
   "A workspace-key `POST /notaries` always returns `202 {\"accepted\": true}` with no `id`. The notary appears in the list only when usable. The call did not fail.",
   "If a request's send was reversed, another send returns `ALREADY_SENT` with the message `This request's send was reversed and it cannot be sent again. Create a new request.` Create a new signing request.",
   "Send the idempotency key for `POST /notaries` in the `Idempotency-Key` header.",
   "the idempotency key is the `idempotency_key` body field.",
   "## v1.46.0",
   "**Release Date:** To be announced",
   "**Release Type:** Minor Release",
   "/guides/api-changelog#v1-46-0",
   "Use the lowercase designation `notary` with `notary_id`; a case variant returns `400`. Ordinary recipient shapes remain unchanged. Only a notary row carries `signing_url`, and that URL always uses the dedicated origin `https://notary.firma.dev/notary/sign/...`.",
   "Only in this case may replacement name the same notary, which selects the notary's new account. Existing signers do not sign again.",
   "Call `POST /signing-requests/{id}/replace-notary` only after the request is sent. Send the exact body `{notary_id, idempotency_key}`; the idempotency key is the `idempotency_key` body field. Firma.dev replays the same key and body for 24 hours. The same key with a different body returns `409 IDEMPOTENCY_KEY_REUSED`.",
   "Download a notary artifact with `GET /signing-requests/{id}/download?artifact=merged_package` or `GET /signing-requests/{id}/download?artifact=notarized_instrument`.",
   "The response's `sha256` with `hash_name` set to `final_sealed_sha256` hashes exactly the downloaded bytes. A selected artifact that is not yet bound returns `409 NOTARIZATION_PENDING`.",
   "Six events are added: `notary.activated`, `notary.certificate.expiring`, `notary.certificate.expired`, `signing_request.notary.signed`, `signing_request.notary.failed`, and `signing_request.notary.paused`.",
   "If Firma.dev temporarily turns off multi-document processing, every notary operation returns `403 NOTARY_NOT_ENABLED` after the usual checks: a malformed id still returns `404 NOT_FOUND`, and a notary artifact download without `artifact` still returns `400 VALIDATION_ERROR`. Notary work pauses and continues later; it is not voided or failed.",
   "Handle the company switch, the platform switch, and a temporary multi-document pause as separate states."
  ],
  "webhooks": [
   "The three `notary.*` events reach only company-wide webhooks. The three `signing_request.notary.*` events reach company-wide webhooks and the webhooks of the request's workspace, never the webhooks of another workspace.",
   "sent once after the final sealed documents are bound",
   "`request_id`, `workspace_id`, `recipient_id`, `safe_fingerprint`, `final_sealed_sha256`",
   "In `signing_request.notary.signed`, `final_sealed_sha256` is the final downloadable hash and `safe_fingerprint` is the safe certificate fingerprint.",
   "No commission-expiry webhook exists. Firma.dev sends commission reminders to the notary by email. No notary event payload includes a certificate serial.",
   "`request_id`, `workspace_id`, `recipient_id`, `failed_at`",
   "Treat `signing_request.notary.failed` as final. Cancel the request and send a new one; every signer signs again.",
   "`request_id`, `workspace_id`, `recipient_id`, `paused_at`, `reason`",
   "A `signing_request.notary.paused` pause can end, after which the request continues where it stopped.",
   "`notary_suspended`",
   "`notary_not_ready`",
   "`notary_account_replaced`",
   "`company_id`, `roster_id`, `status`, `fee_status`, `expires_on`",
   "`company_id`, `roster_id`, `days_remaining`",
   "`company_id`, `roster_id`",
   "`notary_suspended`: Reactivate the notary on the company roster or replace the notary on the request.",
   "`notary_not_ready`: Wait for the notary to restore their commission, certificate, or identity confirmation, or replace the notary.",
   "`notary_account_replaced`: `This notary's account was replaced. Use 'Replace notary' to hand the request to their new account.` Call replace-notary with the same notary to select the new account. Existing signers do not sign again."
  ]
 },
 "es": {
  "changelog": [
   "Esta versión es aditiva dentro de la versión 1 actual de la API. Usa la designación en minúsculas `notary` con `notary_id`; una variante con otra combinación de mayúsculas y minúsculas devuelve `400`. Las estructuras de los destinatarios ordinarios no cambian.",
   "Solo una fila de notario incluye `signing_url`, y esa URL siempre usa el origen dedicado `https://notary.firma.dev/notary/sign/...`.",
   "Usa `notary_status` como estado autoritativo de la notarización. El `status` de la solicitud de firma se sigue derivando de forma independiente, como antes.",
   "Llama a `POST /signing-requests/{id}/replace-notary` solo después de enviar la solicitud. Envía el cuerpo exacto `{notary_id, idempotency_key}`; la clave de idempotencia es el campo `idempotency_key` del cuerpo.",
   "El reemplazo devuelve `409 NOTARY_AUTHORIZATION_EXISTS` después de que se autorice el intento del notario, empiece la firma, se firme o falle.",
   "El paquete combinado es el paquete firmado completo con su certificado de finalización. El instrumento notarial es únicamente el documento notarizado. Para una solicitud con más de un documento, envía también `document_id`, uno de los valores `documents[].document_id` de `GET /signing-requests/{id}`; sin él, la respuesta es `400 VALIDATION_ERROR`.",
   "Selecciona una descarga notarial mediante `artifact`, gestiona `409 NOTARIZATION_PENDING` y envía `document_id` con `notarized_instrument` para una solicitud con más de un documento.",
   "Un documento seleccionado que aún no está vinculado devuelve `409 NOTARIZATION_PENDING`.",
   "Cuando la firma notarial de la empresa está desactivada, Firma.dev rechaza las operaciones de creación, reenvío, asignación y reactivación, además de añadir un notario a una solicitud de firma o enviar esa solicitud. Siguen disponibles la desasignación de un notario y la reducción del acceso, así como las lecturas, la configuración, la suspensión, la eliminación, la cancelación, el rechazo, el reemplazo y la finalización del trabajo ya enviado.",
   "Cuando el interruptor de la plataforma `notary_signing_enabled` está desactivado, se rechazan la habilitación, la preparación, la autorización y el inicio de un intento nuevo de notarización. Un intento que no haya empezado a firmar se anula, mientras que uno que ya haya empezado termina con normalidad. Siguen disponibles el estado, la cancelación, el rechazo, las descargas y el reemplazo, y este interruptor no impide enviar una solicitud notarial.",
   "`signing_request.notary.failed` y `signing_request.notary.paused`",
   "`notary_status_reason` es `null` salvo cuando `notary_status` es `paused`, y la API nunca devuelve al remitente los motivos propios de la cuenta del notario.",
   "Una tarifa notarial impagada se liquida durante el minuto posterior a la llegada de créditos y se vuelve a intentar a diario.",
   "`notary_suspended`",
   "`notary_not_ready`",
   "`notary_account_replaced`",
   "`This notary's account was replaced. Use 'Replace notary' to hand the request to their new account.` Solo en este caso el reemplazo puede indicar al mismo notario, lo que selecciona su cuenta nueva. Los firmantes existentes no vuelven a firmar.",
   "Un `POST /notaries` con una clave de espacio de trabajo siempre devuelve `202 {\"accepted\": true}` sin `id`. El notario solo aparece en la lista cuando puede usarse. La llamada no ha fallado.",
   "Si se revirtió el envío de una solicitud, otro envío devuelve `ALREADY_SENT` con el mensaje `This request's send was reversed and it cannot be sent again. Create a new request.` Crea una solicitud de firma nueva.",
   "Envía la clave de idempotencia de `POST /notaries` en el encabezado `Idempotency-Key`.",
   "la clave de idempotencia es el campo `idempotency_key` del cuerpo.",
   "## v1.46.0",
   "**Fecha de lanzamiento:** Por anunciar",
   "**Tipo de versión:** Versión menor",
   "/es/guides/api-changelog#v1-46-0",
   "Usa la designación en minúsculas `notary` con `notary_id`; una variante con otra combinación de mayúsculas y minúsculas devuelve `400`. Las estructuras de los destinatarios ordinarios no cambian. Solo una fila de notario incluye `signing_url`, y esa URL siempre usa el origen dedicado `https://notary.firma.dev/notary/sign/...`.",
   "Solo en este caso el reemplazo puede indicar al mismo notario, lo que selecciona su cuenta nueva. Los firmantes existentes no vuelven a firmar.",
   "Llama a `POST /signing-requests/{id}/replace-notary` solo después de enviar la solicitud. Envía el cuerpo exacto `{notary_id, idempotency_key}`; la clave de idempotencia es el campo `idempotency_key` del cuerpo. Firma.dev reproduce la misma clave y el mismo cuerpo durante 24 horas. La misma clave con un cuerpo diferente devuelve `409 IDEMPOTENCY_KEY_REUSED`.",
   "Descarga un documento notarial con `GET /signing-requests/{id}/download?artifact=merged_package` o `GET /signing-requests/{id}/download?artifact=notarized_instrument`.",
   "El campo `sha256` de la respuesta, con `hash_name` establecido en `final_sealed_sha256`, es el hash exacto de los bytes descargados. Un documento seleccionado que aún no está vinculado devuelve `409 NOTARIZATION_PENDING`.",
   "Se añaden seis eventos: `notary.activated`, `notary.certificate.expiring`, `notary.certificate.expired`, `signing_request.notary.signed`, `signing_request.notary.failed` y `signing_request.notary.paused`.",
   "Si Firma.dev desactiva temporalmente el procesamiento multidocumento, todas las operaciones notariales devuelven `403 NOTARY_NOT_ENABLED` después de las comprobaciones habituales: un id mal formado sigue devolviendo `404 NOT_FOUND`, y una descarga de un artefacto notarial sin `artifact` sigue devolviendo `400 VALIDATION_ERROR`. El trabajo notarial se pausa y continúa más tarde; no se anula ni falla.",
   "Trata el interruptor de la empresa, el interruptor de la plataforma y una pausa multidocumento temporal como estados separados."
  ],
  "webhooks": [
   "Los tres eventos `notary.*` solo llegan a los webhooks de toda la empresa. Los tres eventos `signing_request.notary.*` llegan a los webhooks de toda la empresa y a los webhooks del espacio de trabajo de la solicitud, nunca a los webhooks de otro espacio de trabajo.",
   "se envía una sola vez después de vincular los documentos finales sellados",
   "`request_id`, `workspace_id`, `recipient_id`, `safe_fingerprint`, `final_sealed_sha256`",
   "En `signing_request.notary.signed`, `final_sealed_sha256` es el hash descargable final y `safe_fingerprint` es la huella segura del certificado.",
   "No existe ningún webhook de vencimiento de la comisión. Firma.dev envía recordatorios de la comisión al notario por correo electrónico. Ningún payload de evento notarial incluye el número de serie de un certificado.",
   "`request_id`, `workspace_id`, `recipient_id`, `failed_at`",
   "Trata `signing_request.notary.failed` como final. Cancela la solicitud y envía una nueva; todos los firmantes vuelven a firmar.",
   "`request_id`, `workspace_id`, `recipient_id`, `paused_at`, `reason`",
   "Una pausa de `signing_request.notary.paused` puede terminar, tras lo cual la solicitud continúa donde se detuvo.",
   "`notary_suspended`",
   "`notary_not_ready`",
   "`notary_account_replaced`",
   "`company_id`, `roster_id`, `status`, `fee_status`, `expires_on`",
   "`company_id`, `roster_id`, `days_remaining`",
   "`company_id`, `roster_id`",
   "`notary_suspended`: Reactiva al notario en la lista de la empresa o reemplázalo en la solicitud.",
   "`notary_not_ready`: Espera a que el notario restablezca su comisión, certificado o confirmación de identidad, o reemplázalo.",
   "`notary_account_replaced`: `This notary's account was replaced. Use 'Replace notary' to hand the request to their new account.` Llama a replace-notary con el mismo notario para seleccionar la cuenta nueva. Los firmantes existentes no vuelven a firmar."
  ]
 },
 "fr": {
  "changelog": [
   "Cette version est additive dans la version 1 actuelle de l'API. Utilisez la désignation en minuscules `notary` avec `notary_id` ; une variante avec une autre casse renvoie `400`. Les structures des destinataires ordinaires ne changent pas.",
   "Seule une ligne de notaire contient `signing_url`, et cette URL utilise toujours l'origine dédiée `https://notary.firma.dev/notary/sign/...`.",
   "Utilisez `notary_status` comme statut de référence de la notarisation. Le `status` de la demande de signature reste dérivé indépendamment, comme auparavant.",
   "Appelez `POST /signing-requests/{id}/replace-notary` uniquement après l'envoi de la demande. Envoyez exactement le corps `{notary_id, idempotency_key}` ; la clé d'idempotence est le champ de corps `idempotency_key`.",
   "Le remplacement renvoie `409 NOTARY_AUTHORIZATION_EXISTS` après l'autorisation de la tentative du notaire, après le début de la signature, après sa signature ou après son échec.",
   "Le paquet fusionné est le paquet signé complet avec son certificat d'achèvement. L'instrument notarié est uniquement le document notarié. Pour une demande contenant plusieurs documents, envoyez aussi `document_id`, l'une des valeurs `documents[].document_id` de `GET /signing-requests/{id}` ; sans ce paramètre, la réponse est `400 VALIDATION_ERROR`.",
   "Sélectionnez un téléchargement notarial avec `artifact`, gérez `409 NOTARIZATION_PENDING` et envoyez `document_id` avec `notarized_instrument` pour une demande contenant plusieurs documents.",
   "Un document sélectionné qui n'est pas encore lié renvoie `409 NOTARIZATION_PENDING`.",
   "Lorsque la signature notariale de l'entreprise est désactivée, Firma.dev refuse les opérations de création, de renvoi, d'affectation et de réactivation, ainsi que l'ajout d'un notaire à une demande de signature ou l'envoi de cette demande. La désaffectation d'un notaire et la réduction de l'accès restent disponibles, tout comme les lectures, les paramètres, la suspension, la suppression, l'annulation, le refus, le remplacement et l'achèvement du travail déjà envoyé.",
   "Lorsque l'interrupteur de plateforme `notary_signing_enabled` est désactivé, l'activation, la préparation, l'autorisation et le démarrage d'une nouvelle tentative de notarisation sont refusés. Une tentative dont la signature n'a pas commencé est annulée, tandis qu'une tentative dont la signature a commencé se termine normalement. Le statut, l'annulation, le refus, les téléchargements et le remplacement restent disponibles, et cet interrupteur n'empêche pas l'envoi d'une demande notariale.",
   "`signing_request.notary.failed` et `signing_request.notary.paused`",
   "`notary_status_reason` vaut `null` sauf lorsque `notary_status` vaut `paused`, et l'API ne renvoie jamais à l'expéditeur les motifs propres au compte du notaire.",
   "Des frais de notaire impayés sont réglés dans la minute qui suit l'arrivée de crédits, avec une nouvelle tentative quotidienne.",
   "`notary_suspended`",
   "`notary_not_ready`",
   "`notary_account_replaced`",
   "`This notary's account was replaced. Use 'Replace notary' to hand the request to their new account.` Dans ce seul cas, le remplacement peut désigner le même notaire, ce qui sélectionne son nouveau compte. Les signataires existants ne signent pas de nouveau.",
   "Un `POST /notaries` avec une clé d'espace de travail renvoie toujours `202 {\"accepted\": true}` sans `id`. Le notaire n'apparaît dans la liste qu'une fois utilisable. L'appel n'a pas échoué.",
   "Si l'envoi d'une demande a été annulé rétroactivement, un nouvel envoi renvoie `ALREADY_SENT` avec le message `This request's send was reversed and it cannot be sent again. Create a new request.` Créez une nouvelle demande de signature.",
   "Envoyez la clé d'idempotence de `POST /notaries` dans l'en-tête `Idempotency-Key`.",
   "la clé d'idempotence est le champ de corps `idempotency_key`.",
   "## v1.46.0",
   "**Date de sortie :** À annoncer",
   "**Type de version :** Version mineure",
   "/fr/guides/api-changelog#v1-46-0",
   "Utilisez la désignation en minuscules `notary` avec `notary_id` ; une variante avec une autre casse renvoie `400`. Les structures des destinataires ordinaires ne changent pas. Seule une ligne de notaire contient `signing_url`, et cette URL utilise toujours l'origine dédiée `https://notary.firma.dev/notary/sign/...`.",
   "Dans ce seul cas, le remplacement peut désigner le même notaire, ce qui sélectionne son nouveau compte. Les signataires existants ne signent pas de nouveau.",
   "Appelez `POST /signing-requests/{id}/replace-notary` uniquement après l'envoi de la demande. Envoyez exactement le corps `{notary_id, idempotency_key}` ; la clé d'idempotence est le champ de corps `idempotency_key`. Firma.dev rejoue la même clé et le même corps pendant 24 heures. La même clé avec un corps différent renvoie `409 IDEMPOTENCY_KEY_REUSED`.",
   "Téléchargez un document notarial avec `GET /signing-requests/{id}/download?artifact=merged_package` ou `GET /signing-requests/{id}/download?artifact=notarized_instrument`.",
   "Le champ `sha256` de la réponse, avec `hash_name` défini sur `final_sealed_sha256`, est le hachage exact des octets téléchargés. Un document sélectionné qui n'est pas encore lié renvoie `409 NOTARIZATION_PENDING`.",
   "Six événements sont ajoutés : `notary.activated`, `notary.certificate.expiring`, `notary.certificate.expired`, `signing_request.notary.signed`, `signing_request.notary.failed` et `signing_request.notary.paused`.",
   "Si Firma.dev désactive temporairement le traitement multi-documents, chaque opération notariale renvoie `403 NOTARY_NOT_ENABLED` après les contrôles habituels : un identifiant mal formé renvoie toujours `404 NOT_FOUND`, et le téléchargement d'un artefact notarial sans `artifact` renvoie toujours `400 VALIDATION_ERROR`. Le travail notarial est mis en pause et reprend plus tard ; il n'est ni annulé ni considéré comme un échec.",
   "Traitez l'interrupteur de l'entreprise, l'interrupteur de la plateforme et une pause multi-documents temporaire comme des états distincts."
  ],
  "webhooks": [
   "Les trois événements `notary.*` atteignent uniquement les webhooks à l'échelle de l'entreprise. Les trois événements `signing_request.notary.*` atteignent les webhooks à l'échelle de l'entreprise et ceux de l'espace de travail de la demande, jamais les webhooks d'un autre espace de travail.",
   "envoyé une fois après la liaison des documents finaux scellés",
   "`request_id`, `workspace_id`, `recipient_id`, `safe_fingerprint`, `final_sealed_sha256`",
   "Dans `signing_request.notary.signed`, `final_sealed_sha256` est le hash téléchargeable final et `safe_fingerprint` est l'empreinte sûre du certificat.",
   "Il n'existe aucun webhook d'expiration de commission. Firma.dev envoie les rappels de commission au notaire par e-mail. Aucun payload d'événement notarial ne contient le numéro de série d'un certificat.",
   "`request_id`, `workspace_id`, `recipient_id`, `failed_at`",
   "Traitez `signing_request.notary.failed` comme définitif. Annulez la demande et envoyez-en une nouvelle ; chaque signataire signe de nouveau.",
   "`request_id`, `workspace_id`, `recipient_id`, `paused_at`, `reason`",
   "Une pause `signing_request.notary.paused` peut prendre fin, après quoi la demande continue là où elle s'était arrêtée.",
   "`notary_suspended`",
   "`notary_not_ready`",
   "`notary_account_replaced`",
   "`company_id`, `roster_id`, `status`, `fee_status`, `expires_on`",
   "`company_id`, `roster_id`, `days_remaining`",
   "`company_id`, `roster_id`",
   "`notary_suspended` : réactivez le notaire dans la liste de l'entreprise ou remplacez-le sur la demande.",
   "`notary_not_ready` : attendez que le notaire rétablisse sa commission, son certificat ou sa confirmation d'identité, ou remplacez-le.",
   "`notary_account_replaced` : `This notary's account was replaced. Use 'Replace notary' to hand the request to their new account.` Appelez replace-notary avec le même notaire pour sélectionner le nouveau compte. Les signataires existants ne signent pas de nouveau."
  ]
 }
}

NOTARY_ENGLISH_ONLY_PINS = tuple(
    p
    for kind in ("changelog", "webhooks")
    for p in NOTARY_DOC_PINS["en"][kind]
    if all(
        p not in q
        for loc in ("es", "fr")
        for k in ("changelog", "webhooks")
        for q in NOTARY_DOC_PINS[loc][k]
    )
)
NOTARY_STATUS_PRECEDENCE_CLAUSES = (
    "1. replaced: a read through the old notary's own signing link after the request moved to another notary (an API GET never uses that link, so it never returns replaced)",
    "2. failed: the notarization failed",
    "3. notarized: the notary signed and every final sealed document is ready",
    "4. signing: the notary started signing a document",
    "5. signing: the notary signed and binding the final sealed documents is pending",
    "6. cancelled: the request was cancelled",
    "7. declined: the request or the notary declined",
    "8. expired: the request was sent, is unfinished and its expiration time has passed",
    "9. paused: the notary step is paused (see notary_status_reason)",
    "10. signing: the notary authorized signing, or a signing job is queued or running",
    "11. awaiting_signers: an earlier signer or approver has not finished, or an earlier organization seal is not applied",
    "12. awaiting_notary: otherwise",
)
NOTARY_TAG_PHRASES = (
    "With company notary signing off",
    "With the platform switch `notary_signing_enabled` off",
    "Under the multi-document global kill",
    "403 NOTARY_NOT_ENABLED",
    "Unassigning a notary continues",
    "never falls through to a frozen route",
)
NOTARY_REPLACE_PHRASES = (
    "never falls through to a frozen route",
    "idempotency_key",
    "NOTARY_AUTHORIZATION_EXISTS",
    "IDEMPOTENCY_KEY_REUSED",
)
NOTARY_ACCOUNT_REPLACED_SENTENCE = (
    "This notary's account was replaced. Use 'Replace notary' to hand the request to their new account."
)
VERSIONED_LINK = re.compile(r"/v\d+\.\d+\.\d+(?:/|\b)|openapi-v\d")
MARKDOWN_LINK = re.compile(r"\]\(([^)]*)\)")


def _section(text: str, heading: str, stop_prefixes: tuple[str, ...]) -> str:
    if (
        not isinstance(text, str)
        or not isinstance(heading, str)
        or not isinstance(stop_prefixes, tuple)
        or not all(isinstance(prefix, str) for prefix in stop_prefixes)
    ):
        return ""
    lines = text.splitlines()
    try:
        start = lines.index(heading)
    except ValueError:
        return ""
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if lines[index].startswith(stop_prefixes):
            end = index
            break
    return "\n".join(lines[start:end])


def _link_violations(block: str, locale: str, label: str) -> list[str]:
    if not isinstance(block, str):
        return [f"{label} is not text"]
    violations = []
    for target in MARKDOWN_LINK.findall(block):
        if not target.startswith("/"):
            violations.append(f"{label} bare link: {target}")
        if locale in ("es", "fr") and not target.startswith(f"/{locale}/"):
            violations.append(f"{label} wrong locale link: {target}")
        if locale == "en" and target.startswith(("/es/", "/fr/")):
            violations.append(f"{label} wrong locale link: {target}")
        if VERSIONED_LINK.search(target) or target.endswith(".json"):
            violations.append(f"{label} versioned link: {target}")
    return violations


def notary_changelog_violations(text: str, locale: str) -> list[str]:
    prefix = f"changelog {locale}: "
    if not isinstance(text, str):
        return [prefix + "page is not text"]
    if not isinstance(locale, str) or locale not in NOTARY_DOC_PINS:
        return [prefix + "unsupported locale"]
    violations = []
    lines = text.splitlines()
    release_count = lines.count(NOTARY_RELEASE_HEADING)
    if release_count == 0:
        violations.append("missing v1.46.0 entry")
    elif release_count > 1:
        violations.append("duplicate v1.46.0 entry")
    first_version = next((i for i, line in enumerate(lines) if line.startswith("## v")), None)
    release_index = next((i for i, line in enumerate(lines) if line == NOTARY_RELEASE_HEADING), None)
    previous_index = next((i for i, line in enumerate(lines) if line == NOTARY_PREVIOUS_HEADING), None)
    if (
        first_version is None
        or lines[first_version] != NOTARY_RELEASE_HEADING
        or release_index is None
        or previous_index is None
        or release_index >= previous_index
    ):
        violations.append("out of order")
    entry = _section(text, NOTARY_RELEASE_HEADING, ("## ",))
    if len(entry) < NOTARY_ENTRY_MIN_CHARS:
        violations.append("truncated")
    pause_reasons = re.findall(r"^- `([^`]+)`\s*:", entry, re.MULTILINE)
    if pause_reasons != ["notary_suspended", "notary_not_ready", "notary_account_replaced"]:
        violations.append("pause reasons")
    summary_rows = [line for line in lines if line.startswith("| [v1.46.0](")]
    previous_row = next((line for line in lines if line.startswith("| [v1.45.0](")), None)
    if len(summary_rows) != 1:
        violations.append("summary row")
    elif previous_row is None or lines.index(summary_rows[0]) >= lines.index(previous_row):
        violations.append("summary row out of order")
    migration_count = lines.count(NOTARY_MIGRATION_HEADINGS[locale])
    if migration_count == 0:
        violations.append("missing migration section")
    elif migration_count > 1:
        violations.append("duplicate migration section")
    migration = _section(text, NOTARY_MIGRATION_HEADINGS[locale], ("## ", "### "))
    summary = summary_rows[0] if summary_rows else ""
    claims = "\n".join((entry, migration, summary))
    for pin in NOTARY_DOC_PINS[locale]["changelog"]:
        if pin not in claims:
            violations.append(f"missing claim: {pin[:60]}")
    if locale in ("es", "fr"):
        for pin in NOTARY_ENGLISH_ONLY_PINS:
            if pin in claims:
                violations.append(f"English copied: {pin[:60]}")
    for block, label in ((entry, "entry"), (migration, "migration"), (summary, "summary row")):
        violations.extend(_link_violations(block, locale, label))
    return [prefix + violation for violation in violations]


def notary_webhooks_violations(text: str, locale: str) -> list[str]:
    prefix = f"webhooks {locale}: "
    if not isinstance(text, str):
        return [prefix + "page is not text"]
    if not isinstance(locale, str) or locale not in NOTARY_EVENTS_HEADINGS:
        return [prefix + "unsupported locale"]
    violations = []
    heading = NOTARY_EVENTS_HEADINGS[locale]
    heading_count = text.splitlines().count(heading)
    if heading_count == 0:
        violations.append("missing notary events section")
    elif heading_count > 1:
        violations.append("duplicate notary events section")
    complete_section = _section(text, heading, ("## ", "### "))
    section = "\n".join(complete_section.splitlines()[1:])
    rows = [line for line in section.splitlines() if line.startswith("| `")]
    parsed_rows = []
    for row in rows:
        parts = row.split("`", 2)
        if len(parts) == 3:
            parsed_rows.append((parts[1], row))
    events = [event for event, _ in parsed_rows]
    if events != list(NOTARY_WEBHOOK_EVENTS):
        violations.append(f"events {events!r}")
    for event, row in parsed_rows:
        cells = [cell.strip() for cell in row.strip().strip("|").split("|")]
        if event in NOTARY_WEBHOOK_ROW_KEYS and cells[-1] != NOTARY_WEBHOOK_ROW_KEYS[event]:
            violations.append(f"{event} payload keys")
    if any("commission" in event for event in events):
        violations.append("commission webhook")
    phrases = NOTARY_SCOPE_PHRASES[locale]
    company_passes = 0
    request_passes = 0
    for event, row in parsed_rows:
        if event in NOTARY_COMPANY_ONLY_EVENTS:
            passes = phrases["company_only"] in row and phrases["request"] not in row
            if not passes:
                violations.append(f"workspace copy of {event}")
            else:
                company_passes += 1
        elif event in NOTARY_REQUEST_SCOPED_EVENTS:
            if phrases["request"] not in row:
                violations.append(f"{event} misses the request workspace")
            if phrases["company_only"] in row:
                violations.append(f"{event} company-only")
            if phrases["request"] in row and phrases["company_only"] not in row:
                request_passes += 1
    if company_passes != 3:
        violations.append(f"company-only rows passing: {company_passes}, expected 3")
    if request_passes != 3:
        violations.append(f"request rows passing: {request_passes}, expected 3")
    for pin in NOTARY_DOC_PINS[locale]["webhooks"]:
        pin_location = text.replace(section, "") if "`notary.*`" in pin else section
        if pin not in pin_location:
            violations.append(f"missing claim: {pin[:60]}")
    pause_reasons = re.findall(r"^- `([^`]+)`\s*:", section, re.MULTILINE)
    if pause_reasons != ["notary_suspended", "notary_not_ready", "notary_account_replaced"]:
        violations.append("pause reasons")
    if locale in ("es", "fr"):
        for pin in NOTARY_ENGLISH_ONLY_PINS:
            if pin in section:
                violations.append(f"English copied: {pin[:60]}")
    violations.extend(_link_violations(section, locale, "notary events section"))
    return [prefix + violation for violation in violations]


def notary_openapi_violations(doc: object) -> list[str]:
    prefix = "openapi: "
    required = ("openapi", "info", "paths", "components", "tags")
    if not isinstance(doc, dict):
        return [prefix + "document must contain openapi, info, paths, components, and tags"]
    violations = []
    if any(key not in doc for key in required):
        violations.append("document must contain openapi, info, paths, components, and tags")
    if doc.get("openapi") != "3.0.3":
        violations.append("openapi version")
    info = doc.get("info")
    if not isinstance(info, dict) or info.get("version") != NOTARY_RELEASE_VERSION:
        violations.append(f"info.version must be {NOTARY_RELEASE_VERSION}")
    components = doc.get("components")
    schemas = components.get("schemas", {}) if isinstance(components, dict) else {}
    if not isinstance(schemas, dict):
        schemas = {}
    status = schemas.get("NotaryStatus", {})
    status_description = status.get("description", "") if isinstance(status, dict) else ""
    if not isinstance(status_description, str) or "notary_status_for_request" not in status_description:
        violations.append("NotaryStatus description misses notary_status_for_request")
    clause_positions = []
    for clause in NOTARY_STATUS_PRECEDENCE_CLAUSES:
        position = status_description.find(clause) if isinstance(status_description, str) else -1
        if position < 0:
            violations.append(f"NotaryStatus description misses precedence clause: {clause}")
        else:
            clause_positions.append(position)
    if any(left >= right for left, right in zip(clause_positions, clause_positions[1:])):
        violations.append("NotaryStatus precedence clause order")
    reason = schemas.get("NotaryStatusReason", {})
    if not isinstance(reason, dict):
        reason = {}
    expected_reasons = ["notary_suspended", "notary_not_ready", "notary_account_replaced", None]
    if reason.get("enum") != expected_reasons:
        violations.append("NotaryStatusReason enum")
    reason_description = reason.get("description", "")
    if not isinstance(reason_description, str) or NOTARY_ACCOUNT_REPLACED_SENTENCE not in reason_description:
        violations.append("NotaryStatusReason account-replaced sentence")
    signing_url = schemas.get("NotarySigningUrl", {})
    expected_pattern = r"^https://notary\.firma\.dev/notary/sign/[^/?#]+$"
    if not isinstance(signing_url, dict) or signing_url.get("pattern") != expected_pattern:
        violations.append("NotarySigningUrl pattern")
    artifact = schemas.get("NotaryArtifactDownloadResponse", {})
    properties = artifact.get("properties", {}) if isinstance(artifact, dict) else {}
    if not isinstance(properties, dict):
        properties = {}
    artifact_property = properties.get("artifact", {})
    artifact_enum = artifact_property.get("enum") if isinstance(artifact_property, dict) else None
    if artifact_enum != ["merged_package", "notarized_instrument"]:
        violations.append("NotaryArtifactDownloadResponse artifact enum")
    hash_property = properties.get("hash_name", {})
    hash_enum = hash_property.get("enum") if isinstance(hash_property, dict) else None
    if hash_enum != ["final_sealed_sha256"]:
        violations.append("NotaryArtifactDownloadResponse hash_name enum")
    for name, expected_keys in NOTARY_WEBHOOK_PAYLOAD_KEYS.items():
        schema = schemas.get(name, {})
        properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
        if not isinstance(properties, dict) or sorted(properties) != expected_keys:
            violations.append(f"{name} payload keys")
        if not isinstance(schema, dict) or schema.get("additionalProperties") is not False:
            violations.append(f"{name} additionalProperties")
    tags = doc.get("tags")
    notaries_description = ""
    if isinstance(tags, list):
        for tag in tags:
            if isinstance(tag, dict) and tag.get("name") == "Notaries":
                description = tag.get("description", "")
                notaries_description = description if isinstance(description, str) else ""
                break
    for phrase in NOTARY_TAG_PHRASES:
        if phrase not in notaries_description:
            violations.append(f"Notaries tag misses: {phrase}")
    paths = doc.get("paths")
    if not isinstance(paths, dict):
        paths = {}
    replace_path = paths.get("/signing-requests/{id}/replace-notary", {})
    replace_post = replace_path.get("post", {}) if isinstance(replace_path, dict) else {}
    replace_description = replace_post.get("description", "") if isinstance(replace_post, dict) else ""
    if not isinstance(replace_description, str):
        replace_description = ""
    for phrase in NOTARY_REPLACE_PHRASES:
        if phrase not in replace_description:
            violations.append(f"replace-notary description misses: {phrase}")
    for path, method in (("/webhooks", "post"), ("/webhooks/{id}", "put")):
        path_item = paths.get(path, {})
        operation = path_item.get(method, {}) if isinstance(path_item, dict) else {}
        request_body = operation.get("requestBody", {}) if isinstance(operation, dict) else {}
        content = request_body.get("content", {}) if isinstance(request_body, dict) else {}
        media = content.get("application/json", {}) if isinstance(content, dict) else {}
        schema = media.get("schema", {}) if isinstance(media, dict) else {}
        webhook_properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
        events_property = webhook_properties.get("events", {}) if isinstance(webhook_properties, dict) else {}
        items = events_property.get("items", {}) if isinstance(events_property, dict) else {}
        enum = items.get("enum", []) if isinstance(items, dict) else []
        enum = enum if isinstance(enum, list) else []
        notary_members = [member for member in enum if isinstance(member, str) and "notary" in member]
        if notary_members != list(NOTARY_WEBHOOK_EVENTS):
            violations.append(f"{method.upper()} {path} notary webhook events")
        if any(isinstance(member, str) and "commission" in member for member in enum):
            violations.append(f"{method.upper()} {path} commission webhook")
    webhook_descriptions = (
        (
            (
                "NotaryActivatedWebhookData",
                "NotaryCertificateExpiringWebhookData",
                "NotaryCertificateExpiredWebhookData",
            ),
            "company-wide webhooks only, never to a workspace webhook",
            None,
        ),
        (
            (
                "SigningRequestNotarySignedWebhookData",
                "SigningRequestNotaryFailedWebhookData",
                "SigningRequestNotaryPausedWebhookData",
            ),
            "webhooks of the request's workspace",
            "never to a workspace webhook",
        ),
    )
    for names, required_phrase, forbidden_phrase in webhook_descriptions:
        for name in names:
            schema = schemas.get(name, {})
            description = schema.get("description", "") if isinstance(schema, dict) else ""
            if not isinstance(description, str) or required_phrase not in description:
                violations.append(f"{name} description misses: {required_phrase}")
            if forbidden_phrase and isinstance(description, str) and forbidden_phrase in description:
                violations.append(f"{name} description contains: {forbidden_phrase}")
    return [prefix + violation for violation in violations]


def load_main_openapi(environ: dict[str, str] | None = None) -> object:
    env = os.environ if environ is None else environ
    root = env.get("FIRMA_MAIN_REPO", "")
    if not root:
        raise RuntimeError("FIRMA_MAIN_REPO is not set: the notary release gate needs the main repository")
    path = Path(root) / "public" / "openapi.json"
    if not path.is_file():
        raise RuntimeError(f"Main repository OpenAPI document is missing: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(f"Could not load main repository OpenAPI document {path}: {error}") from error


class NotaryReleaseGateTest(unittest.TestCase):
    FORBIDDEN = ("global kill", "frozen", "bloqueo global", "congelad", "arrêt global", "figée")

    @classmethod
    def setUpClass(cls) -> None:
        cls.docs_root = Path(__file__).resolve().parents[2]

    def page(self, locale: str, name: str) -> str:
        prefix = "" if locale == "en" else f"{locale}/"
        return (self.docs_root / f"{prefix}guides/{name}.mdx").read_text(encoding="utf-8")

    def test_main_repo_openapi_is_required(self) -> None:
        with self.assertRaises(RuntimeError):
            load_main_openapi({})
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(RuntimeError):
                load_main_openapi({"FIRMA_MAIN_REPO": d})
            Path(d, "public").mkdir()
            Path(d, "public", "openapi.json").write_text("{not json", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                load_main_openapi({"FIRMA_MAIN_REPO": d})

    def test_notary_release_gate_passes(self) -> None:
        doc = load_main_openapi()
        violations = notary_openapi_violations(doc)
        changelogs_checked = 0
        webhook_pages_checked = 0
        for locale in LANGUAGES:
            violations.extend(notary_changelog_violations(self.page(locale, "api-changelog"), locale))
            violations.extend(notary_webhooks_violations(self.page(locale, "webhooks"), locale))
            changelogs_checked += 1
            webhook_pages_checked += 1
        self.assertEqual(violations, [])
        self.assertEqual(changelogs_checked, 3)
        self.assertEqual(webhook_pages_checked, 3)
        self.assertEqual(len(NOTARY_WEBHOOK_EVENTS), 6)
        self.assertEqual(len(NOTARY_COMPANY_ONLY_EVENTS), 3)
        self.assertEqual(len(NOTARY_REQUEST_SCOPED_EVENTS), 3)
        print("PASS: notary release gate (changelogs 3, webhook events 6, company-only 3, workspace-eligible 3, violations 0)")

    def test_api_82_doc_id_changelog(self) -> None:
        """api-82 the 1.46.0 entry explains document_id in en, es and fr"""
        expected = {
            "en": (
                "The notarized instrument is the notarized document alone. For a request with more than one document, also send `document_id`, one of the `documents[].document_id` values of `GET /signing-requests/{id}`; without it the answer is `400 VALIDATION_ERROR`.",
                "- Select a notary download with `artifact`, handle `409 NOTARIZATION_PENDING`, and send `document_id` with `notarized_instrument` for a request with more than one document.",
            ),
            "es": (
                "El instrumento notarial es únicamente el documento notarizado. Para una solicitud con más de un documento, envía también `document_id`, uno de los valores `documents[].document_id` de `GET /signing-requests/{id}`; sin él, la respuesta es `400 VALIDATION_ERROR`.",
                "- Selecciona una descarga notarial mediante `artifact`, gestiona `409 NOTARIZATION_PENDING` y envía `document_id` con `notarized_instrument` para una solicitud con más de un documento.",
            ),
            "fr": (
                "L'instrument notarié est uniquement le document notarié. Pour une demande contenant plusieurs documents, envoyez aussi `document_id`, l'une des valeurs `documents[].document_id` de `GET /signing-requests/{id}` ; sans ce paramètre, la réponse est `400 VALIDATION_ERROR`.",
                "- Sélectionnez un téléchargement notarial avec `artifact`, gérez `409 NOTARIZATION_PENDING` et envoyez `document_id` avec `notarized_instrument` pour une demande contenant plusieurs documents.",
            ),
        }
        old = {
            "en": "is available only for a single-document request",
            "es": "solo está disponible para una solicitud con un único documento",
            "fr": "n'est disponible que pour une demande contenant un seul document",
        }
        for locale in LANGUAGES:
            with self.subTest(locale=locale):
                page = self.page(locale, "api-changelog")
                entry = _section(page, NOTARY_RELEASE_HEADING, ("## ",))
                ending, bullet = expected[locale]
                self.assertIn(ending, entry)
                self.assertIn(bullet, entry)
                self.assertNotIn(old[locale], entry)
                self.assertNotIn("only for a single-document request", entry)
                self.assertEqual(notary_changelog_violations(page, locale), [])
                broken = page.replace(ending, old[locale])
                self.assertNotEqual(notary_changelog_violations(broken, locale), [])

    def test_notary_release_gate_fail_closed(self) -> None:
        en_log = self.page("en", "api-changelog")
        es_log = self.page("es", "api-changelog")
        en_hooks = self.page("en", "webhooks")
        fr_hooks = self.page("fr", "webhooks")
        doc = load_main_openapi()
        self.assertEqual(notary_changelog_violations(en_log, "en"), [])
        self.assertEqual(notary_changelog_violations(es_log, "es"), [])
        self.assertEqual(notary_webhooks_violations(en_hooks, "en"), [])
        self.assertEqual(notary_webhooks_violations(fr_hooks, "fr"), [])
        self.assertEqual(notary_openapi_violations(doc), [])
        entry = _section(en_log, NOTARY_RELEASE_HEADING, ("## ",))
        es_entry = _section(es_log, NOTARY_RELEASE_HEADING, ("## ",))
        en_body = _section(en_hooks, NOTARY_EVENTS_HEADINGS["en"], ("## ", "### "))
        fr_body = _section(fr_hooks, NOTARY_EVENTS_HEADINGS["fr"], ("## ", "### "))

        def row(text: str, event: str) -> str:
            return next(line for line in text.splitlines() if line.startswith(f"| `{event}` |"))

        en_scope = NOTARY_SCOPE_PHRASES["en"]
        billing = next(p for p in NOTARY_DOC_PINS["en"]["changelog"] if "unpaid notary fee" in p)
        activated = row(en_hooks, "notary.activated")
        expiring = row(en_hooks, "notary.certificate.expiring")
        expired = row(en_hooks, "notary.certificate.expired")
        signed = row(en_hooks, "signing_request.notary.signed")
        paused = row(en_hooks, "signing_request.notary.paused")
        webhook_account_replaced = next(
            line for line in en_body.splitlines() if line.startswith("- `notary_account_replaced`:")
        )
        changelog_account_replaced = next(
            line for line in entry.splitlines() if line.startswith("- `notary_account_replaced`:")
        )
        fourth_pause_reason = "- `notary_commission_expired`: Renew the commission."
        unprefixed_pause_reason = "- `commission_expired`: Renew the commission."
        wrong_version = copy.deepcopy(doc)
        wrong_version["info"]["version"] = "01.45.00"
        with_commission = copy.deepcopy(doc)
        with_commission["paths"]["/webhooks"]["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]["events"]["items"]["enum"].append("notary.commission.expiring")
        workspace_copy = copy.deepcopy(doc)
        workspace_copy["components"]["schemas"]["NotaryActivatedWebhookData"]["description"] = "Sent to company-wide webhooks and to the webhooks of the request's workspace."
        no_keyword = copy.deepcopy(doc)
        status = no_keyword["components"]["schemas"]["NotaryStatus"]
        status["description"] = status["description"].replace("started signing", "began")
        meaning_changed = copy.deepcopy(doc)
        meaning_changed_status = meaning_changed["components"]["schemas"]["NotaryStatus"]
        meaning_changed_status["description"] = meaning_changed_status["description"].replace(
            "2. failed: the notarization failed", "2. failed: the notary declined"
        )
        expired_payload = copy.deepcopy(doc)
        expired_payload["components"]["schemas"]["NotaryCertificateExpiredWebhookData"]["properties"][
            "certificate_serial"
        ] = {"type": "string"}
        missing_openapi = copy.deepcopy(doc)
        del missing_openapi["openapi"]
        expired_row_with_serial = en_hooks.replace(
            expired,
            expired.replace(
                NOTARY_WEBHOOK_ROW_KEYS["notary.certificate.expired"],
                "`company_id`, `roster_id`, `certificate_serial`",
            ),
        )
        days_moved_to_expired = en_hooks.replace(
            expiring,
            expiring.replace(
                NOTARY_WEBHOOK_ROW_KEYS["notary.certificate.expiring"], "`company_id`, `roster_id`"
            ),
        ).replace(
            expired,
            expired.replace(
                NOTARY_WEBHOOK_ROW_KEYS["notary.certificate.expired"],
                "`company_id`, `roster_id`, `days_remaining`",
            ),
        )
        fourth_webhook_reason = en_hooks.replace(
            webhook_account_replaced,
            webhook_account_replaced + "\n" + fourth_pause_reason,
        )
        fourth_changelog_reason = en_log.replace(
            changelog_account_replaced,
            changelog_account_replaced + "\n" + fourth_pause_reason,
        )
        unprefixed_webhook_reason = en_hooks.replace(
            webhook_account_replaced,
            webhook_account_replaced + "\n" + unprefixed_pause_reason,
        )
        unprefixed_changelog_reason = en_log.replace(
            changelog_account_replaced,
            changelog_account_replaced + "\n" + unprefixed_pause_reason,
        )
        english_in_french = fr_hooks.replace(
            fr_body,
            NOTARY_EVENTS_HEADINGS["fr"] + "\n" + "\n".join(en_body.splitlines()[1:]),
        )
        webhook_claim_outside_section = en_hooks.replace("No commission-expiry webhook exists.", "", 1)
        webhook_claim_outside_section += "\nNo commission-expiry webhook exists.\n"
        cases: list[tuple[str, list[str], str]] = [
            ("missing changelog page", notary_changelog_violations("", "en"), "missing v1.46.0 entry"),
            (
                "empty entry",
                notary_changelog_violations(en_log.replace(entry, NOTARY_RELEASE_HEADING + "\n\n"), "en"),
                "truncated",
            ),
            (
                "truncated entry",
                notary_changelog_violations(en_log.replace(entry, entry[:2000]), "en"),
                "truncated",
            ),
            (
                "duplicate entry",
                notary_changelog_violations(
                    en_log.replace(NOTARY_PREVIOUS_HEADING, entry + NOTARY_PREVIOUS_HEADING, 1), "en"
                ),
                "duplicate v1.46.0 entry",
            ),
            (
                "out-of-order entry",
                notary_changelog_violations(en_log.replace(entry, "") + "\n" + entry, "en"),
                "out of order",
            ),
            (
                "English copied into Spanish",
                notary_changelog_violations(es_log.replace(es_entry, entry), "es"),
                "English copied",
            ),
            (
                "versioned link",
                notary_changelog_violations(
                    en_log.replace(entry, entry + "\n[Spec](/api-reference/v1.46.0/openapi.json)\n"), "en"
                ),
                "versioned link",
            ),
            (
                "bare link",
                notary_changelog_violations(
                    en_log.replace("](/guides/webhooks#notary-events)", "](webhooks#notary-events)"), "en"
                ),
                "bare link",
            ),
            (
                "Spanish link without locale",
                notary_changelog_violations(
                    es_log.replace("](/es/guides/webhooks", "](/guides/webhooks"), "es"
                ),
                "wrong locale link",
            ),
            (
                "billing claim removed",
                notary_changelog_violations(en_log.replace(billing, ""), "en"),
                "missing claim",
            ),
            ("missing webhooks page", notary_webhooks_violations("", "en"), "missing notary events section"),
            (
                "workspace copy of activated",
                notary_webhooks_violations(
                    en_hooks.replace(
                        activated, activated.replace(en_scope["company_only"], en_scope["request"])
                    ),
                    "en",
                ),
                "workspace copy of notary.activated",
            ),
            (
                "signed event company-only",
                notary_webhooks_violations(
                    en_hooks.replace(
                        signed, signed.replace(en_scope["request"], en_scope["company_only"])
                    ),
                    "en",
                ),
                "signing_request.notary.signed company-only",
            ),
            (
                "signed event to every workspace",
                notary_webhooks_violations(
                    en_hooks.replace(
                        signed,
                        signed.replace(
                            en_scope["request"], "Company-wide webhooks and every workspace webhook"
                        ),
                    ),
                    "en",
                ),
                "signing_request.notary.signed misses the request workspace",
            ),
            (
                "commission webhook",
                notary_webhooks_violations(
                    en_hooks.replace(
                        paused,
                        paused
                        + "\n| `notary.commission.expiring` | Company-wide webhooks only, never a workspace webhook | `company_id` |",
                    ),
                    "en",
                ),
                "commission webhook",
            ),
            (
                "paused event missing",
                notary_webhooks_violations(en_hooks.replace(paused + "\n", ""), "en"),
                "events",
            ),
            (
                "English copied into French",
                notary_webhooks_violations(english_in_french, "fr"),
                "English copied",
            ),
            ("malformed OpenAPI (empty)", notary_openapi_violations({}), "document must contain"),
            (
                "malformed OpenAPI (not an object)",
                notary_openapi_violations("not a document"),
                "document must contain",
            ),
            ("wrong OpenAPI version", notary_openapi_violations(wrong_version), "info.version"),
            (
                "commission webhook in OpenAPI",
                notary_openapi_violations(with_commission),
                "commission webhook",
            ),
            (
                "workspace copy of activated in OpenAPI",
                notary_openapi_violations(workspace_copy),
                "NotaryActivatedWebhookData description misses",
            ),
            (
                "precedence keyword missing",
                notary_openapi_violations(no_keyword),
                "NotaryStatus description misses precedence clause",
            ),
            (
                "precedence clause meaning changed",
                notary_openapi_violations(meaning_changed),
                "NotaryStatus description misses precedence clause",
            ),
            (
                "certificate serial in the expired payload",
                notary_openapi_violations(expired_payload),
                "NotaryCertificateExpiredWebhookData payload keys",
            ),
            (
                "certificate serial in the expired row",
                notary_webhooks_violations(expired_row_with_serial, "en"),
                "notary.certificate.expired payload keys",
            ),
            (
                "days_remaining moved to the expired row",
                notary_webhooks_violations(days_moved_to_expired, "en"),
                "notary.certificate.expiring payload keys",
            ),
            (
                "fourth pause reason on the webhooks page",
                notary_webhooks_violations(fourth_webhook_reason, "en"),
                "pause reasons",
            ),
            (
                "fourth pause reason in the changelog",
                notary_changelog_violations(fourth_changelog_reason, "en"),
                "pause reasons",
            ),
            (
                "unprefixed fourth pause reason on the webhooks page",
                notary_webhooks_violations(unprefixed_webhook_reason, "en"),
                "pause reasons",
            ),
            (
                "unprefixed fourth pause reason in the changelog",
                notary_changelog_violations(unprefixed_changelog_reason, "en"),
                "pause reasons",
            ),
            ("missing openapi field", notary_openapi_violations(missing_openapi), "openapi version"),
            (
                "webhook claim only outside the section",
                notary_webhooks_violations(webhook_claim_outside_section, "en"),
                "missing claim",
            ),
        ]
        self.assertEqual(len(cases), 33)
        for name, violations, expected in cases:
            with self.subTest(name):
                self.assertTrue(
                    any(expected in violation for violation in violations),
                    f"{name} did not report {expected!r}: {violations}",
                )

    def test_owner_wording_or161(self) -> None:
        for locale in LANGUAGES:
            log = self.page(locale, "api-changelog")
            hooks = self.page(locale, "webhooks")
            blocks = (
                ("changelog entry", _section(log, NOTARY_RELEASE_HEADING, ("## ",))),
                ("migration block", _section(log, NOTARY_MIGRATION_HEADINGS[locale], ("## ", "### "))),
                ("webhooks section", _section(hooks, NOTARY_EVENTS_HEADINGS[locale], ("## ", "### "))),
            )
            for label, block in blocks:
                with self.subTest(locale=locale, block=label):
                    self.assertTrue(block, f"{locale} {label} is empty")
                    for wording in self.FORBIDDEN:
                        self.assertNotIn(wording, block.lower(), f"{locale} {label} contains {wording!r}")


if __name__ == "__main__":
    unittest.main()
