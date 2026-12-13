# Releasing

One version covers all five bindings. `.github/workflows/release.yml` publishes
`org.meshtastic:takpacket-sdk` to Maven Central with the Kotlin Toolchain (`./kotlin publish mavenCentral`), pushes
the `vX.Y.Z` tag that SwiftPM resolves, and attaches the Python wheel and sdist, npm tarball,
NuGet package, Swift source zip and JVM jar to the GitHub Release. Nothing publishes to PyPI, npm
or NuGet. The job runs on `macos-latest`: the Toolchain builds Apple targets only on a Mac, and
on Linux the publication would lack them.

## Secrets

`SIGNING_KEY` (the ASCII-armored GPG key, no password), `OSSRH_USERNAME` and `OSSRH_PASSWORD`
(Central Portal credentials), passed as `KOTLIN_TOOLCHAIN_SIGNING_KEY` and
`KOTLIN_TOOLCHAIN_MAVEN_CENTRAL_USERNAME`/`_PASSWORD` on the publish step.

## Cutting a release

1. `gh workflow run prepare-release.yml --repo meshtastic/TAKPacket-SDK` opens or updates the `Release X.Y.Z` PR.
   It infers `X.Y.Z` from `changelog.d/`: Breaking or Removed entries bump for a break, Added or
   Deprecated for a feature, anything else a patch, and before 1.0 a break bumps the minor. The API
   dumps changed since the last tag are a floor, so a removed declaration always bumps for a break.
   `-f version=X.Y.Z` overrides it. It runs `scripts/bump-version.sh` to stamp all five version sources, runs `scripts/changelog.sh cut X.Y.Z` and pushes
   branch `release/next`. A dictionary retrain is always at least a minor: before 1.0 that takes a `breaking` fragment
   or `-f version=X.Y.0`, since an `added` fragment bumps only the patch.
2. Review the PR: its changelog section is the GitHub Release body, verbatim.
3. Merge it. `release.yml` runs on the `CHANGELOG.md` change: it waits for green CI on the merge
   commit, runs every gate, uploads to Central, checks the upload is the checked bundle, publishes it, then
   tags and makes the GitHub Release. No Portal click.

Dispatching `release.yml` retries a release (`version` defaults to the newest in `CHANGELOG.md`);
`-f dry_run=true` runs every gate from any branch and tags, publishes and releases nothing. Pushing a
`vX.Y.Z` tag on `main` runs the same workflow. A PR opened without the release GitHub App starts no
workflows, so `prepare-release.yml` dispatches `ci.yml` on `release/next` itself.

## What the workflow checks, in order

Each gate is a command of `release-checks.sh` from the
[`kotlin-toolchain-release`](https://github.com/meshtastic/kmp-toolchain/tree/main/actions/kotlin-toolchain-release)
action, which a maintainer can also run from a shell.

1. The commit is on `main` (skipped for a dry run).
2. The version equals all five version sources, and any existing `vX.Y.Z` tag points at this
   commit.
3. `scripts/changelog.sh notes X.Y.Z` finds a non-empty section.
4. Every check the `main` ruleset requires (Kotlin, Swift, Python, TypeScript, C#) passed on
   this commit (`green-ci`).
5. The Kotlin (`./kotlin build`, then JVM, wasmJs and macOS tests), Swift, Python, TypeScript and C#
   tests, then `./kotlin publish mavenLocal` into `$MAVEN_LOCAL`. The Toolchain never signs a Maven Local
   publication, so the staged copy is unsigned and signing happens on the Central upload.
6. No staged POM or Gradle module depends on a `-SNAPSHOT`
   (`no-snapshots`). Central rejects that only after upload.
7. The staged wasm artifacts are `takpacket-sdk-wasm-js` and `takpacket-sdk-wasm-wasi`
   (`wasm-ids`). Toolchains before 0.15.0 stage `-wasmjs` and `-wasmwasi`,
   which the gate refuses.
8. The Central bundle (`./kotlin package --format=maven-central-bundle -m takpacket-sdk`) holds exactly
   the staged files, byte for byte apart from signatures and checksums (`bundle`), so the
   attested files are the uploaded ones.
9. Every package for the Release builds.

Then it attests every staged and attached artifact. Unless `X.Y.Z` is already on
`repo1.maven.org` or its GitHub Release exists (`uploaded`), it runs `./kotlin publish
mavenCentral` and checks the uploaded bundle against the checked one. Only after the upload
does it push the annotated `vX.Y.Z` tag, create or update the GitHub Release, and check the tag
and the Central POM. The upload stops at VALIDATED (`publishingMode: manual`) and the workflow
publishes it once it matches the checked bundle; repo1 lags 10 to 30 minutes, so the POM check
only warns.

If a step after the upload fails, the job names the deployment: once repo1 serves the version, a
re-run skips the upload and finishes the tag and Release. If a deployment failed in the Portal
after the GitHub Release exists, re-run with `-f force_upload=true`.

A dry run signs with a throwaway key and runs the real `./kotlin publish mavenCentral` against a
local stand-in for the Portal (`rehearse`). It runs every gate, then fails listing each one a
real release would have stopped at.
Green CI is the exception: the resolve job checks it first, and a dry run on a commit without
it stops there.

## After releasing

`repo1.maven.org` lags the Central Portal by 10 to 30 minutes. Downstream bumps wait until
`https://repo1.maven.org/maven2/org/meshtastic/takpacket-sdk-jvm/X.Y.Z/` resolves.
