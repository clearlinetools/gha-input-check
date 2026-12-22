#!/usr/bin/env python3
"""Unit tests for gha_input_check.py (offline, deterministic)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import tempfile
import unittest
import urllib.error
from unittest import mock

import gha_input_check as cli

SHA = "0123456789abcdef0123456789abcdef01234567"
RELEASE = """
on:
  workflow_call:
    inputs:
      branch: {type: string, required: true}
      sign: {type: boolean, required: true, default: false}
jobs: {}
"""
NODE_ACTION = "inputs:\n  token:\n    required: true\n  Path:\n    default: ''\nruns:\n  using: node20\n  main: i.js\n"
DOCKER_ACTION = "inputs:\n  config-path:\n    required: true\nruns:\n  using: Docker\n  image: Dockerfile\n"
COMPOSITE = "inputs:\n  token:\n    required: true\nruns:\n  using: composite\n  steps: []\n"


class GhaCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name).resolve()
        self.remote: dict[str, str] = {}
        self.fetched: list[str] = []

    def fetch(self, owner, repo, path, ref, **_kw):
        key = f"{owner}/{repo}/{path}@{ref}"
        self.fetched.append(key)
        if key not in self.remote:
            raise urllib.error.HTTPError(key, 404, "Not Found", None, None)
        return self.remote[key].encode()

    def write(self, rel: str, text: str) -> pathlib.Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        return path

    def check(self, text: str, **kw) -> dict:
        wf = self.write(".github/workflows/caller.yml", text)
        return cli.check_workflows([wf], repo_root=self.root, fetcher=self.fetch, **kw)

    def step(self, uses: str, with_block: str = "") -> str:
        text = f"on: push\njobs:\n  j:\n    steps:\n      - uses: {uses}\n"
        return text + (f"        with:\n{with_block}" if with_block else "")

    def run_cli(self, *args) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cli.main([str(a) for a in args])
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()


class TestTargets(GhaCase):
    def test_reusable_workflow_names_are_case_sensitive(self):
        self.remote["org/ci/.github/workflows/release.yml@v2"] = RELEASE
        res = self.check(
            "jobs:\n  rel:\n    uses: org/ci/.github/workflows/release.yml@v2\n"
            "    with:\n      Branch: main\n      nuget: true\n"
        )
        finding = res["findings"][0]
        self.assertEqual(finding["kind"], "workflow")
        self.assertEqual(finding["unknown_inputs"], ["Branch", "nuget"])
        self.assertEqual(finding["missing_required_inputs"], ["branch"])

    def test_action_names_are_case_insensitive(self):
        self.remote["acme/tool/action.yml@v1"] = NODE_ACTION
        res = self.check(self.step("acme/tool@v1", "          TOKEN: x\n          path: y\n"))
        self.assertEqual((res["mismatch_count"], res["error_count"], res["calls_checked"]), (0, 0, 1))

    def test_docker_builtins_only_allowed_for_docker_actions(self):
        self.remote["acme/docker/action.yml@v1"] = DOCKER_ACTION
        self.remote["acme/node/action.yml@v1"] = NODE_ACTION
        keys = "          args: --x\n          entryPoint: /run.sh\n"
        res = self.check(self.step("acme/docker@v1", keys + "          config-path: c\n"))
        self.assertEqual(res["mismatch_count"], 0)
        res = self.check(self.step("acme/node@v1", keys + "          token: t\n"))
        self.assertEqual(res["findings"][0]["unknown_inputs"], ["args", "entryPoint"])

    def test_subdirectory_action_falls_back_to_action_yaml(self):
        self.remote["acme/mono/tools/lint/action.yaml@v3"] = NODE_ACTION
        res = self.check(self.step("acme/mono/tools/lint@v3"))
        self.assertEqual(res["findings"][0]["missing_required_inputs"], ["token"])
        self.assertEqual(self.fetched, ["acme/mono/tools/lint/action.yml@v3", "acme/mono/tools/lint/action.yaml@v3"])

    def test_only_404_triggers_the_yaml_fallback(self):
        def denied(*args, **_kw):
            self.fetched.append(args[2])
            raise urllib.error.HTTPError("u", 403, "rate limited", None, None)

        wf = self.write("w.yml", self.step("acme/tool@v1"))
        res = cli.check_workflows([wf], repo_root=self.root, fetcher=denied)
        self.assertEqual(self.fetched, ["action.yml"])
        self.assertIn("403", res["errors"][0]["error"])

    def test_local_composite_action_with_yaml_extension(self):
        self.write(".github/actions/setup/action.yaml", COMPOSITE)
        res = self.check(self.step("./.github/actions/setup", "          extra: 1\n"), offline=True)
        self.assertEqual(res["findings"][0]["unknown_inputs"], ["extra"])
        self.assertEqual(res["findings"][0]["missing_required_inputs"], ["token"])

    def test_composite_action_file_is_checked_as_a_caller(self):
        self.write(".github/actions/setup/action.yml", COMPOSITE)
        outer = self.write(
            ".github/actions/outer/action.yml",
            "runs:\n  using: composite\n  steps:\n    - uses: ./.github/actions/setup\n",
        )
        res = cli.check_workflows([outer], repo_root=self.root, fetcher=self.fetch)
        self.assertEqual(res["findings"][0]["missing_required_inputs"], ["token"])

    def test_local_reusable_workflow(self):
        self.write(".github/workflows/release.yml", RELEASE)
        res = self.check("jobs:\n  r:\n    uses: ./.github/workflows/release.yml\n    with: {branch: a, sgn: 1}\n")
        self.assertEqual(res["findings"][0]["kind"], "workflow")
        self.assertEqual(res["findings"][0]["unknown_inputs"], ["sgn"])
        self.assertEqual(res["findings"][0]["missing_required_inputs"], [])

    def test_input_free_workflow_call_spellings(self):
        # v0.1.0 reported these valid targets as "does not declare on.workflow_call".
        for on in ("workflow_call", "[push, workflow_call]", "\n  workflow_call:", "\n  workflow_call: {}"):
            self.write(".github/workflows/t.yml", f"on: {on}\njobs: {{}}\n")
            res = self.check("jobs:\n  r:\n    uses: ./.github/workflows/t.yml\n    with:\n      x: 1\n")
            self.assertEqual(res["errors"], [], on)
            self.assertEqual(res["findings"][0]["unknown_inputs"], ["x"], on)
        self.write(".github/workflows/t.yml", "on: push\njobs: {}\n")
        res = self.check("jobs:\n  r:\n    uses: ./.github/workflows/t.yml\n")
        self.assertIn("workflow_call", res["errors"][0]["error"])

    def test_call_site_and_path_errors_are_reported_not_skipped(self):
        self.write(".github/workflows/release.yml", RELEASE)
        steps = {
            "actions/checkout": "missing @ref",
            "./.github/workflows/release.yml": "action directory",
            "org/ci/.github/workflows/release.yml@v2": "from a job",
            "./../outside": "outside the repository root",
            "./nope": "No action.yml",
        }
        for uses, expected in steps.items():
            res = self.check(self.step(uses))
            self.assertEqual(res["error_count"], 1, uses)
            self.assertIn(expected, res["errors"][0]["error"])
        res = self.check("jobs:\n  r:\n    uses: acme/tool@v1\n")
        self.assertIn("job-level", res["errors"][0]["error"])
        res = self.check(self.step("docker://alpine:3.20", "          args: ls\n"))
        self.assertEqual((res["error_count"], res["calls_checked"]), (0, 0))

    def test_multi_job_workflow_reports_each_call_and_fetches_once(self):
        self.remote["acme/tool/action.yml@v1"] = NODE_ACTION
        self.remote["org/ci/.github/workflows/release.yml@v2"] = RELEASE
        res = self.check(
            "jobs:\n"
            "  a:\n    steps:\n      - run: echo\n      - id: one\n        uses: acme/tool@v1\n"
            "  b:\n    steps:\n      - name: Two\n        uses: acme/tool@v1\n        with: {token: t}\n"
            "      - uses: acme/tool@v1\n        with: {token: t, bad: 1}\n"
            "  c:\n    uses: org/ci/.github/workflows/release.yml@v2\n"
        )
        self.assertEqual(res["calls_checked"], 4)
        self.assertEqual([(f["job"], f["step"]) for f in res["findings"]], [("a", "one"), ("b", "step[1]"), ("c", None)])
        self.assertEqual(len(self.fetched), 2)

    def test_required_input_with_empty_default_is_not_missing(self):
        self.remote["acme/tool/action.yml@v1"] = "inputs:\n  a:\n    required: true\n    default: ''\n  b:\n    required: 'TRUE'\n"
        res = self.check(self.step("acme/tool@v1"))
        self.assertEqual(res["findings"][0]["missing_required_inputs"], ["b"])


class TestUnpinned(GhaCase):
    def test_unpinned_refs(self):
        for uses, ref in (
            ("actions/checkout@v4", "v4"),
            ("actions/checkout@main", "main"),
            ("actions/checkout@" + SHA[:7], SHA[:7]),
            ("actions/checkout@" + SHA, None),
            ("org/ci/.github/workflows/r.yml@release/v2", "release/v2"),
            ("./.github/actions/x", None),
            ("docker://alpine:3.20", None),
        ):
            self.assertEqual(cli.unpinned_ref(uses), ref, uses)

    def test_flag_is_opt_in_and_does_not_change_exit_code(self):
        self.remote["acme/tool/action.yml@main"] = "name: x\n"
        self.assertNotIn("unpinned", self.check(self.step("acme/tool@main")))
        res = self.check(self.step("acme/tool@main"), warn_unpinned=True)
        self.assertEqual((res["unpinned_count"], res["mismatch_count"], res["error_count"]), (1, 0, 0))
        wf = self.root / ".github/workflows/caller.yml"
        with mock.patch.object(cli, "check_workflows", return_value=res):
            code, out, _ = self.run_cli(wf, "--warn-unpinned", "--repo-root", self.root)
        self.assertEqual(code, 0)
        self.assertIn("[UNPINNED]", out)


class TestSarif(GhaCase):
    def sarif(self, res: dict) -> dict:
        doc = cli.to_sarif(res, repo_root=self.root)
        self.assertEqual(doc["version"], "2.1.0")
        self.assertTrue(doc["$schema"].endswith("sarif-2.1.0.json"))
        driver = doc["runs"][0]["tool"]["driver"]
        self.assertEqual((driver["name"], driver["version"]), ("gha-input-check", "0.2.0"))
        for r in doc["runs"][0]["results"]:
            self.assertEqual(driver["rules"][r["ruleIndex"]]["id"], r["ruleId"])
            self.assertIn(r["level"], ("error", "warning", "note"))
            self.assertGreaterEqual(r["locations"][0]["physicalLocation"]["region"]["startLine"], 1)
        return doc

    def places(self, doc: dict) -> list[tuple]:
        out = []
        for r in doc["runs"][0]["results"]:
            loc = r["locations"][0]["physicalLocation"]
            out.append((r["ruleId"], r["level"], loc["artifactLocation"]["uri"], loc["region"]["startLine"]))
        return out

    def test_results_point_at_with_keys_and_uses_line(self):
        self.remote["acme/tool/action.yml@v1"] = NODE_ACTION
        self.remote["org/ci/.github/workflows/release.yml@v2"] = RELEASE
        res = self.check(
            "# comment\non: push\njobs:\n  a:\n    steps:\n"
            "      - uses: acme/tool@v1\n        with:\n          # note\n          path: |\n            x\n            y\n"
            "          bad: 1\n"  # line 12
            "  b:\n    uses: org/ci/.github/workflows/release.yml@v2\n    with:\n      Branch: x\n",
            warn_unpinned=True,
        )
        doc = self.sarif(res)
        uri = ".github/workflows/caller.yml"
        self.assertEqual(self.places(doc), [
            ("unknown-input", "warning", uri, 12),
            ("missing-required-input", "warning", uri, 6),
            ("unknown-input", "error", uri, 16),
            ("missing-required-input", "error", uri, 14),
            ("unpinned-ref", "warning", uri, 6),
            ("unpinned-ref", "warning", uri, 14),
        ])
        region = doc["runs"][0]["results"][0]["locations"][0]["physicalLocation"]["region"]
        self.assertEqual(region, {"startLine": 12, "startColumn": 11, "endLine": 12, "endColumn": 14})

    def test_lines_match_github_with_bom_crlf_and_unicode_separators(self):
        self.remote["acme/tool/action.yml@v1"] = "name: x\n"
        text = "\ufeff# a\u2028# b\u0085# c\r\n" + self.step("acme/tool@v1", "          bad: 1\n").replace("\n", "\r\n")
        self.assertEqual(self.places(self.sarif(self.check(text)))[0][3], 8)

    def test_flow_mapping_keys_on_one_line_become_one_result(self):
        self.remote["acme/tool/action.yml@v1"] = "name: x\n"
        doc = self.sarif(self.check("jobs:\n  a:\n    steps:\n      - uses: acme/tool@v1\n        with: {zz: 1, aa: 2}\n"))
        self.assertEqual(len(self.places(doc)), 1)
        self.assertIn("'zz', 'aa'", doc["runs"][0]["results"][0]["message"]["text"])

    def test_yaml_syntax_error_has_a_line(self):
        doc = self.sarif(self.check("jobs:\n  a:\n    x: [1, 2\n  b: }\n"))
        rule, _, _, line = self.places(doc)[0]
        self.assertEqual(rule, "unresolved-target")
        self.assertGreaterEqual(line, 3)

    def test_uri_is_repo_relative_from_any_working_directory(self):
        self.write("act/action.yml", COMPOSITE)
        wf = self.write(".github/workflows/my flow.yml", self.step("./act"))
        self.addCleanup(os.chdir, os.getcwd())
        for cwd, arg, root in (
            (self.root, "./.github/workflows", "."),
            (self.root / "act", "../.github/workflows/my flow.yml", ".."),
            (self.root / "act", wf, self.root),
        ):
            os.chdir(cwd)
            code, out, err = self.run_cli(arg, "--repo-root", root, "--offline", "--sarif", "-")
            self.assertEqual(code, 1)
            self.assertEqual(self.places(json.loads(out))[0][2], ".github/workflows/my%20flow.yml")
            self.assertIn("[MISMATCH]", err)

    def test_symlinked_workflow_is_reported_at_its_real_path(self):
        self.write("act/action.yml", COMPOSITE)
        real = self.write("ci/real.yml", self.step("./act"))
        link = self.root / "link.yml"
        try:
            link.symlink_to(real)
        except OSError:
            self.skipTest("symlinks are not available")
        doc = self.sarif(cli.check_workflows([link], repo_root=self.root, offline=True))
        self.assertEqual(self.places(doc)[0][2], "ci/real.yml")
        base = doc["runs"][0]["originalUriBaseIds"]["%SRCROOT%"]["uri"]
        self.assertEqual(base, self.root.as_uri() + "/")

    def test_file_output_is_written_on_clean_runs_and_with_json(self):
        self.write("act/action.yml", COMPOSITE)
        wf = self.write("w.yml", self.step("./act", "          token: t\n"))
        dest = self.root / "out" / "r.sarif"
        code, out, _ = self.run_cli(wf, "--repo-root", self.root, "--json", "--sarif", dest)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["calls_checked"], 1)
        self.assertEqual(json.loads(dest.read_text(encoding="utf-8"))["runs"][0]["results"], [])

    def test_usage_errors_exit_2(self):
        wf = self.write("w.yml", "jobs: {}\n")
        self.assertEqual(self.run_cli(wf, "--json", "--sarif", "-")[0], 2)
        self.assertEqual(self.run_cli(self.root / "missing")[0], 2)


if __name__ == "__main__":
    unittest.main()
