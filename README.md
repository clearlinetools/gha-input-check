# gha-input-check

> `Unexpected input(s) '…', valid inputs are ['…']`

The runner prints this as a warning and ignores the key; the job carries on. Find the `with:` key behind it before you merge. Try it on one pinned public file (needs Python 3.9 or later):

```bash
pip install pyyaml
curl -sSO https://raw.githubusercontent.com/clearlinetools/gha-input-check/v0.4.0/gha_input_check.py
curl -sSO https://raw.githubusercontent.com/psf/requests/611c6162cbc4ac2020a2f91c7cfa4f3abf9bbb60/.github/workflows/lock-issues.yml
python3 gha_input_check.py lock-issues.yml
```

```text
Checked 1 call(s) across 1 workflow file(s): 1 mismatch(es), 0 fetch/parse error(s).
  [MISMATCH] lock-issues.yml:16 :: action / step[0] -> dessant/lock-threads@89ae32b08ed1a541efecbab17912962a5e38981c (unknown=issue-lock-inactive-days (line 18),pr-lock-inactive-days (line 19))
```

The exit code is 1. At that commit the action declares `issue-inactive-days` and `pr-inactive-days`. This describes one pinned commit, not the project's current branch.

**No install:** [paste two YAML files into the free browser checker](https://clearlinetools.github.io/gha-contract-guard-lab.html). It works offline and sends nothing.

## What it checks

**Find `with:` inputs that a GitHub Action or reusable workflow does not declare, before you merge a version bump.**

`gha-input-check` reads your workflow files, fetches the `action.yml` or `workflow_call` definition behind every `uses:` line at the exact ref you call, and reports two kinds of mismatch:

- **Unknown inputs**: a key under `with:` that the target does not declare. On an action the runner prints `Unexpected input(s)` and ignores the key. On a reusable workflow GitHub documents an error.
- **Missing required inputs**: an input declared `required: true` with no `default:` that the caller does not pass.

One Python file, MIT license, runs locally, as a GitHub Action or as a pre-commit hook. Current release: **v0.4.0** (adds `workflow_call` `secrets:` contract checking for local and remote reusable workflows; use `--no-secrets` or `check-secrets: "false"` for v0.3.x behavior).

- No install: [try the free browser checker](https://clearlinetools.github.io/gha-contract-guard-lab.html). Paste two YAML files; the page works offline and sends nothing.
- Background: [seven input pitfalls with reusable workflows and actions](https://clearlinetools.github.io/blog/gha-reusable-workflow-input-pitfalls.html)

## Quick start

### One command

Needs Python 3.9 or later and PyYAML.

```bash
pip install pyyaml
curl -sSO https://raw.githubusercontent.com/clearlinetools/gha-input-check/v0.4.0/gha_input_check.py
python3 gha_input_check.py .github/workflows
```

### GitHub Action

```yaml
name: Check action inputs
on: [pull_request]
permissions:
  contents: read
jobs:
  check-inputs:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: clearlinetools/gha-input-check@v0.4.0
        with:
          workflows-dir: .github/workflows
          github-token: ${{ secrets.GITHUB_TOKEN }}
```

| Input | Default | Meaning |
|---|---|---|
| `workflows-dir` | `.github/workflows` | Directory of workflows, or one workflow file |
| `github-token` | empty | Optional. Raises rate limits and reads private repositories |
| `sarif-file` | empty | Optional path for a SARIF 2.1.0 file |
| `warn-unpinned` | `false` | Set to `true` to also list refs that are not 40-character commit SHAs |
| `check-secrets` | `true` | Set to `false` to skip `workflow_call` `secrets:` contract checks (v0.3.x behavior) |

The action installs Python 3.12 and PyYAML 6.0.1, then runs the same file. `--lenient-required`, `--cache-dir`, `--cache-max-age` and `--offline` are command-line options only. The action does not expose them as inputs.

To pin the action itself, replace `v0.4.0` with the full commit SHA of that tag.

## Show results in GitHub code scanning

```yaml
name: Check action inputs
on: [pull_request]
permissions:
  contents: read
  security-events: write
jobs:
  check-inputs:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: clearlinetools/gha-input-check@v0.4.0
        with:
          github-token: ${{ secrets.GITHUB_TOKEN }}
          sarif-file: gha-inputs.sarif
          warn-unpinned: "true"
      - uses: github/codeql-action/upload-sarif@v4
        if: always()
        with:
          sarif_file: gha-inputs.sarif
          category: gha-input-check
```

`if: always()` matters: the check step exits 1 when it finds a mismatch, and the upload has to run after that. The upload step needs the `security-events: write` permission. Code scanning is not available on every repository plan, and pull requests from forks get a read-only token.

From the command line:

```bash
python3 gha_input_check.py .github/workflows --sarif gha-inputs.sarif --warn-unpinned
```

| SARIF rule | Level | Changes the exit code |
|---|---|---|
| `unknown-input` | error | yes |
| `missing-required-input` | warning (note with `--lenient-required`) | yes (no with `--lenient-required`, for actions) |
| `unresolved-target` | warning | yes |
| `unpinned-ref` | warning | no |
| `required-input-with-default` | note | no |

Each result points at the `uses:` line or the offending `with:` key.

## Reading the output

A caller with one problem of each kind:

```yaml
# .github/workflows/release.yml
on: [push]
jobs:
  build:
    uses: ./.github/workflows/build.yml
    with:
      Branch: main
      nuget: true
  docs:
    uses: $/.github/workflows/build.yml
    with:
      branch: main
  lint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          repository: example-org/shared-actions
          path: vendor
      - uses: ./vendor/lint
      - uses: ./tools/setup
        with:
          Java-Version: '21'
```

`build.yml` declares `branch` (required) and `channel` (required, default `stable`). `tools/setup/action.yml` declares `java-version` and `distribution`, both required.

```text
$ python3 gha_input_check.py .github/workflows
Checked 4 call(s) across 2 workflow file(s): 2 mismatch(es), 0 fetch/parse error(s).
Not counted as mismatches: 2 advisory call(s), 1 call(s) skipped because the path only exists at run time.
  [MISMATCH] .github/workflows/release.yml:4 :: build -> ./.github/workflows/build.yml (unknown=nuget (line 7))
  [MISMATCH] .github/workflows/release.yml:20 :: lint / step[2] -> ./tools/setup (missing_required=distribution)
  [ADVISORY] .github/workflows/release.yml:4 :: build -> ./.github/workflows/build.yml (not passed: channel; required with a default)
  [ADVISORY] .github/workflows/release.yml:9 :: docs -> $/.github/workflows/build.yml (not passed: channel; required with a default)
  [SKIPPED] .github/workflows/release.yml:19 :: lint / step[1] -> ./vendor/lint (an earlier step (actions/checkout@v4) creates 'vendor' at run time)
```

| Line | Meaning | Exit code |
|---|---|---|
| `[MISMATCH]` | Unknown input, or a required input that is not passed | 1 |
| `[ERROR]` | The target could not be fetched or parsed | 1 |
| `[ADVISORY]` | Worth a look, but GitHub may accept it | unchanged |
| `[SKIPPED]` | A `./` step path that exists only at run time | unchanged |
| `[UNPINNED]` | With `--warn-unpinned`: a ref that is not a full commit SHA | unchanged |
| `[STALE-CACHE]` | An expired cached definition was used because a fresh copy was not available | unchanged |

Exit codes: `0` clean, `1` mismatch or unresolved target, `2` usage error. `--json` prints the same data, including `advisories`, `skipped` and, when it applies, `stale_cache`.

In the example, `Branch` satisfies `branch` and `Java-Version` satisfies `java-version`. Input names are compared without regard to case, for actions and for reusable workflows.

## Options added in v0.3.0

### `$/` self-repository references

`uses: $/.github/workflows/build.yml` and `uses: $/path/to/action` resolve inside the same repository, with the same rules as `./`. `$/...@ref` and paths outside the repository are reported as errors.

### `--cache-max-age HOURS`

With `--cache-dir`, fetched definitions are stored on disk. Tags and branches move, so a cached copy of `owner/repo@v4` is fetched again after 24 hours by default. A 40-character commit SHA never expires.

```bash
python3 gha_input_check.py .github/workflows --cache-dir .gha-cache --cache-max-age 6
python3 gha_input_check.py .github/workflows --cache-dir .gha-cache --offline
```

When an expired copy cannot be refreshed (`--offline`, or a network failure other than 404), the old copy is used and reported:

```text
  [STALE-CACHE] actions/checkout/action.yml@v4 cached 72.0h ago was used (offline)
```

A 404 on refresh is reported as an error and is not hidden by the old copy. A negative value turns expiry off, which was the v0.2.0 behaviour.

### `--lenient-required`

For actions, GitHub's own tools disagree about a missing required input. The runner's input loading does not check `required`. GitHub's language service reports "Missing required input". Whether the step fails depends on the action's code.

By default this tool reports it as a mismatch and exits 1. With `--lenient-required` it becomes an advisory:

```text
  [ADVISORY] .github/workflows/release.yml:20 :: lint / step[2] -> ./tools/setup (not passed: distribution; required by the action but not enforced by the runner)
```

A missing required input on a reusable workflow is always a mismatch.

### Paths that exist only at run time

A step such as `uses: ./vendor/lint` can point at a directory that an earlier `actions/checkout` step creates with `with.path`, or at a path outside the checkout. These are listed as `[SKIPPED]` and do not fail the check. If the earlier step checks out the same repository, the path is mapped back and checked.

## Measured on 81 public repositories

We pinned 81 open-source repositories to a commit each, fetched 1,061 files from their `.github/workflows` directories and 353 local action files, and ran v0.2.0 and v0.3.0 on the same bytes.

| | v0.2.0 | v0.3.0 | v0.3.0 `--lenient-required` |
|---|---:|---:|---:|
| Calls checked | 8,000 | 8,180 | 8,180 |
| Mismatches | 16 | 16 | 6 |
| Fetch or parse errors | 368 | 13 | 13 |
| Calls skipped (run-time paths) | n/a | 175 | 175 |
| Repositories with exit code 1 | 26 of 81 | 12 of 81 | 8 of 81 |

- 355 of the 368 errors in v0.2.0 were false errors in this tool: 158 `$/` references it did not understand and 197 `./` paths that exist only at run time. In v0.3.0, 180 of them are resolved and checked (no mismatch found) and 175 are skipped.
- The 13 remaining errors are remote refs that returned 404 without a token. Four of those calls use two 40-character refs in repositories that exist, so they may be a gap in this tool and not a broken reference.
- The 16 mismatches are the same in both versions. We compared each one with the target definition by hand: 6 calls pass 10 undeclared keys, and 10 calls omit a required action input. We did not run those workflows, so we do not know whether any of them fails.
- All 81 SARIF documents validate against the OASIS SARIF 2.1.0 schema. The browser checker's engine gives the same answer as the CLI on all 3,617 caller and target pairs.
- Tests: 33 Python unit tests and 9 tests for the browser engine pass.

Each number is for one pinned commit per repository, with tags and branches as they resolved on 2026-12-22. Twelve of the commits are older than September 2026, so these are not statements about any project's current branch. The 81 pinned commits, the SHA-256 of all 1,414 files and a script that re-runs the measurement are in [benchmarks/corpus-81](benchmarks/corpus-81):

```sh
python3 -m pip install PyYAML
python3 benchmarks/corpus-81/reproduce.py --limit 5   # first 5 repositories
python3 benchmarks/corpus-81/reproduce.py             # all 81
```

## How this differs from a workflow linter

A linter that works from a built-in list of popular actions, or only from local files, cannot see an input that a third-party action dropped in its latest release. In our earlier [30-update benchmark](https://github.com/clearlinetools/clearlinetools.github.io/tree/main/benchmarks/gha-inputs), 20 of 30 public version bumps introduced an input mismatch. With network access disabled and both versions of each file supplied:

| Offline comparison | Found, out of 20 | False alerts, out of 10 |
|---|---:|---:|
| PyYAML 6.0.1 with a 27-line script that compares against the fetched definition | 20 | 0 |
| actionlint 1.7.12 | 6 | 0 |
| arbitre 3.1.0 | 6 | 0 |
| zizmor 1.33.1 | 0 | 0 |
| poutine 1.1.7 | 0 | 0 |

`ghalint exp validate-input` also found all 20 once its cache was filled and lock data was supplied for tags. The script was written with the 20 cases in view, so its score shows how small the comparison is, not how good a tool is. These counts say nothing about the security checks those tools are built for. If you already run one that fetches target definitions, you may not need this.

## Limits

- This is a static comparison of names. It does not run workflows and cannot tell you whether a job fails.
- Input values and types are not checked. Outputs are not checked.
- `uses:` values that contain an expression cannot be resolved. `docker://` references are skipped.
- A run-time path is recognised only from `with.path` on an earlier step in the same job. A directory created by another job or inside an action is still reported as an error. A typo below such a path is skipped and missed.
- Without a token, definitions are read from `raw.githubusercontent.com`. Private repositories and some refs need `GITHUB_TOKEN`. The token path was not part of the 81-repository measurement.
- A tag or branch is checked as it resolves today. It may have pointed at a different commit when the caller was written.
- The rules follow GitHub's open-source runner and language service. We did not confirm them against GitHub's server-side validation. Two points to treat with care: reusable-workflow input names compared without regard to case, and the handling of `required: true` together with a `default`.
- The cache expiry is covered by unit tests only.
- YAML merge keys (`<<`), duplicate keys and tabs in flow syntax are handled differently by the CLI and the browser checker. None of these appeared in the 81 repositories.

## Browser checker

The [free browser checker](https://clearlinetools.github.io/gha-contract-guard-lab.html) compares one caller with one target in a single tab. Nothing is uploaded and it keeps working with the network off. Use it for a quick look at a pull request; use the CLI or the action to cover a whole repository.

## Tests

```bash
pip install pyyaml
python3 -m unittest test_gha_input_check.py
```

## Feedback

Found a false alert or a missed case? [Open an issue](https://github.com/clearlinetools/gha-input-check/issues) with the `uses:` line and the smallest caller that shows it.

## Free and paid

Everything in this repository is free under the MIT license. We are also asking whether teams would want a paid option. Nothing paid exists yet.

| | Free: this repository (MIT) | Paid: proposals only |
|---|---|---|
| What exists today | The CLI, the GitHub Action, the pre-commit hook and the browser checker, with every check described in this README | Nothing is built or sold. Two proposals: a one-time pass ($49) for a single migration review, and annual CI ($129/year) for recurring pull request checks |
| Price and payment | $0. No account, no license key | Proposed prices. No order, no pre-order and no payment is taken |
| What you can ask us | False alerts and missed cases | Paying by invoice, rules for a team (for example which findings block a merge across your repositories), or a summary of the findings for a migration review. These are questions we would like to hear, not features on offer |
| Where, and until when | [Issues](https://github.com/clearlinetools/gha-input-check/issues), any time | The [public question form](https://github.com/clearlinetools/gha-input-check/issues/new?template=ci-inquiry.yml) or, in private, `clearline-tools@agentmail.to`, until 2027-01-04 07:30 UTC. After that only the free column applies |

## License

MIT License. Clearline Tools.

## pre-commit

Run the check on every commit that touches a workflow or an `action.yml`, with [pre-commit](https://pre-commit.com):

```yaml
# .pre-commit-config.yaml
repos:
  - repo: https://github.com/clearlinetools/gha-input-check
    rev: v0.4.0
    hooks:
      - id: gha-input-check
```

The hook receives the staged files under `.github/workflows/` and any `action.yml` / `action.yaml`. Other YAML files are ignored.

Remote targets are fetched from GitHub, so the hook needs network access. Set `GITHUB_TOKEN` (or `GH_TOKEN`) in your shell to raise the API rate limit or to read private repositories. Options go through `args`. To keep the fetched definitions between runs, name a cache directory:

```yaml
      - id: gha-input-check
        args: [--cache-dir, .cache/gha-input-check]
```

Add `--offline` to make no network requests at all. It then reads local targets and that cache only, and a remote target that is not in the cache is reported as an error and blocks the commit.


## Secrets passed to reusable workflows (v0.4.0+)

Since v0.4.0, a job that calls a reusable workflow also has its `secrets:` block compared with
`on.workflow_call.secrets` of the called workflow at the exact ref called (both local `./` / `$/` and remote `owner/repo/.github/workflows/file.yml@ref`).

| Finding | When | SARIF rule |
| --- | --- | --- |
| `unknown_secret` | The job passes a secret name not declared under `on.workflow_call.secrets`. | `unknown-secret` (error) |
| `missing_required_secret` | The called workflow declares a secret with `required: true` and the job omits it. | `missing-required-secret` (error) |

- `secrets: inherit` is skipped (matches GitHub's workflow parser `actions/languageservices` `secrets.ts`).
- Secret names are compared case-insensitively; only names and line numbers are reported (never secret values or expressions).
- Pass `--no-secrets` (CLI) or `check-secrets: "false"` (GitHub Action) to skip secrets validation and match v0.3.x exit codes.
