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
    def test_reusable_workflow_names_are_case_insensitive(self):
        # v0.2.0 compared exactly and reported `Branch` as unknown plus `branch` as missing.
        self.remote["org/ci/.github/workflows/release.yml@v2"] = RELEASE
        res = self.check(
            "jobs:\n  rel:\n    uses: org/ci/.github/workflows/release.yml@v2\n"
            "    with:\n      Branch: main\n      nuget: true\n"
        )
        finding = res["findings"][0]
        self.assertEqual(finding["kind"], "workflow")
        self.assertEqual(finding["unknown_inputs"], ["nuget"])
        self.assertEqual(finding["missing_required_inputs"], [])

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
            "./nope": "No action.yml",
        }
        for uses, expected in steps.items():
            res = self.check(self.step(uses))
            self.assertEqual(res["error_count"], 1, uses)
            self.assertIn(expected, res["errors"][0]["error"])
        res = self.check("jobs:\n  r:\n    uses: acme/tool@v1\n")
        self.assertIn("job-level", res["errors"][0]["error"])
        res = self.check("jobs:\n  r:\n    uses: ./../outside.yml\n")
        self.assertIn("outside the repository root", res["errors"][0]["error"])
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


class TestV030(GhaCase):
    """Behaviour added in v0.3.0 after the 81-repository corpus audit."""

    def test_self_repository_references_resolve_like_local_ones(self):
        self.write(".github/actions/setup/action.yml", COMPOSITE)
        self.write("action.yml", NODE_ACTION)
        self.write(".github/workflows/release.yml", RELEASE)
        res = self.check(
            "jobs:\n"
            "  a:\n    steps:\n"
            "      - uses: $/.github/actions/setup\n        with: {token: t, extra: 1}\n"
            "      - uses: $/\n        with: {token: t, path: p}\n"
            "  b:\n    uses: $/.github/workflows/release.yml\n    with: {branch: main, sign: true, nuget: 1}\n",
            warn_unpinned=True,
        )
        self.assertEqual((res["calls_checked"], res["error_count"], res["unpinned_count"]), (3, 0, 0))
        self.assertEqual([(f["uses"], f["unknown_inputs"]) for f in res["findings"]], [
            ("$/.github/actions/setup", ["extra"]), ("$/.github/workflows/release.yml", ["nuget"])])
        self.assertEqual(self.fetched, [])

    def test_malformed_self_repository_references_are_errors(self):
        self.write(".github/actions/setup/action.yml", COMPOSITE)
        for uses, expected in {
            "$/.github/actions/setup@v1": "cannot have an @ref",
            "$/../elsewhere": "outside the repository root",
            "$/.github/actions/nope": "No action.yml",
        }.items():
            res = self.check(self.step(uses))
            self.assertEqual((res["error_count"], res["skipped_count"]), (1, 0), uses)
            self.assertIn(expected, res["errors"][0]["error"])

    def test_lenient_required_turns_action_required_into_an_advisory(self):
        self.write("act/action.yml", NODE_ACTION)
        wf = self.write(".github/workflows/caller.yml", self.step("./act"))
        res = self.check(self.step("./act"), offline=True)  # default: a mismatch, as in v0.2.0
        self.assertEqual((res["mismatch_count"], res["advisory_count"]), (1, 0))
        self.assertEqual(res["findings"][0]["missing_required_inputs"], ["token"])
        res = self.check(self.step("./act"), offline=True, lenient_required=True)
        self.assertEqual((res["mismatch_count"], res["advisory_count"]), (0, 1))
        self.assertEqual((res["advisories"][0]["rule"], res["advisories"][0]["inputs"]), ("missing-required-input", ["token"]))
        note = cli.to_sarif(res, repo_root=self.root)["runs"][0]["results"][0]
        self.assertEqual((note["ruleId"], note["level"]), ("missing-required-input", "note"))
        code, out, _ = self.run_cli(wf, "--repo-root", self.root, "--offline")
        self.assertEqual(code, 1)
        self.assertIn("[MISMATCH]", out)
        code, out, _ = self.run_cli(wf, "--repo-root", self.root, "--offline", "--lenient-required")
        self.assertEqual(code, 0)
        self.assertIn("[ADVISORY]", out)
        self.assertNotIn("[MISMATCH]", out)

    def test_lenient_required_still_fails_on_unknown_inputs_and_workflows(self):
        self.remote["acme/tool/action.yml@v1"] = NODE_ACTION
        self.remote["org/ci/.github/workflows/release.yml@v2"] = RELEASE
        res = self.check(self.step("acme/tool@v1", "          tokn: t\n"), lenient_required=True)
        self.assertEqual((res["mismatch_count"], res["advisory_count"]), (1, 1))
        self.assertEqual(res["findings"][0]["unknown_inputs"], ["tokn"])
        self.assertEqual(res["findings"][0]["missing_required_inputs"], [])
        res = self.check("jobs:\n  c:\n    uses: org/ci/.github/workflows/release.yml@v2\n", lenient_required=True)
        self.assertEqual(res["findings"][0]["missing_required_inputs"], ["branch"])  # the platform enforces these

    def test_required_workflow_input_with_default_is_an_advisory(self):
        self.write(".github/workflows/release.yml", RELEASE)
        res = self.check("jobs:\n  r:\n    uses: ./.github/workflows/release.yml\n    with: {branch: a}\n")
        self.assertEqual((res["mismatch_count"], res["advisory_count"]), (0, 1))
        self.assertEqual((res["advisories"][0]["rule"], res["advisories"][0]["inputs"]), ("required-input-with-default", ["sign"]))
        doc = cli.to_sarif(res, repo_root=self.root)
        result = doc["runs"][0]["results"][0]
        self.assertEqual((result["ruleId"], result["level"]), ("required-input-with-default", "note"))
        self.assertEqual(doc["runs"][0]["tool"]["driver"]["rules"][result["ruleIndex"]]["id"], result["ruleId"])
        res = self.check("jobs:\n  r:\n    uses: ./.github/workflows/release.yml\n    with: {branch: a, SIGN: true}\n")
        self.assertEqual((res["mismatch_count"], res["advisory_count"]), (0, 0))
        res = self.check("jobs:\n  r:\n    uses: ./.github/workflows/release.yml\n")
        self.assertEqual(res["findings"][0]["missing_required_inputs"], ["branch"])

    def test_run_time_checkout_paths(self):
        self.write(".github/actions/setup/action.yml", COMPOSITE)
        self.write("tools/.keep", "")
        job = "on: push\njobs:\n  j:\n    steps:\n"
        same = job + "      - uses: actions/checkout@v4\n        with: {path: src}\n      - uses: ./src/.github/actions/setup\n        with: {token: t, extra: 1}\n"
        res = self.check(same)  # same repository checked out into ./src: re-rooted and really checked
        self.assertEqual((res["calls_checked"], res["error_count"], res["skipped_count"]), (2 - 1, 1, 0))
        self.assertEqual(res["findings"][0]["unknown_inputs"], ["extra"])
        other = job + "      - uses: actions/checkout@v4\n        with: {repository: org/x, path: ./ext}\n      - uses: ./ext/build\n"
        res = self.check(other)
        self.assertEqual((res["error_count"], res["skipped_count"]), (1, 1))  # the error is actions/checkout itself
        self.assertIn("creates './ext' at run time", res["skipped"][0]["reason"])
        res = self.check(self.step("./../action/init"))
        self.assertEqual((res["error_count"], res["skipped_count"], res["calls_checked"]), (0, 1, 0))
        for uses in ("./nope", "./.github/actions/typo", "./tools/missing"):  # nothing creates these
            res = self.check(self.step(uses))
            self.assertEqual((res["error_count"], res["skipped_count"]), (1, 0), uses)
        later = job + "      - uses: ./ext/build\n      - uses: actions/checkout@v4\n        with: {repository: org/x, path: ext}\n"
        res = self.check(later)  # the checkout comes after the call, so it cannot explain it
        self.assertEqual(res["skipped_count"], 0)
        self.assertEqual(sum("No action.yml" in e["error"] for e in res["errors"]), 1)

    def test_aliased_uses_is_reported_at_the_call_site(self):
        self.remote["acme/tool/action.yml@v1"] = NODE_ACTION
        res = self.check(
            "on: push\n"
            "env:\n"
            "  _A: &tool acme/tool@v1\n"       # line 3: anchor definition
            "jobs:\n"
            "  a:\n"
            "    steps:\n"
            "      - uses: *tool\n"            # line 7: call site
            "        with: {bad: 1}\n"
            "  b:\n"
            "    steps: &shared\n"
            "      - uses: acme/tool@v1\n"     # line 11
            "        with:\n"
            "          worse: 1\n"            # line 13
            "  c:\n"
            "    steps: *shared\n",
            warn_unpinned=True,
        )
        self.assertEqual([f["region"]["startLine"] for f in res["findings"]], [7, 11, 11])
        self.assertEqual([u["region"]["startLine"] for u in res["unpinned"]], [7, 11, 11])
        doc = cli.to_sarif(res, repo_root=self.root)
        lines = sorted((r["ruleId"], r["locations"][0]["physicalLocation"]["region"]["startLine"])
                       for r in doc["runs"][0]["results"])
        # jobs b and c share the same lines through the alias: one result each, not two
        self.assertEqual(lines, [("missing-required-input", 7), ("missing-required-input", 11),
                                 ("unknown-input", 8), ("unknown-input", 13),
                                 ("unpinned-ref", 7), ("unpinned-ref", 11)])

    def test_remote_action_with_only_a_dockerfile(self):
        self.remote["acme/box/Dockerfile@v1"] = "FROM alpine\n"
        res = self.check(self.step("acme/box@v1", "          args: ls\n          other: 1\n"))
        self.assertEqual((res["error_count"], res["calls_checked"]), (0, 1))
        self.assertEqual(res["findings"][0]["unknown_inputs"], ["other"])
        self.assertEqual(self.fetched, ["acme/box/action.yml@v1", "acme/box/action.yaml@v1", "acme/box/Dockerfile@v1"])
        res = self.check(self.step("acme/none@v1"))
        self.assertIn("Could not fetch action.yml/action.yaml", res["errors"][0]["error"])

    def _cached(self, ref: str, age_hours: float) -> pathlib.Path:
        cache = self.root / "cache"
        cache.mkdir(exist_ok=True)
        cp = cache / cli._cache_key("acme", "tool", "action.yml", ref)
        cp.write_text("inputs: {old: {}}\n", encoding="utf-8")
        old = cp.stat().st_mtime - age_hours * 3600
        os.utime(cp, (old, old))
        return cache

    def test_cached_moving_ref_expires_but_a_sha_does_not(self):
        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        calls = []

        def urlopen(req, timeout=0):
            calls.append(req.full_url)
            return Resp(b"inputs: {new: {}}\n")

        with mock.patch.object(cli.urllib.request, "urlopen", urlopen):
            cache = self._cached("v1", 48)
            notes: list = []
            fresh = cli.fetch_remote_file("acme", "tool", "action.yml", "v1", cache_dir=cache, max_age_hours=24, notes=notes)
            self.assertIn(b"new", fresh)
            self.assertEqual((len(calls), notes), (1, []))
            again = cli.fetch_remote_file("acme", "tool", "action.yml", "v1", cache_dir=cache, max_age_hours=24)
            self.assertIn(b"new", again)  # rewritten cache entry is fresh again
            self.assertEqual(len(calls), 1)
            cache = self._cached(SHA, 48)
            self.assertIn(b"old", cli.fetch_remote_file("acme", "tool", "action.yml", SHA, cache_dir=cache, max_age_hours=24))
            cache = self._cached("v2", 48)
            self.assertIn(b"old", cli.fetch_remote_file("acme", "tool", "action.yml", "v2", cache_dir=cache, max_age_hours=None))
            self.assertEqual(len(calls), 1)

    def test_stale_cache_is_used_with_a_notice_when_it_cannot_be_refreshed(self):
        cache = self._cached("v1", 72)
        wf = self.write(".github/workflows/caller.yml", self.step("acme/tool@v1", "          old: 1\n"))
        res = cli.check_workflows([wf], repo_root=self.root, cache_dir=cache, offline=True)
        self.assertEqual((res["mismatch_count"], res["error_count"]), (0, 0))
        self.assertEqual((res["stale_cache"][0]["target"], res["stale_cache"][0]["reason"]), ("acme/tool/action.yml@v1", "offline"))
        self.assertGreaterEqual(res["stale_cache"][0]["age_hours"], 71.9)
        code, out, _ = self.run_cli(wf, "--repo-root", self.root, "--cache-dir", cache, "--offline")
        self.assertEqual(code, 0)
        self.assertIn("[STALE-CACHE] acme/tool/action.yml@v1", out)
        code, out, _ = self.run_cli(wf, "--repo-root", self.root, "--cache-dir", cache, "--offline", "--cache-max-age", "-1")
        self.assertNotIn("[STALE-CACHE]", out)

        def down(req, timeout=0):
            raise urllib.error.URLError("no route")

        def gone(req, timeout=0):
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", None, None)

        notes: list = []
        with mock.patch.object(cli.urllib.request, "urlopen", down):
            data = cli.fetch_remote_file("acme", "tool", "action.yml", "v1", cache_dir=cache, max_age_hours=24, notes=notes)
        self.assertIn(b"old", data)
        self.assertIn("refresh failed", notes[0]["reason"])
        with mock.patch.object(cli.urllib.request, "urlopen", gone):
            with self.assertRaises(urllib.error.HTTPError):  # a deleted tag must not hide behind the cache
                cli.fetch_remote_file("acme", "tool", "action.yml", "v1", cache_dir=cache, max_age_hours=24)

    def test_json_result_keeps_v020_keys(self):
        self.remote["acme/tool/action.yml@v1"] = NODE_ACTION
        res = self.check(self.step("acme/tool@v1", "          bad: 1\n"), warn_unpinned=True)
        for key in ("files_checked", "calls_checked", "mismatch_count", "error_count", "findings", "errors",
                    "unpinned_count", "unpinned"):
            self.assertIn(key, res)
        self.assertEqual(set(res["findings"][0]), {"workflow", "job", "step", "uses", "region", "kind",
                                                   "unknown_inputs", "missing_required_inputs", "unknown_input_regions"})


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
        self.assertEqual((driver["name"], driver["version"]), ("gha-input-check", "0.4.0"))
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
        # `Branch` satisfies `branch` (case-insensitive since v0.3.0), so job b is clean; job c is not.
        self.assertEqual([f["job"] for f in res["findings"]], ["a"])
        res = self.check(
            "# comment\non: push\njobs:\n  a:\n    steps:\n"
            "      - uses: acme/tool@v1\n        with:\n          # note\n          path: |\n            x\n            y\n"
            "          bad: 1\n"  # line 12
            "  b:\n    uses: org/ci/.github/workflows/release.yml@v2\n    with:\n      nuget: x\n",
            warn_unpinned=True,
        )
        doc = self.sarif(res)
        uri = ".github/workflows/caller.yml"
        self.assertEqual(self.places(doc), [
            ("unknown-input", "warning", uri, 12),
            ("missing-required-input", "warning", uri, 6),
            ("unknown-input", "error", uri, 16),
            ("missing-required-input", "error", uri, 14),
            ("required-input-with-default", "note", uri, 14),  # `sign` is required with a default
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


# --------------------------------------------------------------------------- v0.4.0: secrets contract

LOCAL = "./.github/workflows/t.yml"
SECRET_TARGET = """on:
  workflow_call:
    inputs:
      env: {type: string, required: false}
    secrets:
      NPM_TOKEN:
        required: true
      SLACK_URL:
        required: false
      bare:
jobs: {}
"""


class TestSecretsContract(GhaCase):
    """`secrets:` of a job that calls a reusable workflow, against on.workflow_call.secrets (v0.4.0)."""

    def call(self, secrets: str = "", target: str = SECRET_TARGET, uses: str = LOCAL, **kw) -> dict:
        self.write(".github/workflows/t.yml", target)
        return self.check(f"on: push\njobs:\n  rel:\n    uses: {uses}\n{secrets}", **kw)

    def secret_keys(self, res: dict) -> list[str]:
        return sorted(
            [f"{f['job']}:unknown_secret:{k}" for f in res["secret_findings"] for k in f["unknown_secrets"]]
            + [f"{f['job']}:missing_required_secret:{k}" for f in res["secret_findings"]
               for k in f["missing_required_secrets"]])

    def test_unknown_secret_is_reported_with_its_line(self):
        res = self.call("    secrets:\n      NPM_TOKEN: ${{ secrets.NPM_TOKEN }}\n      NPM_TOKN: x\n")
        self.assertEqual((res["secret_mismatch_count"], res["mismatch_count"], res["error_count"]), (1, 0, 0))
        finding = res["secret_findings"][0]
        self.assertEqual(set(finding), {"workflow", "job", "step", "uses", "region", "kind", "unknown_secrets",
                                        "missing_required_secrets", "unknown_secret_regions"})
        self.assertEqual((finding["kind"], finding["job"], finding["step"]), ("workflow", "rel", None))
        self.assertEqual((finding["unknown_secrets"], finding["missing_required_secrets"]), (["NPM_TOKN"], []))
        self.assertEqual(finding["unknown_secret_regions"]["NPM_TOKN"]["startLine"], 7)
        self.assertEqual(finding["region"]["startLine"], 4)  # the `uses:` line

    def test_missing_required_secret_is_reported(self):
        for secrets in ("", "    secrets:\n      SLACK_URL: x\n"):
            res = self.call(secrets)
            self.assertEqual(self.secret_keys(res), ["rel:missing_required_secret:NPM_TOKEN"], secrets)
            self.assertEqual(res["secret_findings"][0]["unknown_secret_regions"], {})

    def test_secrets_inherit_is_never_reported(self):
        for secrets in ("    secrets: inherit\n", "    secrets: 'inherit'\n", '    secrets: "inherit"\n'):
            res = self.call(secrets)
            self.assertEqual((res["secret_mismatch_count"], res["secret_error_count"]), (0, 0), secrets)
            self.assertEqual(res["secret_calls"]["inherit"], 1)
        # also when the target declares no secrets at all
        res = self.call("    secrets: inherit\n", target="on: workflow_call\njobs: {}\n")
        self.assertEqual((res["secret_mismatch_count"], res["calls_checked"]), (0, 1))

    def test_secret_names_are_case_insensitive(self):
        res = self.call("    secrets:\n      npm_token: x\n      Slack_Url: y\n      BARE: z\n")
        self.assertEqual(res["secret_findings"], [])
        res = self.call("    secrets:\n      DEPLOY_KEY: x\n",
                        target="on:\n  workflow_call:\n    secrets:\n      deploy_key: {required: true}\njobs: {}\n")
        self.assertEqual(res["secret_findings"], [])
        # unknown names keep the caller's spelling, missing names the target's
        res = self.call("    secrets:\n      Typo_Key: x\n",
                        target="on:\n  workflow_call:\n    secrets:\n      Deploy_Key: {required: true}\njobs: {}\n")
        self.assertEqual(self.secret_keys(res), ["rel:missing_required_secret:Deploy_Key", "rel:unknown_secret:Typo_Key"])

    def test_empty_secrets_means_nothing_is_passed(self):
        for secrets in ("    secrets:\n", "    secrets: {}\n", "    secrets: ~\n", "    secrets: null\n"):
            res = self.call(secrets)
            self.assertEqual(self.secret_keys(res), ["rel:missing_required_secret:NPM_TOKEN"], secrets)
            self.assertEqual(res["secret_error_count"], 0)
        res = self.call("    secrets:\n", target="on:\n  workflow_call:\n    secrets:\n      OPT: {required: false}\njobs: {}\n")
        self.assertEqual(res["secret_findings"], [])

    def test_yaml_aliases_in_secrets(self):
        self.write(".github/workflows/t.yml", SECRET_TARGET)
        res = self.check(
            "on: push\nenv:\n  _I: &inh inherit\njobs:\n"
            f"  a:\n    uses: {LOCAL}\n    secrets: &s\n      NPM_TOKEN: x\n      EXTRA: y\n"
            f"  b:\n    uses: {LOCAL}\n    secrets: *s\n"
            f"  c:\n    uses: {LOCAL}\n    secrets: *inh\n"
        )
        self.assertEqual(self.secret_keys(res), ["a:unknown_secret:EXTRA", "b:unknown_secret:EXTRA"])
        self.assertEqual([f["unknown_secret_regions"]["EXTRA"]["startLine"] for f in res["secret_findings"]], [9, 9])
        self.assertEqual([f["region"]["startLine"] for f in res["secret_findings"]], [6, 11])
        self.assertEqual(res["secret_calls"]["inherit"], 1)
        # SARIF: the two alias uses point at the same key line and collapse into one result
        results = cli.to_sarif(res, repo_root=self.root)["runs"][0]["results"]
        self.assertEqual([r["ruleId"] for r in results], ["unknown-secret"])

    def test_target_without_declared_secrets(self):
        for target in ("on: workflow_call\njobs: {}\n", "on: [push, workflow_call]\njobs: {}\n",
                       "on:\n  workflow_call:\njobs: {}\n",
                       "on:\n  workflow_call:\n    inputs:\n      env: {type: string}\njobs: {}\n"):
            res = self.call("    secrets:\n      TOKEN: x\n", target=target)
            self.assertEqual(self.secret_keys(res), ["rel:unknown_secret:TOKEN"], target)
            self.assertEqual(self.secret_keys(self.call("", target=target)), [], target)

    def test_declared_secret_without_required_true_is_optional(self):
        target = ("on:\n  workflow_call:\n    secrets:\n      A:\n      B: {}\n      C: {description: d}\n"
                  "      D: {required: false}\n      E: {required: 'true'}\n      F: {required: True}\n"
                  "      G: {required: yes}\njobs: {}\n")
        res = self.call("", target=target)
        self.assertEqual(self.secret_keys(res), ["rel:missing_required_secret:E", "rel:missing_required_secret:F"])
        self.assertEqual((res["secret_calls"]["names_declared"], res["secret_calls"]["names_required"]), (7, 2))

    def test_actions_and_steps_have_no_secrets_contract(self):
        self.remote["acme/tool/action.yml@v1"] = NODE_ACTION
        self.write(".github/actions/a/action.yml", COMPOSITE)
        res = self.check(
            "on: push\njobs:\n  j:\n    secrets:\n      X: y\n    steps:\n"
            "      - uses: acme/tool@v1\n        with: {token: t}\n        secrets: {X: y}\n"
            "      - uses: ./.github/actions/a\n        with: {token: t}\n"
        )
        self.assertEqual((res["calls_checked"], res["mismatch_count"], res["error_count"]), (2, 0, 0))
        self.assertEqual((res["secret_findings"], res["secret_errors"]), ([], []))
        self.assertEqual(res["secret_calls"]["workflow_calls"], 0)

    def test_remote_reusable_workflow_secrets(self):
        self.remote[f"org/ci/.github/workflows/release.yml@{SHA}"] = SECRET_TARGET
        res = self.check(
            f"jobs:\n  rel:\n    uses: org/ci/.github/workflows/release.yml@{SHA}\n"
            "    secrets:\n      SLACK_URL: x\n      GH_PAT: y\n"
        )
        self.assertEqual(self.secret_keys(res), ["rel:missing_required_secret:NPM_TOKEN", "rel:unknown_secret:GH_PAT"])
        self.assertEqual(res["secret_findings"][0]["uses"], f"org/ci/.github/workflows/release.yml@{SHA}")

    def test_with_findings_are_separate_and_unchanged(self):
        secrets = "    with:\n      bogus: 1\n    secrets:\n      NOPE: x\n"
        res = self.call(secrets)
        off = self.call(secrets, check_secrets=False)
        for key in ("files_checked", "calls_checked", "mismatch_count", "error_count", "advisory_count",
                    "skipped_count", "findings", "errors", "advisories", "skipped"):
            self.assertEqual(res[key], off[key], key)
        self.assertEqual(set(res["findings"][0]), {"workflow", "job", "step", "uses", "region", "kind",
                                                   "unknown_inputs", "missing_required_inputs", "unknown_input_regions"})
        self.assertEqual(res["findings"][0]["unknown_inputs"], ["bogus"])
        self.assertEqual(self.secret_keys(res), ["rel:missing_required_secret:NPM_TOKEN", "rel:unknown_secret:NOPE"])
        for key in ("secret_mismatch_count", "secret_error_count", "secret_findings", "secret_errors", "secret_calls"):
            self.assertIn(key, res)
            self.assertNotIn(key, off)

    def test_unreadable_secrets_value_is_a_secret_error(self):
        for secrets in ("    secrets: all\n", "    secrets: [NPM_TOKEN]\n", "    secrets: Inherit\n"):
            res = self.call("    with:\n      bogus: 1\n" + secrets)
            self.assertEqual((res["secret_error_count"], res["secret_mismatch_count"]), (1, 0), secrets)
            self.assertIn("neither a mapping nor `inherit`", res["secret_errors"][0]["error"])
            self.assertEqual(res["secret_errors"][0]["region"]["startLine"], 7)  # the `secrets` key
            # the `with:` comparison of the same call is not disturbed
            self.assertEqual((res["mismatch_count"], res["error_count"], res["calls_checked"]), (1, 0, 1))

    def test_unresolved_target_gives_no_secret_findings(self):
        res = self.check("jobs:\n  rel:\n    uses: org/ci/.github/workflows/gone.yml@v1\n    secrets:\n      X: y\n")
        self.assertEqual((res["error_count"], res["secret_mismatch_count"], res["secret_error_count"]), (1, 0, 0))
        self.assertEqual(res["secret_calls"]["workflow_calls"], 0)

    def test_sarif_secret_rules_are_appended(self):
        res = self.call("    secrets:\n      NOPE: s3cr3t-value\n      Nope2: y\n")
        doc = cli.to_sarif(res, repo_root=self.root)
        rules = [r["id"] for r in doc["runs"][0]["tool"]["driver"]["rules"]]
        self.assertEqual(rules, ["unknown-input", "missing-required-input", "unresolved-target", "unpinned-ref",
                                 "required-input-with-default", "unknown-secret", "missing-required-secret"])
        results = doc["runs"][0]["results"]
        self.assertEqual([(r["ruleId"], r["ruleIndex"], r["level"]) for r in results], [
            ("unknown-secret", 5, "error"), ("unknown-secret", 5, "error"), ("missing-required-secret", 6, "error")])
        self.assertEqual([r["locations"][0]["physicalLocation"]["region"]["startLine"] for r in results], [6, 7, 4])
        self.assertIn("'NOPE'", results[0]["message"]["text"])
        self.assertIn("'NPM_TOKEN'", results[2]["message"]["text"])
        self.assertEqual(results[0]["locations"][0]["physicalLocation"]["artifactLocation"],
                         {"uri": ".github/workflows/caller.yml", "uriBaseId": "%SRCROOT%"})
        self.assertNotIn("s3cr3t-value", json.dumps(doc) + json.dumps(res))  # names only, never values

    def test_cli_exit_code_text_and_no_secrets_flag(self):
        self.write(".github/workflows/t.yml", SECRET_TARGET)
        wf = self.write(".github/workflows/caller.yml",
                        f"on: push\njobs:\n  rel:\n    uses: {LOCAL}\n    secrets:\n      NOPE: x\n")
        code, out, _ = self.run_cli(wf, "--repo-root", self.root)
        self.assertEqual(code, 1)
        self.assertIn("0 mismatch(es), 0 fetch/parse error(s)", out)  # the v0.3.0 line counts `with:` only
        self.assertIn("Secrets passed to reusable workflows: 1 mismatch(es)", out)
        self.assertIn("[SECRET-MISMATCH]", out)
        self.assertIn("unknown_secret=NOPE (line 6); missing_required_secret=NPM_TOKEN", out)
        code, out, _ = self.run_cli(wf, "--repo-root", self.root, "--no-secrets")
        self.assertEqual(code, 0)
        self.assertNotIn("SECRET", out)
        code, out, _ = self.run_cli(wf, "--repo-root", self.root, "--no-secrets", "--json")
        self.assertNotIn("secret_findings", json.loads(out))
        # a clean call prints nothing new and exits 0
        wf.write_text(f"on: push\njobs:\n  rel:\n    uses: {LOCAL}\n    secrets: inherit\n", encoding="utf-8")
        code, out, _ = self.run_cli(wf, "--repo-root", self.root)
        self.assertEqual((code, out.count("\n")), (0, 1))

    def test_version_is_0_4_0(self):
        self.assertEqual(cli.__version__, "0.4.0")
        code, out, _ = self.run_cli("--version")
        self.assertEqual((code, out.strip().split()[-1]), (0, "0.4.0"))

    def test_shared_case_table(self):
        """The same table drives check.test.mjs, so both engines are held to one expectation."""
        table = json.loads((pathlib.Path(__file__).resolve().parent / "secrets_cases.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(table["cases"]), 30)
        for case in table["cases"]:
            self.write(".github/workflows/t.yml", case["target"])
            res = self.check(case["caller"])
            self.assertEqual(self.secret_keys(res), case["expect"], case["id"])
            self.assertEqual(res["secret_error_count"], 1 if case.get("unreadable") else 0, case["id"])
            self.assertEqual(res["error_count"], 0, case["id"])
            if "inputs_expect" in case:
                got = sorted([f"{f['job']}:unknown:{k}" for f in res["findings"] for k in f["unknown_inputs"]]
                             + [f"{f['job']}:missing:{k}" for f in res["findings"] for k in f["missing_required_inputs"]])
                self.assertEqual(got, case["inputs_expect"], case["id"])
            else:
                self.assertEqual(res["findings"], [], case["id"])


if __name__ == "__main__":
    unittest.main()
