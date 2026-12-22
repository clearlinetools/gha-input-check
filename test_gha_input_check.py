#!/usr/bin/env python3
"""Unit tests for gha_input_check.py (offline, deterministic)."""
from __future__ import annotations

import pathlib
import tempfile
import unittest

import gha_input_check as cli


class TestGhaInputCheck(unittest.TestCase):
    def test_remote_reusable_workflow_exact_case_and_unknown(self):
        remote_store = {
            ("org", "ci", ".github/workflows/release.yml", "v2"): b"""
on:
  workflow_call:
    inputs:
      branch:
        type: string
        required: true
      sign:
        type: boolean
        required: true
        default: false
jobs:
  build:
    runs-on: ubuntu-latest
    steps: []
"""
        }

        def fake_fetch(owner, repo, path, ref, **_kw):
            key = (owner, repo, path, ref)
            if key not in remote_store:
                raise FileNotFoundError(key)
            return remote_store[key]

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            wf = root / "caller.yml"
            wf.write_text(
                """
on: [push]
jobs:
  rel:
    uses: org/ci/.github/workflows/release.yml@v2
    with:
      Branch: main
      nuget: true
""",
                encoding="utf-8",
            )
            res = cli.check_workflows([wf], repo_root=root, fetcher=fake_fetch)
            self.assertEqual(res["calls_checked"], 1)
            self.assertEqual(res["mismatch_count"], 1)
            finding = res["findings"][0]
            self.assertEqual(finding["kind"], "workflow")
            self.assertEqual(finding["unknown_inputs"], ["Branch", "nuget"])
            self.assertEqual(finding["missing_required_inputs"], ["branch"])

    def test_remote_action_case_insensitive_and_docker_builtins(self):
        remote_store = {
            ("acme", "tool", "action.yml", "deadbeef"): b"""
name: Docker Tool
inputs:
  config-path:
    required: true
runs:
  using: docker
  image: Dockerfile
"""
        }

        def fake_fetch(owner, repo, path, ref, **_kw):
            key = (owner, repo, path, ref)
            if key not in remote_store:
                raise FileNotFoundError(key)
            return remote_store[key]

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            wf = root / "ci.yml"
            wf.write_text(
                """
on: [push]
jobs:
  run:
    runs-on: ubuntu-latest
    steps:
      - name: Run tool
        uses: acme/tool@deadbeef
        with:
          CONFIG-PATH: ./cfg.json
          args: --check
""",
                encoding="utf-8",
            )
            res = cli.check_workflows([wf], repo_root=root, fetcher=fake_fetch)
            self.assertEqual(res["calls_checked"], 1)
            self.assertEqual(res["mismatch_count"], 0)
            self.assertEqual(res["error_count"], 0)

    def test_local_action_missing_required(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "my-act").mkdir()
            (root / "my-act" / "action.yaml").write_text(
                "name: Local\ninputs:\n  token:\n    required: true\nruns:\n  using: composite\n  steps: []\n",
                encoding="utf-8",
            )
            wf = root / "w.yml"
            wf.write_text(
                "on: [push]\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: ./my-act\n        with:\n          extra: 1\n",
                encoding="utf-8",
            )
            res = cli.check_workflows([wf], repo_root=root, offline=True)
            self.assertEqual(res["mismatch_count"], 1)
            self.assertEqual(res["findings"][0]["unknown_inputs"], ["extra"])
            self.assertEqual(res["findings"][0]["missing_required_inputs"], ["token"])


if __name__ == "__main__":
    unittest.main()
