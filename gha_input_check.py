#!/usr/bin/env python3
"""MIT-licensed CLI: check GitHub Actions caller `with:` inputs and reusable-workflow `secrets:`
against remote or local targets.

Resolves `uses:` targets for:
  - Reusable workflows: owner/repo/.github/workflows/<file>.yml@<ref>  (exact-case input names)
  - Actions:            owner/repo@<ref> or owner/repo/subdir@<ref>    (case-insensitive input names)
  - Local references:   ./.github/workflows/<file>.yml or ./path/to/action
  - Self-repository:    $/.github/workflows/<file>.yml or $/path/to/action (same rules as ./)

Usage:
  python3 gha_input_check.py .github/workflows
  python3 gha_input_check.py .github/workflows/release.yml --json
  python3 gha_input_check.py .github/workflows --sarif gha-inputs.sarif --warn-unpinned
  python3 gha_input_check.py .github/workflows --cache-dir .gha-cache --offline

Since v0.4.0 a job that calls a reusable workflow also has its `secrets:` mapping compared with the
target's `on.workflow_call.secrets` (names case-insensitive): a passed name the target does not
declare is an unknown secret, and a `required: true` secret that is not passed is a missing required
secret. `secrets: inherit` passes everything and is never reported. Actions have no secrets contract,
so steps are not checked. Results are listed separately (`secret_findings`); `findings` and
`mismatch_count` keep their v0.3.0 meaning (`with:` inputs only). `--no-secrets` turns the check off.

Exit codes: 0 = clean, 1 = mismatch (input or secret) or unresolved target, 2 = usage error.
`--warn-unpinned` findings, advisories, skipped run-time paths and stale-cache notices never change
the exit code. A reusable-workflow input that is `required: true` with a `default` and is not passed
is an advisory. With `--lenient-required`, a `required: true` action input that is not passed is an
advisory too (the runner itself does not check `required` for action inputs); by default it is a
mismatch, as in v0.2.0.

License: MIT (Clearline Tools · https://clearlinetools.github.io/gha-contract-guard-lab.html)
"""
from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import os
import pathlib
import posixpath
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Iterator

import yaml

__version__ = "0.4.0"

INFO_URI = "https://github.com/clearlinetools/gha-input-check"
SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"

REMOTE_WORKFLOW_RE = re.compile(
    r"^(?P<owner>[^/\s]+)/(?P<repo>[^/\s]+)/(?P<path>\.github/workflows/[^@\s]+)@(?P<ref>[^\s]+)$"
)
REMOTE_ACTION_RE = re.compile(
    r"^(?P<owner>[^/\s]+)/(?P<repo>[^/@\s]+)(?:/(?P<subpath>[^@\s]+))?@(?P<ref>[^\s]+)$"
)
FULL_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
LOCAL_PREFIXES = ("./", "$/")  # "$/" is the self-repository form and resolves like "./"
DEFAULT_CACHE_MAX_AGE_HOURS = 24.0
DOCKER_BUILTINS = {"args", "entrypoint"}
DOCKERFILE_ACTION: dict[str, Any] = {"runs": {"using": "docker", "image": "Dockerfile"}}

RULES: list[tuple[str, str, str, str]] = [
    (
        "unknown-input", "warning",
        "Input is not declared by the called action or reusable workflow",
        "The `with:` key is not declared by the target at the referenced version. Reusable workflows "
        "and actions both compare names case-insensitively. Rename or remove the key.",
    ),
    (
        "missing-required-input", "warning",
        "Required input without a default is not passed",
        "The target declares this input as `required: true` with no `default`, but the caller does not "
        "pass it. Add the input under `with:`.",
    ),
    (
        "unresolved-target", "warning",
        "The call could not be checked",
        "The workflow or the `uses:` target could not be read or parsed, so its inputs were not compared. "
        "This is not evidence that the call is correct.",
    ),
    (
        "unpinned-ref", "warning",
        "`uses:` reference is not a 40-character commit SHA",
        "Tags and branches can move, which can change the target's inputs without a change in this "
        "repository. Pin the reference to a full commit SHA.",
    ),
    (
        "required-input-with-default", "note",
        "Required reusable-workflow input with a default is not passed",
        "The called workflow declares this input as `required: true` and also gives it a `default`. "
        "GitHub's workflow parser reports a required input that is not passed even when a default "
        "exists, while other linters accept it. Pass the input explicitly to avoid the ambiguity.",
    ),
    (
        "unknown-secret", "error",
        "Secret is not declared by the called reusable workflow",
        "The `secrets:` key is not declared under `on.workflow_call.secrets` of the called workflow at the "
        "referenced version. Names are compared case-insensitively. Rename or remove the key, or declare "
        "the secret in the called workflow.",
    ),
    (
        "missing-required-secret", "error",
        "Required secret is not passed to the called reusable workflow",
        "The called workflow declares this secret as `required: true`, but the calling job neither passes "
        "it under `secrets:` nor uses `secrets: inherit`.",
    ),
]


class SkippedCall(Exception):
    """The target only exists at run time, so the call is listed as skipped instead of failing."""


# --------------------------------------------------------------------------- YAML with positions

class _Source:
    """Decoded YAML text plus an LF-based line index.

    PyYAML's Mark.line also counts U+0085/U+2028/U+2029 as line breaks, unlike GitHub's file view,
    so lines are derived from Mark.index instead.
    """

    def __init__(self, raw: bytes) -> None:
        utf16 = raw.startswith((b"\xff\xfe", b"\xfe\xff"))
        self.text = raw.decode("utf-16" if utf16 else "utf-8-sig")
        self._starts = [0] + [m.end() for m in re.finditer("\n", self.text)]

    def position(self, mark: Any) -> tuple[int, int]:
        line = bisect.bisect_right(self._starts, mark.index)
        return line, mark.index - self._starts[line - 1] + 1

    def region(self, node: yaml.Node) -> dict[str, int]:
        line, col = self.position(node.start_mark)
        end_line, end_col = self.position(node.end_mark)
        if end_line != line or end_col <= col:
            return {"startLine": line, "startColumn": col}
        return {"startLine": line, "startColumn": col, "endLine": end_line, "endColumn": end_col}


def _load_yaml_doc(raw: bytes) -> dict[str, Any]:
    docs = list(yaml.load_all(_Source(raw).text, Loader=yaml.BaseLoader))
    if len(docs) != 1 or not isinstance(docs[0], dict):
        raise ValueError("Expected a single YAML mapping document")
    return docs[0]


def _node_map(node: Any) -> dict[str, tuple[yaml.Node, yaml.Node]]:
    """Map scalar keys of a mapping node to (key_node, value_node); {} for anything else."""
    if not isinstance(node, yaml.MappingNode):
        return {}
    return {k.value: (k, v) for k, v in node.value if isinstance(k, yaml.ScalarNode)}


# --------------------------------------------------------------------------- contract comparison

def _extract_workflow_call_inputs(doc: dict[str, Any]) -> dict[str, Any] | None:
    on_block = doc.get("on")
    if on_block == "workflow_call":  # on: workflow_call
        return {}
    if isinstance(on_block, list):  # on: [push, workflow_call]
        return {} if "workflow_call" in on_block else None
    if not isinstance(on_block, dict) or "workflow_call" not in on_block:
        return None
    wc = on_block["workflow_call"]  # BaseLoader yields "" for an empty value
    inputs = wc.get("inputs") if isinstance(wc, dict) else None
    return inputs if isinstance(inputs, dict) else {}


def _extract_workflow_call_secrets(doc: dict[str, Any]) -> dict[str, Any] | None:
    """`on.workflow_call.secrets` of a parsed workflow: {} when none are declared, None when the
    document has no workflow_call trigger."""
    on_block = doc.get("on")
    if on_block == "workflow_call":
        return {}
    if isinstance(on_block, list):
        return {} if "workflow_call" in on_block else None
    if not isinstance(on_block, dict) or "workflow_call" not in on_block:
        return None
    wc = on_block["workflow_call"]
    secrets = wc.get("secrets") if isinstance(wc, dict) else None
    return secrets if isinstance(secrets, dict) else {}


def compare_call_secrets(secrets_map: dict[str, Any], target_doc: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Return (unknown_secret_names, missing_required_secret_names) for one reusable-workflow call.

    secrets_map holds the names the calling job passes under `secrets:` ({} when it passes none); do
    not call this for `secrets: inherit`. Both sides are lower-cased, as GitHub's workflow parser does
    (actions/languageservices workflow-parser/src/model/converter/job/secrets.ts). Unknown names keep
    the caller's spelling and missing names keep the target's. A declared secret needs `required: true`
    to be reported as missing; secrets have no `default`.
    """
    declared = _extract_workflow_call_secrets(target_doc)
    if declared is None:
        raise ValueError("Target workflow does not declare on.workflow_call")
    sent_keys = [str(k) for k in (secrets_map or {}).keys()]
    declared_lower = {str(k).lower() for k in declared}
    sent_lower = {k.lower() for k in sent_keys}
    unknown = sorted(k for k in sent_keys if k.lower() not in declared_lower)
    missing = sorted(str(k) for k, spec in declared.items()
                     if _is_required(spec) and str(k).lower() not in sent_lower)
    return unknown, missing


def _is_docker_action(doc: dict[str, Any]) -> bool:
    runs = doc.get("runs")
    return isinstance(runs, dict) and str(runs.get("using") or "").strip().lower() == "docker"


def _is_required(spec: Any) -> bool:
    return isinstance(spec, dict) and str(spec.get("required") or "").strip().lower() == "true"


def _has_default(spec: Any) -> bool:
    return isinstance(spec, dict) and "default" in spec and spec.get("default") is not None


def _is_required_without_default(spec: Any) -> bool:
    return _is_required(spec) and not _has_default(spec)


def _declared_inputs(kind: str, target_doc: dict[str, Any]) -> dict[str, Any]:
    if kind == "workflow":
        inputs = _extract_workflow_call_inputs(target_doc)
        if inputs is None:
            raise ValueError("Target workflow does not declare on.workflow_call")
        return inputs
    raw_inputs = target_doc.get("inputs")
    return raw_inputs if isinstance(raw_inputs, dict) else {}


def compare_call_inputs(
    kind: str,
    with_map: dict[str, Any],
    target_doc: dict[str, Any],
) -> tuple[list[str], list[str]]:
    """Return (unknown_keys, missing_required_keys).

    Names are compared case-insensitively for actions (Runner ActionRunner.cs) and for reusable
    workflows (GitHub's workflow parser lower-cases both sides: actions/languageservices
    workflow-parser/src/model/converter/job/inputs.ts). Unknown keys keep the caller's spelling and
    missing keys keep the target's spelling.
    """
    sent_keys = [str(k) for k in (with_map or {}).keys()]
    inputs = _declared_inputs(kind, target_doc)
    declared_lower = {str(k).lower() for k in inputs}
    if kind != "workflow" and _is_docker_action(target_doc):
        declared_lower |= DOCKER_BUILTINS
    sent_lower = {k.lower() for k in sent_keys}
    unknown = sorted(k for k in sent_keys if k.lower() not in declared_lower)
    missing = sorted(
        str(k) for k, spec in inputs.items()
        if _is_required_without_default(spec) and str(k).lower() not in sent_lower
    )
    return unknown, missing


def required_with_default_not_passed(with_map: dict[str, Any], target_doc: dict[str, Any]) -> list[str]:
    """Reusable-workflow inputs that are `required: true`, have a `default` and are not passed."""
    sent_lower = {str(k).lower() for k in (with_map or {}).keys()}
    return sorted(
        str(k) for k, spec in _declared_inputs("workflow", target_doc).items()
        if _is_required(spec) and _has_default(spec) and str(k).lower() not in sent_lower
    )


# --------------------------------------------------------------------------- target resolution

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
    max_age_hours: float | None = None,
    notes: list[dict[str, Any]] | None = None,
) -> bytes:
    """Fetch one file, using --cache-dir when given.

    A cached copy of a full-SHA ref never expires. A cached copy of a tag or branch is refetched once
    it is older than max_age_hours (None = never expires, as in v0.2.0). When the refetch is not
    possible (offline, or a network error other than 404) the old copy is used and recorded in notes.
    """
    stale: pathlib.Path | None = None
    if cache_dir is not None:
        cp = cache_dir / _cache_key(owner, repo, path, ref)
        if cp.is_file():
            age = max(0.0, (time.time() - cp.stat().st_mtime) / 3600.0)
            expired = max_age_hours is not None and not FULL_SHA_RE.match(ref) and age > max_age_hours
            if not expired:
                return cp.read_bytes()
            stale = cp
            if offline:
                if notes is not None:
                    notes.append({"target": f"{owner}/{repo}/{path}@{ref}", "age_hours": round(age, 1),
                                  "reason": "offline"})
                return cp.read_bytes()
    if offline:
        raise FileNotFoundError(f"Offline mode: missing cached {owner}/{repo}/{path}@{ref}")

    headers = {"User-Agent": f"clearline-gha-input-check/{__version__}"}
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
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
    except Exception as exc:
        if stale is None or (isinstance(exc, urllib.error.HTTPError) and exc.code == 404):
            raise  # a 404 means the ref or file is gone: do not hide that behind an old copy
        if notes is not None:
            age = max(0.0, (time.time() - stale.stat().st_mtime) / 3600.0)
            notes.append({"target": f"{owner}/{repo}/{path}@{ref}", "age_hours": round(age, 1),
                          "reason": f"refresh failed: {exc}"})
        return stale.read_bytes()
    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / _cache_key(owner, repo, path, ref)).write_bytes(data)
    return data


def _resolve_local(uses: str, call_kind: str, repo_root: pathlib.Path) -> tuple[str, dict[str, Any]]:
    root = repo_root.resolve()
    self_ref = uses.startswith("$/")
    rel = uses[2:]
    if "@" in rel and (self_ref or call_kind == "workflow"):
        what = "self-repository reference" if self_ref else "local reusable workflow"
        raise ValueError(f"A {what} cannot have an @ref: {uses}")
    target = (root / rel).resolve()
    if target != root and root not in target.parents:
        if self_ref:
            raise ValueError(f"Self-repository target is outside the repository root: {uses}")
        if call_kind == "action":  # ./ is relative to the workspace, which other steps can populate
            raise SkippedCall("the path leaves the repository checkout and only exists at run time")
        raise ValueError(f"Local target is outside the repository root: {uses}")
    if call_kind == "workflow":
        if not target.is_file():
            raise FileNotFoundError(f"Local reusable workflow not found: {uses}")
        return ("workflow", _load_yaml_doc(target.read_bytes()))
    if target.is_file():
        raise ValueError(f"A step must reference an action directory, not a file: {uses}")
    for name in ("action.yml", "action.yaml"):
        if (target / name).is_file():
            return ("action", _load_yaml_doc((target / name).read_bytes()))
    if any((target / name).is_file() for name in ("Dockerfile", "dockerfile")):
        return ("action", DOCKERFILE_ACTION)
    raise FileNotFoundError(f"No action.yml or action.yaml in local target: {uses}")


def _runtime_checkout(uses: str, checkouts: list[tuple[str, str, bool]], repo_root: pathlib.Path) -> str:
    """Map a ./ step path that an earlier step of the same job creates at run time.

    checkouts holds (uses, with.path, has_with_repository) of the earlier steps. When the directory is
    missing from the repository and lies under such a path, the call is either re-rooted (an
    actions/checkout of this same repository into a sub-directory) or skipped (anything else).
    """
    rel = posixpath.normpath(uses[2:] or ".")
    if rel == ".." or rel.startswith("../") or (repo_root / rel).exists():
        return uses
    for step_uses, path, other_repo in reversed(checkouts):
        base = posixpath.normpath(path.strip()[2:] if path.strip().startswith("./") else path.strip())
        if base in ("", ".") or not (rel == base or rel.startswith(base + "/")):
            continue
        same_repo = step_uses.strip().lower().startswith("actions/checkout@") and not other_repo
        if same_repo:
            return "./" + rel[len(base):].lstrip("/")
        raise SkippedCall(f"an earlier step ({step_uses.strip()}) creates '{path.strip()}' at run time")
    return uses


def resolve_target(
    uses: str,
    *,
    repo_root: pathlib.Path,
    call_kind: str = "action",
    cache_dir: pathlib.Path | None = None,
    offline: bool = False,
    token: str | None = None,
    cache_max_age_hours: float | None = DEFAULT_CACHE_MAX_AGE_HOURS,
    cache_notes: list[dict[str, Any]] | None = None,
    fetcher=fetch_remote_file,
) -> tuple[str, dict[str, Any]] | None:
    """Resolve `uses:` into (kind, parsed_yaml_dict), or None for docker:// images.

    call_kind is decided by the call site: "workflow" for jobs.<id>.uses, "action" for steps[*].uses.
    """
    u = uses.strip()
    if call_kind == "action" and u.startswith("docker://"):
        return None
    if u.startswith(LOCAL_PREFIXES):
        return _resolve_local(u, call_kind, repo_root)

    opts = {"cache_dir": cache_dir, "offline": offline, "token": token}
    if cache_dir is not None:  # freshness options only matter (and are only passed) with a cache
        opts.update(max_age_hours=cache_max_age_hours, notes=cache_notes)
    mw = REMOTE_WORKFLOW_RE.match(u)
    if call_kind == "workflow":
        if not mw:
            raise ValueError(f"A job-level `uses` must reference a .github/workflows file: {u!r}")
        return ("workflow", _load_yaml_doc(fetcher(mw["owner"], mw["repo"], mw["path"], mw["ref"], **opts)))
    if mw:
        raise ValueError(f"A reusable workflow must be called from a job, not a step: {u}")

    ma = REMOTE_ACTION_RE.match(u)
    if not ma:
        raise ValueError(f"Unsupported `uses` syntax (missing @ref?): {u!r}")
    sub = (ma["subpath"] or "").strip("/")
    last_err: Exception | None = None
    for fname in ("action.yml", "action.yaml"):
        try:
            raw = fetcher(ma["owner"], ma["repo"], f"{sub}/{fname}" if sub else fname, ma["ref"], **opts)
        except urllib.error.HTTPError as exc:
            if exc.code != 404:  # auth, rate limit or outage: do not mistake it for a missing file
                raise
            last_err = exc
        except FileNotFoundError as exc:
            last_err = exc
        else:
            return ("action", _load_yaml_doc(raw))
    try:  # an action can consist of a Dockerfile alone (the runner falls back to it)
        fetcher(ma["owner"], ma["repo"], f"{sub}/Dockerfile" if sub else "Dockerfile", ma["ref"], **opts)
    except (urllib.error.HTTPError, FileNotFoundError) as exc:
        if isinstance(exc, urllib.error.HTTPError) and exc.code != 404:
            raise
    else:
        return ("action", DOCKERFILE_ACTION)
    raise FileNotFoundError(f"Could not fetch action.yml/action.yaml for {u}: {last_err}")


def unpinned_ref(uses: str) -> str | None:
    """Return the mutable ref of a remote `uses:`, or None if local, $/, docker:// or a full SHA."""
    u = uses.strip()
    if u.startswith(LOCAL_PREFIXES + ("docker://",)):
        return None
    m = REMOTE_WORKFLOW_RE.match(u) or REMOTE_ACTION_RE.match(u)
    return m["ref"] if m and not FULL_SHA_RE.match(m["ref"]) else None


# --------------------------------------------------------------------------- workflow scanning

def _scalar(node: Any) -> str:
    return node.value if isinstance(node, yaml.ScalarNode) else ""


def _iter_step_calls_ctx(job: str, steps: Any) -> Iterator[dict[str, Any]]:
    if not isinstance(steps, yaml.SequenceNode):
        return
    checkouts: list[tuple[str, str, bool]] = []
    for idx, step_node in enumerate(steps.value):
        step = _node_map(step_node)
        if "uses" not in step:
            continue
        label = next(
            (step[k][1].value for k in ("id", "name")
             if k in step and isinstance(step[k][1], yaml.ScalarNode) and step[k][1].value),
            f"step[{idx}]",
        )
        with_node = step["with"][1] if "with" in step else None
        yield {
            "job": job, "step": label, "call_kind": "action", "uses_key": step["uses"][0],
            "uses_node": step["uses"][1], "with_node": with_node, "checkouts": list(checkouts),
        }
        with_map = _node_map(with_node)
        if "path" in with_map and _scalar(with_map["path"][1]).strip():
            checkouts.append((_scalar(step["uses"][1]), _scalar(with_map["path"][1]), "repository" in with_map))


def _iter_calls_ctx(root: yaml.Node) -> Iterator[dict[str, Any]]:
    top = _node_map(root)
    if "jobs" in top:
        for job_id, (_key, job_node) in _node_map(top["jobs"][1]).items():
            job = _node_map(job_node)
            if "uses" in job:
                yield {
                    "job": job_id, "step": None, "call_kind": "workflow", "uses_key": job["uses"][0],
                    "uses_node": job["uses"][1], "with_node": job["with"][1] if "with" in job else None,
                    "secrets_key": job["secrets"][0] if "secrets" in job else None,
                    "secrets_node": job["secrets"][1] if "secrets" in job else None,
                    "checkouts": [],
                }
            if "steps" in job:
                yield from _iter_step_calls_ctx(job_id, job["steps"][1])
    elif "runs" in top:
        runs = _node_map(top["runs"][1])
        if "steps" in runs:
            yield from _iter_step_calls_ctx("runs", runs["steps"][1])


def iter_calls(root: yaml.Node) -> Iterator[tuple[str, str | None, str, yaml.Node, Any]]:
    """Yield (job, step_label, call_kind, uses_node, with_node_or_None).

    Accepts workflow files and composite action files (reported as job "runs").
    """
    for call in _iter_calls_ctx(root):
        yield call["job"], call["step"], call["call_kind"], call["uses_node"], call["with_node"]


def _call_region(src: _Source, key_node: yaml.Node, value_node: yaml.Node) -> dict[str, int]:
    """Region of the `uses` value at the call site.

    `uses: *alias` composes to the anchored node, whose marks point at the anchor definition (often a
    different job or an `env:` block). Fall back to the `uses` key so the result stays on the call.
    """
    key_line = src.position(key_node.start_mark)[0]
    if src.position(value_node.start_mark)[0] == key_line and value_node.start_mark.index > key_node.start_mark.index:
        return src.region(value_node)
    return src.region(key_node)


def _compose_single(src: _Source) -> yaml.Node:
    nodes = list(yaml.compose_all(src.text, Loader=yaml.BaseLoader))
    if len(nodes) != 1 or not isinstance(nodes[0], yaml.MappingNode):
        raise ValueError("Expected a single YAML mapping document")
    return nodes[0]


def _collect_files(paths: list[pathlib.Path]) -> list[pathlib.Path]:
    found: dict[pathlib.Path, pathlib.Path] = {}
    for p in paths:
        for f in sorted([*p.glob("*.yml"), *p.glob("*.yaml")]) if p.is_dir() else [p]:
            found.setdefault(f.resolve(), f)
    return list(found.values())


def _check_call_secrets(
    src: _Source,
    call: dict[str, Any],
    where: dict[str, Any],
    target_doc: dict[str, Any],
    findings: list[dict[str, Any]],
    errors: list[dict[str, Any]],
    stats: dict[str, int],
) -> None:
    """Compare one job-level call's `secrets:` with the resolved reusable workflow."""
    node = call.get("secrets_node")
    stats["workflow_calls"] += 1
    declared = _extract_workflow_call_secrets(target_doc) or {}
    stats["names_declared"] += len(declared)
    stats["names_required"] += sum(1 for spec in declared.values() if _is_required(spec))
    if isinstance(node, yaml.ScalarNode) and node.value == "inherit":
        stats["inherit"] += 1  # every secret of the caller is passed: nothing can be unknown or missing
        return
    if isinstance(node, yaml.MappingNode):
        stats["mapping"] += 1
        nodes = _node_map(node)
    elif node is None or (isinstance(node, yaml.ScalarNode) and node.value in ("", "~", "null")):
        stats["none"] += 1
        nodes = {}
    else:
        errors.append({**where, "region": src.region(call["secrets_key"]),
                       "error": "`secrets` is neither a mapping nor `inherit`"})
        return
    stats["names_passed"] += len(nodes)
    unknown, missing = compare_call_secrets(nodes, target_doc)
    if unknown or missing:
        findings.append({
            **where,
            "kind": "workflow",
            "unknown_secrets": unknown,
            "missing_required_secrets": missing,
            "unknown_secret_regions": {k: src.region(nodes[k][0]) for k in unknown},
        })


def check_workflows(
    paths: list[pathlib.Path],
    *,
    repo_root: pathlib.Path,
    cache_dir: pathlib.Path | None = None,
    offline: bool = False,
    token: str | None = None,
    warn_unpinned: bool = False,
    lenient_required: bool = False,
    cache_max_age_hours: float | None = DEFAULT_CACHE_MAX_AGE_HOURS,
    fetcher=fetch_remote_file,
    check_secrets: bool = True,
) -> dict[str, Any]:
    files = _collect_files(paths)
    secret_findings: list[dict[str, Any]] = []
    secret_errors: list[dict[str, Any]] = []
    secret_stats = {"workflow_calls": 0, "inherit": 0, "mapping": 0, "none": 0,
                    "names_passed": 0, "names_declared": 0, "names_required": 0}
    findings: list[dict[str, Any]] = []
    advisories: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    unpinned: list[dict[str, Any]] = []
    cache_notes: list[dict[str, Any]] = []
    checked_calls = 0
    resolved_cache: dict[tuple[str, str], Any] = {}

    def resolve(uses: str, call_kind: str) -> Any:
        key = (call_kind, uses)
        if key not in resolved_cache:
            try:
                resolved_cache[key] = resolve_target(
                    uses, repo_root=repo_root, call_kind=call_kind, cache_dir=cache_dir,
                    offline=offline, token=token, cache_max_age_hours=cache_max_age_hours,
                    cache_notes=cache_notes, fetcher=fetcher,
                )
            except Exception as exc:  # network, YAML and path problems are all reported per call
                resolved_cache[key] = exc
        if isinstance(resolved_cache[key], Exception):
            raise resolved_cache[key]
        return resolved_cache[key]

    for wf in files:
        try:
            src = _Source(wf.read_bytes())
            root = _compose_single(src)
        except Exception as exc:
            err: dict[str, Any] = {"workflow": str(wf), "error": f"YAML parse error: {exc}"}
            mark = getattr(exc, "problem_mark", None)
            err["region"] = {"startLine": src.position(mark)[0] if mark else 1}
            errors.append(err)
            continue

        for call in _iter_calls_ctx(root):
            call_kind, uses_node, with_node = call["call_kind"], call["uses_node"], call["with_node"]
            uses = _scalar(uses_node)
            where = {
                "workflow": str(wf), "job": call["job"], "step": call["step"], "uses": uses,
                "region": _call_region(src, call["uses_key"], uses_node),
            }
            if warn_unpinned:
                ref = unpinned_ref(uses)
                if ref:
                    unpinned.append({**where, "ref": ref})
            try:
                target = uses.strip()
                if call_kind == "action" and target.startswith("./"):
                    target = _runtime_checkout(target, call["checkouts"], repo_root)
                resolved = resolve(target, call_kind)
                if resolved is None:
                    continue
                if isinstance(with_node, yaml.MappingNode):
                    with_nodes = _node_map(with_node)
                elif with_node is None or with_node.value in ("", "~", "null"):
                    with_nodes = {}
                else:
                    raise ValueError("`with` is not a mapping")
                kind, target_doc = resolved
                checked_calls += 1
                unknown, missing = compare_call_inputs(kind, with_nodes, target_doc)
                soft = required_with_default_not_passed(with_nodes, target_doc) if kind == "workflow" else []
            except SkippedCall as exc:
                skipped.append({**where, "reason": str(exc)})
                continue
            except Exception as exc:
                errors.append({**where, "error": str(exc)})
                continue
            if kind == "action" and missing and lenient_required:
                # The runner does not check `required` for action inputs; whether the run fails is up
                # to the action's own code. --lenient-required keeps these out of the exit code.
                advisories.append({**where, "kind": kind, "rule": "missing-required-input", "inputs": missing})
                missing = []
            if soft:
                advisories.append({**where, "kind": kind, "rule": "required-input-with-default", "inputs": soft})
            if unknown or missing:
                findings.append({
                    **where,
                    "kind": kind,
                    "unknown_inputs": unknown,
                    "missing_required_inputs": missing,
                    "unknown_input_regions": {k: src.region(with_nodes[k][0]) for k in unknown},
                })
            if check_secrets and kind == "workflow":
                # Evaluated after, and apart from, the `with:` comparison so that nothing here can
                # change `findings`, `errors` or `calls_checked`.
                _check_call_secrets(src, call, where, target_doc, secret_findings, secret_errors, secret_stats)

    result: dict[str, Any] = {
        "files_checked": len(files),
        "calls_checked": checked_calls,
        "mismatch_count": len(findings),
        "error_count": len(errors),
        "advisory_count": len(advisories),
        "skipped_count": len(skipped),
        "findings": findings,
        "errors": errors,
        "advisories": advisories,
        "skipped": skipped,
    }
    if check_secrets:
        result["secret_mismatch_count"] = len(secret_findings)
        result["secret_error_count"] = len(secret_errors)
        result["secret_findings"] = secret_findings
        result["secret_errors"] = secret_errors
        result["secret_calls"] = secret_stats
    if cache_notes:
        result["stale_cache"] = cache_notes
    if warn_unpinned:
        result["unpinned_count"] = len(unpinned)
        result["unpinned"] = unpinned
    return result


# --------------------------------------------------------------------------- SARIF 2.1.0

def _artifact_location(path: str, repo_root: pathlib.Path) -> dict[str, str]:
    """Repo-root-relative POSIX URI, or an absolute file: URI when the file is outside the root.

    Symlinks are resolved because code scanning cannot display results on a symlinked path.
    """
    p = pathlib.Path(path).resolve()
    try:
        rel = p.relative_to(repo_root.resolve())
    except ValueError:
        return {"uri": p.as_uri()}
    return {"uri": urllib.parse.quote(rel.as_posix()), "uriBaseId": "%SRCROOT%"}


def to_sarif(result: dict[str, Any], *, repo_root: pathlib.Path) -> dict[str, Any]:
    rule_index = {rule[0]: i for i, rule in enumerate(RULES)}
    results: list[dict[str, Any]] = []

    seen: set[str] = set()

    def add(rule: str, level: str, text: str, item: dict[str, Any], region: dict[str, int]) -> None:
        # Steps or jobs reused through a YAML alias produce the same result on the same lines once
        # per use; code scanning would show them as duplicates.
        key = json.dumps([rule, item["workflow"], region, text], sort_keys=True)
        if key in seen:
            return
        seen.add(key)
        results.append({
            "ruleId": rule,
            "ruleIndex": rule_index[rule],
            "level": level,
            "message": {"text": text},
            "locations": [{
                "physicalLocation": {
                    "artifactLocation": _artifact_location(item["workflow"], repo_root),
                    "region": region,
                },
            }],
        })

    def names(keys: list[str]) -> str:
        return ", ".join(f"'{k}'" for k in keys)

    def target_of(item: dict[str, Any]) -> str:
        return f"{'reusable workflow' if item['kind'] == 'workflow' else 'action'} {item['uses']}"

    for f in result["findings"]:
        # The runner only warns about undeclared action inputs and does not enforce `required`.
        level = "error" if f["kind"] == "workflow" else "warning"
        target = target_of(f)
        # One result per line: same-rule results on one line can collapse into a single alert.
        by_line: dict[int, list[str]] = {}
        for key in f["unknown_inputs"]:
            by_line.setdefault(f["unknown_input_regions"][key]["startLine"], []).append(key)
        for _line, keys in sorted(by_line.items()):
            keys.sort(key=lambda k: f["unknown_input_regions"][k].get("startColumn", 0))
            add("unknown-input", level, f"Input {names(keys)} is not declared by {target}.",
                f, f["unknown_input_regions"][keys[0]])
        if f["missing_required_inputs"]:
            add("missing-required-input", level,
                f"Required input {names(f['missing_required_inputs'])} is not passed to {target}.",
                f, f["region"])
    for f in result.get("secret_findings", []):
        target = target_of(f)
        by_line = {}
        for key in f["unknown_secrets"]:
            by_line.setdefault(f["unknown_secret_regions"][key]["startLine"], []).append(key)
        for _line, keys in sorted(by_line.items()):
            keys.sort(key=lambda k: f["unknown_secret_regions"][k].get("startColumn", 0))
            add("unknown-secret", "error", f"Secret {names(keys)} is not declared by {target}.",
                f, f["unknown_secret_regions"][keys[0]])
        if f["missing_required_secrets"]:
            add("missing-required-secret", "error",
                f"Required secret {names(f['missing_required_secrets'])} is not passed to {target}.",
                f, f["region"])
    for e in result.get("secret_errors", []):
        add("unresolved-target", "warning", f"Could not check the secrets passed to {e['uses']}: {e['error']}",
            e, e["region"])
    for a in result.get("advisories", []):
        if a["rule"] == "missing-required-input":
            text = (f"Required input {names(a['inputs'])} is not passed to {target_of(a)}. "
                    "The runner does not enforce `required` for action inputs.")
        else:
            text = (f"Input {names(a['inputs'])} of {target_of(a)} is `required: true` with a `default` "
                    "and is not passed.")
        add(a["rule"], "note", text, a, a["region"])
    for e in result["errors"]:
        prefix = f"Could not check {e['uses']}: " if e.get("uses") else ""
        add("unresolved-target", "warning", prefix + e["error"], e, e["region"])
    for u in result.get("unpinned", []):
        add("unpinned-ref", "warning",
            f"{u['uses']} uses the mutable ref '{u['ref']}' instead of a 40-character commit SHA.",
            u, u["region"])

    return {
        "$schema": SARIF_SCHEMA,
        "version": "2.1.0",
        "runs": [{
            "tool": {
                "driver": {
                    "name": "gha-input-check",
                    "version": __version__,
                    "semanticVersion": __version__,
                    "informationUri": INFO_URI,
                    "rules": [
                        {
                            "id": rid,
                            "name": "".join(part.capitalize() for part in rid.split("-")),
                            "shortDescription": {"text": short},
                            "fullDescription": {"text": full},
                            "help": {"text": full},
                            "helpUri": INFO_URI,
                            "defaultConfiguration": {"level": level},
                            "properties": {"tags": ["github-actions"]},
                        }
                        for rid, level, short, full in RULES
                    ],
                },
            },
            "originalUriBaseIds": {
                "%SRCROOT%": {
                    "uri": repo_root.resolve().as_uri().rstrip("/") + "/",
                    "description": {"text": "The repository root (--repo-root)."},
                },
            },
            "columnKind": "unicodeCodePoints",
            "results": results,
        }],
    }


def write_sarif(doc: dict[str, Any], dest: str) -> None:
    text = json.dumps(doc, indent=2) + "\n"
    if dest == "-":
        sys.stdout.write(text)
        return
    out = pathlib.Path(dest)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")


# --------------------------------------------------------------------------- CLI

def _print_summary(result: dict[str, Any], stream: Any) -> None:
    def loc(item: dict[str, Any]) -> str:
        text = f"{item['workflow']}:{item['region']['startLine']}"
        if item.get("job"):
            text += f" :: {item['job']}" + (f" / {item['step']}" if item["step"] else "")
        return text

    print(
        f"Checked {result['calls_checked']} call(s) across {result['files_checked']} workflow file(s): "
        f"{result['mismatch_count']} mismatch(es), {result['error_count']} fetch/parse error(s).",
        file=stream,
    )
    if result.get("advisory_count") or result.get("skipped_count"):
        print(
            f"Not counted as mismatches: {result.get('advisory_count', 0)} advisory call(s), "
            f"{result.get('skipped_count', 0)} call(s) skipped because the path only exists at run time.",
            file=stream,
        )
    if result.get("secret_mismatch_count") or result.get("secret_error_count"):
        print(
            f"Secrets passed to reusable workflows: {result['secret_mismatch_count']} mismatch(es), "
            f"{result['secret_error_count']} unreadable `secrets:` value(s).",
            file=stream,
        )
    for f in result["findings"]:
        parts = []
        if f["unknown_inputs"]:
            parts.append("unknown=" + ",".join(
                f"{k} (line {f['unknown_input_regions'][k]['startLine']})" for k in f["unknown_inputs"]))
        if f["missing_required_inputs"]:
            parts.append("missing_required=" + ",".join(f["missing_required_inputs"]))
        print(f"  [MISMATCH] {loc(f)} -> {f['uses']} ({'; '.join(parts)})", file=stream)
    for f in result.get("secret_findings", []):
        parts = []
        if f["unknown_secrets"]:
            parts.append("unknown_secret=" + ",".join(
                f"{k} (line {f['unknown_secret_regions'][k]['startLine']})" for k in f["unknown_secrets"]))
        if f["missing_required_secrets"]:
            parts.append("missing_required_secret=" + ",".join(f["missing_required_secrets"]))
        print(f"  [SECRET-MISMATCH] {loc(f)} -> {f['uses']} ({'; '.join(parts)})", file=stream)
    for e in result["errors"]:
        print(f"  [ERROR] {loc(e)} {e.get('uses', '')}: {e['error']}", file=stream)
    for e in result.get("secret_errors", []):
        print(f"  [ERROR] {loc(e)} {e.get('uses', '')}: {e['error']}", file=stream)
    for a in result.get("advisories", []):
        why = ("required by the action but not enforced by the runner"
               if a["rule"] == "missing-required-input" else "required with a default")
        print(f"  [ADVISORY] {loc(a)} -> {a['uses']} (not passed: {','.join(a['inputs'])}; {why})", file=stream)
    for k in result.get("skipped", []):
        print(f"  [SKIPPED] {loc(k)} -> {k['uses']} ({k['reason']})", file=stream)
    for n in result.get("stale_cache", []):
        print(f"  [STALE-CACHE] {n['target']} cached {n['age_hours']}h ago was used ({n['reason']})", file=stream)
    for u in result.get("unpinned", []):
        print(f"  [UNPINNED] {loc(u)} -> {u['uses']}", file=stream)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Check GitHub Actions caller `with:` inputs and reusable-workflow `secrets:` against remote/local action.yml and workflow_call definitions."
    )
    ap.add_argument("paths", nargs="+", help="Workflow or composite action file(s), or a directory (e.g. .github/workflows)")
    ap.add_argument("--repo-root", default=".", help="Repository root for ./ local targets and SARIF paths")
    ap.add_argument("--cache-dir", default="", help="Optional directory to cache fetched remote YAML files")
    ap.add_argument("--offline", action="store_true", help="Do not make network requests (use local files and --cache-dir only)")
    ap.add_argument("--warn-unpinned", action="store_true", help="Also report remote refs that are not 40-character commit SHAs (exit code unchanged)")
    ap.add_argument("--lenient-required", action="store_true", help="Report required action inputs that are not passed as advisories (exit code unchanged) instead of mismatches; the runner does not check `required` for action inputs")
    ap.add_argument("--no-secrets", action="store_true", help="Do not compare `secrets:` of reusable-workflow calls with on.workflow_call.secrets (v0.3.0 behaviour)")
    ap.add_argument("--cache-max-age", type=float, default=DEFAULT_CACHE_MAX_AGE_HOURS, metavar="HOURS", help="Refetch cached tag/branch targets older than HOURS (default 24; full-SHA refs never expire; a negative value disables expiry)")
    ap.add_argument("--json", action="store_true", help="Emit JSON output")
    ap.add_argument("--sarif", metavar="PATH", help="Write SARIF 2.1.0 to PATH, or '-' for stdout (summary goes to stderr)")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = ap.parse_args(argv)
    if args.json and args.sarif == "-":
        ap.error("--json and --sarif - both write to stdout; give --sarif a file path")
    paths = [pathlib.Path(p) for p in args.paths]
    for p in paths:
        if not p.exists():
            ap.error(f"path not found: {p}")

    repo_root = pathlib.Path(args.repo_root)
    result = check_workflows(
        paths,
        repo_root=repo_root,
        cache_dir=pathlib.Path(args.cache_dir) if args.cache_dir else None,
        offline=args.offline,
        token=os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or None,
        warn_unpinned=args.warn_unpinned,
        lenient_required=args.lenient_required,
        cache_max_age_hours=None if args.cache_max_age < 0 else args.cache_max_age,
        check_secrets=not args.no_secrets,
    )

    if args.sarif:
        write_sarif(to_sarif(result, repo_root=repo_root), args.sarif)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        _print_summary(result, sys.stderr if args.sarif == "-" else sys.stdout)

    failed = (result["mismatch_count"] > 0 or result["error_count"] > 0
              or result.get("secret_mismatch_count", 0) > 0 or result.get("secret_error_count", 0) > 0)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
