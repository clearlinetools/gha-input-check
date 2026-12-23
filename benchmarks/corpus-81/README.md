# corpus-81: gha-input-check on 81 public repositories, reproducible

This folder lets you re-run the measurement behind the numbers in the
[gha-input-check README](../../README.md): one pinned commit from each of 81 public
open-source repositories, 1,414 files, and the results of v0.2.0 and v0.3.0 on the same bytes.

It contains no third-party workflow files. It lists where they are (repository, 40-character
commit, path, SHA-256) and downloads them from GitHub when you run it.

## Reproduce it

You need Python 3.9 or later, PyYAML, and network access to `raw.githubusercontent.com`.
No token, no account and no `git clone` of the 81 repositories.

```sh
git clone https://github.com/clearlinetools/gha-input-check
cd gha-input-check
python3 -m pip install PyYAML
python3 benchmarks/corpus-81/reproduce.py --limit 5     # first 5 repositories, about 10 seconds
python3 benchmarks/corpus-81/reproduce.py               # all 81, about 2 minutes
```

Other ways to run it:

```sh
python3 benchmarks/corpus-81/reproduce.py --repos psf/requests,astral-sh/uv   # pick repositories
python3 benchmarks/corpus-81/reproduce.py --tool-ref v0.2.0                   # the version with 368 errors
python3 benchmarks/corpus-81/reproduce.py --lenient-required                  # required inputs as advisories
python3 benchmarks/corpus-81/reproduce.py --tool path/to/gha_input_check.py   # your own build
```

The script does four things:

1. Downloads each file in `manifest.json` at its pinned commit and checks its size and SHA-256.
2. Runs `gha_input_check.py` once per repository as a subprocess, with `GITHUB_TOKEN` and
   `GH_TOKEN` removed from the environment.
3. Compares files, calls, mismatches, errors, skipped calls, the exit code and the list of
   mismatches with `summary.json`, which records the run of 2026-12-22.
4. Lists the remote `uses:` targets whose bytes are no longer the ones recorded on 2026-12-22.

It exits 0 when every selected repository matches the record, 1 when at least one differs, and
2 when a corpus file cannot be downloaded or fails its SHA-256 check.

Output of `--limit 5` on 2026-12-23:

```text
repository                                   files  calls  mism   err  skip exit  result
actions/runner                                  13     56     0     0     0    0  match
aio-libs/aiohttp                                 9     58     1     0     0    1  match
alacritty/alacritty                              2      5     0     0     0    0  match
apache/arrow                                    21    131     0     0     4    0  match
astral-sh/ruff                                   7    141     1     0     0    1  match
total (5 repositories)                          52    391     2     0     4    2  (last column: repositories with exit code 1)
recorded on 2026-12-22                          52    391     2     0     4    2

RESULT: all 5 repositories match the record of 2026-12-22.
```

## What was measured

| | v0.2.0 | v0.3.0 | v0.3.0 `--lenient-required` |
| --- | ---: | ---: | ---: |
| Workflow files checked | 1,059 | 1,059 | 1,059 |
| `uses:` calls checked | 8,000 | 8,180 | 8,180 |
| Input mismatches | 16 | 16 | 6 |
| Fetch or parse errors | 368 | 13 | 13 |
| Calls skipped as run-time paths | n/a | 175 | 175 |
| Advisories | n/a | 0 | 10 |
| Repositories with exit code 1 | 26 of 81 | 12 of 81 | 8 of 81 |

The corpus has 8,368 calls with a target to resolve. v0.2.0 checked 8,000 of them and reported
an error for 368. v0.3.0 checked 8,180, skipped 175 and reported an error for 13.

v0.3.1 adds a pre-commit hook and packaging files. Its `gha_input_check.py` is byte-for-byte the
v0.3.0 file and prints `0.3.0` for `--version`, so the v0.3.0 column is also the v0.3.1 result.

### The 368 errors of v0.2.0

| Cause | Calls | Repositories | In v0.3.0 |
| --- | ---: | ---: | --- |
| `$/` self-repository reference the tool did not understand | 158 | 11 | resolved and checked, 0 mismatches |
| `./` path that leaves the checkout (exists only while the job runs) | 153 | 2 | skipped |
| `./` path below a directory that an earlier step creates | 44 | 4 | 22 resolved and checked, 22 skipped |
| Remote target that returned HTTP 404 without a token | 13 | 4 | still reported |
| **Total** | **368** | | **13 errors** |

The first three rows are false errors in the tool: 158 + 153 + 44 = 355. Of those, 180 are now
resolved and checked (158 + 22) and 175 are skipped (153 + 22). A skipped call does not change
the exit code.

### The 16 mismatches

Both versions report the same 16 calls, in 10 repositories:

- 6 calls pass 10 `with:` keys that the target does not declare.
- 10 calls, in 6 repositories, omit an input the action marks `required: true` with no default.
  The runner does not check `required` for action inputs, so `--lenient-required` reports these
  as advisories.

`summary.json` lists every one of them with repository, workflow file, line and `uses:` value.
[repositories.md](repositories.md) has the per-repository table.

## Limits

- No workflow was run. Every result is a comparison of names in files.
- Each row describes one pinned commit, with tags and branches as they resolved on 2026-12-22.
  It is not a statement about any project's current branch. We did not contact the projects.
- A `uses:` target behind a tag or branch can change after 2026-12-22, and the result can change
  with it. `reproduce.py` prints which recorded targets have different bytes, so you can tell a
  moved ref from a real disagreement. Targets pinned to a full commit SHA do not move.
- The 13 remaining errors are remote refs that returned 404 when fetched without a token. For
  some of them we only know that every candidate file at that ref returned 404. We are not
  calling them broken.
- The 81 repositories are not a random sample. We started from 121 candidates and kept the ones
  whose commit and file list we could pin through a public module proxy. Large repositories and
  ones with unusual file names dropped out.
- The pinned commits date from 2022-12-08 to 2026-12-22. Twelve are older than September 2026
  because the proxy returned an old branch tip. For those, the result pairs an old caller with
  tags and branches as they resolved on 2026-12-22.
- Everything was fetched without a token. The authenticated API path was not measured.
- 1,061 files sit in the `.github/workflows` directories of the corpus. The checker reads the
  1,059 `.yml` and `.yaml` files directly in that directory. The other two are a Dockerfile and
  an `action.yml` in subdirectories.
- Dockerfiles are written as empty marker files after their SHA-256 is checked. The checker only
  tests that they exist.
- The rules come from GitHub's open-source runner and language service. They have not been
  checked against GitHub's server-side validation.

## Files

| File | Contents |
| --- | --- |
| `reproduce.py` | The script above. Python standard library only. MIT. |
| `manifest.json` | 81 entries: `repo`, `sha` (40 characters), `committed`, `commit_url`, and for each of the 1,414 files `path`, `sha256` and `bytes`. |
| `summary.json` | Totals, the error classes of v0.2.0, per-repository counts for both versions, the 16 mismatches and the 13 errors. |
| `remote_targets.sha256.json` | SHA-256 (or `HTTP 404`) of the 822 remote `uses:` targets as fetched on 2026-12-22. |
| `repositories.md` | The per-repository table, generated from `summary.json`. |

The scripts and data files in this folder are under the repository's [MIT license](../../LICENSE).
The workflow files they point to belong to their projects and stay under those projects' licenses.

This benchmark and the tool were built with AI assistance. We maintain gha-input-check.
