import Foundation
import Testing
@testable import MeshtasticTAK

/// The Kotlin suite asserts the same inputs and expected strings.
@Suite("Route data package")
struct RouteDataPackageTests {
    private typealias Point = (latI: Int32, lonI: Int32)

    private static let twoLinks: [Point] = [(400_000_000, -750_000_000), (400_001_000, -749_999_000)]

    private func routePacket(
        uid: String = "route-1",
        callsign: String = "Alpha",
        links: [Point] = twoLinks,
        truncated: Bool = false,
        cotTypeID: CotType = .bMR,
        cotTypeStr: String = ""
    ) -> TAKPacketV2 {
        var route = Route()
        route.truncated = truncated
        route.links = links.map { point in
            var link = Route.Link()
            link.point.latDeltaI = point.latI
            link.point.lonDeltaI = point.lonI
            return link
        }
        var packet = TAKPacketV2()
        packet.cotTypeID = cotTypeID
        packet.cotTypeStr = cotTypeStr
        packet.uid = uid
        packet.callsign = callsign
        packet.route = route
        return packet
    }

    private func packageOf(_ packet: TAKPacketV2) throws -> RoutePackage {
        try #require(RouteDataPackage.build(packet))
    }

    /// Compared as bytes: `String ==` treats canonically equivalent text as equal.
    private func nameOf(_ callsign: String) throws -> [UInt8] {
        let kml = try packageOf(routePacket(callsign: callsign)).kml
        let start = try #require(kml.range(of: "<name>", options: .literal))
        let end = try #require(kml.range(of: "</name>", options: .literal))
        return Array(String(kml[start.upperBound..<end.lowerBound]).utf8)
    }

    private func utf8(_ text: String) -> [UInt8] { Array(text.utf8) }

    private func contains(_ text: String, _ part: String) -> Bool {
        text.range(of: part, options: .literal) != nil
    }

    // Hashes below are `printf '<input>' | sha256sum`.

    @Test("SHA-256 matches the standard vectors")
    func sha256Vectors() {
        #expect(PortableSHA256.hex([]) == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")
        #expect(PortableSHA256.hex(utf8("abc")) == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
        #expect(
            PortableSHA256.hex(utf8("abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"))
                == "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1")
    }

    @Test("SHA-256 handles the longest one-block and a whole-block input")
    func sha256BlockBoundaries() {
        #expect(
            PortableSHA256.hex(utf8(String(repeating: "a", count: 55)))
                == "9f4390f8d30c2dd92ec9f095b65e2b9ae9b0a925a5258e241c9f1e910f734318")
        #expect(
            PortableSHA256.hex(utf8(String(repeating: "a", count: 64)))
                == "ffe054fe7ae0cb6dc65c3af9b61d5209f439851db43d0ba5997337df154668eb")
    }

    @Test("a uid holding a path names neither the entry nor the manifest")
    func pathUid() throws {
        let pkg = try packageOf(routePacket(uid: "../../up"))

        #expect(pkg.fileName == "_.._up-29b18949.zip")
        #expect(pkg.kmlEntryName == "_.._up-29b18949.kml")
        #expect(contains(pkg.manifest, #"zipEntry="_.._up-29b18949.kml""#))
        #expect(contains(pkg.manifest, #"value="Meshtastic Route.29b18949100a81be217adc74458a59ad""#))
        #expect(!contains(pkg.manifest, "../"))
    }

    @Test("uids that clean to the same text get different files")
    func collidingUids() throws {
        #expect(try packageOf(routePacket(uid: "a/b")).fileName == "a_b-c14cddc0.zip")
        #expect(try packageOf(routePacket(uid: "a_b")).fileName == "a_b-648fa9b3.zip")
        #expect(try packageOf(routePacket(uid: "a/b")).kmlEntryName == "a_b-c14cddc0.kml")
        #expect(try packageOf(routePacket(uid: "a_b")).kmlEntryName == "a_b-648fa9b3.kml")
    }

    @Test("the KML entry name never holds a path separator")
    func entryNameSeparators() throws {
        let name = try packageOf(routePacket(uid: "/a\\b/..\\c/")).kmlEntryName

        #expect(!name.unicodeScalars.contains { $0 == "/" || $0 == "\\" }, "\(name)")
    }

    @Test("dots at the ends of a uid are dropped from the file name")
    func dottedUid() throws {
        #expect(try packageOf(routePacket(uid: "a..")).fileName == "a-aed2eb3f.zip")
        #expect(try packageOf(routePacket(uid: "...")).fileName == "route-ab5df625.zip")
    }

    @Test("an empty uid still gets a named file")
    func emptyUid() throws {
        #expect(try packageOf(routePacket(uid: "")).fileName == "route-e3b0c442.zip")
    }

    @Test("a long uid is cut to 64 characters in the file name")
    func longUid() throws {
        let pkg = try packageOf(routePacket(uid: String(repeating: "a", count: 100)))

        #expect(pkg.fileName == String(repeating: "a", count: 64) + "-28165978.zip")
    }

    @Test("a character outside the basic plane becomes one underscore in the file name")
    func supplementaryUid() throws {
        #expect(try packageOf(routePacket(uid: "a\u{1F600}b")).fileName == "a_b-6fba5b2e.zip")
    }

    @Test("a route payload under another event type gets no package")
    func otherEventType() {
        #expect(RouteDataPackage.build(routePacket(cotTypeID: .aFG)) == nil)
    }

    @Test("the event type string decides when the type id is other")
    func eventTypeString() {
        #expect(RouteDataPackage.build(routePacket(cotTypeID: .other, cotTypeStr: "b-m-r")) != nil)
    }

    @Test("a route event type without a route payload gets no package")
    func noRoutePayload() {
        var packet = TAKPacketV2()
        packet.cotTypeID = .bMR
        packet.uid = "route-1"

        #expect(RouteDataPackage.build(packet) == nil)
    }

    @Test("one waypoint off the globe refuses the route")
    func offGlobe() {
        func build(_ last: Point) -> RoutePackage? {
            RouteDataPackage.build(routePacket(links: [(0, 0), (0, 0), last]))
        }

        #expect(build((900_000_000, 1_800_000_000)) != nil)
        #expect(build((-900_000_000, -1_800_000_000)) != nil)
        #expect(build((900_000_001, 0)) == nil)
        #expect(build((-900_000_001, 0)) == nil)
        #expect(build((0, 1_800_000_001)) == nil)
        #expect(build((0, -1_800_000_001)) == nil)
    }

    @Test("waypoints are deltas from the event point")
    func deltas() throws {
        var packet = routePacket(links: [(0, 0), (-1_000, 1_000)])
        packet.latitudeI = 400_000_000
        packet.longitudeI = -750_000_000

        let pkg = try packageOf(packet)

        #expect(contains(pkg.kml, "\n          -75.0000000,40.0000000,0\n          -74.9999000,39.9999000,0\n"))
    }

    @Test("a waypoint across the antimeridian keeps its place")
    func antimeridian() throws {
        var packet = routePacket(links: [(0, 0), (0, 696_967_296)])
        packet.longitudeI = 1_799_000_000

        #expect(contains(try packageOf(packet).kml, "-179.9000000,0.0000000,0"))
    }

    @Test("a delta that overflows 32 bits refuses the route instead of trapping")
    func overflowingDelta() {
        var packet = routePacket(links: [(0, 0), (1, 0)])
        packet.latitudeI = .max

        #expect(RouteDataPackage.build(packet) == nil)
    }

    @Test("a route needs 2 to 64 waypoints")
    func waypointCount() {
        func build(_ count: Int32) -> RoutePackage? {
            RouteDataPackage.build(routePacket(links: (0..<count).map { ($0, $0) }))
        }

        #expect(build(1) == nil)
        #expect(build(2) != nil)
        #expect(build(64) != nil)
        #expect(build(65) == nil)
    }

    @Test("coordinates are fixed-point degrees in lon lat order")
    func coordinates() throws {
        let pkg = try packageOf(routePacket(links: [(400_001_000, -749_999_000), (1_000, -5)]))

        #expect(contains(pkg.kml, "\n          -74.9999000,40.0001000,0\n          -0.0000005,0.0001000,0\n"))
    }

    @Test("the route name is escaped once")
    func escapedName() throws {
        let pkg = try packageOf(routePacket(callsign: "A&B <1>"))

        #expect(contains(pkg.kml, "<name>A&amp;B &lt;1&gt;</name>"))
        #expect(contains(pkg.manifest, #"<Parameter name="name" value="A&amp;B &lt;1&gt;"/>"#))
    }

    @Test("quotes in the route name are escaped")
    func escapedQuotes() throws {
        let pkg = try packageOf(routePacket(callsign: "a\"b'c"))

        #expect(contains(pkg.manifest, #"<Parameter name="name" value="a&quot;b&apos;c"/>"#))
    }

    @Test("markup followed by a combining mark is still escaped")
    func combiningMark() throws {
        #expect(try nameOf("<\u{0301}\"\u{0301}") == utf8("&lt;\u{0301}&quot;\u{0301}"))
    }

    @Test("control characters are dropped from the route name")
    func controlCharacters() throws {
        #expect(try nameOf("Al\u{01}pha") == utf8("Alpha"))
    }

    @Test("DEL, C1 controls and the last two BMP code units are dropped from the route name")
    func highControls() throws {
        #expect(try nameOf("a\u{7F}\u{85}\u{9F}\u{FFFE}\u{FFFF}b\u{FFFD}") == utf8("ab\u{FFFD}"))
    }

    @Test("the route name is trimmed of Unicode spaces but not of zero-width ones")
    func trimming() throws {
        let spaces = "\u{20}\u{A0}\u{1680}\u{2007}\u{2028}\u{2029}\u{202F}\u{3000}"

        #expect(try nameOf("\(spaces)\u{200B}Alpha\u{200B}\(spaces)") == utf8("\u{200B}Alpha\u{200B}"))
    }

    @Test("a route name with nothing left gets the default")
    func defaultName() throws {
        #expect(try nameOf("") == utf8("Mesh Route"))
        #expect(try nameOf(" \u{01} ") == utf8("Mesh Route"))
    }

    @Test("a long route name is cut to 64 characters")
    func longName() throws {
        let pkg = try packageOf(routePacket(callsign: String(repeating: "x", count: 100)))

        #expect(contains(pkg.kml, "<name>\(String(repeating: "x", count: 64))</name>"))
    }

    @Test("the route name is trimmed before it is cut")
    func trimThenCut() throws {
        #expect(try nameOf("  " + String(repeating: "x", count: 100)) == utf8(String(repeating: "x", count: 64)))
    }

    @Test("the route name length counts UTF-16 code units")
    func utf16Length() throws {
        let emoji = "\u{1F600}"

        #expect(try nameOf(String(repeating: emoji, count: 40)) == utf8(String(repeating: emoji, count: 32)))
    }

    @Test("a cut through a surrogate pair drops the whole character")
    func splitSurrogate() throws {
        let head = String(repeating: "x", count: 63)

        #expect(try nameOf(head + "\u{1F600}") == utf8(head))
    }

    @Test("a character past the cut is dropped")
    func characterPastTheCut() throws {
        let head = String(repeating: "x", count: 64)

        #expect(try nameOf(head + "\u{1F600}") == utf8(head))
    }

    @Test("a route the sender shortened says so in its name")
    func incomplete() throws {
        let pkg = try packageOf(routePacket(truncated: true))

        #expect(contains(pkg.kml, "<name>Alpha (incomplete)</name>"))
    }

    @Test("the incomplete marker survives the name cut")
    func incompleteAfterCut() throws {
        let pkg = try packageOf(routePacket(callsign: String(repeating: "x", count: 100), truncated: true))

        #expect(contains(pkg.kml, "<name>\(String(repeating: "x", count: 64)) (incomplete)</name>"))
    }

    @Test("the route fixture builds the shared package text")
    func sharedGolden() throws {
        let data = try Data(contentsOf: TestFixtures.testDataDir.appendingPathComponent("protobuf/route_3wp.pb"))
        let pkg = try packageOf(TAKPacketV2(serializedBytes: data))
        let golden = TestFixtures.testDataDir.appendingPathComponent("route_package")

        #expect(pkg.fileName == "a3f58c21-91e4-4b76-8d5f-6291704835ab-73406815.zip")
        #expect(pkg.kmlEntryName == "a3f58c21-91e4-4b76-8d5f-6291704835ab-73406815.kml")
        #expect(utf8(pkg.kml) == Array(try Data(contentsOf: golden.appendingPathComponent("route_3wp.kml"))))
        #expect(
            utf8(pkg.manifest)
                == Array(try Data(contentsOf: golden.appendingPathComponent("route_3wp.manifest.xml"))))
    }
}
