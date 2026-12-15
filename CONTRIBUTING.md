# Contributing to TAKPacket-SDK

Thanks for helping improve the SDK. This guide covers building, testing, documenting, and
releasing across the five language bindings. For a deep architectural reference (and the rules an
AI coding agent should follow), see [`AGENTS.md`](AGENTS.md); this document is its human-facing
companion and does not duplicate it wholesale.

## What this repo is

TAKPacket-SDK converts ATAK Cursor-on-Target (CoT) XML into Meshtastic's `TAKPacketV2` protobuf
and compresses it with zstd dictionary compression for LoRa mesh transport (225-byte MTU,
port 78). **Five parallel implementations** — Kotlin (canonical), Swift, Python, TypeScript, C# —
produce cross-decodable wire payloads, validated by 51 shared test fixtures under
[`testdata/`](testdata/).

> **Interop nuance:** every binding decodes every other binding's frames, and the intermediate
> protobuf goldens (`.pb`) are byte-identical across bindings. The *compressed* bytes (`.bin`) may
> differ slightly per binding (zstd encoders differ), so cross-language tests assert
> **decodability + a size tolerance**, never compressed-byte-identity.

```
protobufs/     Git submodule (meshtastic/protobufs) — proto schema source of truth
dictionaries/  Canonical zstd dictionaries
testdata/      51 CoT XML fixtures + .pb/.bin goldens + sanitizer fixtures
kotlin/ swift/ python/ typescript/ csharp/   the five bindings
```

## Prerequisites

| Binding | Needs |
|---------|-------|
| Kotlin | Nothing to install: `kotlin/kotlin` (`./kotlin`) provisions the Kotlin Toolchain and its JDK. Apple targets build only on macOS. |
| Swift | Xcode toolchain. Unit tests need the Xcode `Testing` module (won't run CLI-only). |
| Python | `python/.venv` with `protobuf` + `zstandard`: `python -m venv python/.venv && python/.venv/bin/pip install -e "python[dev]"` |
| TypeScript | Node.js + npm. |
| C# | .NET 9 SDK. |

Always initialize the proto submodule first:

```sh
git submodule update --init --recursive
```

## Build & test

```sh
# Individual bindings
cd kotlin && ./kotlin test -m takpacket-sdk -p jvm    # name the platforms; js and wasmWasi have no test task
cd swift && swift test                    # needs Xcode Testing module
cd python && .venv/bin/python -m pytest -q
cd typescript && npm install && npm run build && npm test
cd csharp && dotnet test

# All at once
./build.sh test
```

Kotlin lint and the public API check (run from `kotlin/`):

```sh
./kotlin check detekt lint -m takpacket-sdk -m codegen                                # ./kotlin do lintFormat fixes ktlint findings
./kotlin build && ./kotlin check abi -m takpacket-sdk                                 # macOS only
./kotlin build && ./kotlin do updateAbi -m takpacket-sdk                              # rewrite api/ after an intended change
```

The API check is the `abi` plugin vendored from meshtastic/kmp-toolchain. It reads every target's klib,
Apple ones included, so it runs on macOS only; on Linux `./kotlin build` skips the Apple targets and the check
refuses to compare without their klibs.

## Regenerating golden files (Kotlin is canonical)

Kotlin generates every `.pb` and `.bin` golden and the compression report; the other four
bindings validate against them. After **any** wire / schema / dictionary change:

```sh
cd kotlin && ./kotlin test -m takpacket-sdk -p jvm --include-classes org.meshtastic.tak.CompressionTest
```

This writes `testdata/golden/*.bin`, `testdata/protobuf/*.pb`, and
`testdata/compression-report.md`. Then re-run the other four suites against the new goldens.
`CompatibilityTest` mismatches *after* such a change are expected — regenerate, don't "fix" the
test.

## Adding a test fixture

Drop a `.xml` file into [`testdata/cot_xml/`](testdata/cot_xml/) — `TestFixtures.kt`
auto-discovers it. Run `./kotlin test -m takpacket-sdk -p jvm` from `kotlin/` to regenerate the goldens, then commit the new `.xml`,
`.bin`, `.pb`, and the updated `compression-report.md`.

### ⚠️ PII / sensitive-data redaction — read before adding any real capture

Real ATAK captures have leaked operator data into fixtures before, and the binary `.pb`/`.bin`
intermediates retain it even after the source XML is fixed. **Never** commit: high-precision
lat/lon that isn't a public landmark, real `ANDROID-<hex>` device IDs, RFC 1918 IPs, MAC
addresses, or real callsigns. Edit a redacted copy in `/tmp/` first, substituting DC-area public
landmarks, sequential `ANDROID-000…0N` IDs, and the RFC 5737 docs IP range, then sanity-grep
before staging. The full substitution table and recovery playbook live in
[`.github/copilot-instructions.md`](.github/copilot-instructions.md) under "PII and test-fixture
sanitization."

## Proto schema changes

The schema lives in the `protobufs` submodule (`meshtastic/atak.proto`). To change it: commit +
push in the submodule, bump the submodule ref here, and regenerate the checked-in bindings
(Swift `atak.pb.swift`, Python `atak_pb2.py`, C# `Atak.cs`; TypeScript loads the `.proto` at
runtime). For **Kotlin**, additionally publish a new `org.meshtastic:protobufs` release and bump
its version in `kotlin/gradle/libs.versions.toml` — Kotlin gets its proto types from that
published artifact, not from local codegen.

## Building the documentation

Each binding generates browsable API docs from its in-source doc comments; the
[`docs.yml`](.github/workflows/docs.yml) workflow assembles them into one
[GitHub Pages site](https://meshtastic.github.io/TAKPacket-SDK/).

```sh
(cd kotlin && ./kotlin do dokka -m takpacket-sdk)         # Dokka → kotlin/build/dokka/takpacket-sdk
cd swift && swift package generate-documentation \         # DocC (macOS)
  --target MeshtasticTAK --transform-for-static-hosting \
  --hosting-base-path TAKPacket-SDK/swift --output-path ../site/swift
cd typescript && npm run docs                              # TypeDoc → typescript/docs
cd python && .venv/bin/pdoc meshtastic_tak -o docs         # pdoc → python/docs
cd csharp && docfx docfx.json                              # DocFX → csharp/_site
```

The same comments ship through each ecosystem's native channel: a README-only placeholder **javadoc jar** on Maven
Central (the Dokka site above is the reference), the **XML doc file** in the NuGet package, the **`.d.ts`** TSDoc in npm, the README as
the **PyPI** long description, and **DocC** Quick Help in Xcode.

> **One-time setup:** to publish the Pages site, a repo admin must set **Settings → Pages →
> Source = "GitHub Actions"**. This can't be automated from a PR.

## Changelog

[`CHANGELOG.md`](CHANGELOG.md) lives at the repo root and covers **all five bindings**, because
one `VERSION` produces one tag and one GitHub Release. It is hand-written in
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) form, and no entry is generated from a
commit. A PR never edits it. The entry is a fragment file, `changelog.d/<name>.<section>.md`,
where `<name>` is the PR number or a short slug and `<section>` is `breaking`, `added`,
`changed`, `deprecated`, `removed`, `fixed` or `security`. The file holds the `- ` bullets
exactly as they will read in the changelog; [`changelog.d/README.md`](changelog.d/README.md)
has the format.

`scripts/changelog.sh check` validates the fragments in CI, and `scripts/changelog.sh preview`
shows what the next release folds in. [`scripts/changelog.sh`](scripts/changelog.sh) folds, cuts
and reads sections without re-rendering the file, so prose under any heading survives a release.

Add a fragment for anything a consumer would notice — a new or changed
public API in any binding, a behaviour change, a fix to something they could have hit, a security
property, a wire-format or dictionary change. Refactors, test-only changes and CI work need none.

Two rules on top of that:

- **A change that moves `kotlin/api/takpacket-sdk.api` or `kotlin/api/takpacket-sdk.klib.api`
  always needs a fragment**, and it is `breaking` if a consumer has to change code
  rather than just recompile.
- **A change that lands in more than one binding gets one fragment**, naming the bindings. The
  bindings ship together; describing the same change five times is how the descriptions diverge.

Groups, in order: `Breaking`, `Added`, `Changed`, `Deprecated`, `Removed`, `Fixed`, `Security`.
`Breaking` leads because the SDK carries committed ABI dumps — the first thing a consumer needs
to know is whether recompiling is enough.

## Releasing

The [`prepare-release.yml`](.github/workflows/prepare-release.yml) workflow picks the next version from
the fragments and the API dumps, stamps it into all five coordinates, folds the fragments into a dated
`## [x.y.z]` section, and opens a PR. Review the changelog diff in that PR: it is the GitHub Release body,
verbatim. Merging it runs [`release.yml`](.github/workflows/release.yml). It gates on `main`,
the version sources, the changelog section and green CI, publishes the Kotlin artifacts to
**Maven Central**, pushes the tag, and attaches the Python wheel and sdist, npm tarball, NuGet
package, Swift source zip and JVM jar to the GitHub Release. Nothing publishes to PyPI, npm or
NuGet. [RELEASING.md](RELEASING.md) has the steps and every gate.

Dictionary retraining is wire-incompatible, so batch it into a minor version bump.

## Commit conventions

- The repo owner prefers to be the commit author — **do not add `Co-Authored-By` trailers.**
- Imperative mood; a detailed body explaining *what* and *why*.
- Don't auto-commit on a contributor's behalf — stage changes and describe them.
