# Release patchbay

How to make a release, publish its images, and check it. Only a maintainer can do this. The
version is in one place, `src/patchbay/__init__.py`.

## Before you start

Look at the pinned engine versions in `images/*/Dockerfile`, and merge or decline Dependabot's open
engine updates. An engine's security update ships as a patch release, even when patchbay's own code
didn't change. MariaDB and Redis are pinned by digest in the stack file's template, and
`.github/dependabot.yml` says how to take an update of one.

From 1.0, only the newest minor gets patch releases. After 1.5.0, don't tag 1.4.3: the image tags `1`
and `latest` follow the last tag pushed, so they would go back to a version that can't open a 1.5
database.

## Make the release commit

A release is one commit, `Release X.Y.Z`. It does the following:

1. Bumps `__version__`.
1. Renames `## [Unreleased]` in `CHANGELOG.md` to `## [X.Y.Z] — YYYY-MM-DD`, and opens a new empty
   `## [Unreleased]` above it.
1. Regenerates the live demo, with no site config loaded:

   ```sh
   PATCHBAY_ENV=/dev/null patchbay demo --db /tmp/demo.db &&
   PATCHBAY_ENV=/dev/null PATCHBAY_DB=/tmp/demo.db patchbay snapshot --out docs/demo-snapshot.html
   ```

1. Updates the test count in `AGENTS.md`.
1. Regenerates the stack files (`compose.yaml` and `compose.app.yaml`) and the Podman unit bundle in
   `quadlet/`:

   ```sh
   PYTHONPATH=src python scripts/stack_file.py
   ```

   The units name the release (`Image=...:X.Y.Z`), so they change every time. The stack files change
   only with `stack/compose.template.yaml`, `stack.REVISION`, or the default tag. The `stack` check
   fails on stale files. `scripts/check_bundle_parity.py` compares the units with `docker compose
   config`: a new service or a changed value that it reports needs a fix, or an entry in its
   `ALLOWED` list with a reason.
1. Checks the upgrade notes. Each change that asks the operator to do something has a `[[note]]` in
   `src/patchbay/upgrade_notes.toml` with `release = "X.Y.Z"`, which says the same as the **Upgrade
   notes** in the changelog. The image ships the notes, and **Ops** lists those of every release that
   an upgrade crossed.

**For 1.0.0,** the default tag in the stack files switches from `latest` to the major tag, `1`. The
same commit raises `stack.REVISION`, so that **Ops** reports a kept file as behind and shows the
refresh command.

## Merge and tag

1. Open a pull request, and wait for the required checks: `pytest`, `build`, `upgrade`, and
   `stack-test`. Nobody bypasses them. On this pull request, `stack-test` runs the whole stack,
   because the version changes: it sets up a new install, upgrades from the previous release, and
   boots the unit bundle.
1. Merge it with `gh pr merge --rebase`. That rewrites the commit, so tag the one on `main`, and not the
   branch's.
1. Run `git pull --ff-only`, check that the head is `Release X.Y.Z`, and then tag it:

   ```sh
   git tag vX.Y.Z && git push origin vX.Y.Z
   ```

The tag publishes three images, `patchbay`, `patchbay-monitor`, and `patchbay-config-backup`, under
`ghcr.io/dsmorgan/`. Each has the tags `X.Y.Z`, `X.Y`, and `latest`, and from 1.0.0 the major tag `X`,
for amd64 and arm64. A push to `main` publishes `main` and the short SHA.

## Check the images

After the build, look at every tag of all three images:

```sh
docker buildx imagetools inspect ghcr.io/dsmorgan/patchbay:<tag>
```

All the tags of one image must have the digest of `X.Y.Z`, and both platforms. The first publish of a
new package is private on GitHub: make it public once, in the package settings.

## Check that the stack ran

Before you create the GitHub release, check that the stack really ran and passed on `main` for the
tagged commit:

```bash
sha=$(git rev-parse 'vX.Y.Z^{commit}')
id=$(gh run list --workflow stack-test.yml --branch main --event push \
  --commit "$sha" --json databaseId -q '.[0].databaseId')
gh run view "$id" --json jobs -q '.jobs[] | "\(.conclusion) \(.name)"'
```

All six jobs must say `success`: `changes`, both `stack-test-matrix` legs, `podman-boot`,
`stack-upgrade`, and `stack-test`. A green `stack-test` alone isn't enough, because it also passes when
the path filter skipped the other jobs, which then say `skipped`.

| You see | Do this |
|---|---|
| an empty conclusion | the job is still running: `gh run watch "$id"` |
| a cancelled run | a later push to `main` cancelled it, and that push's run doesn't count for this commit. Run `gh run rerun "$id"`, after any newer stack test on `main` ends, because the rerun cancels it |
| a failed job | `gh run rerun "$id" --failed` |

To run the stack test on another branch, use `gh workflow run stack-test.yml --ref <branch>`.

## Publish the release

Create the GitHub release `X.Y.Z`, with the changelog section as its body. Make 0.9x releases normal
releases, and not pre-releases, because CI and the update check ignore pre-releases.

Publishing it runs `release.yml`, which checks the stack files and the unit bundle of the tag's commit,
and attaches `compose.yaml`, `compose.app.yaml`, and `patchbay-quadlet.tar.gz`. Check that all three are
there: the quick start downloads them from `releases/latest/download/`, which answers 404 until they
are. To attach them again, run the workflow by hand with the tag.
