# Releasing the Corra SDK for Python

Releases go to PyPI as the `corra` project, owned by the Timefiber PyPI organisation. Publishing
uses **PyPI trusted publishing** (OpenID Connect from GitHub Actions): there is no PyPI API token
anywhere. Repository: <https://github.com/timefiber/corra-sdk-python>.

## One-time setup (owner)

Done once, before the first release; the full checklist lives with the platform notes.

- GitHub environments `testpypi` and `pypi` on this repository. `pypi` has required reviewers
  (a person approves every production upload) and a deployment rule allowing tags `v*` only.
- Trusted publishers (pending publishers until the project exists) on pypi.org and
  test.pypi.org: project `corra`, owner `timefiber`, repository `corra-sdk-python`, workflow
  `release.yml`, environment `pypi` (PyPI) / `testpypi` (TestPyPI).

## Release steps

1. Start from an up-to-date `main` with CI green.
2. Bump the version in `corra/_version.py` (the only place; the package and the user agent read
   it). Use [Semantic Versioning](https://semver.org/) and PEP 440 spelling (`1.1.0`, `1.1.0rc1`).
3. In `CHANGELOG.md` move the `[Unreleased]` notes under `## [X.Y.Z] - YYYY-MM-DD` and update the
   compare links at the bottom.
4. If the contracts changed: copy them into `models-src/`, run `python scripts/build_models.py`
   and `python scripts/generate_clients.py`, commit the result (CI runs both with `--check`).
5. Open a pull request, get it reviewed, merge when CI is green.
6. Tag the merge commit and push the tag:

   ```bash
   git switch main && git pull
   git tag -a vX.Y.Z -m "Corra SDK for Python X.Y.Z"
   git push origin vX.Y.Z
   ```

7. Watch **Actions > Release**. Approve the `pypi` deployment when TestPyPI has passed.
8. After it is on PyPI: import the API reference and tested examples into the docs site
   (tf-corra-docs) — `scripts/import_reference.sh python <version> docs/_build/html` there, and
   `scripts/export_snippets.sh <tf-corra-docs checkout>` here.

A dry run without a tag: **Actions > Release > Run workflow**. It builds, attests and publishes the
current version to TestPyPI only (an existing version there is skipped), then installs it back.

## What the release workflow does

| Job | What | Credentials |
|---|---|---|
| `build` | checks the tag equals `corra/_version.py`, generated code `--check`, `python -m build` (sdist + wheel), `twine check --strict`, GitHub build provenance attestation | `id-token` for Sigstore only |
| `testpypi` | uploads to TestPyPI | OIDC, environment `testpypi` |
| `testpypi-install` | `pip install "corra[crypto]==X.Y.Z"` from TestPyPI, imports it, runs `corra --version` | none |
| `pypi` | uploads the same files to PyPI with PEP 740 attestations (tags only) | OIDC, environment `pypi` |
| `github-release` | GitHub Release with the files and the CHANGELOG section (`rc`/`a`/`b` = pre-release) | `contents: write` |

The files uploaded to PyPI are the exact files built and attested in `build`; nothing is rebuilt.

## If something goes wrong

- **Failed before `pypi`**: nothing public changed. Fix, delete the tag
  (`git push --delete origin vX.Y.Z && git tag -d vX.Y.Z`), tag again.
- **Bad release on PyPI**: PyPI never allows a version to be uploaded twice, even after deletion.
  *Yank* it (pypi.org > corra > Manage > Releases > X.Y.Z > Options > Yank, with a reason):
  `pip install corra` then skips it unless pinned exactly. Fix forward with `X.Y.(Z+1)`. Delete a
  release only for leaked secrets or legal reasons. Mark the GitHub Release as such in its notes.
- **Trusted publishing refused** (`invalid-publisher`): the publisher on PyPI must match exactly
  owner, repository, workflow file name and environment; renaming any of them needs a new
  publisher entry.
