#!/usr/bin/env python3
"""MIT-licensed CLI: check GitHub Actions caller `with:` inputs against remote or local targets.

Resolves `uses:` targets for:
  - Reusable workflows: owner/repo/.github/workflows/<file>.yml@<ref>  (exact-case input names)
  - Actions:            owner/repo@<ref> or owner/repo/subdir@<ref>    (case-insensitive input names)
  - Local references:   ./.github/workflows/<file>.yml or ./path/to/action

Usage:
  python3 gha_input_check.py .github/workflows
  python3 gha_input_check.py .github/workflows/release.yml --json
  python3 gha_input_check.py .github/workflows --sarif gha-inputs.sarif --warn-unpinned
  python3 gha_input_check.py .github/workflows --cache-dir .gha-cache --offline

Exit codes: 0 = clean, 1 = mismatch or unresolved target, 2 = usage error.
`--warn-unpinned` findings never change the exit code.

License: MIT (Clearline Tools · https://clearlinetools.github.io/gha-contract-guard-lab.html)
"""
from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import os
import pathlib
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Iterator

import yaml

__version__ = "0.2.0"

INFO_URI = "https://github.com/clearlinetools/gha-input-check"
SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"

REMOTE_WORKFLOW_RE = re.compile(
    r"^(?P<owner>[^/\s]+)/(?P<repo>[^/\s]+)/(?P<path>\.github/workflows/[^@\s]+)@(?P<ref>[^\s]+)$"
)
REMOTE_ACTION_RE = re.compile(
    r"^(?P<owner>[^/\s]+)/(?P<repo>[^/@\s]+)(?:/(?P<subpath>[^@\s]+))?@(?P<ref>[^\s]+)$"
)
FULL_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
DOCKER_BUILTINS = {"args", "entrypoint"}
DOCKERFILE_ACTION: dict[str, Any] = {"runs": {"using": "docker", "image": "Dockerfile"}}

RULES: list[tuple[str, str, str, str]] = [
    (
        "unknown-input", "warning",
        "Input is not declared by the called action or reusable workflow",
        "The `with:` key is not declared by the target at the referenced version. Reusable workflows "
        "compare names exactly; actions compare them case-insensitively. Rename or remove the key.",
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
]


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
        unknown = sorted(k for k in sent_keys if k not in inputs)
        missing = sorted(
            k for k, spec in inputs.items()
            if _is_required_without_default(spec) and k not in sent_keys
        )
        return unknown, missing

    # Action (case-insensitive per GitHub Actions Runner ActionRunner.cs)
    raw_inputs = target_doc.get("inputs")
    inputs = raw_inputs if isinstance(raw_inputs, dict) else {}
    declared_lower = {str(k).lower() for k in inputs}
    if _is_docker_action(target_doc):
        declared_lower |= DOCKER_BUILTINS
    sent_lower = {k.lower() for k in sent_keys}
    unknown = sorted(k for k in sent_keys if k.lower() not in declared_lower)
    missing = sorted(
        str(k) for k, spec in inputs.items()
        if _is_required_without_default(spec) and str(k).lower() not in sent_lower
    )
    return unknown, missing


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
) -> bytes:
    if cache_dir is not None:
        cp = cache_dir / _cache_key(owner, repo, path, ref)
        if cp.is_file():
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
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / _cache_key(owner, repo, path, ref)).write_bytes(data)
    return data


def _resolve_local(uses: str, call_kind: str, repo_root: pathlib.Path) -> tuple[str, dict[str, Any]]:
    root = repo_root.resolve()
    target = (root / uses).resolve()
    if target != root and root not in target.parents:
        raise ValueError(f"Local target is outside the repository root: {uses}")
    if call_kind == "workflow":
        if "@" in uses:
            raise ValueError(f"A local reusable workflow cannot have an @ref: {uses}")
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


def resolve_target(
    uses: str,
    *,
    repo_root: pathlib.Path,
    call_kind: str = "action",
    cache_dir: pathlib.Path | None = None,
    offline: bool = False,
    token: str | None = None,
    fetcher=fetch_remote_file,
) -> tuple[str, dict[str, Any]] | None:
    """Resolve `uses:` into (kind, parsed_yaml_dict), or None for docker:// images.

    call_kind is decided by the call site: "workflow" for jobs.<id>.uses, "action" for steps[*].uses.
    """
    u = uses.strip()
    if call_kind == "action" and u.startswith("docker://"):
        return None
    if u.startswith("./"):
        return _resolve_local(u, call_kind, repo_root)

    opts = {"cache_dir": cache_dir, "offline": offline, "token": token}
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
    raise FileNotFoundError(f"Could not fetch action.yml/action.yaml for {u}: {last_err}")


def unpinned_ref(uses: str) -> str | None:
    """Return the mutable ref of a remote `uses:`, or None if local, docker:// or a full SHA."""
    u = uses.strip()
    if u.startswith(("./", "docker://")):
        return None
    m = REMOTE_WORKFLOW_RE.match(u) or REMOTE_ACTION_RE.match(u)
    return m["ref"] if m and not FULL_SHA_RE.match(m["ref"]) else None


# --------------------------------------------------------------------------- workflow scanning

def _iter_step_calls(job: str, steps: Any) -> Iterator[tuple[str, str | None, str, yaml.Node, Any]]:
    if not isinstance(steps, yaml.SequenceNode):
        return
    for idx, step_node in enumerate(steps.value):
        step = _node_map(step_node)
        if "uses" not in step:
            continue
        label = next(
            (step[k][1].value for k in ("id", "name")
             if k in step and isinstance(step[k][1], yaml.ScalarNode) and step[k][1].value),
            f"step[{idx}]",
        )
        yield job, label, "action", step["uses"][1], step["with"][1] if "with" in step else None


def iter_calls(root: yaml.Node) -> Iterator[tuple[str, str | None, str, yaml.Node, Any]]:
    """Yield (job, step_label, call_kind, uses_node, with_node_or_None).

    Accepts workflow files and composite action files (reported as job "runs").
    """
    top = _node_map(root)
    if "jobs" in top:
        for job_id, (_key, job_node) in _node_map(top["jobs"][1]).items():
            job = _node_map(job_node)
            if "uses" in job:
                yield job_id, None, "workflow", job["uses"][1], job["with"][1] if "with" in job else None
            if "steps" in job:
                yield from _iter_step_calls(job_id, job["steps"][1])
    elif "runs" in top:
        runs = _node_map(top["runs"][1])
        if "steps" in runs:
            yield from _iter_step_calls("runs", runs["steps"][1])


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


def check_workflows(
    paths: list[pathlib.Path],
    *,
    repo_root: pathlib.Path,
    cache_dir: pathlib.Path | None = None,
    offline: bool = False,
    token: str | None = None,
    warn_unpinned: bool = False,
    fetcher=fetch_remote_file,
) -> dict[str, Any]:
    files = _collect_files(paths)
    findings: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    unpinned: list[dict[str, Any]] = []
    checked_calls = 0
    resolved_cache: dict[tuple[str, str], Any] = {}

    def resolve(uses: str, call_kind: str) -> Any:
        key = (call_kind, uses)
        if key not in resolved_cache:
            try:
                resolved_cache[key] = resolve_target(
                    uses, repo_root=repo_root, call_kind=call_kind, cache_dir=cache_dir,
                    offline=offline, token=token, fetcher=fetcher,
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

        for job_id, step_label, call_kind, uses_node, with_node in iter_calls(root):
            uses = uses_node.value if isinstance(uses_node, yaml.ScalarNode) else ""
            where = {
                "workflow": str(wf), "job": job_id, "step": step_label, "uses": uses,
                "region": src.region(uses_node),
            }
            if warn_unpinned:
                ref = unpinned_ref(uses)
                if ref:
                    unpinned.append({**where, "ref": ref})
            try:
                resolved = resolve(uses, call_kind)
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
            except Exception as exc:
                errors.append({**where, "error": str(exc)})
                continue
            if unknown or missing:
                findings.append({
                    **where,
                    "kind": kind,
                    "unknown_inputs": unknown,
                    "missing_required_inputs": missing,
                    "unknown_input_regions": {k: src.region(with_nodes[k][0]) for k in unknown},
                })

    result = {
        "files_checked": len(files),
        "calls_checked": checked_calls,
        "mismatch_count": len(findings),
        "error_count": len(errors),
        "findings": findings,
        "errors": errors,
    }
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

    def add(rule: str, level: str, text: str, item: dict[str, Any], region: dict[str, int]) -> None:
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

    for f in result["findings"]:
        # The runner only warns about undeclared action inputs and does not enforce `required`.
        level = "error" if f["kind"] == "workflow" else "warning"
        target = f"{'reusable workflow' if f['kind'] == 'workflow' else 'action'} {f['uses']}"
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
    for f in result["findings"]:
        parts = []
        if f["unknown_inputs"]:
            parts.append("unknown=" + ",".join(
                f"{k} (line {f['unknown_input_regions'][k]['startLine']})" for k in f["unknown_inputs"]))
        if f["missing_required_inputs"]:
            parts.append("missing_required=" + ",".join(f["missing_required_inputs"]))
        print(f"  [MISMATCH] {loc(f)} -> {f['uses']} ({'; '.join(parts)})", file=stream)
    for e in result["errors"]:
        print(f"  [ERROR] {loc(e)} {e.get('uses', '')}: {e['error']}", file=stream)
    for u in result.get("unpinned", []):
        print(f"  [UNPINNED] {loc(u)} -> {u['uses']}", file=stream)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Check GitHub Actions caller `with:` inputs against remote/local action.yml and workflow_call definitions."
    )
    ap.add_argument("paths", nargs="+", help="Workflow or composite action file(s), or a directory (e.g. .github/workflows)")
    ap.add_argument("--repo-root", default=".", help="Repository root for ./ local targets and SARIF paths")
    ap.add_argument("--cache-dir", default="", help="Optional directory to cache fetched remote YAML files")
    ap.add_argument("--offline", action="store_true", help="Do not make network requests (use local files and --cache-dir only)")
    ap.add_argument("--warn-unpinned", action="store_true", help="Also report remote refs that are not 40-character commit SHAs (exit code unchanged)")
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
    )

    if args.sarif:
        write_sarif(to_sarif(result, repo_root=repo_root), args.sarif)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        _print_summary(result, sys.stderr if args.sarif == "-" else sys.stdout)

    return 1 if (result["mismatch_count"] > 0 or result["error_count"] > 0) else 0


if __name__ == "__main__":
    raise SystemExit(main())
