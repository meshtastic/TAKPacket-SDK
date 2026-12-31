/// The text of an ATAK-importable data package for one route.
///
/// Zip ``kml`` as ``kmlEntryName`` and ``manifest`` as
/// ``RouteDataPackage/manifestEntryName``, both UTF-8, and save the zip as ``fileName``.
public struct RoutePackage: Equatable, Sendable {
    /// A `.zip` name that is safe to use as a single path component.
    public let fileName: String
    /// The zip entry for ``kml``. ATAK stores the KML under this name, so it is
    /// unique to the route.
    public let kmlEntryName: String
    /// The route as a KML LineString.
    public let kml: String
    /// The MissionPackageManifest v2 document.
    public let manifest: String
}

/// Builds an ATAK-importable data package from a received route.
///
/// ATAK ignores route CoT events (`b-m-r`) on a TCP streaming connection, so a
/// route reaches it only as a file the user imports.
///
/// The package is built from the decoded packet, never from CoT XML. Its
/// coordinates are the packet's integers, its names are constants, the cleaned uid and hashes, and
/// the only sender text in it is the route name.
public enum RouteDataPackage {
    /// The zip entry holding ``RoutePackage/manifest``.
    public static let manifestEntryName = "MANIFEST/manifest.xml"

    /// The most waypoints a route can have and still get a package.
    public static let maxWaypoints = 64

    private static let minWaypoints = 2
    private static let routeCotType = "b-m-r"
    private static let defaultRouteName = "Mesh Route"
    private static let incompleteSuffix = " (incomplete)"
    private static let maxNameLength = 64
    private static let maxFileStemLength = 64
    private static let fileHashLength = 8
    private static let manifestHashLength = 32
    private static let e7: Int64 = 10_000_000
    private static let e7Digits = 7

    private struct Waypoint {
        let latI: Int32
        let lonI: Int32

        var isOnGlobe: Bool {
            (-90 * e7...90 * e7).contains(Int64(latI)) && (-180 * e7...180 * e7).contains(Int64(lonI))
        }
    }

    /// Returns nil unless `packet` is a `b-m-r` route with 2 to ``maxWaypoints``
    /// waypoints that are all on the globe. One bad waypoint refuses the whole
    /// route: leaving it out would join its neighbors with a leg nobody planned.
    public static func build(_ packet: TAKPacketV2) -> RoutePackage? {
        guard case .route(let route)? = packet.payloadVariant,
              (CotTypeMapper.typeToString(packet.cotTypeID) ?? packet.cotTypeStr) == routeCotType,
              (minWaypoints...maxWaypoints).contains(route.links.count)
        else { return nil }

        // The add wraps like the Kotlin decoder's, so a leg across the antimeridian lands on the far side.
        let waypoints = route.links.map { link in
            Waypoint(
                latI: packet.latitudeI &+ link.point.latDeltaI,
                lonI: packet.longitudeI &+ link.point.lonDeltaI
            )
        }
        guard waypoints.allSatisfy(\.isOnGlobe) else { return nil }

        let name = xmlEscaped(routeName(packet.callsign, truncated: route.truncated))
        let uidHash = PortableSHA256.hex(Array(packet.uid.utf8))
        let stem = "\(fileStem(packet.uid))-\(uidHash.prefix(fileHashLength))"
        let kmlEntryName = "\(stem).kml"
        return RoutePackage(
            fileName: "\(stem).zip",
            kmlEntryName: kmlEntryName,
            kml: kml(name, waypoints),
            manifest: manifest(
                name,
                uidHash: String(uidHash.prefix(manifestHashLength)),
                kmlEntryName: kmlEntryName
            )
        )
    }

    private static func kml(_ name: String, _ waypoints: [Waypoint]) -> String {
        var lines = [
            #"<?xml version="1.0" encoding="UTF-8"?>"#,
            #"<kml xmlns="http://www.opengis.net/kml/2.2">"#,
            "  <Document>",
            "    <name>\(name)</name>",
            "    <Placemark>",
            "      <name>\(name)</name>",
            "      <Style>",
            "        <LineStyle><color>ff0000ff</color><width>3</width></LineStyle>",
            "      </Style>",
            "      <LineString>",
            "        <coordinates>",
        ]
        // KML order is lon,lat,hae, the reverse of CoT's lat,lon,hae.
        lines += waypoints.map { "          \(degrees($0.lonI)),\(degrees($0.latI)),0" }
        lines += [
            "        </coordinates>",
            "      </LineString>",
            "    </Placemark>",
            "  </Document>",
            "</kml>",
        ]
        return lines.joined(separator: "\n")
    }

    private static func manifest(_ name: String, uidHash: String, kmlEntryName: String) -> String {
        [
            #"<MissionPackageManifest version="2">"#,
            "  <Configuration>",
            #"    <Parameter name="uid" value="Meshtastic Route.\#(uidHash)"/>"#,
            #"    <Parameter name="name" value="\#(name)"/>"#,
            #"    <Parameter name="onReceiveDelete" value="true"/>"#,
            "  </Configuration>",
            "  <Contents>",
            #"    <Content ignore="false" zipEntry="\#(kmlEntryName)"/>"#,
            "  </Contents>",
            "</MissionPackageManifest>",
        ].joined(separator: "\n")
    }

    /// Works on Unicode scalars: one underscore per scalar, not per grapheme.
    private static func fileStem(_ uid: String) -> String {
        let safe = uid.unicodeScalars.map { scalar -> Character in
            switch scalar {
            case "a"..."z", "A"..."Z", "0"..."9", ".", "_", "-": return Character(scalar)
            default: return "_"
            }
        }
        let trimmed = safe.drop { $0 == "." }.reversed().drop { $0 == "." }.reversed()
        let stem = String(trimmed.prefix(maxFileStemLength))
        return stem.isEmpty ? "route" : stem
    }

    /// Matches the Kotlin binding, which filters, trims and cuts UTF-16 code units.
    private static func routeName(_ callsign: String, truncated: Bool) -> String {
        let kept = callsign.unicodeScalars.filter { scalar in
            scalar.properties.generalCategory != .control && scalar.value != 0xFFFE && scalar.value != 0xFFFF
        }
        let trimmed = kept.drop(while: isSpace).reversed().drop(while: isSpace).reversed()
        var units = Array(String(String.UnicodeScalarView(trimmed)).utf16.prefix(maxNameLength))
        // A cut through a surrogate pair must not leave half a character.
        if let last = units.last, UTF16.isLeadSurrogate(last) { units.removeLast() }
        var name = String(decoding: units, as: UTF16.self)
        if name.isEmpty { name = defaultRouteName }
        return truncated ? name + incompleteSuffix : name
    }

    /// The separators Kotlin's `trim()` removes once controls are gone.
    private static func isSpace(_ scalar: Unicode.Scalar) -> Bool {
        switch scalar.properties.generalCategory {
        case .spaceSeparator, .lineSeparator, .paragraphSeparator: return true
        default: return false
        }
    }

    /// Replaces scalar by scalar: `String` matching would miss markup that a combining mark follows.
    private static func xmlEscaped(_ text: String) -> String {
        var out = ""
        for scalar in text.unicodeScalars {
            switch scalar {
            case "&": out += "&amp;"
            case "<": out += "&lt;"
            case ">": out += "&gt;"
            case "\"": out += "&quot;"
            case "'": out += "&apos;"
            default: out.unicodeScalars.append(scalar)
            }
        }
        return out
    }

    /// Fixed-point degrees: no locale, and no exponent form for values near zero.
    private static func degrees(_ value: Int32) -> String {
        let magnitude = abs(Int64(value))
        let sign = value < 0 ? "-" : ""
        let fraction = String(magnitude % e7)
        return "\(sign)\(magnitude / e7).\(String(repeating: "0", count: e7Digits - fraction.count))\(fraction)"
    }
}
