---
name: release
description: Guide through the Jumpstarter release process (branch, tag, FLS bump, operator bundle)
argument-hint: "Optional: version (e.g. '0.9.0-rc.1') or phase (e.g. 'operator-bundle', 'fls')"
---

# Jumpstarter Release

You are guiding the user through the Jumpstarter project release process.

Before proceeding, read `.claude/rules/releasing-operator.md` for operator-specific details.

Release input: $ARGUMENTS

## Conventions

- **Git tags** use a `v` prefix: `v0.8.1`, `v0.9.0-rc.1`
- **Container image tags** do NOT use a `v` prefix: `:0.8.1`, `:0.9.0-rc.1`
- **RC tag format**: `vX.Y.Z-rc.N` (with dot before N). Reject old formats like `rc1` or `-rc1`.
- **RC-first rule**: When a release branch has no final release tags yet, the first tag MUST be an RC. Never tag a direct `vX.Y.0` final on a new branch without at least one RC first.
- **FLS tags** do NOT use a `v` prefix: `0.3.0`, `0.4.0` (repo: `jumpstarter-dev/fls`)
- Python packages are versioned automatically from git tags via `hatch-vcs` — no manual version files.
- The `bundle/` directory is NOT committed to the repo.
- Preserve published tags and existing generated artifacts. Before generation, inspect `git status --short` and save any existing `bundle/`, `bundle.Dockerfile`, and `dist/install.yaml` under a task-specific `.scratch/` directory; restore them after validation/contribution. Stage only intended files.
- Release preparation and validation are local operations: use `KUBECONFIG=/dev/null`, with build intermediates under `.scratch/`. They do not authorize live-cluster tests.
- `GITHUB_USER` env var controls the fork for community-operators and for pushing version-bump PRs. Auto-detected via `gh api user -q .login` if not set.
- `UV_PUBLISH_TOKEN` env var is required for the manual PyPI publish fallback (final releases only). Must be set before running `uv publish`. The `publish-pypi.yaml` workflow uses OIDC trusted publishing and needs no token.
- Do NOT add image defaults to `controller/deploy/operator/api/v1alpha1/jumpstarter_types.go`. A Jumpstarter that names no image gets the ones in the operator's `RELATED_IMAGE_*` variables, which the `build-installer` and `bundle` targets in `controller/deploy/operator` set to the operator's own tag.

## Release branch policy

- During the RC cycle, keep `release-X.Y` open to authorized direct admin pushes for backports, release preparation, and tweaks. Check the actual repository rules and the user's authorization before pushing; do not bypass an existing review requirement.
- At the first final release (`vX.Y.0`), have a maintainer enable release-branch protection requiring reviews and the merge queue for subsequent changes. Protection is a final-release checklist item, not an RC prerequisite.
- Every release-branch change that also belongs on `main`, including applicable version updates, needs a PR to `main`. Backports already present on `main` need no additional PR. Track pending source PRs when backporting before their merge.

If SSH authentication fails, use command-scoped HTTPS rather than changing global Git configuration:

```bash
git -c url.https://github.com/.insteadOf=git@github.com: \
  -c credential.helper='!gh auth git-credential' push origin HEAD:release-X.Y
```

Investigate missing LFS objects before retrying a push. Only for a metadata-only change or tag whose required LFS content is already available remotely, use command-scoped `GIT_LFS_SKIP_PUSH=1`; do not disable LFS checks globally.

## Ordering constraint

```text
[optional FLS release] -> Makefile/FLS pin update -> commit -> tag push -> GitHub Release / [CI builds images] -> make bundle -> make contribute
```

If a new FLS version is needed, release FLS first so binaries exist before Jumpstarter CI builds the exporter image. Images must exist before bundle generation. The skill enforces this by splitting the process into phases.

## Steps

### 1. Gather context and determine release type

Fetch the latest remote state and detect the GitHub user early:

```bash
GITHUB_USER="${GITHUB_USER:-$(gh api user -q .login)}"
echo "GitHub user: $GITHUB_USER"

git fetch origin --tags
git branch --show-current
git branch -r | grep 'origin/release-'
git tag --sort=-version:refname | head -20
gh release list --limit 5
grep -E '^(VERSION|REPLACES) ' controller/deploy/operator/Makefile
# Current FLS pins in Jumpstarter
grep -E 'ARG FLS_VERSION=' python/Containerfile
rg -n 'DEFAULT_FLS_VERSION|fls_version:|--fls-version' \
  python/packages/jumpstarter-driver-flashers/jumpstarter_driver_flashers/client.py
```

Also inspect the FLS repo for unreleased work (local checkout preferred, e.g. `~/dev/fls`; otherwise use the GitHub API):

```bash
# Prefer local fls checkout (git-only; no gh/network required after fetch)
FLS_DIR="${FLS_DIR:-$HOME/dev/fls}"
# FLS release tags: X.Y.Z or X.Y.Z-rc.N (no v prefix). Ignore non-SemVer tags (e.g. ridesx).
FLS_TAG_RE='^[0-9]+\.[0-9]+\.[0-9]+(-rc\.[0-9]+)?$'
# Parse [package].version from Cargo.toml (ignore other version= keys)
cargo_pkg_version() {
  awk '
    /^\[package\]/ { in_pkg=1; next }
    /^\[/ { in_pkg=0 }
    in_pkg && /^version[[:space:]]*=/ {
      if (match($0, /"[^"]+"/)) { print substr($0, RSTART+1, RLENGTH-2); exit }
    }
  '
}
if git -C "$FLS_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  git -C "$FLS_DIR" fetch origin --tags
  # version:refname is SemVer-aware (0.10.0 > 0.9.0); filter out non-version tags first
  LATEST_FLS=$(git -C "$FLS_DIR" tag --list --sort=-version:refname | grep -E "$FLS_TAG_RE" | head -1)
  # Always read Cargo.toml from origin/main (not the working tree / current branch)
  CARGO_VER=$(git -C "$FLS_DIR" show origin/main:Cargo.toml | cargo_pkg_version)
  echo "Latest FLS tag (local): $LATEST_FLS"
  echo "Cargo.toml version (origin/main): $CARGO_VER"
  echo "Commits on origin/main since $LATEST_FLS:"
  git -C "$FLS_DIR" log --oneline "${LATEST_FLS}..origin/main"
  echo "Commit count: $(git -C "$FLS_DIR" rev-list --count "${LATEST_FLS}..origin/main")"
else
  # Fallback without local checkout — same SemVer filter/sort as the local path
  # (gh release view returns latest-by-date, which can disagree with highest SemVer tag)
  LATEST_FLS=$(gh api repos/jumpstarter-dev/fls/tags --paginate -q '.[].name' | grep -E "$FLS_TAG_RE" | sort -V -r | head -1)
  CARGO_VER=$(gh api "repos/jumpstarter-dev/fls/contents/Cargo.toml?ref=main" --jq '.content' | base64 -d | cargo_pkg_version)
  echo "Latest FLS tag: $LATEST_FLS"
  echo "Cargo.toml version (main): $CARGO_VER"
  gh api "repos/jumpstarter-dev/fls/compare/${LATEST_FLS}...main" --jq '{ahead_by, commits: [.commits[].commit.message|split("\n")[0]]}'
fi
```

Using the git state and `$ARGUMENTS` (if provided), resolve the following. Ask only for decisions the user has not already supplied, including whether FLS should remain unchanged:

1. **What type of release is this?**
   - **(A) Create a new release branch** — starting a new `X.Y` cycle from `main`
   - **(B) FLS release / bump** — release a new FLS version and/or bump the FLS pin in Jumpstarter (often done before tagging)
   - **(C) Tag a release** — cut an RC or final from an existing release branch
   - **(D) Operator bundle contribution** — generate and contribute the OLM bundle (after images are built)

2. **What version?** Suggest the next logical version based on existing tags. Examples:
   - Latest tag is `v0.8.1` → suggest `v0.9.0-rc.1` for a new branch, or `v0.8.2-rc.1` for a patch
   - Latest RC is `v0.9.0-rc.2` → suggest `v0.9.0-rc.3` or `v0.9.0` (final)

3. **Validate the version:**
   - Format must be `vX.Y.Z` or `vX.Y.Z-rc.N`
   - If this is a final release (`vX.Y.Z` without `-rc`), verify that at least one `vX.Y.Z-rc.*` tag exists. If not, warn the user and suggest creating an RC first.
   - If creating a new release branch, the first tag must be an RC (e.g., `vX.Y.0-rc.1`)

4. **Decide FLS action** from the gathered evidence. Compute:
   - `PINNED` = `FLS_VERSION` in `python/Containerfile` (check the flashers `DEFAULT_FLS_VERSION` fallback too; CLI/`flash()` defaults intentionally remain `None`)
   - `LATEST` = latest FLS release tag (from local tags when using a checkout; otherwise GitHub tags with SemVer sort)
   - `CARGO` = `version` in FLS `Cargo.toml` on `main`
   - `AHEAD` = commits on `main` since `LATEST` (count + short log)

   **Version comparisons must use SemVer precedence**, not string/lexicographic order.
   Examples: `0.10.0 > 0.9.0`; prereleases sort below the matching final (`0.4.0-rc.1 < 0.4.0`).
   Prefer `git tag --sort=-version:refname`, `sort -V`, or an equivalent SemVer library — never raw string `>` / `<`.

   Recommend exactly one action:

   | Condition | Recommendation |
   |---|---|
   | `AHEAD > 0` (unreleased commits on FLS `main`) | **Cut new FLS release** (step 2B Phase 0), then bump Jumpstarter pins. Suggest next version: if SemVer(`CARGO`) > SemVer(`LATEST`), use `CARGO`; otherwise propose a patch bump of `LATEST`. |
   | `AHEAD == 0` and `PINNED != LATEST` | **Bump pins only** to `LATEST` (no new FLS release needed). |
   | `AHEAD == 0` and `PINNED == LATEST` | **Leave FLS unchanged**. |
   | SemVer(`CARGO`) != SemVer(`LATEST`) and `AHEAD == 0` | Warn: `Cargo.toml` version does not match the published release tag — ask the user before proceeding. |
   | Pin files disagree with each other | Warn and fix pins to a single version before tagging. |

   Present the recommendation with the supporting numbers (`PINNED`, `LATEST`, `CARGO`, `AHEAD`) and the detected `GITHUB_USER` (so the user can override via `export GITHUB_USER=...` if needed), then ask the user to confirm or override.

### 2A. Create a new release branch

Only if the user selected type (A).

Create the branch from current `main`, following the release branch policy above:

```bash
git fetch origin
git checkout -b release-X.Y origin/main
git push origin release-X.Y
```

If rules block creation, ask a repository administrator to resolve the policy mismatch. Do not work around it through a different API or silently remove protection.

After pushing, inform the user:

- The branch push triggers CI to build images tagged with the branch name (e.g., `:release-0.9`)
- If a new FLS version is needed, do step 2B next; otherwise tag the first RC via step 2C (`vX.Y.0-rc.1`)

### 2B. Release FLS and bump Jumpstarter pins

Only if the user selected type (B), or chose to bump FLS as part of type (C).

Do this **before** tagging Jumpstarter when a new FLS binary is required — the exporter `Containerfile` downloads FLS assets at image build time.

FLS lives in a separate repo (`jumpstarter-dev/fls`). Jumpstarter pins the version in two places that must stay in sync:

| Location | What to update |
|---|---|
| `python/Containerfile` | `ARG FLS_VERSION=X.Y.Z` (pre-installed binary in the exporter image) |
| `python/packages/jumpstarter-driver-flashers/jumpstarter_driver_flashers/client.py` | `DEFAULT_FLS_VERSION` fallback for exporters without a usable FLS binary |

Keep the CLI and `flash()` defaults at `None`: they defer to the exporter's configured version or shipped binary before using the fallback. An explicit user request to keep FLS unchanged takes precedence over an optional upgrade recommendation.

#### Phase 0: Cut a new FLS release (skip if only bumping to an already-published version)

Work in the local `fls` checkout (commonly `~/dev/fls` or sibling of this repo):

```bash
cd /path/to/fls
git fetch origin
git checkout main
git pull --ff-only origin main
```

1. **Bump `Cargo.toml` version** to the new FLS version (no `v` prefix), e.g. `version = "0.4.0"`.
2. **Commit and push** to `main` (or the release branch used by that repo).
3. **Create the GitHub Release** — creating the release triggers `.github/workflows/release.yml`, which builds and uploads binaries for each target. FLS tags have NO `v` prefix.

   Final release:

   ```bash
   gh release create 0.4.0 \
     --repo jumpstarter-dev/fls \
     --title "0.4.0" \
     --generate-notes
   ```

   RC release (`X.Y.Z-rc.N`) — mark as prerelease:

   ```bash
   gh release create 0.4.0-rc.1 \
     --repo jumpstarter-dev/fls \
     --title "0.4.0-rc.1" \
     --generate-notes \
     --prerelease
   ```

4. **Wait for FLS CI** to finish uploading assets (`fls-x86_64-linux`, `fls-aarch64-linux-musl`, etc.):

   ```bash
   gh run list --repo jumpstarter-dev/fls --workflow=release.yml --limit 3
   gh run watch --repo jumpstarter-dev/fls <RUN_ID>
   ```

   Confirm assets exist before continuing (use the FLS version from Phase 0):

   ```bash
   gh release view <NEW_FLS_VERSION> --repo jumpstarter-dev/fls
   ```

#### Phase 1: Bump FLS pins in Jumpstarter

On the Jumpstarter branch that will carry the bump (`main` for a PR, or `release-X.Y` when tagging):

1. **`python/Containerfile`** — set `ARG FLS_VERSION=` to the new version.
2. **`python/packages/jumpstarter-driver-flashers/jumpstarter_driver_flashers/client.py`** — update `DEFAULT_FLS_VERSION` to the same version, preserving the `None` CLI/`flash()` defaults.
3. **Commit** (or include these file changes in the same pre-tag commit as the operator Makefile bump in step 2C).

Do not proceed to Jumpstarter image builds until the FLS release assets are published.

### 2C. Tag a release

Only if the user selected type (C), or continuing from step 2A.

If a new FLS version is part of this release, complete step 2B (FLS release + pin bump) before or as part of Phase 1 below.

#### Phase 1: Pre-tag code changes

Ensure you are on the correct `release-X.Y` branch:

```bash
git fetch origin
git checkout release-X.Y
git pull --ff-only origin release-X.Y
```

**Update version references:**

1. **`controller/deploy/operator/Makefile`** — update:
   - `VERSION ?= X.Y.Z` (or `X.Y.Z-rc.N` for RCs, no `v` prefix)
   - `REPLACES ?= jumpstarter-operator.vPREVIOUS` — must point to the most recently published version in the OLM channel (including RCs). Check existing tags to determine the correct value. For the first release on a new branch, check what the last published version was across all branches.

2. **FLS pins (if bumping)** — update the image pin and fallback (see step 2B):
   - `python/Containerfile` → `ARG FLS_VERSION=`
   - `python/packages/jumpstarter-driver-flashers/jumpstarter_driver_flashers/client.py` → `DEFAULT_FLS_VERSION`

3. **Regenerate manifests and set the operator image tag:**

   ```bash
   make -C controller/deploy/operator build-installer
   grep newTag controller/deploy/operator/config/manager/kustomization.yaml   # all three must show X.Y.Z
   ```

   `build-installer` runs `make manifests generate` and then sets the operator, controller and exporterset-controller `newTag` in `config/manager/kustomization.yaml` from `VERSION`. It needs no images, so it belongs in this pre-tag commit. The `bundle` target in step 2D sets the same tag, but only after the tag is cut, so without this step the tagged tree keeps the previous release's image tag.

4. **Commit and push according to the release branch policy.** Files to review and include:
   - `controller/deploy/operator/Makefile`
   - `controller/deploy/operator/config/manager/kustomization.yaml`
   - Any other files changed by the `build-installer` target
   - FLS pin files (if bumped): `python/Containerfile`, `python/packages/jumpstarter-driver-flashers/jumpstarter_driver_flashers/client.py`

   For an authorized direct admin push during the RC cycle, stage the explicit files, commit, then push `HEAD:release-X.Y` to upstream. Open a separate PR for changes that should carry to `main`.

   When reviews are required, push to the user's fork and create a PR targeting the release branch:

   ```bash
   BUMP_BRANCH="release-X.Y-version-bump-X.Y.Z"
   git checkout -b "$BUMP_BRANCH"
   git add controller/deploy/operator/Makefile controller/deploy/operator/config/manager/kustomization.yaml
   # Add any reviewed generated changes and FLS pin changes explicitly.
   git commit -m "chore: bump version to X.Y.Z"

   # Push to fork — use the remote pointing to GITHUB_USER's fork.
   # Common names: "upstream" or the user's username. Check with `git remote -v`.
   git push <fork-remote> "$BUMP_BRANCH"

   gh pr create \
     --title "chore: bump version to X.Y.Z" \
     --body "Version bump for release X.Y.Z" \
     --head "${GITHUB_USER}:${BUMP_BRANCH}" \
     --base release-X.Y
   ```

   Wait for the merge queue to complete. Monitor with `gh pr view <PR_URL> --json state,mergeStateStatus` or watch for the merge notification.

#### Phase 1.5: Sync local branch after merge

After a preparation PR merges, fetch and fast-forward the clean local release branch before tagging. Keep the PR branch intact; if the release branch has diverged, inspect it rather than discarding commits:

```bash
git checkout release-X.Y
git fetch origin
git merge --ff-only origin/release-X.Y
```

#### Phase 2: Tag and GitHub Release

<!-- pyml disable-next-line md029 -->
5. **Create and push the git tag:**

   ```bash
   git tag -a vX.Y.Z -m "Jumpstarter vX.Y.Z"       # or vX.Y.Z-rc.N
   git push origin vX.Y.Z
   ```

6. **Create the GitHub Release:**

   ```bash
   # For a release candidate:
   gh release create vX.Y.Z-rc.N \
     --title "vX.Y.Z-rc.N" \
     --prerelease \
     --generate-notes \
     --notes-start-tag vPREVIOUS_TAG

   # For a final release:
   gh release create vX.Y.Z \
     --title "vX.Y.Z" \
     --generate-notes \
     --notes-start-tag vPREVIOUS_TAG
   ```

   Use the previous tag as `--notes-start-tag` to scope the generated release notes.

   Preserve the previous release-note structure and cumulative contributor credits. Describe the increment separately, attribute original authors and backport authors without double-counting, and count squashed backports as such rather than claiming they were merged PRs. Use `--notes-file` for the reviewed notes. Never move a published tag to incorporate a correction.

#### Phase 3: Wait for CI

The tag push triggers:

- `build-images.yaml` — builds and pushes all container images
- `trigger-packages.yaml` — dispatches index generation to `jumpstarter-dev/packages`; the downstream build/deploy must also succeed

The GitHub Release triggers:

- `release-operator-installer.yaml` — uploads `operator-installer.yaml` to the release
- `publish-pypi.yaml` — builds and publishes the Python packages to PyPI (final releases only, RC releases are skipped)

Tell the user that CI is now building the container images and you will monitor progress.

Find the CI run triggered by the tag and monitor it:

```bash
# Find the run triggered by the tag push
gh run list --workflow=build-images.yaml --limit 3 --json databaseId,status,conclusion,headBranch,event,createdAt

# Watch the run until it completes (use the databaseId from above)
gh run watch <RUN_ID>
```

Inspect failures with `gh run view <RUN_ID> --log-failed` before retrying. For an unattended agent, use scheduled follow-up rather than a blocking watch or a polling loop (see Follow-up below). Verify every image matrix job and attestation, not just that the run started.

Download the published `operator-installer.yaml` into `.scratch/`, compare it with the installer generated from the tagged tree, and verify that operator, controller, and exporterset-controller all use the release tag without `v`.

For RC packages, verify the downstream workflow and the actual index:

```bash
gh api repos/jumpstarter-dev/packages/actions/workflows/publish-index.yml --jq '{id,state}'
gh run list --repo jumpstarter-dev/packages --workflow publish-index.yml --limit 5
curl -fsSL https://pkg.jumpstarter.dev/rc/simple/jumpstarter/
```

Confirm both the wheel and source archive contain the expected PEP 440 version (e.g. `0.10.0rc3`). If the workflow is `disabled_inactivity`, re-enable and dispatch it within the release authorization, then follow its build/deploy to completion. A successful dispatch alone is not publication. RC PyPI runs should be skipped.

When the build-images workflow succeeds, inform the user and proceed to Phase 4 (for final releases) or skip directly to step 2D.

#### Phase 4: Publish to PyPI (final releases only)

**Skip this phase entirely for RC releases.** Only final releases (`vX.Y.Z` without `-rc`) are published to PyPI; RCs are published to the internal package repo instead.

**Prerequisite:** Check out the tag so `hatch-vcs` derives the correct version:

```bash
git checkout vX.Y.Z   # detached HEAD is fine
```

First check the automated `publish-pypi.yaml` release run and package availability; use this manual fallback only for missing publication. Build all workspace packages into a new scratch directory so existing artifacts are preserved:

```bash
mkdir -p .scratch/pypi-X.Y.Z
uv build --project python --all --out-dir .scratch/pypi-X.Y.Z

# Verify the version in the built filenames matches the release
ls .scratch/pypi-X.Y.Z/ | head -20
```

Confirm the `.whl` and `.tar.gz` filenames contain the expected version (e.g., `X.Y.Z`, no `.devN` suffix). If versions look wrong, ensure `git describe --tags --exact-match` resolves to the correct tag.

**Exclude `hatch-pin-jumpstarter`** — it has independent versioning (0.1.0) and will fail if already on PyPI. Only publish the `X.Y.Z`-versioned packages:

```bash
# Requires UV_PUBLISH_TOKEN set to a PyPI API token
${UV_PUBLISH_TOKEN:?ERROR: UV_PUBLISH_TOKEN is not set — get a PyPI API token first}
uv publish .scratch/pypi-X.Y.Z/jumpstarter-X.Y.Z* .scratch/pypi-X.Y.Z/jumpstarter_*-X.Y.Z*
```

**PyPI rate limit on new projects:** PyPI returns `429 Too Many Requests — Too many new projects created` when an account registers too many new projects in a short window. `uv publish` stops on the first failure, so a bulk upload of all packages will abort mid-batch if any are new.

**Strategy when rate-limited:**

1. Check which packages already exist on PyPI (any version):

   ```bash
   for f in .scratch/pypi-X.Y.Z/jumpstarter-X.Y.Z-py3-none-any.whl .scratch/pypi-X.Y.Z/jumpstarter_*-X.Y.Z-py3-none-any.whl; do
     name=$(basename "$f" | sed 's/-X.Y.Z-.*//' | tr '_' '-')
     code=$(curl -s -o /dev/null -w "%{http_code}" "https://pypi.org/pypi/${name}/json")
     [ "$code" = "200" ] && echo "EXISTS: $name" || echo "NEW:    $name"
   done
   ```

2. Publish existing packages one at a time (they won't hit the new-project limit):

   ```bash
   uv publish .scratch/pypi-X.Y.Z/<existing_package>-X.Y.Z*
   ```

3. For new packages, wait for the rate limit to reset (typically a few hours, sometimes ~24h) and retry:

   ```bash
   uv publish .scratch/pypi-X.Y.Z/<new_package>-X.Y.Z*
   ```

4. Report to the user which packages succeeded and which are still pending.

The `publish-pypi.yaml` workflow uses PyPI Trusted Publishing (OIDC, no token) on GitHub Release publication. A pending publisher does not pre-create the PyPI project — the first publish creates it, so the new-project rate limit can still apply on the first release of a new package.

After publishing, verify a representative package is available:

```bash
pip index versions jumpstarter 2>/dev/null || pip install jumpstarter==X.Y.Z --dry-run
```

### 2D. Operator bundle contribution

Only if the user selected type (D), or continuing after step 2C.

#### Verify images exist

Before generating the bundle, confirm the container images for this version are available:

```bash
gh run list --workflow=build-images.yaml --limit 5
```

The user can also check `quay.io/jumpstarter-dev/jumpstarter-controller:X.Y.Z` directly.

#### Verify correct branch state

During long CI waits, the user may have switched branches. Before generating the bundle, verify HEAD matches the intended release tag and the version is correct. A locally prefixed release branch or detached tag is fine; the commit matters:

```bash
CURRENT_VERSION=$(grep '^VERSION ?= ' controller/deploy/operator/Makefile | awk '{print $3}')
test "$(git rev-parse HEAD)" = "$(git rev-parse 'vX.Y.Z^{commit}')"
test "$CURRENT_VERSION" = "X.Y.Z"
git status --short
```

Stop on a mismatch or unexpected tracked edits. Preserve user work before switching; do not automatically check out a different branch and continue.

#### Generate the OLM bundle

For new or changed owned CRDs, follow **New or changed CRDs: visibility and examples** in `.claude/rules/releasing-operator.md`. Recommend visible APIs with descriptions and examples for user/admin configuration, or `internal-objects` for implementation-only APIs; explain the recommendation and ask the user when the intended audience or a visibility change needs a decision. Do not hide resources just to suppress validation warnings.

```bash
make -C controller/deploy/operator bundle
controller/deploy/operator/bin/operator-sdk bundle validate controller/deploy/operator/bundle --select-optional suite=operatorframework
```

#### Verify the bundle output

```bash
# Image references should show :X.Y.Z (no :latest, no :vX.Y.Z)
grep -E "containerImage|image: quay" controller/deploy/operator/bundle/manifests/jumpstarter-operator.clusterserviceversion.yaml

# Release config
cat controller/deploy/operator/bundle/release-config.yaml
```

Verify channel, OpenShift range, `replaces`, and `skipRange` against the last published catalog version. Confirm owned-CRD descriptions and expected `alm-examples` survive generation, including both architecture pairs when provided. Report warnings and their ownership; local validation does not establish OpenShift console behavior. If end-to-end publication is already authorized and these values match, continue; ask about unexpected differences.

#### Contribute to community-operators

**Note:** The `contribute` target depends on the `bundle` target internally and will re-run bundle generation. This means the branch state guard above is critical — if the wrong branch is checked out, the `contribute` target will silently produce a wrong bundle.

**Pre-check: Ensure forks exist** under `GITHUB_USER`. If they don't, the `contribute` target will fail mid-way:

```bash
for REPO in k8s-operatorhub/community-operators redhat-openshift-ecosystem/community-operators-prod; do
  if ! gh repo view "${GITHUB_USER}/$(basename $REPO)" &>/dev/null; then
    echo "Forking $REPO..."
    gh repo fork "$REPO" --clone=false
  fi
done
```

Inspect both nested repositories for user changes and existing release branches first. The current script uses `checkout -B`, which resets a matching local branch: use it only for a fresh contribution branch in clean repositories. For an existing contribution, inspect and update it without resetting or force-pushing. Read any repository instructions and PR templates before creating the PRs.

Then run the contribute script:

```bash
# GITHUB_USER controls which fork the contribute script uses
# The script prompts for y/N; it does not implement AUTO_CONFIRM.
make -C controller/deploy/operator contribute GITHUB_USER="${GITHUB_USER}"
```

For already-authorized noninteractive publication, supply `y` on stdin. Review the generated commits, retain their Signed-off-by trailers, and add any required assistant attribution before pushing. After the script completes, push to the fork and create PRs using `gh`:

```bash
BRANCH="jumpstarter-operator-release-X.Y.Z"

cd controller/deploy/operator/contribute/community-operators
git push user "$BRANCH"

cd ../community-operators-prod
git push user "$BRANCH"
```

Then create PRs on both repos:

```bash
# PR for community-operators
cd controller/deploy/operator/contribute/community-operators
gh pr create --repo k8s-operatorhub/community-operators \
  --title "operator jumpstarter-operator (X.Y.Z)" \
  --body "Release X.Y.Z of the jumpstarter-operator for the alpha channel." \
  --head ${GITHUB_USER}:$BRANCH --base main

# PR for community-operators-prod
cd ../community-operators-prod
gh pr create --repo redhat-openshift-ecosystem/community-operators-prod \
  --title "operator jumpstarter-operator (X.Y.Z)" \
  --body "Release X.Y.Z of the jumpstarter-operator for the alpha channel." \
  --head ${GITHUB_USER}:$BRANCH --base main
```

The `GITHUB_USER` variable was detected in step 1 and is used throughout.

#### Follow through catalog publication

Use the downstream completion checks in `.claude/rules/releasing-operator.md`. Neither creating nor merging the bundle PRs completes publication: Kubernetes needs its release workflow, and OpenShift needs the generated FBC PR and its final release pipeline. Restore preserved local artifacts after contribution and remove only task-created scratch files when they are no longer needed.

### 3. Post-release steps

#### Protect the branch at the first final release

When cutting `vX.Y.0`, have a repository maintainer add `release-X.Y` to the ruleset requiring reviews and the merge queue for subsequent changes, and verify that protection is active. Do not require this during the RC cycle. Report an outstanding maintainer action explicitly rather than marking the checklist complete.

#### Synchronize applicable changes to main

Open a PR to `main` for each applicable release-branch tweak, including version preparation where appropriate, not just infrastructure fixes. Separate unrelated fixes from version bumps. Track these PRs through review and merge; do not self-approve or bypass the merge queue. Backports already on `main` need no duplicate PR.

#### Follow-up

For long-running builds and catalog pipelines, schedule follow-up when automation is available. Record the release SHA/tag, run IDs, PR URLs, pending steps, and any artifact backups needing restoration. Refresh that state as work advances rather than treating the initial prompt as current status. Continue authorized release work, report meaningful transitions or precise blockers, and avoid repetitive unchanged updates. Remove the follow-up job when publication and main synchronization are complete; at expiry summarize remaining work without claiming completion.

#### Checklist

Present a checklist of what was done (mark completed items) and what remains:

- [ ] Release branch created (if new `X.Y` cycle)
- [ ] Release branch protected with required reviews and merge queue (first final release only)
- [ ] FLS released in `jumpstarter-dev/fls` (if new FLS version) and release assets uploaded
- [ ] FLS image pin and `DEFAULT_FLS_VERSION` fallback updated if requested; `None` defaults preserved
- [ ] Operator Makefile VERSION and REPLACES updated
- [ ] Operator image tag (`newTag` in `config/manager/kustomization.yaml`) matches VERSION in the pre-tag commit
- [ ] Git tag created and pushed
- [ ] GitHub Release created (with `--prerelease` for RCs)
- [ ] All release image jobs and attestations succeeded
- [ ] Published `operator-installer.yaml` matches the tagged build and all three image tags
- [ ] RC index build/deploy succeeded and wheel/source archive are available (RCs only)
- [ ] PyPI publication verified (final releases only; skipped for RCs)
- [ ] OLM bundle generated and verified (`make -C controller/deploy/operator bundle`)
- [ ] New/changed CRDs classified as user/admin-facing or internal, with user decisions resolved and examples/visibility metadata verified
- [ ] Community-operators PRs created (`make -C controller/deploy/operator contribute` + `gh pr create`)
- [ ] Kubernetes catalog PR merged and downstream release/OperatorHub publication succeeded
- [ ] OpenShift bundle and FBC PRs merged; final release pipeline published all intended indices
- [ ] Applicable changes merged into `main` through PRs
- [ ] Preserved artifacts restored, task scratch cleaned, and follow-up automation removed
