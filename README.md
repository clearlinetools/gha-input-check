# gha-input-check

**Catch broken GitHub Actions input contracts before you merge Dependabot / Renovate updates.**

A single-file MIT-licensed Python CLI and composite GitHub Action that resolves remote `@ref` / `@sha` `action.yml` and reusable `workflow_call` definitions and checks caller workflows for:

- **Unknown inputs** passed under `with:` that the target action or reusable workflow no longer declares
- **Missing required inputs** (with no `default:`) omitted by the caller

Why this exists: static linters like `actionlint` and `arbitre` check built-in registries or local `./` paths, so in our [30-update public benchmark](https://github.com/clearlinetools/clearlinetools.github.io/tree/main/benchmarks/gha-inputs) they caught only **6 / 20** real input-drift upgrades, while security scanners (`zizmor`, `poutine`) caught **0 / 20**.

- **Try offline in your browser (no install):** <https://clearlinetools.github.io/gha-contract-guard-lab.html>
- **Read the 30-update study:** <https://clearlinetools.github.io/blog/github-actions-input-drift.html>

## Quick Start (GitHub Action)

```yaml
name: Check Action Inputs
on: [pull_request]
jobs:
  check-inputs:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: clearlinetools/gha-input-check@v0.1.0
        with:
          workflows-dir: .github/workflows
          github-token: ${{ secrets.GITHUB_TOKEN }}
```

## Quick Start (Local CLI)

Requires Python 3.9+ and `PyYAML` (zero other dependencies):

```bash
pip install pyyaml
python3 gha_input_check.py .github/workflows
```

Pass `GITHUB_TOKEN` to avoid unauthenticated rate limits or inspect private repositories:

```bash
GITHUB_TOKEN=ghp_your_token python3 gha_input_check.py .github/workflows
```

The CLI exits non-zero when unknown or missing required inputs are detected.

## Feedback & Extended CI Checks

Found an edge case, or want org-wide PR diffing (comparing old vs new refs across private reusable workflows, outputs, and secrets)? Open an issue in this repo or visit <https://clearlinetools.github.io/gha-contract-guard-lab.html>.

## License

MIT License — Clearline Tools.
