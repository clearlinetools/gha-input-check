#!/usr/bin/env python3
"""MIT-licensed CLI: check GitHub Actions caller `with:` inputs against remote or local targets.

Resolves pinned @sha / @tag targets for:
  - Reusable workflows: owner/repo/.github/workflows/<file>.yml@<ref>  (exact-case input names)
  - Actions:            owner/repo[@<ref>] or owner/repo/subpath@<ref> (case-insensitive input names)
  - Local references:   ./.github/workflows/<file>.yml or ./path/to/action

Usage:
  python3 gha_input_check.py .github/workflows
  python3 gha_input_check.py .github/workflows/release.yml --json
  python3 gha_input_check.py .github/workflows --cache-dir .gha-cache --offline

License: MIT (Clearline Tools · https://clearlinetools.github.io/gha-contract-guard-lab.html)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

import yaml

REMOTE_WORKFLOW_RE = re.compile(
    r"^(?P<owner>[^/\s]+)/(?P<repo>[^/\s]+)/(?P<path>\.github/workflows/[^@\s]+)@(?P<ref>[^\s]+)$"
)
REMOTE_ACTION_RE = re.compile(
    r"^(?P<owner>[^/\s]+)/(?P<repo>[^/@\s]+)(?:/(?P<subpath>[^@\s]+))?@(?P<ref>[^\s]+)$"
)
DOCKER_BUILTINS = {"args", "entrypoint"}


def _load_yaml_doc(raw: bytes) -> dict[str, Any]:
    docs = list(yaml.load_all(raw, Loader=yaml.BaseLoader))
    if len(docs) != 1 or not isinstance(docs[0], dict):
        raise ValueError("Expected a single YAML mapping document")
    return docs[0]


def _extract_workflow_call_inputs(doc: dict[str, Any]) -> dict[str, dict[str, Any]] | None:
    on_block = doc.get("on")
    if not isinstance(on_block, dict):
        return None
    wc = on_block.get("workflow_call")
    if wc is None:
        return {} if "workflow_call" in on_block else None
    if not isinstance(wc, dict):
        return None
    inputs = wc.get("inputs")
    return inputs if isinstance(inputs, dict) else {}


def _is_docker_action(doc: dict[str, Any]) -> bool:
    runs = doc.get("runs")
    return isinstance(runs, dict) and str(runs.get("using") or "").strip().lower() == "docker"


def _is_required_without_default(spec: Any) -> bool:
    if not isinstance(spec, dict):
        return False
    req = str(spec.get("required") or "").strip().lower() == "true"
    return req and ("default" not in spec or spec.get("default") is None)


def compare_call_inputs(
    kind: str,
    with_map: dict[str, Any],
    target_doc: dict[str, Any],
) -> tuple[list[str], list[str]]:
    """Return (unknown_keys, missing_required_keys)."""
    sent_keys = [str(k) for k in (with_map or {}).keys()]
    if kind == "workflow":
        inputs = _extract_workflow_call_inputs(target_doc)
        if inputs is None:
            raise ValueError("Target workflow does not declare on.workflow_call")
        declared = set(inputs.keys())
        unknown = sorted(k for k in sent_keys if k not in declared)
        missing = sorted(
            k for k, spec in inputs.items()
            if _is_required_without_default(spec) and k not in set(sent_keys)
        )
        return unknown, missing

    # Action (case-insensitive per GitHub Actions Runner ActionRunner.cs)
    raw_inputs = target_doc.get("inputs")
    inputs = raw_inputs if isinstance(raw_inputs, dict) else {}
    declared_lower = {str(k).lower(): str(k) for k in inputs.keys()}
    if _is_docker_action(target_doc):
        for bk in DOCKER_BUILTINS:
            declared_lower.setdefault(bk, bk)
    sent_lower = {k.lower() for k in sent_keys}
    unknown = sorted(k for k in sent_keys if k.lower() not in declared_lower)
    missing = sorted(
        str(k) for k, spec in inputs.items()
        if _is_required_without_default(spec) and str(k).lower() not in sent_lower
    )
    return unknown, missing


def _cache_key(owner: str, repo: str, path: str, ref: str) -> str:
    h = hashlib.sha256(f"{owner}/{repo}/{path}@{ref}".encode("utf-8")).hexdigest()[:20]
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{owner}_{repo}_{path.split('/')[-1]}")[:60]
    return f"{safe}_{h}.yml"


def fetch_remote_file(
    owner: str,
    repo: str,
    path: str,
    ref: str,
    *,
    cache_dir: pathlib.Path | None = None,
    offline: bool = False,
    token: str | None = None,
    timeout: float = 15.0,
) -> bytes:
    if cache_dir is not None:
        cp = cache_dir / _cache_key(owner, repo, path, ref)
        if cp.is_file():
            return cp.read_bytes()
    if offline:
        raise FileNotFoundError(f"Offline mode: missing cached {owner}/{repo}/{path}@{ref}")

    headers = {"User-Agent": "clearline-gha-input-check/1.0"}
    if token:
        url = (
            f"https://api.github.com/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}"
            f"/contents/{urllib.parse.quote(path)}?ref={urllib.parse.quote(ref)}"
        )
        headers["Authorization"] = f"Bearer {token}"
        headers["Accept"] = "application/vnd.github.raw+json"
    else:
        url = (
            f"https://raw.githubusercontent.com/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}"
            f"/{urllib.parse.quote(ref)}/{urllib.parse.quote(path)}"
        )

    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / _cache_key(owner, repo, path, ref)).write_bytes(data)
    return data


def resolve_target(
    uses: str,
    *,
    repo_root: pathlib.Path,
    cache_dir: pathlib.Path | None = None,
    offline: bool = False,
    token: str | None = None,
    fetcher=fetch_remote_file,
) -> tuple[str, dict[str, Any]] | None:
    """Resolve `uses:` into (kind, parsed_yaml_dict), or None if unsupported (e.g. docker://)."""
    u = uses.strip()
    if not u or u.startswith("docker://"):
        return None
    if u.startswith("./"):
        rel = u[2:].split("@", 1)[0]
        p = repo_root / rel
        if p.is_file():
            return ("workflow", _load_yaml_doc(p.read_bytes()))
        for cand in ("action.yml", "action.yaml"):
            ap = p / cand
            if ap.is_file():
                return ("action", _load_yaml_doc(ap.read_bytes()))
        raise FileNotFoundError(f"Local target not found: {u}")

    mw = REMOTE_WORKFLOW_RE.match(u)
    if mw:
        raw = fetcher(
            mw.group("owner"), mw.group("repo"), mw.group("path"), mw.group("ref"),
            cache_dir=cache_dir, offline=offline, token=token,
        )
        return ("workflow", _load_yaml_doc(raw))

    ma = REMOTE_ACTION_RE.match(u)
    if ma:
        sub = (ma.group("subpath") or "").strip("/")
        last_err: Exception | None = None
        for fname in ("action.yml", "action.yaml"):
            rel_path = f"{sub}/{fname}" if sub else fname
            try:
                raw = fetcher(
                    ma.group("owner"), ma.group("repo"), rel_path, ma.group("ref"),
                    cache_dir=cache_dir, offline=offline, token=token,
                )
                return ("action", _load_yaml_doc(raw))
            except (urllib.error.HTTPError, FileNotFoundError) as exc:
                last_err = exc
                continue
        raise FileNotFoundError(f"Could not fetch action.yml/action.yaml for {u}: {last_err}")

    return None


def iter_calls(workflow_doc: dict[str, Any]):
    jobs = workflow_doc.get("jobs")
    if not isinstance(jobs, dict):
        return
    for job_id, job in jobs.items():
        if not isinstance(job, dict):
            continue
        if isinstance(job.get("uses"), str):
            yield (str(job_id), None, job["uses"], job.get("with") or {})
        steps = job.get("steps")
        if isinstance(steps, list):
            for idx, step in enumerate(steps):
                if isinstance(step, dict) and isinstance(step.get("uses"), str):
                    step_label = str(step.get("id") or step.get("name") or f"step[{idx}]")
                    yield (str(job_id), step_label, step["uses"], step.get("with") or {})


def check_workflows(
    paths: list[pathlib.Path],
    *,
    repo_root: pathlib.Path,
    cache_dir: pathlib.Path | None = None,
    offline: bool = False,
    token: str | None = None,
    fetcher=fetch_remote_file,
) -> dict[str, Any]:
    files: list[pathlib.Path] = []
    for p in paths:
        if p.is_dir():
            files.extend(sorted(list(p.glob("*.yml")) + list(p.glob("*.yaml"))))
        elif p.is_file():
            files.append(p)

    findings: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    checked_calls = 0

    for wf in files:
        try:
            doc = _load_yaml_doc(wf.read_bytes())
        except Exception as exc:
            errors.append({"workflow": str(wf), "error": f"YAML parse error: {exc}"})
            continue
        for job_id, step_label, uses, with_map in iter_calls(doc):
            if not isinstance(with_map, dict):
                with_map = {}
            try:
                resolved = resolve_target(
                    uses, repo_root=repo_root, cache_dir=cache_dir,
                    offline=offline, token=token, fetcher=fetcher,
                )
            except Exception as exc:
                errors.append({"workflow": str(wf), "job": job_id, "step": step_label, "uses": uses, "error": str(exc)})
                continue
            if resolved is None:
                continue
            kind, target_doc = resolved
            checked_calls += 1
            try:
                unknown, missing = compare_call_inputs(kind, with_map, target_doc)
            except Exception as exc:
                errors.append({"workflow": str(wf), "job": job_id, "step": step_label, "uses": uses, "error": str(exc)})
                continue
            if unknown or missing:
                findings.append({
                    "workflow": str(wf),
                    "job": job_id,
                    "step": step_label,
                    "uses": uses,
                    "kind": kind,
                    "unknown_inputs": unknown,
                    "missing_required_inputs": missing,
                })

    return {
        "files_checked": len(files),
        "calls_checked": checked_calls,
        "mismatch_count": len(findings),
        "error_count": len(errors),
        "findings": findings,
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Check GitHub Actions caller `with:` inputs against remote/local action.yml and workflow_call definitions."
    )
    ap.add_argument("paths", nargs="+", help="Workflow file(s) or directory (e.g. .github/workflows)")
    ap.add_argument("--repo-root", default=".", help="Repository root for ./ local targets")
    ap.add_argument("--cache-dir", default="", help="Optional directory to cache fetched remote YAML files")
    ap.add_argument("--offline", action="store_true", help="Do not make network requests (use local files and --cache-dir only)")
    ap.add_argument("--json", action="store_true", help="Emit JSON output")
    args = ap.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or None
    cache_dir = pathlib.Path(args.cache_dir) if args.cache_dir else None
    result = check_workflows(
        [pathlib.Path(p) for p in args.paths],
        repo_root=pathlib.Path(args.repo_root),
        cache_dir=cache_dir,
        offline=args.offline,
        token=token,
    )

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"Checked {result['calls_checked']} call(s) across {result['files_checked']} workflow file(s): "
            f"{result['mismatch_count']} mismatch(es), {result['error_count']} fetch/parse error(s)."
        )
        for f in result["findings"]:
            loc = f"{f['workflow']} :: {f['job']}" + (f" / {f['step']}" if f["step"] else "")
            parts = []
            if f["unknown_inputs"]:
                parts.append("unknown=" + ",".join(f["unknown_inputs"]))
            if f["missing_required_inputs"]:
                parts.append("missing_required=" + ",".join(f["missing_required_inputs"]))
            print(f"  [MISMATCH] {loc} -> {f['uses']} ({'; '.join(parts)})")
        for e in result["errors"]:
            print(f"  [ERROR] {e['workflow']} {e.get('uses', '')}: {e['error']}")

    return 1 if (result["mismatch_count"] > 0 or result["error_count"] > 0) else 0


if __name__ == "__main__":
    raise SystemExit(main())
