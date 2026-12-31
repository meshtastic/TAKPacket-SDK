# AGENTS.md

Instructions for coding agents working on TAKPacket-SDK.

## What this repo is

TAKPacket-SDK is a cross-platform library that converts ATAK Cursor-on-Target (CoT) XML into Meshtastic's `TAKPacketV2` protobuf format and compresses it with zstd dictionary compression for LoRa mesh transport (225-byte MTU, port 78). Five parallel implementations — Kotlin, Swift, Python, TypeScript, C# — produce cross-decodable wire payloads validated by 51 shared test fixtures.

> **Interop nuance (important):** every binding can decode any other binding's frames, and the intermediate protobuf goldens (`.pb`) are byte-identical across bindings, which the tests check. That holds for these fixtures, not for every packet: Kotlin's Wire runtime writes fields in `.proto` declaration order and the others in tag order, and `start_epoch_lo14` (43) is declared ahead of `marti` and the payload oneof, so a packet that sets it serializes differently per binding. No fixture sets it. The *compressed* bytes (`.bin`) may differ slightly per binding (zstd encoders differ), so cross-language tests assert **decodability + a size tolerance**, NOT compressed-byte-identity. Do not write a test that requires byte-identical compressed output across languages.

## Repository layout

```
protobufs/           Git submodule (meshtastic/protobufs @ master)
                     Single source of truth: meshtastic/atak.proto
dictionaries/        Canonical zstd dictionaries (non-aircraft 512KB proto-trained, aircraft 4KB)
testdata/
  cot_xml/           51 CoT XML fixtures (input)
  golden/            51 .bin compressed wire payloads (Kotlin-generated)
  protobuf/          51 .pb intermediate protobuf bytes (Kotlin-generated)
  fragment/          golden fragment sets: <case>.inner + <case>.frames + manifest.json (Kotlin-generated, FragmentGoldenTest; verified every run, regenerate with REGENERATE_FRAGMENT_GOLDENS=1)
  sanitizer/         CotMeshSanitizer input/output pairs (outputs Kotlin-generated, CotMeshSanitizerTest; verified every run, regenerate with REGENERATE_SANITIZER_GOLDENS=1)
  malformed/         malformed input test files
  route_package/     expected RouteDataPackage text for protobuf/route_3wp.pb (hand-written; Kotlin and Swift assert it)
  raw_detail/        raw-detail fragments every binding's CotXmlBuilder must emit verbatim (accept/) or drop (reject/), one per file
  compression-report.md   Auto-generated size report
kotlin/              Canonical implementation (Kotlin Toolchain project; full KMP: jvm + js + wasmJs + wasmWasi + 9 native — consumes published org.meshtastic:protobufs)
swift/               Swift Package (SwiftProtobuf + CZstd)
python/              Python package (protobuf + zstandard)
typescript/          npm package (protobufjs + zstd-napi)
csharp/              .NET 9 library (Google.Protobuf + ZstdSharp)
```

## Architecture — every platform implements the first 6 classes

| Class | Responsibility |
|-------|---------------|
| `CotXmlParser` | CoT XML string -> internal data model |
| `CotXmlBuilder` | Internal data model -> CoT XML string |
| `TakCompressor` | Data model -> `[flags][zstd protobuf]` wire payload, and reverse |
| `CotTypeMapper` | Bidirectional CoT type string <-> enum, aircraft classification |
| `AtakPalette` | ARGB <-> Team enum bidirectional lookup for the 14 ATAK colors |
| `CotMeshSanitizer` | CoT-XML hygiene for mesh: `stripNonEssentialForMesh` (drop display-only detail, **preserve voice/marti**) + `normalizeCotXml` (drop `<?xml?>`, collapse inter-tag whitespace). Pure regex; **Kotlin lives in `commonMain`** (so KMP consumers can call it on iOS too). Hoisted from the app strip pipelines so the rules live in one golden-tested place (`testdata/sanitizer/`) and can't drift. |
| `RouteDataPackage` | Decoded `b-m-r` route -> KML + MissionPackageManifest text and file name (Kotlin and Swift only) |

Plus per-platform: `DictionaryProvider` (loads zstd dicts from resources) and `TakPacketV2Serializer` (Kotlin only — bridges `TakPacketV2Data` <-> Wire-generated proto types).

## Kotlin is canonical

- **The zstd codec is the pure-Kotlin `org.meshtastic:kzstd` library on every target** (https://github.com/meshtastic/kzstd), so the codec lives and is tested in one place. The SDK consumes it as a plain dependency of `kotlin/takpacket-sdk` (`$libs.kzstd`, version in `kotlin/gradle/libs.versions.toml`); the thin `ZstdCodec` object wraps kzstd's one-shot `Zstd` API and its digested, immutable `ZstdDictionary`. One codec on jvm, all 9 native targets, js, wasmJs and wasmWasi: no `zstd-jni`, no native `libzstd` cinterop, no `@bokuweb/zstd-wasm`. It interoperates with libzstd in both directions: our decoder reads every golden, and the libzstd-based Swift/Python/TS/C# bindings plus kzstd's own libzstd interop suite read our frames. That interop gate lives in kzstd's test suite; the SDK keeps a golden-decode oracle (`GoldenDecodeCommonTest`) over its own dicts and wire frames. `kzstd` ships transitively in the published POM/metadata alongside `protobufs`.
- Kotlin generates all golden `.pb` and `.bin` files via `CompressionTest.generate compression report`
- Other platforms validate AGAINST those goldens; they don't generate them
- When adding a new fixture: drop `.xml` in `testdata/cot_xml/`, run `./kotlin test -m takpacket-sdk -p jvm` from `kotlin/` (auto-discovers via `TestFixtures.kt`), commit the generated goldens
- JVM tests run with the module directory (`kotlin/takpacket-sdk`) as their working directory, so the file-based tests read `../../testdata`; the generated goldens land in the real `testdata/`.
- Proto types come from the published `org.meshtastic:protobufs` KMP artifact (version in `kotlin/gradle/libs.versions.toml`, a plain dependency, because Native/JS/Wasm cannot link a `compileOnly` one) — they are not generated in this repo. It ships transitively in the published POM/metadata; Android consumers bring the same artifact and own its version. That artifact is Wire-generated upstream with `boxOneOfsMinSize = 5000` (flattens oneofs to nullable fields), which is why the serializer sees nullable oneof arms.
- **Except `TAKPacketV2.detection` (tag 47):** no published `org.meshtastic:protobufs` has `TAKDetection` yet, so `DetectionWire` writes it as a Wire unknown field and reads it back from the packet's bytes. It doesn't read `unknownFields`, so it still works when a consumer's protobufs knows the field. Unknown fields go out last, which is where tag order puts 47, so the four `detection_*` `.pb` goldens match the protoc bindings byte for byte, and those bindings compare them as bytes. Once a release with the type is the floor, the serializer can use the generated type and drop `DetectionWire`. But the generated type writes 47 in declaration order, ahead of `marti` and the payload oneof, and those byte comparisons would then fail.
- Published to **Maven Central** by the Kotlin Toolchain (`./kotlin publish mavenCentral`): `org.meshtastic:takpacket-sdk:<version>`, which Gradle resolves to the matching target variant.

**Environment prerequisites (these cost real time when missed):**
- **The Kotlin build is the Kotlin Toolchain**: run `./kotlin` from `kotlin/` (it provisions its own JDK). Apple targets build only on macOS: on Linux `./kotlin build` exits 0 and skips them, so the API check (`./kotlin check abi`) and the release run on macOS.
- **Python uses a venv that has `protobuf` + `zstandard`:** `python/.venv/bin/python`. Run tests as `python/.venv/bin/python -m pytest -q`.
- **Swift tests run on macOS and Linux.** CI runs `swift test` on Linux for pull requests and on macOS in the merge queue and on `main`. `CotXmlParser.swift` imports `FoundationXML` where it exists, since Linux keeps `XMLParser` there.

```bash
# Individual platforms
cd kotlin && ./kotlin test -m takpacket-sdk -p jvm
cd swift && swift test
cd python && .venv/bin/python -m pytest -q
cd typescript && npm run build && npm test
cd csharp && dotnet test

# All at once
./build.sh test

# Regenerate golden files + compression report (Kotlin is canonical for these)
cd kotlin && ./kotlin test -m takpacket-sdk -p jvm --include-classes org.meshtastic.tak.CompressionTest
# This one test writes testdata/golden/*.bin, testdata/protobuf/*.pb, and
# testdata/compression-report.md. Run it after ANY wire/schema/dict change,
# then re-run the other 4 suites against the new goldens.

# Publish for local Android consumer testing (resolves as org.meshtastic:takpacket-sdk[-jvm]:<VERSION>)
cd kotlin && KOTLIN_CLI_JAVA_OPTIONS=-Dmaven.repo.local=/tmp/tak-m2 ./kotlin publish mavenLocal   # stages into /tmp/tak-m2 (add it as a Maven repository in the consumer); the Toolchain never signs Maven Local
```

## Wire format (critical constants)

- **MTU:** 225 bytes. That is what both clients cap a TAK payload at. The firmware ceiling for `Data.payload` is 233, and Android's `sendData` check leaves 228 for a port-78 payload. Earlier docs said 237, which no frame can actually reach.
- **Port:** 78 (`ATAK_PLUGIN_V2`)
- **Wire payload:** `[1 byte flags][N bytes zstd body]`
- **Flags byte:** bits 0-5 = dictionary ID, bits 6-7 = reserved (ignore on receive, zero on send)
- **Dict IDs:** 0 = non-aircraft (512KB proto-trained dict), 1 = aircraft (4KB dict), 0xFF = uncompressed raw protobuf
- **Frame slimming (−8 B/packet):** compress with `dictID` / `contentSize` / `checksum` all OFF, then **strip the 4-byte zstd magic** (`28 B5 2F FD`) on encode and re-prepend it on decode. Done **manually and uniformly in all 5 bindings** (NOT zstd native "magicless" — `zstd-napi` in TS can't do that). The on-wire body has no magic number. The magic is a compile-time constant, so this stays fully stateless.
- **Skip-compress:** if the raw protobuf ≤ the zstd body, emit `[0xFF][raw protobuf]` instead. Tiny/incompressible packets never expand (worst case = raw + 1 flags byte). The `0xFF` path already existed on decode in all bindings.
- **Max decompressed size:** 4,096 bytes (security guard, reject anything larger)
- **Compression level:** 19 requested everywhere, but the Kotlin binding's `org.meshtastic:kzstd` encoder treats `level` as a documented no-op (single fixed strategy) — only the libzstd-based Swift/Python/TS/C# encoders actually vary output with it
- **Aircraft classification:** 3rd atom of CoT type string = "A" (e.g. `a-n-A-C-F`) selects the aircraft dict. **Exception:** a packet with a `detection` (tag 47) whose payload isn't an aircraft track is compressed with dict 0 whatever its type (skip-compress can still send it raw as `0xFF`), because the 4 KB aircraft dict compresses detection markers poorly. Every binding's compressor applies it; the public `selectDictId` stays type-only.

> **Resilience invariant (HARD CONSTRAINT — never violate):** every packet must be fully, independently decodable from its own bytes + the static shipped dict. ZERO cross-packet state. Use the one-shot compress/decompress API only — NEVER the zstd streaming API (`compressStream`/`ZSTD_compressStream2`). The dict is static/shipped, never adapted from runtime traffic. `ResilienceTest` in every binding guards this. LoRa is lossy; losing one packet must never affect any other.

## Key data model patterns

- **`TakPacketV2Data`** has 26 envelope fields + `Payload` sealed class with its oneof variants (Chat, Aircraft, RawDetail, DrawnShape, Marker, RangeAndBearing, Route, CasevacReport, EmergencyAlert, TaskRequest, TakTalk, TakTalkRoom, and in Kotlin only VoiceProfile, VoiceProfileRequest and TakTalkRoomRequest, which are `y-` events the TAKTALK plugin routes by UID prefix; a TakTalk's `<voice>` body is its voiceProfileId, and fromVoice has no XML counterpart). **PLI is implicit**: there is no PLI oneof arm — a packet with NO payload variant + an `a-f-*` cot type IS a PLI. Proto tag 30 is reserved.
- **`EnvironmentData`**, **`SensorFovData`** and **`DetectionData`** are optional top-level annotations (not payload variants) — they attach to any event type. `DetectionData` (tag 47, `<__detection>`) is passive-sensor metadata; its XML contract lives in `DetectionXml.kt` and `WIRE_FORMAT.md`, and its only identifier is the Remote ID UAS ID, kept only for kind `uas`
- **Delta encoding:** Route waypoints (`Route.Link.point`) and R&B anchor use `CotGeoPoint` lat/lon deltas. **DrawnShape vertices** are two PACKED `repeated sint32` columns — `vertex_lat_deltas` (tag 18) + `vertex_lon_deltas` (tag 19), zigzag deltas from the envelope `latitude_i`/`longitude_i`. Old `repeated CotGeoPoint vertices = 12` is reserved. (CotGeoPoint still exists for Route/R&B.)
- **Dual color encoding:** Every color field carries both a `Team` palette enum (compact) and an exact `_argb` int32 (lossless fallback)
- **Remarks fallback:** `compressWithRemarksFallback()` tries with remarks, strips them if over MTU, returns null if still too big

## Proto schema management

- Schema lives in the `protobufs` git submodule (`meshtastic/protobufs` repo, branch `master`). Package: `meshtastic`, java_package: `org.meshtastic.proto`. The submodule is the schema source of truth and is consumed directly by the Swift/Python/TypeScript/C# bindings; **Kotlin does not codegen from it** — there is no Wire plugin in this repo, so nothing is generated into `build/generated/source/wire/`.
- When editing proto: commit + push in the submodule first, then bump the submodule ref in the SDK repo. **For Kotlin, additionally** publish a new `org.meshtastic:protobufs` release and bump its version in `kotlin/gradle/libs.versions.toml` — Kotlin gets its proto types from that published artifact, not from local codegen.
- Swift proto bindings (`atak.pb.swift`) ARE checked in; regenerate with:
  `protoc --proto_path=../protobufs --swift_opt=Visibility=Public --swift_out=swift/Sources/MeshtasticTAK ../protobufs/meshtastic/atak.proto`
- Python (`atak_pb2.py`) and C# (`Atak.cs`) bindings are also checked in and regenerated manually. TypeScript has no codegen step — it loads `protobufs/meshtastic/atak.proto` at runtime via protobufjs.

## Naming constraints

- **Do NOT name proto messages `Environment`, `State`, `View`, `Task`, `Observable`, or `Notification`** — these collide with SwiftUI/Foundation types in iOS consumers. Prefix with `TAK` (e.g. `TAKEnvironment`).
- Field names on `TAKPacketV2` use snake_case (Wire convention). The SDK's internal data classes use camelCase.
- CotType enum values use `CotType_` prefix. Team enum has a typo: `Unspecifed_Color` (not `Unspecified`) — this is the canonical Wire-generated name, do not "fix" it.

## Unit conventions

| Field | Unit | Notes |
|-------|------|-------|
| `latitude_i` / `longitude_i` | degrees * 1e7 (sfixed32) | Standard Meshtastic convention |
| `speed` | cm/s (uint32) | ATAK sends m/s, multiply by 100 |
| `course` | degrees * 100 (uint32) | ATAK sends degrees, multiply by 100 |
| `altitude` | meters HAE (sint32) | Can be negative |
| `temperature_c_x10` | deci-degrees Celsius (sint32) | 225 = 22.5 C |
| `wind_speed_cm_s` | cm/s (uint32) | Matches speed convention |
| Shape radii (`major_cm`, `minor_cm`) | centimeters | ATAK sends meters, multiply by 100 |
| `range_cm` (R&B) | centimeters | |
| `bearing_cdeg` (R&B) | degrees * 100 | |
| `bullseye_distance_dm` | decimeters | |
| `stroke_weight_x10` | weight * 10 | |

## Test fixture rules

- Most of the 51 fixtures are clustered near Truth or Consequences, NM (~33.13, -107.25); newer redacted fixtures use DC-area public landmarks (see PII section)
- Aircraft fixtures use the same area at different altitudes
- `delete_event.xml` uses 0,0 (intentional — delete events have no location)
- Adding a fixture: just drop the `.xml` file; `TestFixtures.kt` auto-discovers from `testdata/cot_xml/`
- After adding: run `./kotlin test -m takpacket-sdk -p jvm` from `kotlin/` to regenerate goldens, then commit the new `.bin`, `.pb`, and updated `compression-report.md`

## Dictionary retraining

- Dictionaries are trained in a separate repo (`meshtastic/TAKPacket-ZTSD`)
- **Train on PROTO bytes, not XML.** The SDK compresses serialized `TAKPacketV2`, so the dict must be trained on proto. Use `TAKPacket-ZTSD/train_proto.py` — it re-encodes the corpus XML through the Python SDK to proto, then trains. (`train.py` trains on raw CoT XML and underperforms: an XML-trained dict spends its budget on XML structural tokens that never hit the wire.)
- Current dicts: **non-aircraft 512 KB + aircraft 4 KB**, zstd level 19, proto-trained. 512 KB is the measured "knee" of a 64 KB→1 MB sweep — 1 MB *overfits* (median/worst-case regress). Footprint is unconstrained (phones/Linux), so size at the knee, not the smallest.
- **Deploy:** `cd TAKPacket-ZTSD && python train_proto.py` writes candidates; copy the chosen one to `output/dict_non_aircraft.zstd`, then `bash deploy.sh ../TAKPacket-SDK`. `deploy.sh` copies ONLY the two canonical filenames into each binding resource dir — it must NOT glob `output/*.zstd` (that leaks sweep candidates like `dict_non_aircraft_524288.zstd` into the shipped packages; deploy.sh is hardened against this).
- **After deploy:** re-baseline Kotlin goldens (regen command below), then re-run all 5 suites. Run `train_proto.py` with the SDK's Python venv (`python/.venv`) — it needs both `protobuf` and `zstandard`; ZTSD's own venv lacks protobuf.
- Retraining is wire-incompatible (forces a lockstep mesh upgrade) — batch it into a minor version bump.

## Common pitfalls

1. **Running `./kotlin test` with no `-p`** — it runs every platform this machine can, and the js and wasmWasi targets have no test task; name the platforms (`-p jvm`, `-p wasmJs`, `-p linuxX64`, `-p macosArm64`, `-p iosSimulatorArm64`)
2. **Forgetting `git submodule update --init --recursive`** — the TypeScript binding loads `protobufs/meshtastic/atak.proto` at runtime and the manual Swift/Python/C# regeneration reads it, so both fail without the submodule
3. **Stale golden files after fixture changes** — first `./kotlin test -p jvm` run regenerates goldens but `CompatibilityTest.all golden files exist` may fail; second run is steady state
4. **Kotlin consumers take the KMP coordinate** — `org.meshtastic:takpacket-sdk`, which Gradle resolves to the matching variant (Android gets `jvm()`). The `-jvm` coordinate (`org.meshtastic:takpacket-sdk-jvm`) is only for consumers without Gradle module metadata. iOS consumers use the `MeshtasticTAK` Swift package rather than the Kotlin/Native klibs.
5. **Swift protoc visibility** — always pass `--swift_opt=Visibility=Public` or the generated types are internal and break downstream consumers
6. **Negative speed/course from ATAK** — ATAK sends `speed="-1.0"` for stationary; the parser clamps negatives to 0 (uint32 field)
7. **IEEE 754 rounding on longitude assertions** — use `roundToInt()` not `toInt()` when comparing `(lon * 1e7)` to `longitudeI`
8. **TypeScript zstd-napi: set `windowLog` BEFORE `loadDictionary`.** `windowLog` is a *compression* parameter (unlike the frame-only `contentSizeFlag`/`checksumFlag`/`dictIDFlag`, which are safe to set after). Setting it after the dict is loaded silently resets the digested dictionary → worse ratios AND "Data corruption" on decode. zstd-napi also does NOT auto-size its window to a large loaded dict, so without an explicit `windowLog` (≥ enough to cover the dict, e.g. 21 for a 512 KB dict) it misses deep dict matches and compresses small inputs much worse than the other bindings. Also set `windowLogMax` on the decompressor so it accepts peers' large-window frames. The other 4 bindings auto-size their window — only TS needs this.
9. **Never `glob` dicts in deploy** — `TAKPacket-ZTSD/deploy.sh` copies the two canonical dict filenames by name. A `cp output/*.zstd` glob leaks sweep candidates (`dict_non_aircraft_<size>.zstd`) into every binding's shipped resources (megabytes of dead weight). The runtime loaders read exact filenames only.
10. **Phantom "optimizations" that were evaluated and NOT shipped** — do not re-introduce or document these as done: `course` stays `uint32` degrees×100 (NOT whole degrees), `uid` stays `string` (NOT 16 raw bytes — UUID case-sensitivity would corrupt ATAK object correlation), `stale_seconds` stays tag 16 (NOT renumbered), `altitude` stays plain `sint32` (the `optional`-to-omit-sentinel attempt *regressed* worst case because the dict already crushes the 9999999 sentinel). Lesson: field-level micro-opts are ≈0 after the dictionary for constant/sentinel values — measure before assuming a saving.
11. **Regenerate goldens after any wire/schema/dict change**, then re-run all 5 suites. `CompatibilityTest` golden mismatches after such a change are EXPECTED — regenerate (item above), don't "fix" the test. The full JVM test run regenerates the report as a side effect, so snapshot `git show HEAD:testdata/compression-report.md` for before/after comparisons, not a `/tmp` copy taken mid-run.
12. **`reserved` inside a `oneof` is invalid proto3** — reserve dropped oneof tags at the *message* level (e.g. `reserved 30;` for the old `bool pli`), not inside the `oneof` block. Wire AND protoc reject it (protoc silently no-ops, leaving stale generated code).

## Commit conventions

- The repo owner prefers to be the commit author — do not add `Co-Authored-By` trailers
- Commit messages should follow the existing style: imperative mood, detailed body explaining what + why
- Do not auto-commit — stage changes and describe what you did so the user can commit

## Changelog

- `CHANGELOG.md` is at the **repo root** and covers **all five bindings**: one `VERSION`, one tag, one Release, one entry. It is hand-written; `scripts/changelog.sh` folds, cuts and reads it without re-rendering any other line
- Record an entry as a `changelog.d/<name>.<section>.md` fragment (format in `changelog.d/README.md`) for anything a consumer would notice; never edit `CHANGELOG.md` in a PR. `scripts/changelog.sh check|preview|fold` validate, show and apply them. **A change that moves `kotlin/api/*.api` always needs one**, `breaking` if a consumer must change code rather than just recompile. A change landing in several bindings gets ONE fragment naming them
- `scripts/changelog.sh notes X.Y.Z` is what `release.yml` puts in the Release body, and GitHub's own `generate_release_notes` is off, so the release is described once. It fails on a missing or empty section, which stops the release before anything is tagged. `scripts/changelog.sh cut X.Y.Z` folds the fragments first and is what the Prepare release workflow runs
- See CONTRIBUTING.md → Changelog for the full policy

## CI/CD

- **CI** (`.github/workflows/ci.yml`): the merge queue tests all 5 platforms on the commit that lands. A pull request runs a language's job only when its directory or a shared input (`testdata/`, `protobufs`, `dictionaries/`, `VERSION`, `scripts/`, `ci.yml`) changes, and a push to `main` skips a job that already passed on that commit; `scripts/ci-scope.sh` has the rules. The Linux Kotlin job runs on every change.
- **Prepare release** (`.github/workflows/prepare-release.yml`, the shared reusable workflow): dispatch, optionally with a version; otherwise `scripts/changelog.sh next` infers it from `changelog.d/` and the API dumps. Stamps all five version sources via `scripts/bump-version.sh`, cuts the changelog, and opens the `release/next` PR.
- **Release** (`.github/workflows/release.yml`): runs when a merged release PR adds an untagged version to `CHANGELOG.md` on `main`; dispatch (optional `version`, `dry_run`) to retry or rehearse, or push a `vX.Y.Z` tag on `main`. Gates on `main`, all five version sources equal to the requested version, the changelog section, green required CI on the commit, no `-SNAPSHOT` in the staged POMs, the wasm artifact ids and the Central bundle against the staged files (the shared `release-checks.sh` from meshtastic/kmp-toolchain's `kotlin-toolchain-release` action), then tests all platforms, **uploads `org.meshtastic:takpacket-sdk` to Maven Central** (`./kotlin publish mavenCentral`, then the workflow publishes the validated deployment), and only then pushes the tag and creates or updates the GitHub Release with the per-language packages attached. An existing GitHub Release or repo1 POM means uploaded, so a re-run skips the upload. A dry run rehearses the upload against a local stand-in Portal, tags, publishes and releases nothing, and lists every gate a real release would stop at. Steps in `RELEASING.md`.

## Downstream consumers

- **Meshtastic-Android** (`core/model`, `core/takserver`): depends on the KMP `org.meshtastic:takpacket-sdk` coordinate (`takpacket-sdk-kmp` in its version catalog), and on the **same `org.meshtastic:protobufs` KMP artifact** directly; it has no proto submodule. protobufs is a transitive `commonMain implementation` dependency in the SDK's POM, and the consumer owns/aligns its own protobufs version.
- **Meshtastic-Apple**: depends on `MeshtasticTAK` Swift package via remote SPM URL, proto submodule at `protobufs/`, regenerated `atak.pb.swift` at `MeshtasticProtobufs/Sources/meshtastic/`

## PII / sensitive-data handling — read before adding any fixture

The repo has had real-world ATAK captures land in test fixtures by accident
before. The compressed `.bin` and `.pb` intermediates retain the leaked
identifiers even after the source XML is fixed, because filter-repo's text
replacement skips files containing null bytes. Treat this as a recurring
hazard.

**Patterns that must never appear in committed fixtures or docs:**

| Pattern | What it leaks | Required substitute |
|---|---|---|
| High-precision lat/lon (5+ decimals) that's not a public landmark | Operator's actual location, often a home | DC-area public landmarks: `38.8895,-77.0353` (Washington Monument), `38.8814,-77.0502` (Lincoln Memorial), or `0.0,0.0` for non-positional events like `m-t-t` / `y-` |
| `ANDROID-[16 hex chars]` where the hex isn't all-zeros | A specific Android device's ANDROID_ID — never changes, can fingerprint the device for years | Sequential placeholder: `ANDROID-0000000000000001`, `…02`, etc. |
| RFC 1918 private IPs (`192.168.x.x`, `10.x.x.x`, `172.16-31.x.x`) | Home/office network topology | RFC 5737 docs range: `192.0.2.1`, `198.51.100.1`, `203.0.113.1` |
| MAC addresses | Hardware fingerprint | `00:00:00:00:00:0X` placeholder |
| Real operator callsigns (first names, military rank+name, ham calls) | Identity | Generic operator handles: `ALPHA-1`, `BRAVO-2`, `ASPEN`, `ETHEL` |

**When you're handed a real CoT Explorer capture / pg_dump excerpt to add as a fixture:**

1. Don't drop it into `testdata/` raw. Edit a redacted copy in `/tmp/` first.
2. Apply every substitution above. Random UUIDs (message IDs, room IDs, chatgrp UIDs) can stay — they're high-entropy and not identifying on their own.
3. Sanity-grep the redacted file before staging:
   ```bash
   grep -nE '\b\d{1,3}\.\d{5,}\b|ANDROID-[0-9a-f]{12,}|\b(192\.168|10\.|172\.(1[6-9]|2[0-9]|3[01]))\.[0-9]+\.[0-9]+\b' /tmp/<file>.xml
   ```
   Hits on coords with 5+ decimal places, non-sequential ANDROID hex, or RFC 1918 IPs mean it's still dirty. (Sequential `ANDROID-0+\d+` is allowed — that's the test-fake convention.)
4. Regenerate goldens from `kotlin/` via `./kotlin test -m takpacket-sdk -p jvm --include-classes org.meshtastic.tak.CompressionTest` so the derived `.pb` / `.bin` artifacts pick up the clean strings. The Kotlin test writes both into `testdata/golden/` and `testdata/protobuf/`.

**If a leak ships to master:**

The recovery is `git filter-repo` in two passes — text substitution for the XML/code/docs, then a `--blob-callback` for the binary `.pb` and `.bin` files (filter-repo skips text replacement on files with null bytes, so binaries need an explicit callback that swaps the bad blob SHAs for clean re-baselined ones). Force-push every branch and tag. Open a GitHub Support ticket to purge orphaned commits — they remain reachable by SHA URL until cache expires (~30 days). Forks aren't touched by the force-push.

The detailed playbook is in `.github/copilot-instructions.md` under "PII and test-fixture sanitization."
