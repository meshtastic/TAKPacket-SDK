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

1. Pick `X.Y.Z` (SemVer; before 1.0 a minor may break, and a dictionary retrain is always a
   minor).
2. `gh workflow run bump-version.yml --repo meshtastic/TAKPacket-SDK -f version=X.Y.Z`. It runs
   `scripts/bump-version.sh` to stamp `VERSION`, `kotlin/takpacket-sdk/module.yaml` (`settings.publishing.version`),
   `python/pyproject.toml`, `typescript/package.json` and the C# `.csproj`, then
   `scripts/changelog.sh cut X.Y.Z`, which folds the `changelog.d/` fragments into `## [Unreleased]` and moves it under a dated `## [X.Y.Z]`
   heading and updates the compare links, touching nothing else. It refuses an empty
   Unreleased. Both scripts also run locally.
3. Review and merge the `release: bump version to X.Y.Z` PR. The changelog section is the
   Release body.
4. `gh workflow run release.yml --repo meshtastic/TAKPacket-SDK -f version=X.Y.Z`. Add
   `-f dry_run=true` to run every gate and build every package without tagging, attesting,
   publishing or releasing; a dry run may start from any branch. Pushing a `vX.Y.Z` tag on
   `main` runs the same workflow.

## What the workflow checks, in order

Each gate is a command of `release-checks.sh` from the
[`kotlin-toolchain-release`](https://github.com/meshtastic/.github/tree/master/actions/kotlin-toolchain-release)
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
8. The Central bundle (`./kotlin task :takpacket-sdk:prepareMavenCentralBundle`) holds exactly
   the staged files, byte for byte apart from signatures and checksums (`bundle`), so the
   attested files are the uploaded ones.
9. Every package for the Release builds.

Then it attests every staged and attached artifact. Unless `X.Y.Z` is already on
`repo1.maven.org` or its GitHub Release exists (`uploaded`), it runs `./kotlin publish
mavenCentral` and checks the uploaded bundle against the checked one. Only after the upload
does it push the annotated `vX.Y.Z` tag, create or update the GitHub Release, and check the tag
and the Central POM. `publishingMode` is `manual`, so the upload waits in the Central Portal
until someone releases it there; the POM check warns, without waiting, until then. Release the
deployment only after the workflow is green, so the tag SPM consumers resolve exists for every
version Central has.

If a step after the upload fails, the job names the deployment: drop it in the Portal before
re-running, or the re-run uploads a second one. If a deployment is dropped after the GitHub
Release exists, re-run with `-f force_upload=true`.

A dry run signs with a throwaway key and runs the real `./kotlin publish mavenCentral` against a
local stand-in for the Portal (`rehearse`). It runs every gate, then fails listing each one a
real release would have stopped at.

## After releasing

`repo1.maven.org` lags the Central Portal by 10 to 30 minutes. Downstream bumps wait until
`https://repo1.maven.org/maven2/org/meshtastic/takpacket-sdk-jvm/X.Y.Z/` resolves.
