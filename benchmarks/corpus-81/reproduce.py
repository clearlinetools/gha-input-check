#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Re-run gha-input-check on the 81-repository corpus and compare with the recorded numbers.

    python3 reproduce.py                  # all 81 repositories
    python3 reproduce.py --limit 5        # the first 5 in manifest.json
    python3 reproduce.py --repos psf/requests,astral-sh/uv
    # v0.4.0 runs with --no-secrets to compare inputs against the v0.3.0 record.
    python3 reproduce.py --tool-ref v0.2.0   # the version that reported 368 errors

What it does:
  1. Downloads every file listed in manifest.json from raw.githubusercontent.com at its pinned
     40-character commit and checks size and SHA-256. Nothing is cloned and no token is used.
  2. Runs gha_input_check.py once per repository (as a subprocess, with GITHUB_TOKEN and GH_TOKEN
     removed from the environment), the same way you would run it on your own checkout.
  3. Compares files, calls, mismatches, errors, skipped calls, the exit code and the list of
     mismatches with summary.json, which records the run of 2026-12-22.
  4. For repositories that differ, lists the remote `uses:` targets whose bytes changed since
     2026-12-22 (tags and branches move; commits do not).

Needs Python 3.9+ and PyYAML (the checker imports it). Standard library only otherwise.
Exit code: 0 = every selected repository matches the record, 1 = at least one differs,
2 = a corpus file could not be downloaded or failed its SHA-256 check.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
TOOL_URL = "https://raw.githubusercontent.com/clearlinetools/gha-input-check/{ref}/gha_input_check.py"
USER_AGENT = "gha-input-check-corpus-81"
FULL_SHA = re.compile(r"[0-9a-f]{40}")
COUNTS = ("files", "calls", "mismatches", "errors", "skipped", "exit_code")


def http_get(url: str, attempts: int = 4) -> bytes:
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 404) or attempt == attempts - 1:
                raise
        except Exception:  # noqa: BLE001 - timeouts and connection resets are retried
            if attempt == attempts - 1:
                raise
        time.sleep(2 + 2 * attempt)
    raise AssertionError("unreachable")


def fetch_file(job: tuple[str, str, dict, pathlib.Path]) -> str | None:
    """Download one pinned file. Returns None on success, or a message."""
    repo, sha, item, root = job
    dest = root / repo.replace("/", "__") / item["path"]
    marker = dest.name.lower() == "dockerfile"  # the checker only tests that a Dockerfile exists
    if dest.is_file() and (marker or hashlib.sha256(dest.read_bytes()).hexdigest() == item["sha256"]):
        return None
    url = f"https://raw.githubusercontent.com/{repo}/{sha}/{urllib.parse.quote(item['path'])}"
    try:
        data = http_get(url)
    except Exception as exc:  # noqa: BLE001
        return f"{repo} {item['path']}: download failed ({exc})"
    if len(data) != item["bytes"] or hashlib.sha256(data).hexdigest() != item["sha256"]:
        return f"{repo} {item['path']}: SHA-256 or size differs from manifest.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"" if marker else data)
    return None


def cache_file(cache: pathlib.Path, key: str) -> pathlib.Path:
    """Where gha_input_check.py (v0.2.0 to v0.3.x) keeps `owner/repo/path@ref` in --cache-dir."""
    target, _, ref = key.rpartition("@")
    owner, repo, path = target.split("/", 2)
    digest = hashlib.sha256(f"{owner}/{repo}/{path}@{ref}".encode("utf-8")).hexdigest()[:20]
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{owner}_{repo}_{path.split('/')[-1]}")[:60]
    return cache / f"{safe}_{digest}.yml"


def run_tool(tool: pathlib.Path, root: pathlib.Path, cache: pathlib.Path, lenient: bool, inputs_only: bool) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN")}
    cmd = [sys.executable, str(tool), "--repo-root", str(root), "--cache-dir", str(cache), "--json"]
    if inputs_only:
        cmd.append("--no-secrets")
    if lenient:
        cmd.append("--lenient-required")
    cmd.append(str(root / ".github" / "workflows"))
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=1800)
    try:
        out = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise SystemExit(f"{tool.name} did not print JSON for {root.name}:\n{proc.stderr[-2000:]}")
    out["exit_code"] = proc.returncode
    return out


def counts_of(result: dict) -> dict:
    return {"files": result["files_checked"], "calls": result["calls_checked"],
            "mismatches": result["mismatch_count"], "errors": result["error_count"],
            "skipped": result.get("skipped_count", 0), "exit_code": result["exit_code"]}


def finding_keys(findings: list[dict], prefix: str = "") -> list[tuple]:
    return sorted((f["workflow"].replace(prefix, ""), f["uses"], tuple(sorted(f["unknown_inputs"])),
                   tuple(sorted(f["missing_required_inputs"]))) for f in findings)


def main() -> int:
    ap = argparse.ArgumentParser(description="Re-run gha-input-check on the pinned 81-repository corpus.")
    ap.add_argument("--limit", type=int, default=0, metavar="N", help="only the first N repositories of manifest.json")
    ap.add_argument("--repos", default="", metavar="A/B,C/D", help="only these repositories (comma separated)")
    ap.add_argument("--tool", default="", metavar="PATH",
                    help="gha_input_check.py to test (default: ../../gha_input_check.py if present, else --tool-ref)")
    ap.add_argument("--tool-ref", default="", metavar="TAG",
                    help="download gha_input_check.py at this tag or commit of clearlinetools/gha-input-check (e.g. v0.3.1, v0.2.0)")
    ap.add_argument("--lenient-required", action="store_true", help="pass --lenient-required to the checker (v0.3.0+)")
    ap.add_argument("--workdir", default="", metavar="DIR",
                    help="where the corpus and the cache go (default: a new temporary directory; files in it are reused)")
    ap.add_argument("--jobs", type=int, default=16, help="parallel downloads of corpus files (default 16)")
    ap.add_argument("--json", default="", metavar="OUT", dest="json_out", help="also write the per-repository counts to OUT")
    args = ap.parse_args()

    manifest = json.loads((HERE / "manifest.json").read_text(encoding="utf-8"))
    summary = json.loads((HERE / "summary.json").read_text(encoding="utf-8"))
    recorded_targets = json.loads((HERE / "remote_targets.sha256.json").read_text(encoding="utf-8"))
    if args.repos:
        wanted = [r.strip().lower() for r in args.repos.split(",") if r.strip()]
        known = {r["repo"].lower() for r in manifest}
        missing = [w for w in wanted if w not in known]
        if missing:
            ap.error("not in manifest.json: " + ", ".join(missing))
        manifest = [r for r in manifest if r["repo"].lower() in wanted]
    if args.limit:
        manifest = manifest[:args.limit]

    work = pathlib.Path(args.workdir or tempfile.mkdtemp(prefix="corpus-81-")).resolve()
    corpus, cache = work / "corpus", work / "cache"
    corpus.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)

    # ---- the checker under test
    sibling = HERE.parent.parent / "gha_input_check.py"
    if args.tool:
        tool = pathlib.Path(args.tool).resolve()
    elif not args.tool_ref and sibling.is_file():
        tool = sibling
    else:
        ref = args.tool_ref or "v0.3.1"
        tool = work / f"gha_input_check_{re.sub(r'[^A-Za-z0-9._-]', '_', ref)}.py"
        tool.write_bytes(http_get(TOOL_URL.format(ref=urllib.parse.quote(ref))))
    version = subprocess.run([sys.executable, str(tool), "--version"], capture_output=True, text=True).stdout.split()[-1]
    inputs_only = version == "0.4.0"
    column = {"0.2.0": "v0.2.0", "0.3.0": "v0.3.0", "0.4.0": "v0.3.0"}.get(version)
    if column == "v0.3.0" and args.lenient_required:
        column = "v0.3.0 --lenient-required"
    print(f"checker: {tool} (reports version {version}, sha256 {hashlib.sha256(tool.read_bytes()).hexdigest()})")
    if inputs_only:
        print("scope:   --no-secrets (with: inputs only; the v0.3.0 record has no secret-name checks)")
    print(f"workdir: {work}")
    print(f"record:  {'summary.json column ' + repr(column) if column else 'no recorded column for this version; counts are printed without comparison'}")

    # ---- 1. corpus files at pinned commits
    jobs = [(r["repo"], r["sha"], f, corpus) for r in manifest for f in r["workflows"] + r["local_targets"]]
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        failures = [msg for msg in pool.map(fetch_file, jobs) if msg]
    print(f"corpus:  {len(manifest)} repositories, {len(jobs)} files, {len(jobs) - len(failures)} verified by SHA-256, {len(failures)} failed")
    for msg in failures[:20]:
        print("  ! " + msg)
    if failures:
        return 2

    # ---- 2. and 3. run and compare
    expected = {r["repo"]: r for r in summary["per_repo"]}
    expected_findings: dict[str, list] = {}
    for f in summary["findings"].get(column or "", []):
        expected_findings.setdefault(f["repo"], []).append(f)
    rows, different = [], []
    print(f"\n{'repository':44} {'files':>5} {'calls':>6} {'mism':>5} {'err':>5} {'skip':>5} {'exit':>4}  result")
    for r in manifest:
        root = corpus / r["repo"].replace("/", "__")
        want = expected[r["repo"]].get(column) if column else None
        for attempt in range(3):  # a transient network error shows up as an extra error: try again
            result = run_tool(tool, root, cache, args.lenient_required, inputs_only)
            got = counts_of(result)
            same = want is None or (all(got[k] == want.get(k, 0) for k in COUNTS) and
                                    finding_keys(result["findings"], str(root) + "/") == finding_keys(expected_findings.get(r["repo"], [])))
            if same or got["errors"] <= (want or {}).get("errors", 0):
                break
            time.sleep(3)
        verdict = "-" if want is None else ("match" if same else "DIFFERENT (recorded: " + " ".join(f"{k}={want.get(k, 0)}" for k in COUNTS) + ")")
        print(f"{r['repo']:44} {got['files']:5} {got['calls']:6} {got['mismatches']:5} {got['errors']:5} {got['skipped']:5} {got['exit_code']:4}  {verdict}", flush=True)
        rows.append({"repo": r["repo"], "sha": r["sha"], **got, "matches_record": None if want is None else same})
        if want is not None and not same:
            different.append(r["repo"])

    total = {k: sum(row[k] for row in rows) for k in COUNTS}
    print(f"{'total (' + str(len(rows)) + ' repositories)':44} {total['files']:5} {total['calls']:6} {total['mismatches']:5} {total['errors']:5} {total['skipped']:5} {total['exit_code']:4}  (last column: repositories with exit code 1)")
    if column:
        rec = {k: sum(expected[row["repo"]][column].get(k, 0) for row in rows) for k in COUNTS}
        print(f"{'recorded on ' + summary['measured_on']:44} {rec['files']:5} {rec['calls']:6} {rec['mismatches']:5} {rec['errors']:5} {rec['skipped']:5} {rec['exit_code']:4}")

    # ---- 4. remote targets that are not the bytes of 2026-12-22
    changed, appeared, compared = [], [], 0
    for key, digest in recorded_targets.items():
        path = cache_file(cache, key)
        if not path.is_file():
            continue
        compared += 1
        if digest.startswith("HTTP"):
            appeared.append(key)
        elif hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            changed.append(key)
    moving = [k for k in changed if not FULL_SHA.fullmatch(k.rpartition("@")[2])]
    print(f"\nremote targets: {compared} fetched in this run are in the 2026-12-22 record; "
          f"{len(changed)} have different bytes now ({len(moving)} of them behind a tag or branch), "
          f"{len(appeared)} returned 404 then and exist now")
    for key in (changed + appeared)[:40]:
        print("  ~ " + key)

    if args.json_out:
        pathlib.Path(args.json_out).write_text(json.dumps(
            {"checker_version": version, "checker_sha256": hashlib.sha256(tool.read_bytes()).hexdigest(),
             "compared_with": column, "repositories": rows, "total": total,
             "remote_targets_changed": changed, "remote_targets_now_found": appeared}, indent=1) + "\n", encoding="utf-8")
    if not column:
        print("\nRESULT: counts printed; there is no recorded column for this checker version.")
        return 0
    if different:
        print(f"\nRESULT: {len(different)} of {len(rows)} repositories differ from the record: {', '.join(different)}")
        print("A difference with changed remote targets above means a tag or branch moved after 2026-12-22.")
        return 1
    print(f"\nRESULT: all {len(rows)} repositories match the record of {summary['measured_on']}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
