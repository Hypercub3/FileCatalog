# SYNC.md — Portable Repository Maintenance & Release Workflow

A drop-in, zero-config **`sync`** workflow for keeping any GitHub application or library repository synchronized across source code, quality gates, documentation, builds, Git history, and GitHub Releases.

> **Usage**: Place `SYNC.md` in a repository root (or reference it from `AGENTS.md` / `CLAUDE.md`). When the user invokes `sync`, run the workflow below from start to finish using live repository auto-discovery.

---

## Invocation Variants

- **`sync`**: Standard sync using auto-discovery, change classification, and automatic patch-version bump when release-triggering changes exist.
- **`sync vX.Y.Z`** *(or `sync X.Y.Z`, matching the repository's tag prefix)*: Explicitly sets the target release version instead of auto-bumping the patch version.
- **`sync --replace`**: Explicitly authorizes replacing release assets and/or release notes on an already-published GitHub Release for the current version.
  - **Safety rule**: **Never** overwrite or delete assets on an already-published GitHub Release unless `--replace` is explicitly requested.

---

## Step 1 — Auto-Discover Repository & Classify Changes

Perform read-only inspection to learn the repository's conventions before modifying any files.

### 1.1 Auto-Discovery Checklist

1. **Default / Release Branch & Remote URL**:
   - Inspect `git branch --show-current`, `git symbolic-ref refs/remotes/origin/HEAD`, `git remote get-url origin`, or `gh repo view --json defaultBranchRef,url`.
   - **Safety stop**: If the working tree is on a detached HEAD or a non-release feature branch, pause and confirm with the user before committing, tagging, or releasing.
2. **Latest Tag & Prior Release Pattern**:
   - Run `git describe --tags --abbrev=0` (if tags exist) and `gh release list --limit 5`.
   - Inspect the latest release (`gh release view <latest_tag> --json tagName,assets,body`) to learn:
     - Tag prefix convention (`vX.Y.Z` vs `X.Y.Z`).
     - Whether releases attach binary/archive assets, checksum files, or release notes only.
     - Asset naming and staging directory conventions (if local artifacts are archived in-repo or in a release staging folder).
3. **Version Source Files**:
   - Locate all version declarations across standard manifests and source files (e.g., `pyproject.toml`, `package.json`, `Cargo.toml`, `*.csproj`, `pubspec.yaml`, `pom.xml`, `VERSION`, or `__version__` / `version` constants in `src/`).
   - If a prior tag exists, run `git show <latest_tag> --stat` to catch any custom version files updated in previous releases.
4. **Pre-Release Quality Gates**:
   - Detect test, lint, type-check, and build verification commands from project manifests (`pyproject.toml`, `package.json`, `Cargo.toml`, `Makefile`, `justfile`, etc.), `.github/workflows/`, and developer documentation.
5. **Release Mode**:
   - Inspect `.github/workflows/` (or other CI configs), local build/packaging scripts, and prior GitHub Releases to classify the repository into one of three modes:
     - **Mode A — Local Build + `gh` Upload**: Builds and packages release artifacts locally, then uploads them via `gh release create`.
     - **Mode B — CI / Tag-Triggered Build**: Pushing a release tag triggers a GitHub Actions (or other CI) workflow that builds and publishes the release artifacts.
     - **Mode C — Tag & Release Notes Only**: Source, web, or library release with no binary attachments.
   - **Ambiguity stop**: For a brand-new repository with no prior releases where the intended release mode is unclear, pause and ask the user once before proceeding.

### 1.2 Classify Changes Since Latest Tag

1. Run `git status`, `git diff`, and `git log <latest_tag>..HEAD` (or full commit history if no tags exist yet).
2. Classify all uncommitted and unreleased changes:
   - **Release-triggering changes**: Modifications to application or library source code, runtime assets, build/packaging scripts, dependency manifests/lockfiles, or CI/release definitions that affect shipped output.
   - **Non-release changes**: Modifications strictly confined to documentation (`README.md`, `docs/`, `CHANGELOG.md`, `AGENTS.md`, `SYNC.md`, etc.), `.gitignore`, or tests only.
3. Determine version action:
   - **Release-triggering changes**:
     - Use the explicit version if provided (`sync vX.Y.Z` or `sync X.Y.Z`); otherwise **auto-bump the patch version** (preserving the repository's tag prefix, e.g., `v1.2.3` → `v1.2.4`; if no prior tag or version exists, use `v0.1.0` or confirm the initial version if unclear).
     - Update all discovered version files so they remain in sync.
   - **Non-release changes** *(without an explicit version or `--replace`)*:
     - Do **not** bump the version, do **not** create a tag, and **skip** building or packaging release artifacts.

---

## Step 2 — Pre-Release Quality Gates (Blocking)

1. Run all discovered quality gates from the repository root (tests, linters, format checks, type checks, and build/smoke checks as applicable).
2. **Hard stop**: If any gate fails, abort `sync` immediately and report the failures before building release packages, committing, tagging, or publishing.
3. Ensure temporary test artifacts, coverage outputs, or cache directories created during verification are not staged or tracked in Git.

---

## Step 3 — Documentation Audit & Update

1. Auto-discover documentation files (`README.md`, `docs/**`, `CHANGELOG.md` if present, API/CLI references, installation, user, architecture, and development guides).
2. Compare all changes since `<latest_tag>` against the documentation and update every affected file so docs accurately match the current code, defaults, and behavior:
   - Current version references, badges, and latest release links.
   - Added, changed, or removed features, CLI flags, UI controls, configuration keys, and default values.
   - Updated installation prerequisites, dependencies, build instructions, or test suite details.
   - Update `CHANGELOG.md` only if the repository already maintains one, following its existing format.

---

## Step 4 — Build & Package Release Artifacts *(Release-Triggering or `--replace` Only)*

Skip this step entirely for non-release (docs/tests-only) syncs.

- **Mode A — Local Build + `gh` Upload**:
  1. Run the discovered build and packaging scripts from the repository root.
  2. Verify all expected output artifacts exist and have modification timestamps newer than the latest source change.
  3. Follow the repository's existing asset naming and staging conventions.
  4. If binary or archive assets are produced (or prior releases include checksums), generate SHA-256 checksums (`lowercase_hex  filename`) using the host OS's standard checksum tool (e.g., `sha256sum`, `shasum -a 256`, or `Get-FileHash`).
  5. Draft categorized release notes containing:
     - A download table with exact file sizes in MB (when attaching binaries/archives).
     - A categorized **What's Changed** summary covering all commits since `<prev_tag>`.
     - A Full Changelog comparison link (`https://github.com/<owner>/<repo>/compare/<prev_tag>...<tag>`).
     - Verification instructions and exact SHA-256 checksums matching the generated checksum file (if applicable).

- **Mode B — CI / Tag-Triggered Build**:
  1. Do not duplicate CI-built release binaries locally.
  2. Prepare categorized release notes and the compare link in case the CI workflow leaves release notes blank or minimal.

- **Mode C — Tag & Release Notes Only**:
  1. Skip binary packaging.
  2. Prepare categorized release notes and the compare link.

---

## Step 5 — Git Hygiene, Commit & Push

1. **Repository Hygiene Guard**:
   - Inspect `git status --short` and `git diff --cached`.
   - Confirm `.gitignore` excludes build outputs, caches, temporary test directories, local secrets/environment files (`.env`, credentials, tokens), and machine-specific runtime configs.
   - Verify no untracked or ignored build artifacts, release binaries, or local secret/config files are staged.
2. Stage all intended source, test, version, and documentation changes and commit to the detected release branch with a concise, descriptive commit message.
3. Push the release branch to `origin` (`git push origin <branch>`).

---

## Step 6 — Tag & Publish GitHub Release

1. Verify GitHub CLI authentication (`gh auth status`).
2. **If release-triggering sync (new version `<tag>`)**:
   - Create and push the annotated tag:
     ```sh
     git tag -a "<tag>" -m "<Project Name> <tag>"
     git push origin "<tag>"
     ```
   - Determine release channel flag: use `--prerelease` if `<tag>` contains a pre-release suffix (such as `-alpha`, `-beta`, or `-rc`); otherwise use `--latest`.
   - **Mode A (Local Build + `gh` Upload)**:
     - Publish the release with all packaged artifacts (and checksum file, if generated):
       ```sh
       gh release create "<tag>" <artifact-paths...> --title "<Project Name> <tag>" --notes-file "<notes-file>" --latest
       ```
     - Verify via `gh release view "<tag>" --json url,assets` that every asset is uploaded with the expected size/digest.
   - **Mode B (CI / Tag-Triggered Build)**:
     - Monitor the triggered workflow (`gh run list --limit 5` / `gh run watch`) until it completes.
     - Verify the resulting release via `gh release view "<tag>" --json url,assets`.
     - If CI created a release without full notes, update only the body via `gh release edit "<tag>" --notes-file "<notes-file>"` without touching CI-uploaded assets.
   - **Mode C (Tag & Release Notes Only)**:
     - Publish the tag-only release:
       ```sh
       gh release create "<tag>" --title "<Project Name> <tag>" --notes-file "<notes-file>" --latest
       ```
     - Verify via `gh release view "<tag>" --json url`.
3. **If `sync --replace` was explicitly requested**:
   - **Mode A**: Upload replacement assets with `--clobber` (`gh release upload "<tag>" <artifact-paths...> --clobber`), update release notes (`gh release edit "<tag>" --notes-file "<notes-file>"`), and verify updated asset digests via `gh release view`.
   - **Mode B / C**: Update release notes via `gh release edit "<tag>" --notes-file "<notes-file>"` (re-run a CI release workflow only if explicitly needed).
4. **If non-release sync (docs/tests only)**:
   - Do **not** create a new tag or modify binary release assets.
   - Only if release notes for `<latest_tag>` were intentionally clarified, update the release body text via `gh release edit "<latest_tag>" --notes-file "<notes-file>"`.

---

## Step 7 — Post-Sync Verification Summary

Always conclude `sync` with a concise summary table:

| Check | Reported Details |
|---|---|
| **Quality Gates** | Commands run and pass/skip counts (tests, lint, type-check, build) |
| **Git** | Target version, commit SHA, branch sync status, and tag (if created) |
| **Docs** | Documentation files updated (or confirmed current) |
| **Build & Packaging** | Release mode (`Mode A`/`B`/`C`), build/skip status, artifact sizes, and SHA-256 checksums (if applicable) |
| **GitHub Release** | Release URL, release channel (`latest`/`prerelease`), and verified asset/notes status (or notes-only / unchanged) |
