package org.meshtastic.tak

import okio.ByteString.Companion.encodeUtf8

/**
 * The text of an ATAK-importable data package for one route.
 *
 * Zip [kml] as [kmlEntryName] and [manifest] as [RouteDataPackage.MANIFEST_ENTRY_NAME],
 * both UTF-8, and save the zip as [fileName].
 *
 * @property fileName a `.zip` name that is safe to use as a single path component.
 * @property kmlEntryName the zip entry for [kml]. ATAK stores the KML under this name, so it is unique to the route.
 * @property kml the route as a KML LineString.
 * @property manifest the MissionPackageManifest v2 document.
 */
public class RoutePackage internal constructor(
    public val fileName: String,
    public val kmlEntryName: String,
    public val kml: String,
    public val manifest: String,
)

/**
 * Builds an ATAK-importable data package from a received route.
 *
 * ATAK ignores route CoT events (`b-m-r`) on a TCP streaming connection, so a route reaches it only as a file the
 * user imports.
 *
 * The package is built from the decoded packet, never from CoT XML. Its coordinates are the packet's integers, its
 * names are constants, the cleaned uid and hashes, and the only sender text in it is the route name.
 */
public object RouteDataPackage {
    /** The zip entry holding [RoutePackage.manifest]. */
    public const val MANIFEST_ENTRY_NAME: String = "MANIFEST/manifest.xml"

    /** The most waypoints a route can have and still get a package. */
    public const val MAX_WAYPOINTS: Int = CotXmlParser.MAX_ROUTE_LINKS_LARGE

    private const val MIN_WAYPOINTS = 2
    private const val ROUTE_COT_TYPE = "b-m-r"
    private const val DEFAULT_ROUTE_NAME = "Mesh Route"
    private const val INCOMPLETE_SUFFIX = " (incomplete)"
    private const val MAX_NAME_LENGTH = 64
    private const val MAX_FILE_STEM_LENGTH = 64
    private const val FILE_HASH_LENGTH = 8
    private const val MANIFEST_HASH_LENGTH = 32
    private const val E7 = 10_000_000L
    private const val E7_DIGITS = 7
    private const val MAX_LATITUDE_E7 = 90 * E7
    private const val MAX_LONGITUDE_E7 = 180 * E7
    private const val NONCHARACTER_FFFE = 0xFFFE
    private val UNSAFE_FILE_NAME_CHARS = Regex("[^a-zA-Z0-9._-]")

    /**
     * Returns null unless [packet] is a `b-m-r` route with 2 to [MAX_WAYPOINTS] waypoints that are all on the globe.
     * One bad waypoint refuses the whole route: leaving it out would join its neighbors with a leg nobody planned.
     */
    public fun build(packet: TakPacketV2Data): RoutePackage? {
        val route = packet.payload as? TakPacketV2Data.Payload.Route
        val links = route?.links.orEmpty()
        val usable =
            packet.cotTypeString() == ROUTE_COT_TYPE &&
                links.size in MIN_WAYPOINTS..MAX_WAYPOINTS &&
                links.all { it.isOnGlobe() }
        return if (route != null && usable) assemble(packet, route) else null
    }

    private fun assemble(
        packet: TakPacketV2Data,
        route: TakPacketV2Data.Payload.Route,
    ): RoutePackage {
        val name = routeName(packet.callsign, route.truncated).xmlEscaped()
        val uidHash =
            packet.uid
                .encodeUtf8()
                .sha256()
                .hex()
        val fileStem =
            packet.uid
                .replace(UNSAFE_FILE_NAME_CHARS, "_")
                .trim('.')
                .take(MAX_FILE_STEM_LENGTH)
                .ifEmpty { "route" }
        val stem = "$fileStem-${uidHash.take(FILE_HASH_LENGTH)}"
        val kmlEntryName = "$stem.kml"
        return RoutePackage(
            fileName = "$stem.zip",
            kmlEntryName = kmlEntryName,
            kml = kml(name, route.links),
            manifest = manifest(name, uidHash.take(MANIFEST_HASH_LENGTH), kmlEntryName),
        )
    }

    private fun kml(
        name: String,
        links: List<TakPacketV2Data.Payload.Route.Link>,
    ): String =
        buildString {
            appendLine("""<?xml version="1.0" encoding="UTF-8"?>""")
            appendLine("""<kml xmlns="http://www.opengis.net/kml/2.2">""")
            appendLine("  <Document>")
            appendLine("    <name>$name</name>")
            appendLine("    <Placemark>")
            appendLine("      <name>$name</name>")
            appendLine("      <Style>")
            appendLine("        <LineStyle><color>ff0000ff</color><width>3</width></LineStyle>")
            appendLine("      </Style>")
            appendLine("      <LineString>")
            appendLine("        <coordinates>")
            for (link in links) {
                // KML order is lon,lat,hae, the reverse of CoT's lat,lon,hae.
                appendLine("          ${degrees(link.lonI)},${degrees(link.latI)},0")
            }
            appendLine("        </coordinates>")
            appendLine("      </LineString>")
            appendLine("    </Placemark>")
            appendLine("  </Document>")
            append("</kml>")
        }

    private fun manifest(
        name: String,
        uidHash: String,
        kmlEntryName: String,
    ): String =
        buildString {
            appendLine("""<MissionPackageManifest version="2">""")
            appendLine("  <Configuration>")
            appendLine("""    <Parameter name="uid" value="Meshtastic Route.$uidHash"/>""")
            appendLine("""    <Parameter name="name" value="$name"/>""")
            appendLine("""    <Parameter name="onReceiveDelete" value="true"/>""")
            appendLine("  </Configuration>")
            appendLine("  <Contents>")
            appendLine("""    <Content ignore="false" zipEntry="$kmlEntryName"/>""")
            appendLine("  </Contents>")
            append("</MissionPackageManifest>")
        }

    private fun TakPacketV2Data.Payload.Route.Link.isOnGlobe(): Boolean {
        val latitudeOk = latI in -MAX_LATITUDE_E7..MAX_LATITUDE_E7
        return latitudeOk && lonI in -MAX_LONGITUDE_E7..MAX_LONGITUDE_E7
    }

    private fun routeName(
        callsign: String,
        truncated: Boolean,
    ): String {
        val clean =
            callsign
                .filterNot { it.isISOControl() || it.code >= NONCHARACTER_FFFE }
                .trim()
                .take(MAX_NAME_LENGTH)
                .dropLastWhile { it.isHighSurrogate() }
                .ifEmpty { DEFAULT_ROUTE_NAME }
        return if (truncated) clean + INCOMPLETE_SUFFIX else clean
    }

    private fun String.xmlEscaped(): String =
        replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace("\"", "&quot;")
            .replace("'", "&apos;")

    /** Fixed-point degrees: no locale, and no exponent form for values near zero. */
    private fun degrees(e7: Int): String {
        val magnitude = if (e7 < 0) -e7.toLong() else e7.toLong()
        val sign = if (e7 < 0) "-" else ""
        return "$sign${magnitude / E7}.${(magnitude % E7).toString().padStart(E7_DIGITS, '0')}"
    }
}
