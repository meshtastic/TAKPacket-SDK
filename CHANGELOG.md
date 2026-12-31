# Changelog

All notable changes to TAKPacket-SDK are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

One version covers all five bindings, so a release is a single tag and a single entry here, whichever bindings it touched.

## [Unreleased]

## [0.11.5] - 2026-12-31

### Added

- Kotlin and Swift have `RouteDataPackage.build`, which turns a decoded `b-m-r` route into the KML,
  MissionPackageManifest v2 text, KML entry name and file name of an ATAK-importable data package.
  Zipping stays with the caller. Python, TypeScript and C# don't have it.

### Fixed

- Kotlin builds on `org.meshtastic:protobufs` 2.8.4, whose `TAKPacketV2` has
  `detection` (tag 47) as a generated field. `TakPacketV2Serializer.deserialize`
  no longer fails a whole packet whose tag 47, or a field inside it, is in the
  wrong wire type when the consumer's protobufs is 2.8.4 or newer: the field is
  skipped, as the other bindings skip it.
- All five bindings now emit a `raw_detail` fragment only if it is well-formed XML element
  content, so a truncated or unbalanced fragment no longer yields an event that will not parse.
  A fragment that fails is dropped and the rest of the event is built as before. Also dropped:
  bytes that are not UTF-8, undeclared namespace prefixes, undefined entities, non-ASCII element
  or attribute names, an `xmlns` value containing `&`, a redeclared `xml` or `xmlns` prefix, one
  local attribute name under two prefixes, `xml:space` other than `default` or `preserve`,
  nesting past 32 elements, an element named `event`, and any `</detail` end tag or
  `<!DOCTYPE`/`<!ENTITY` text, even in a comment. Elements such as `<details/>` and
  `<eventData/>`, previously dropped, are now kept.

## [0.11.4] - 2026-12-17

### Changed

- The Kotlin artifact depends on kzstd 0.3.1.

## [0.11.3] - 2026-12-13

### Changed

- A release notifies klibs.io, so each new version is listed there without waiting for its
  Maven Central scan.

## [0.11.2] - 2026-12-10

### Changed

- Kotlin: kzstd 0.3.0, the first kzstd built with the Kotlin Toolchain. Its ABI is
  unchanged from 0.2.2.

## [0.11.1] - 2026-12-10

### Changed

- Kotlin: the build moves from Gradle to the Kotlin Toolchain (`./kotlin`). The public API is
  unchanged, and the wasm artifacts keep the `-wasm-js` and `-wasm-wasi` ids
  (the release's `wasm-ids` gate enforces it). JitPack
  (`com.github.meshtastic.TAKPacket-SDK`) is retired: depend on `org.meshtastic:takpacket-sdk`
  from Maven Central. The javadoc jar is a README placeholder (the API docs are the Dokka
  site), the Apple targets publish no `*MetadataElements` variants, and no snapshots go to
  Central. The js and wasmWasi tests compile but no longer run: the Toolchain has no test
  runner for them.

### Fixed

- All bindings: a CASEVAC (`b-r-f-h-c`) from ATAK keeps its 9-line. ATAK puts
  a `<color>` and a parent `<link>` on every CASEVAC, and `CotXmlParser` tested
  for marker data before CASEVAC data, so the event went out as a plain
  `Marker` and every 9-line field was dropped (measured with ATAK-CIV 5.5.1.8
  and Meshtastic Android 2.8.4, #261). CASEVAC and emergency events are now
  classified by their type before the generic marker test.
- All bindings: 9-line Lines 6 (security) and 7 (HLZ marking) use ATAK's own
  encoding, the 0-based position in its list: `security="1"` is "P - Possible
  enemy" and `hlz_marking="2"` is "C - Smoke". The parser read a number as the
  enum value, one off, so ATAK's "No enemy" became unspecified and its
  "Possible enemy" became `NoEnemy`. The builder wrote letters and names
  (`P`, `Smoke`), which ATAK's MedLine reads with `Integer.parseInt`: a
  receiving ATAK 5.5.1.8 logged a `NumberFormatException` and showed its
  default, "N - No enemy troops in area". Letters and names are still read.
- All bindings: `CotXmlBuilder` writes ATAK's `equipment_none`,
  `nonus_military` and `nonus_civilian` (it wrote `none`, `non_us_military`
  and `non_us_civilian`, which ATAK does not read), and `CotXmlParser` reads
  `equipment_none`. New fixture `casevac_atak.xml` is a redacted ATAK 5.5.1.8
  capture.

## [0.11.0] - 2026-11-28

### Breaking

- Kotlin: `TakPacketV2Data` gains a trailing `detection: DetectionData?`
  parameter, which changes its all-args constructor and `copy()` in
  `kotlin/api/*.api`. Kotlin source that leaves it out still compiles, after a
  recompile. Java code that calls either must pass `null` for it, or build the
  packet with `TakPacketV2Data.Builder` instead.
- Kotlin: `TakPacketV2Data.Payload` has three new subclasses
  (`VoiceProfile`, `VoiceProfileRequest`, `TakTalkRoomRequest`), so an
  exhaustive `when` over a payload no longer compiles. Add branches for them,
  or an `else`.

### Added

- Kotlin: the wire core for fragmenting large `TAKPacketV2` messages across
  several frames, following `docs/design/large-payload-chunking.md`.
  `TakFragmenter` splits a wire payload that doesn't fit one frame into
  fragments (flags byte `0xFE`, 7-byte header). `TakReassembler` rebuilds it
  from any K of the fragments, in any order. `TakFragment` holds the wire
  constants, and `MessageIdSource` supplies random 32-bit message IDs.

  Losses are recovered with a systematic Cauchy erasure code over GF(256): the
  K source fragments are followed by repair fragments, and any K distinct
  fragments decode. Each message carries a CRC-32. Reassembly keys messages on
  their ID alone, never on the mesh packet's sender, and is bounded per partial
  message and in total, with timeouts derived from the modem preset's airtime.
  Frames over the firmware's 233 B `Data.payload` ceiling
  (`TakFragment.MAX_FRAME_BYTES`) are dropped before they are buffered.
  `TakCompressor.decompress(payload, maxDecompressedSize)` decodes a
  reassembled payload with `TakFragment.MAX_REASSEMBLED_DECOMPRESSED_SIZE`
  (32 KB), and `split` refuses a protobuf larger than that.

  Nothing changes for existing callers: a payload that fits one frame comes
  back unchanged, and nothing fragments unless the app uses these classes. The
  other four bindings follow separately; golden fragment sets for them are in
  `testdata/fragment/`.

- Kotlin: the send and receive paths for fragmented messages.
  `TakCompressor.compressForMesh(cotXml or packet, fragmenter,
  fragmentIfOversize, airtime)` returns the frames to send for one CoT, as a
  `MeshEncodeResult` (`SINGLE_FRAME`, `FRAGMENTED`, `TOO_LARGE` or
  `INSUFFICIENT_AIRTIME`). Fragmenting is opt-in per CoT. With
  `fragmentIfOversize = false` (the default) it sends one frame or nothing, and
  a packet that doesn't fit goes through the same fallbacks as
  `compressWithRemarksFallbackDetailed`, plus two more: a protobuf over 4,096 B
  counts as not fitting even when it compresses small enough, since receivers
  would reject it, and a packet built with more shape vertices or route links
  than `CotXmlParser.Limits.SINGLE_FRAME` allows is cut down to them (the XML
  overload parses with those limits, so this only affects packets built
  directly). Only what still doesn't fit after dropping the remarks and
  truncating is `TOO_LARGE`. With `true`, an oversized CoT is fragmented, and
  the remarks-then-truncate fallbacks run only when the fragment cap is
  exceeded.
  `AirtimeBudget` blocks a fragment burst that wouldn't fit the hour's
  duty-cycle budget, and can be built from the radio's `air_util_tx` and queue
  depth.

  `TakMeshReceiver.onPayload(payload, now)` routes port-78 payloads:
  fragments go to a `TakReassembler` and are decoded once complete, everything
  else decodes as before.

  Supporting additions: `CotXmlParser.parse(cotXml, limits)` with
  `CotXmlParser.Limits.SINGLE_FRAME` (32 vertices, 16 route links; the default)
  and `Limits.LARGE` (512 and 64), and `TakFragmenter.sourceFragmentsFor(size)`,
  which reports K for a payload size.

- Kotlin: `FragmentPolicy`, a three-way choice for `compressForMesh` of what
  gives way first when a CoT does not fit one frame. `NEVER` and
  `FRAGMENT_FIRST` are the two behaviours that `fragmentIfOversize = false` and
  `true` already select. `STRIP_FIRST` is new: it drops the remarks before it
  considers a fragment set. A CoT that misses one frame only because of its
  remarks then still goes out as one frame, where `FRAGMENT_FIRST` spends a
  burst to keep them whenever the fragmenter's caps and the airtime budget
  allow one (three frames for two source fragments under the default repair
  policy). Under `STRIP_FIRST` a burst is spent only on what dropping the
  remarks cannot fix, such as geometry or a long chat message, and a CoT with
  no remarks behaves the same under both policies.

  Both `compressForMesh` overloads take the policy in place of the flag, and
  the XML overload parses with `CotXmlParser.Limits.LARGE` for either
  fragmenting policy. Under those two, a shape over 32 vertices that fits one
  frame therefore goes out whole, where `NEVER` cuts it to 32 at parse. The
  `fragmentIfOversize` overloads are unchanged and remain as shorthand, so no
  existing caller has to change. The policy overloads carry `@JvmOverloads`
  like the flag ones, so Java can name a policy and leave off `airtime`.
  `README.md` has a flowchart and a table of what each policy does.

- Kotlin: a Java-friendly API on the JVM artifact. Fluent builders replace the
  long Kotlin constructors from Java: `TakPacketV2Data.Builder` (with
  `cotType(String)`, `how(String)`, `latitudeDegrees`/`longitudeDegrees`,
  `startEpochSeconds` and `addMarti` helpers) and builders for the `Chat`,
  `TakTalk`, `TakTalkRoom`, `Marker`, `DrawnShape`, `Route`, `RangeAndBearing`
  and `EmergencyAlert` payloads, each with `toBuilder()`. The fragmentation and
  mesh calls gain `@JvmOverloads`/`@JvmStatic` (`TakFragmenter`,
  `TakReassembler`, `TakMeshReceiver`, `compressForMesh`,
  `AirtimeBudget.fromDeviceMetrics`, `MessageIdSource.random`,
  `TakFragment.isFragment`), so Java can omit default arguments. A Java test
  in `kotlin/src/jvmTest/java` keeps this surface compiling from Java.

- Kotlin: the TAKTALK voice profile and request payloads from `atak.proto`,
  each with a Java builder: `Payload.VoiceProfile` (`voice_profile`, tag 44),
  `Payload.VoiceProfileRequest` (`voice_profile_request`, tag 45) and
  `Payload.TakTalkRoomRequest` (`taktalk_room_request`, tag 46). The requests
  are `y-` events addressed with Marti; the replies are a `VoiceProfile` and a
  `TakTalkRoom`. `Payload.TakTalk` gains `voiceProfileId` (`TakTalkMessage`
  tag 5), naming the profile a message is spoken with; empty means the
  receiver's default voice. Its constructor and `copy` gain the parameter, so
  code compiled against an earlier SDK needs recompiling. A voice profile's opaque model data is usually larger than
  one frame, so send it with `fragmentIfOversize = true` and a fragmenter whose
  `maxSourceFragments` covers it (the default 8 carries about 1.7 KB).

  All three round-trip as CoT XML the way the ATAK TAKTALK plugin writes
  them: type `y-`, routed by UID prefix (`TAKTALK-RESPONSE-`,
  `TAKTALK-REQUEST-`, and `ROOM-REQUEST` with no trailing hyphen), each with
  `<sender-callsign>`, written even when the callsign is empty since the
  plugin's receiver reads it unguarded; the room broadcast now does the same.
  The room request adds `<chatroom-id>`; the voice profile
  adds `<voice-data>` (Base64 in 76-character lines), `<voice-id>` and
  `<voice-name>`. `CotXmlBuilder` adds the prefix to a UID that lacks it and,
  like the plugin, sends these events already stale. `CotXmlParser` resolves
  character references before decoding `<voice-data>` strictly, so a corrupt
  profile throws `IllegalArgumentException` instead of arriving as wrong
  bytes. The request XML has no profile ID, so a
  `VoiceProfileRequest.voiceProfileId` doesn't survive it; set
  `TakPacketSdk.logger` to see that and other dropped fields logged.

  A receiver on an earlier SDK, or on the Swift, Python, TypeScript or C#
  bindings, decodes an unfragmented one as a PLI, since it does not know the
  arm; one without fragment support rejects a fragmented voice profile.

- Kotlin, Swift, Python, C# and TypeScript: the `TAKPacketV2.detection`
  annotation (tag 47), metadata for an event that reports an object a passive
  sensor found: an uncrewed aircraft, its operator or home point, a person or a
  vehicle. It carries the object's kind, the kinds of sensing behind the
  report, confidence, track state and trend, a count, whether the point is the
  sensor rather than the object, horizontal uncertainty and received power. Its
  only identifier is the UAS ID that Remote ID broadcasts, which every binding
  keeps only for kind `uas`, in CoT XML and in the compressors alike. It travels
  as up to 20 bytes, so the binary UUID and session-ID forms survive as well as
  text serial numbers. Affiliation stays in the CoT type.

  In CoT XML it is one `<__detection>` child of `<detail>`, parsed and built
  the same way in all five bindings; `WIRE_FORMAT.md` has the attributes and
  tokens. A text UAS ID is written as itself and any other as `hex:` and its
  bytes, and it is read trimmed, like the element's other attributes. Its `cep`
  is also written as the event's `<point ce>`; events
  without the annotation keep `ce="9999999"`. Four new fixtures cover it.

  The compressors send a detection that is not an aircraft track with the
  non-aircraft dictionary, whatever its CoT type. By type alone an `a-u-A-…`
  UAS marker would take the 4 KB aircraft dictionary, which is built for
  aircraft tracks; the two UAS fixtures come out 22 and 13 bytes smaller this
  way, at 156 and 140 bytes. An aircraft track is still picked by its type.
  Receivers need no change, since the dictionary ID travels in the flags byte,
  and `selectDictId` itself still picks by type alone.

  Wire-compatible: the field is optional, so an older peer skips it, and no
  existing golden changes. Firmware never reads it (`FT_IGNORE` in
  `atak.options`).

  Kotlin: `DetectionData` has a Java-friendly `Builder`, and `TakPacketV2Data`
  takes it as a new trailing parameter (see Breaking). No published
  `org.meshtastic:protobufs` has `TAKDetection` yet, so Kotlin writes and reads
  the field itself and stays on 2.8.3: consumers need no newer `protobufs`.

  The Swift, Python and C# generated classes are regenerated for it, which also
  brings in `VoiceProfile`, `VoiceProfileRequest` and `TakTalkRoomRequest`
  (tags 44-46) and `FieldMetadata.sensitive`: earlier submodule bumps never
  regenerated them. Nothing hand-written in those bindings uses them yet.

### Changed

- All bindings: `CotXmlBuilder` no longer writes `how="null"` for TAKTALK
  `m-t-t` and `y-` events; a missing `how` falls back to `"m-g"` for every type.

- Kotlin: a TAKTALK message's `<voice>` element now carries
  `TakTalk.voiceProfileId` as its body, and `CotXmlBuilder` writes it for
  every `m-t-t`, `<voice/>` when there is no ID. `CotXmlParser` reads the ID
  from it and no longer sets `fromVoice` from the element being present:
  `fromVoice` has no CoT XML counterpart, so a parsed message has it false and
  the builder doesn't render it. The two `<voice/>` fixtures' goldens change
  accordingly (`from_voice` is no longer set). The Swift, Python, TypeScript
  and C# parsers still set `from_voice` from `<voice>` and ignore its body.

- Kotlin: `org.meshtastic:protobufs` 2.8.3, for the TAKTALK voice profile and
  request messages.
  Consumers that pin their own `protobufs` need 2.8.3 or later.

### Fixed

- TypeScript: `parseCotXml` now decodes XML's predefined entities and its
  character references in attribute values and text, as the other bindings'
  parsers do. It left them encoded, so `A &amp; B` reached the packet as
  written rather than as `A & B`. It still rejects DOCTYPE and ENTITY
  declarations.
- Swift, Python, C# and TypeScript: `CotXmlParser` now reads `<environment>`
  and `<sensor>`, and `CotXmlBuilder` writes them back, as Kotlin always has.
  These four bindings dropped both elements on parse, and never rebuilt one
  they received from a Kotlin sender. The rules are Kotlin's: a bare
  `<sensor/>` has azimuth 270 and fov 45, the sensor type is inferred from
  `model` (only `radar` or `rf-` gives RF), `range` stays unset unless it
  parses, and the builder never writes a `type`. All five bindings now
  produce the same protobuf for the `pli_with_sensor` fixture, byte for byte.

- Kotlin: `CotXmlParser` dropped entity references from element bodies, so
  `A &amp; B` parsed as `A  B` and `&#65;` disappeared, in every text field.
  The reader now expands them. Declared entities are still refused; an
  undeclared reference is malformed XML and now throws
  `IllegalArgumentException`.

- Python: `CotXmlBuilder` left `"` unescaped in attribute values, so a
  callsign, UID, chatroom, marti `dest` callsign, iconset path or any other
  value containing one ended its attribute early, and the receiver couldn't
  parse the event. It now escapes `& < > " '` as
  `&amp; &lt; &gt; &quot; &apos;` in every attribute value and element body,
  as the Kotlin, Swift, TypeScript and C# builders do. Element text such as
  `<remarks>` therefore carries `&quot;` and `&apos;` where it had bare quotes;
  it parses back to the same text.

- The documented LoRa MTU is now 225 bytes, not 237, in `WIRE_FORMAT.md`, every
  binding's README and API docs, and each binding's compression tests.

  237 bytes was never sendable. The firmware caps `Data.payload` at 233 bytes,
  and Android's `sendData` checks the whole encoded `Data` message against that,
  which leaves 228 bytes for a port-78 payload. Both Meshtastic clients cap a
  TAK payload at 225 bytes, and the SDK's own `compressWithRemarksFallback`
  examples already used that figure.

  No wire format or API changes. All 47 fixtures fit, the largest being 193
  bytes. Callers that sized `maxWireBytes` from the old documentation should
  use 225.

- TypeScript: `parseCotXml` dropped `startEpochLo14` when the event's `start`
  was 0 mod 16384, one second in every 16384 (about every 4.55 hours), so the
  receiver rebuilt that event with its own decode time instead of the sender's
  `start`. The parser's final `stripZeros` pass removes proto3 default values
  and took that 0 for one, though `start_epoch_lo14` is `optional` precisely so
  a zero stays distinct from no value. The pass now keeps it, as the Kotlin,
  Swift, Python and C# parsers already did. No wire format or API changes.

- C#: `CotXmlBuilder` now writes the same XML whatever the current culture is.
  Integers were formatted in the current culture, so under sv-SE, nb-NO or
  fi-FI a negative altitude or ARGB color came out with a U+2212 minus
  (`hae="−22"`), and under ar-SA, fa-IR or he-IL with a bidi mark in front of
  it. No binding's parser reads either form back, and the C# parser throws on
  it. The `time`, `start` and `stale` timestamps used the culture's time
  separator and calendar: fi-FI and da-DK wrote `06.28.05`, th-TH put the year
  543 years ahead, and ar-SA and fa-IR wrote Hijri and Persian dates, which a
  receiver reads as an event that went stale centuries ago.

- C#, Python and Swift: `CotXmlParser` now rounds like Kotlin, with a half
  going toward positive infinity (Java's `Math.round`), so every scaled field
  gets the same integer as in Kotlin's protobuf. C# rounded latitude,
  longitude, speed and course half to even, so `course="0.125"` gave 12 where
  Kotlin gives 13, and truncated altitude, RSSI, ellipse radii, stroke weight,
  bullseye distance and range and bearing. Python truncated those and speed
  and course as well, and rounded latitude and longitude half to even. Swift
  truncated the same fields as C#, and rounded the other four with a negative
  half away from zero, so `lon="-77.03530015"` gave -770353002 where Kotlin
  gives -770353001. In all three, `hae="-29.667"` gave -29 where Kotlin gives
  -30, and three fixtures (`pli_full`, `chat_taktalk_dm`,
  `chat_taktalk_voice_profile`) parsed to a different altitude than their
  Kotlin goldens.

  Out-of-range and NaN values no longer crash Swift or make Python raise.
  Swift stopped with a fatal conversion error on `hae="1e10"`, `hae="NaN"` or
  `speed="1e10"`, and Python raised `ValueError` or `OverflowError`. A value
  too large for its field now clamps to the Int32 range, as in Kotlin, and a
  NaN gives 0, where Kotlin's parser rejects the event.

- All bindings: `CotXmlParser` computes `stale_seconds` the same way. C#,
  Python, Swift and TypeScript now round `time` and `stale` each down to
  whole epoch seconds before subtracting, as Kotlin does. C#, Python and
  Swift truncated the difference and TypeScript rounded it, so they could be
  a second off Kotlin whenever the two timestamps had different fractions:
  `00.900` to `02.100` gave 1 where Kotlin gives 2, and TypeScript gave 2 for
  `00.100` to `01.900` where Kotlin gives 1.

  A span longer than about 68 years now caps at 2,147,483,647 seconds in all
  five, as it already did in C#. Kotlin keeps `stale_seconds` in a signed
  Int, so a receiver on the Kotlin binding reads a larger value as negative
  and marks the event stale 45 seconds after it arrives. Kotlin's own parser
  gave a negative `staleSeconds` for a span of 68 to 136 years, so those
  events went stale 45 seconds after reaching another Kotlin client, and it
  wrapped a longer span around to a shorter one: 174 years came out as about
  38. Swift crashed on a span over about 136 years and Python raised
  `ValueError` on one.

## [0.10.0] - 2026-10-31

### Added

- `TAKPacketV2.start_epoch_lo14`: the low 14 bits of a CoT event's `start` as
  epoch seconds, so a receiver can tell how old a report actually is.

  The format previously carried no origin time at all. `CotXmlParser` read
  `time` and `stale` only to derive `stale_seconds` and never read `start`, so
  `CotXmlBuilder` had nothing to rebuild it from and stamped the decode instant.
  Every packet therefore decoded as current however long it spent in transit,
  which made two reports for one UID impossible to order.

  14 bits because a value below 16384 fits a two-byte varint where a full
  epoch-seconds value needs five, and the 4.55 hour window it implies is far
  wider than any plausible transit. Receivers rebuild the full value by picking
  the candidate nearest their own clock, which is exact in both directions at a
  window boundary; a plain bit-splice is not. Senders omit the field when
  `start` is further from transmission than the window can express, because an
  out-of-range value would reconstruct silently as a plausible recent time.

  Wire-compatible: the field is optional and omitted when absent, so all 47
  golden frames are unchanged and an older peer simply ignores it. Implemented
  in all five bindings. Each carries its own nearest-candidate reconstruction
  rather than sharing one, since the bindings share no runtime, and all five
  reproduce the same ten test vectors including both window-boundary cases where
  a bit-splice errs in opposite directions.

- `CotXmlBuilder.buildWithOrigin`, returning the CoT XML together with a
  `StartRecovery` case and the sender's own `start` when there is one.

  `build` cannot express the difference. It stamps the decode instant whenever
  it has nothing better, and that fallback is indistinguishable from a genuine
  `start` once it is in the XML while reading as maximally fresh, so a consumer
  reading the attribute back out would let an unorderable copy win every
  comparison. `build` is unchanged and now delegates, so one computation backs
  both and the reported instant can never disagree with the emitted attribute.

  `RECOVERED`, `ABSENT` and `REFUSED` are three cases rather than a nullable
  because a consumer that discards a report over an unusable timestamp needs
  the last two separated: `ABSENT` means the sender populated nothing, while
  `REFUSED` means it populated a value its own clock certified and the receiver
  disagreed by more than the bound, which accuses a clock rather than reporting
  an old event. What to do about `REFUSED` stays with the caller, since a bad
  clock does not impeach the uid, type or position.

  The reference instant is a parameter, defaulting to now. Rebuilding a stored
  capture against the current clock would refuse every carried `start` by
  construction, so passing the original decode instant is what makes a
  recording decodable.

### Changed

- The Kotlin JVM artifact is Java 17 bytecode (class file 61), so it loads on a
  Java 17 runtime, and it pins `org.meshtastic:kzstd` 0.2.2, the first kzstd
  release that is Java 17 bytecode too. With kzstd 0.2.1 a Java 17 consumer
  still failed with `UnsupportedClassVersionError` on the codec.
- Both `start_epoch_lo14` bounds are an hour, in either direction, up from a few
  seconds on the future side. The skew budget is spent by BOTH clocks, so a
  receiver twenty minutes slow reading a sender twenty minutes fast presents a
  forty minute apparent offset while neither device is far off alone.

### Fixed

- Documentation: the guidance said the sender gate made the wrong-window band
  unreachable and attributed the required 2.55 hours to transit. The gate bounds
  a `start` against the SENDER's own clock and says nothing about the two clocks
  disagreeing, which is what actually carries an offset into the band; transit
  contributes seconds. The band is an accepted risk, reachable only by a clock
  wrong by hours, and the guidance now says so and states that the timestamps
  are UTC.

## [0.9.3] - 2026-10-03

The first release on Maven Central since 0.9.1: 0.9.2 was tagged but never
published, so this release carries its changes as well.

### Changed

- `org.meshtastic:protobufs` 2.8.1, a tagged release, replacing the
  `2.8.0.85-ge319346-SNAPSHOT` pin. Maven Central rejects a release that
  depends on a snapshot.

## [0.9.2]

Maintenance release. The committed ABI dumps are unchanged from 0.9.1, and no
CoT or TAKPacketV2 mapping changed, so decoded output is identical across all
five language bindings.

### Changed

- `org.meshtastic:kzstd` 0.2.1. A maintenance release of the codec - its ABI is
  byte-identical to 0.2.0, so nothing this SDK compiles against moved; it picks
  up zstd-jni 1.5.7-16 on the JVM backend.
- `TakPacketV2Serializer` constructs proto types through Wire's `Builder`
  rather than the generated all-args constructor. The constructor encodes every
  field in its signature, so a consumer compiled against one protobufs version
  fails against another with `NoSuchMethodError` while the wire format stays
  compatible. A Builder property does not move when a field is added.
- Snapshots publish from a Linux runner rather than macOS.
- Gradle wrapper 9.7.0 and spotless 8.10.0.

### Fixed

- Raised the JS test-harness CVE floors and stopped Dependabot rewriting
  `kotlin-js-store`. Test-only; nothing in the published packages changed.

### Build

- The changelog moved from `kotlin/` to the repo root, because a release covers
  all five language coordinates and not just the Kotlin one.
- A release now describes itself once, from this file: the workflow fails when
  a version has no section here, and the release body is rendered from that
  section instead of from commit titles.
- The Gradle daemon is pinned to Java 21 so detekt 1.23.8 never sees a
  `java.version` its shaded IntelliJ parser rejects.

## [0.9.1]

Released before this file was plugin-managed. See the
[GitHub Release](https://github.com/meshtastic/TAKPacket-SDK/releases/tag/v0.9.1)
for the change list.

## [0.9.0]

Released before this file was plugin-managed. See the
[GitHub Release](https://github.com/meshtastic/TAKPacket-SDK/releases/tag/v0.9.0)
for the change list.

## [0.8.1] — CoT rebuild hygiene

Bug-fix release. The wire format is unchanged (all `.bin`/`.pb` goldens are
byte-identical to v0.8.0) and no public API changed — only the values the
parser stores and the builder re-emits.

- **A peer's `<contact>` endpoint no longer travels over the mesh** (#122).
  The parser previously stored any `endpoint` attribute that was not one of the
  two known defaults, and the builder re-emitted it on rebuild. That address is
  a host on the *sending* peer's own LAN, so every other mesh member handed its
  TAK client an address it has no route to — surfacing as a transmission socket
  that could not be created for `<peer-lan-ip>:4243`. The parser now never
  stores a contact endpoint and the builder always emits the TAK server-reply
  form.
- **Malformed raw detail is dropped rather than re-emitted** (#122).
- Both fixes are applied consistently across all five bindings (Kotlin, Swift,
  Python, TypeScript, C#), each with a `RebuildHygiene` test suite.

### Tooling and CI

No effect on published artifacts.

- Native and Apple targets now actually **execute** their test suites in CI: a
  `macos-latest` leg runs `macosArm64Test` and `iosSimulatorArm64Test`, and the
  Linux leg adds `jsTest`, `wasmJsTest`, and `linuxX64Test`. Previously only
  `jvmTest` ran, leaving 12 of 13 targets compile-checked but never tested
  (#121).
- Spotless (ktlint) and detekt now gate the Kotlin module (#121).
- klib ABI validation enforced in CI, with the native/common surface dumped
  alongside the JVM one (#111).
- Every third-party GitHub Action is pinned to a full commit SHA (#117, #119);
  CodeQL and OpenSSF Scorecard analysis added (#112); Codecov reports gate on
  coverage regression (#118); JS test-harness dependencies pinned to clear
  Dependabot alerts (#114).
- Stale `master` references repointed at `main` after the branch rename,
  including the `bump-version` workflow's PR base, which had been broken since
  the rename (#113, #121).
- Community-health files, `CODEOWNERS`, Gradle wrapper checksum pinning, and a
  refreshed Kotlin README badge row (#115, #116, #120).

## [0.8.0] — Kotlin 2.4.10 toolchain, protobufjs 8, xmlutil 1.0

Dependency-refresh release; the wire format is unchanged (`atak.proto` is
byte-identical to v0.7.0 — the protobufs submodule updates over this window
touched other files only, and all `.bin`/`.pb` goldens are unchanged).

- **Kotlin 2.4.10** (was 2.3.x) (#100). Native/iOS consumers of the KMP
  artifact need a Kotlin 2.4.x toolchain to consume the published klibs;
  JVM/Android consumers are unaffected. This is why the version is 0.8.0
  rather than 0.7.1.
- **TypeScript: protobufjs 8** (#62). protobufjs 8 elides set-to-default
  values on encode (proto3-canonical; 7.x wrote them), so `decompress()` now
  materializes proto3 defaults via `toObject(msg, { defaults: true })` —
  absent scalars come back as `0`/`""`/`false`, exactly like the
  Wire/protobuf runtimes in the Kotlin/Swift/Python/C# bindings. TS consumers
  that distinguished `undefined` from `0`/`""` on decompressed packets must
  use proto3 semantics instead.
- **Kotlin: xmlutil 1.0** (#85) — API-stabilization release of the CoT XML
  parsing dependency; no `CotXmlParser` changes needed.
- Per-platform API docs and publishing for all 5 bindings (#69).
- Security: yarn resolution floors for the Kotlin/JS **test harness**
  (ws 8.21.0, serialize-javascript 7.0.5, webpack 5.104.1, diff 8.0.3),
  clearing all six open Dependabot alerts; dev-time only, nothing ships in
  published artifacts (#106).
- Toolchain/CI: Gradle 9.6.1, JUnit 6.1.2, vanniktech publish 0.37.0,
  swift-protobuf 1.38.1, zstd-napi 0.0.13, .NET test SDK 18.8.1, Python 3.14,
  GitHub Actions updates; Renovate now batches protobufs digest bumps weekly
  and holds typescript <7 until a stable typedoc supports it (#105).

## [0.7.0] — zstd codec extracted to the standalone kzstd library

The pure-Kotlin zstd codec introduced in 0.6.0 now lives in its own published
library, **`org.meshtastic:kzstd`**. This SDK deletes its vendored `internal.zstd`
copy (~3,200 lines) and consumes kzstd as a `commonMain` dependency, so the codec
is maintained and tested in exactly ONE place — there is no longer a near-identical
second copy to keep in sync.

This is **wire-transparent: kzstd IS the same engine**, just relocated. The `.bin`
wire goldens and the `.pb` protobuf goldens are byte-for-byte unchanged, and old
and new nodes stay fully interoperable in BOTH directions. kzstd produces and reads
full, standard zstd frames that real libzstd — and therefore the Swift/Python/
TypeScript/C# bindings — interoperate with; that interop gate now lives in kzstd's
own test suite. The SDK keeps only a golden-decode integration oracle
(`GoldenDecodeCommonTest`) over its own dictionaries and wire frames.

### Changed

- **Codec extracted to `org.meshtastic:kzstd`** (pinned `0.1.0`, declared as a
  `commonMain implementation` dependency, so it ships transitively in the published
  POM/metadata alongside `protobufs`). `ZstdCodec` is now a thin adapter over
  kzstd's one-shot `Zstd` API plus its immutable, digested `ZstdDictionary`: it
  digests each shipped dictionary ONCE into a `@Volatile` holder, reuses it for
  every packet, and normalizes kzstd's exception into the SDK's public
  `ZstdException`. The codec's internal signatures are unchanged, so `TakCompressor`
  and the public API surface are untouched. All wire framing (the 4-byte magic
  strip, the `0xFF` skip-compress path, the `0x3F` flags masking, and the
  `MAX_DECOMPRESSED_SIZE = 4096` guard) stays ABOVE the codec in `TakCompressor`,
  exactly as before.
- `org.meshtastic:protobufs` digest bumped to `da60cee` (#63).
- Dependency and tooling bumps: Dokka 2.2.0 (#58), JUnit 6 (#59),
  kotlinx-atomicfu 0.33.0 (#57, subsequently removed — see below), and automated
  version bumps across all five release sources (`VERSION`, Kotlin, C#, Python,
  TypeScript) (#60).

### Removed

- **The vendored `internal.zstd` package** — `BitReader`, `BitWriter`, `Fse`,
  `FseEncoder`, `Huffman`, `MatchIndex`, `OutputBuffer`, `SequenceTables`,
  `ZstdDecoder`, `ZstdEncoder`, `ZstdDictionary`, and `ZstdFormatException`
  (~3,200 LOC) — extracted wholesale into the standalone kzstd library, along with
  the SDK-side encoder/decoder unit suites that now live and run in kzstd.
- **`kotlinx-atomicfu`** as a dependency. kzstd's `ZstdDictionary` is immutable, so
  the old `SynchronizedObject`-guarded reference-keyed caches are replaced by two
  `@Volatile` digest holders — safe lock-free publication; a benign double-build
  race only wastes work.

### Fixed

- The decoder accepts 0-bit Huffman weight FSE transitions (#64). This fix landed
  in the vendored decoder first and is now carried by kzstd.

## [0.6.0] — Kotlin Multiplatform migration + pure-Kotlin zstd codec unification

This release does two large things in lockstep, both shipped under the same version
bump: it migrates the module to **full Kotlin Multiplatform** (13 targets), then
**unifies every target on a single pure-Kotlin zstd codec** with no per-platform
compression backend. The codec it introduces here is the one later extracted to
`org.meshtastic:kzstd` in 0.7.0.

### Kotlin Multiplatform migration

Migrated the module from a `jvm()`-only Kotlin Multiplatform project to **full KMP
across 13 declared targets** — 13 of the 14 targets the published
`org.meshtastic:protobufs` artifact supports (the 14th, `android`, is intentionally
not declared; Android is served via the `-jvm` artifact, R8). The eight core classes
now live in `commonMain` behind two narrow internal SPIs (`ZstdCodec`,
`DictionaryLoader`). The same parser, serializer, compressor, and pure-Kotlin zstd
decoder run on the JVM, every Apple/Linux/Windows native target, and the web
(js / wasmJs / wasmWasi) targets.

**The wire format is UNCHANGED** — this migration is a pure port. The frozen
`testdata` goldens (`.pb` and `.bin`) are byte-for-byte unchanged, and
`CompatibilityTest` passes with `.pb` byte-identical / `.bin` within the existing
cross-binding size tolerance. The byte-level guarantees are preserved verbatim: the
4-byte zstd magic (`28 B5 2F FD`) strip-on-encode / re-prepend-on-decode, the
`0xFF` skip-compress path, the dictionary-ID flags-byte masking (`and 0x3F`),
`dictID` / `contentSize` / `checksum` all OFF on compress, and the
`MAX_DECOMPRESSED_SIZE = 4096` decompression-bomb guard.

The 13 declared targets:

- **`jvm`** — Android consumers keep consuming the `-jvm` artifact (no
  `androidTarget()` / AGP is added).
- **9 native targets** — `iosArm64`, `iosSimulatorArm64`, `iosX64`, `macosArm64`,
  `tvosArm64`, `tvosSimulatorArm64`, `linuxX64`, `linuxArm64`, `mingwX64`.
- **`js` + `wasmJs`** and **`wasmWasi`** — full pure-Kotlin code (parser, builder,
  serializer, type/palette mappers, sanitizer) plus the pure-Kotlin decoder.

#### Changed

- `CotXmlParser` re-ported from xpp3 (`org.xmlpull`) + `java.io` + `java.time` to
  `io.github.pdvrieze.xmlutil:core` + `kotlinx-datetime`, moved to `commonMain`
  (proven `.pb` byte-identical across all 47 fixtures by the Stage-0 parser-parity
  spike before any KMP scaffolding).
- `CotXmlBuilder` time handling re-ported from `java.time` to `kotlinx-datetime`,
  moved to `commonMain`.
- `TakCompressor` routes zstd through the `ZstdCodec` SPI while keeping ALL wire
  framing (magic strip, `0xFF` path, flags masking, size guard) above the SPI in one
  place; moved to `commonMain`.
- `DictionaryProvider` loads dictionaries through the `DictionaryLoader` SPI
  (JVM = classpath resources; native/js/wasm = embedded bytes), moved to
  `commonMain`.
- `TakPacketV2Data`, `TakPacketV2Serializer`, `AtakPalette`, `CotTypeMapper` moved
  to `commonMain` unchanged. `CotMeshSanitizer` already lived there.
- `org.meshtastic:protobufs` is now a `commonMain implementation` dependency (was a
  jvm-only `compileOnly`) — `compileOnly` can't link on Native/JS/Wasm.

#### Added

- **Internal SPIs** `ZstdCodec` and `DictionaryLoader`, plus the typed
  `ZstdException` so callers catch one platform-independent exception.
- **Pure-Kotlin, dictionary-aware zstd DECODER** in `commonMain` (`internal.zstd`:
  BitReader, FSE, Huffman, sequence tables, decoder). It decodes the SDK's golden
  frames byte-for-byte against the trained dictionaries.
- A zero-cost `Logger` diagnostics facility (`Logger` `fun interface`, `NoOpLogger`
  sentinel, `TakPacketSdk.logger`, inline `trace { }` that never builds the message
  string when no logger is installed).
- **Cross-platform test suites** (`kotlin.test`, run on every target):
  `RoundTripCommonTest`, `ResilienceCommonTest`, `LoggerCommonTest`,
  `PureZstdDecoderCommonTest`, and a wasmWasi-specific `WasmWasiCodecTest`, over
  codegen-inlined fixtures. The JVM file-based suites remain the comprehensive
  golden oracle; these are additive cross-platform coverage.
- **Codegen tasks**: `generateInlinedFixtures` (emits an `InlinedFixtures` object so
  common tests run without filesystem access on Native/JS/Wasm) and
  `generateEmbeddedDictionaries` (embeds the canonical dictionaries for targets with
  no classpath resources).
- **Tooling**: Gradle version catalog (`gradle/libs.versions.toml`), `explicitApi()`,
  `-Xexpect-actual-classes`, binary-compatibility-validator (ignoring
  `org.meshtastic.proto`), Dokka, reproducible archives, `.editorconfig`, and this
  changelog.

#### Removed

- The xpp3 (`org.ogce:xpp3`) dependency.

### Pure-Kotlin zstd codec unification

With the KMP scaffolding in place, the pure-Kotlin zstd codec became **THE** codec
on every target. The per-platform compression backends are gone: no `zstd-jni`
(JVM), no cinterop `libzstd` (the 9 native targets), no `@bokuweb/zstd-wasm`
(js / wasmJs). Every binding compresses AND decompresses through the same
`commonMain` `PureZstdEncoder` / `PureZstdDecoder`. (In 0.7.0 this codec is
extracted to the published `org.meshtastic:kzstd` library.)

This is a **compression-engine swap, not a breaking wire change.** Old and new nodes
stay fully interoperable in BOTH directions: our decoder reads real libzstd frames
(proven by decoding every golden), and our encoder's frames are read by real libzstd
(proven by the zstd-jni cross-decode oracle and by the Python/Swift/C#/TypeScript
bindings, which all use libzstd). The flags byte, the 4-byte magic strip, the `0xFF`
skip-compress path, the `0x3F` dict-ID masking, and the `MAX_DECOMPRESSED_SIZE = 4096`
guard are all unchanged.

#### Changed

- **One codec on all targets.** `ZstdCodec` and `DictionaryLoader` collapsed from
  `expect`/`actual` (one per target) to a single plain `commonMain object` each,
  delegating to `PureZstdEncoder.encode` / `PureZstdDecoder.decode` and the generated
  `EmbeddedDictionaries`. The internal codec signatures are unchanged, so
  `TakCompressor` and the public API surface are untouched.
- **`.bin` goldens regenerated** with the pure-Kotlin encoder. The intermediate `.pb`
  protobuf goldens are byte-for-byte unchanged (only the compression engine changed,
  not the proto). All 47 frames stay under the 237 B LoRa MTU; the pure encoder's
  slightly simpler strategy nudges the median ~87→89 B and the worst case 184→220 B
  (still 92% of MTU), well within the cross-binding size tolerance.
- The codec's parsed-dictionary and match-index caches (shared by the now-common
  `ZstdCodec` singleton) are guarded by a kotlinx-atomicfu `SynchronizedObject` lock.
  (Removed in 0.7.0 once the codec moved to kzstd's immutable dictionary.)

#### Removed

- **`zstd-jni`** as a runtime dependency (retained only as a jvmTest oracle).
- **The entire native cinterop**: `zstd.def`, the vendored `zstd.h` /
  `zstd_errors.h`, the per-konanTarget `lib/<target>/libzstd.a` vendoring, the
  `fetchZstdStatic` task, and `kotlin.mpp.enableCInteropCommonization`. The 9 native
  targets remain declared — they now compile pure Kotlin. This also eliminates the 8
  CI-pending `libzstd.a` archives entirely.
- **`@bokuweb/zstd-wasm`** from js / wasmJs (and its npm lockfile entries). js,
  wasmJs, and wasmWasi are now fully dependency-free. The public
  `ensureZstdWasmInitialized()` web entry point is gone (no async wasm init to
  await), and the per-leaf web compress bridge / `jsCommonMain` split is removed.
- The `zstdCanCompress` test capability flag and its per-leaf actuals — compress now
  runs on every target, so the common round-trip / resilience suites are ungated.

#### Fixed

- BCV `klibApiCheck` is **attached** to `apiCheck`. (During the interim cinterop
  stage it was detached because the non-host native `libzstd.a` archives were
  missing; once the codec became pure Kotlin those archives no longer exist, so the
  klib API surface is gated on every build.)

[Unreleased]: https://github.com/meshtastic/TAKPacket-SDK/compare/v0.11.5...HEAD
[0.11.5]: https://github.com/meshtastic/TAKPacket-SDK/compare/v0.11.4...v0.11.5
[0.11.4]: https://github.com/meshtastic/TAKPacket-SDK/compare/v0.11.3...v0.11.4
[0.11.3]: https://github.com/meshtastic/TAKPacket-SDK/compare/v0.11.2...v0.11.3
[0.11.2]: https://github.com/meshtastic/TAKPacket-SDK/compare/v0.11.1...v0.11.2
[0.11.1]: https://github.com/meshtastic/TAKPacket-SDK/compare/v0.11.0...v0.11.1
[0.11.0]: https://github.com/meshtastic/TAKPacket-SDK/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/meshtastic/TAKPacket-SDK/compare/v0.9.3...v0.10.0
[0.9.3]: https://github.com/meshtastic/TAKPacket-SDK/compare/v0.9.2...v0.9.3
[0.9.2]: https://github.com/meshtastic/TAKPacket-SDK/compare/v0.9.1...v0.9.2
[0.9.1]: https://github.com/meshtastic/TAKPacket-SDK/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/meshtastic/TAKPacket-SDK/compare/v0.8.1...v0.9.0
[0.8.1]: https://github.com/meshtastic/TAKPacket-SDK/compare/v0.8.0...v0.8.1
[0.8.0]: https://github.com/meshtastic/TAKPacket-SDK/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/meshtastic/TAKPacket-SDK/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/meshtastic/TAKPacket-SDK/commits/v0.6.0
