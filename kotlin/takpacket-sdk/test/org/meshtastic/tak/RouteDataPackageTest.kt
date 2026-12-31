package org.meshtastic.tak

import kotlin.test.Test
import kotlin.test.assertContains
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNotNull
import kotlin.test.assertNull

/** The Swift suite asserts the same inputs and expected strings. */
class RouteDataPackageTest {
    private fun link(
        latI: Int,
        lonI: Int,
    ) = TakPacketV2Data.Payload.Route.Link(latI = latI, lonI = lonI)

    private val twoLinks = listOf(link(400_000_000, -750_000_000), link(400_001_000, -749_999_000))

    private fun routePacket(
        uid: String = "route-1",
        callsign: String = "Alpha",
        links: List<TakPacketV2Data.Payload.Route.Link> = twoLinks,
        truncated: Boolean = false,
        cotTypeId: Int = CotTypeMapper.COTTYPE_B_M_R,
        cotTypeStr: String? = null,
    ) = TakPacketV2Data(
        cotTypeId = cotTypeId,
        cotTypeStr = cotTypeStr,
        uid = uid,
        callsign = callsign,
        payload = TakPacketV2Data.Payload.Route(links = links, truncated = truncated),
    )

    private fun packageOf(packet: TakPacketV2Data) = assertNotNull(RouteDataPackage.build(packet))

    private fun nameOf(callsign: String): String {
        val kml = packageOf(routePacket(callsign = callsign)).kml
        return kml.substringAfter("<name>").substringBefore("</name>")
    }

    // Hashes below are `printf '<uid>' | sha256sum`.

    @Test
    fun `a uid holding a path names neither the entry nor the manifest`() {
        val pkg = packageOf(routePacket(uid = "../../up"))

        assertEquals("_.._up-29b18949.zip", pkg.fileName)
        assertEquals("_.._up-29b18949.kml", pkg.kmlEntryName)
        assertContains(pkg.manifest, """zipEntry="_.._up-29b18949.kml"""")
        assertContains(pkg.manifest, """value="Meshtastic Route.29b18949100a81be217adc74458a59ad"""")
        assertFalse(pkg.manifest.contains("../"))
    }

    @Test
    fun `uids that clean to the same text get different files`() {
        assertEquals("a_b-c14cddc0.zip", packageOf(routePacket(uid = "a/b")).fileName)
        assertEquals("a_b-648fa9b3.zip", packageOf(routePacket(uid = "a_b")).fileName)
        assertEquals("a_b-c14cddc0.kml", packageOf(routePacket(uid = "a/b")).kmlEntryName)
        assertEquals("a_b-648fa9b3.kml", packageOf(routePacket(uid = "a_b")).kmlEntryName)
    }

    @Test
    fun `the kml entry name never holds a path separator`() {
        val name = packageOf(routePacket(uid = "/a\\b/..\\c/")).kmlEntryName

        assertFalse(name.any { it == '/' || it == '\\' }, name)
    }

    @Test
    fun `dots at the ends of a uid are dropped from the file name`() {
        assertEquals("a-aed2eb3f.zip", packageOf(routePacket(uid = "a..")).fileName)
        assertEquals("route-ab5df625.zip", packageOf(routePacket(uid = "...")).fileName)
    }

    @Test
    fun `an empty uid still gets a named file`() {
        assertEquals("route-e3b0c442.zip", packageOf(routePacket(uid = "")).fileName)
    }

    @Test
    fun `a long uid is cut to 64 characters in the file name`() {
        assertEquals("a".repeat(64) + "-28165978.zip", packageOf(routePacket(uid = "a".repeat(100))).fileName)
    }

    @Test
    fun `a character outside the basic plane becomes one underscore in the file name`() {
        assertEquals("a_b-6fba5b2e.zip", packageOf(routePacket(uid = "a\uD83D\uDE00b")).fileName)
    }

    @Test
    fun `a route payload under another event type gets no package`() {
        assertNull(RouteDataPackage.build(routePacket(cotTypeId = CotTypeMapper.COTTYPE_A_F_G)))
    }

    @Test
    fun `the event type string decides when the type id is other`() {
        assertNotNull(
            RouteDataPackage.build(routePacket(cotTypeId = CotTypeMapper.COTTYPE_OTHER, cotTypeStr = "b-m-r")),
        )
    }

    @Test
    fun `a route event type without a route payload gets no package`() {
        assertNull(RouteDataPackage.build(TakPacketV2Data(cotTypeId = CotTypeMapper.COTTYPE_B_M_R, uid = "route-1")))
    }

    @Test
    fun `one waypoint off the globe refuses the route`() {
        val onGlobe = link(0, 0)

        fun build(lastLink: TakPacketV2Data.Payload.Route.Link): RoutePackage? {
            val links = listOf(onGlobe, onGlobe, lastLink)
            return RouteDataPackage.build(routePacket(links = links))
        }

        assertNotNull(build(link(900_000_000, 1_800_000_000)))
        assertNotNull(build(link(-900_000_000, -1_800_000_000)))
        assertNull(build(link(900_000_001, 0)))
        assertNull(build(link(-900_000_001, 0)))
        assertNull(build(link(0, 1_800_000_001)))
        assertNull(build(link(0, -1_800_000_001)))
    }

    @Test
    fun `a route needs 2 to 64 waypoints`() {
        fun build(count: Int) = RouteDataPackage.build(routePacket(links = List(count) { link(it, it) }))

        assertNull(build(1))
        assertNotNull(build(2))
        assertNotNull(build(64))
        assertNull(build(65))
    }

    @Test
    fun `coordinates are fixed-point degrees in lon lat order`() {
        val pkg = packageOf(routePacket(links = listOf(link(400_001_000, -749_999_000), link(1_000, -5))))

        assertEquals(
            listOf("          -74.9999000,40.0001000,0", "          -0.0000005,0.0001000,0"),
            pkg.kml.lines().filter { it.endsWith(",0") },
        )
    }

    @Test
    fun `a decoded waypoint across the antimeridian keeps its place`() {
        val sent =
            routePacket(links = listOf(link(0, 1_799_000_000), link(0, -1_799_000_000)))
                .copy(longitudeI = 1_799_000_000)
        val received = TakPacketV2Serializer.deserialize(TakPacketV2Serializer.serialize(sent))

        assertContains(packageOf(received).kml, "-179.9000000,0.0000000,0")
    }

    @Test
    fun `the route name is escaped once`() {
        val pkg = packageOf(routePacket(callsign = "A&B <1>"))

        assertContains(pkg.kml, "<name>A&amp;B &lt;1&gt;</name>")
        assertContains(pkg.manifest, """<Parameter name="name" value="A&amp;B &lt;1&gt;"/>""")
    }

    @Test
    fun `quotes in the route name are escaped`() {
        val pkg = packageOf(routePacket(callsign = "a\"b'c"))

        assertContains(pkg.manifest, """<Parameter name="name" value="a&quot;b&apos;c"/>""")
    }

    @Test
    fun `markup followed by a combining mark is still escaped`() {
        val mark = Char(0x0301)

        assertEquals("&lt;$mark&quot;$mark", nameOf("<$mark\"$mark"))
    }

    @Test
    fun `control characters are dropped from the route name`() {
        val pkg = packageOf(routePacket(callsign = "Al" + Char(1) + "pha"))

        assertContains(pkg.kml, "<name>Alpha</name>")
    }

    @Test
    fun `DEL C1 controls and the last two BMP code units are dropped from the route name`() {
        val dropped = listOf(0x7F, 0x85, 0x9F, 0xFFFE, 0xFFFF).joinToString("") { Char(it).toString() }

        assertEquals("ab" + Char(0xFFFD), nameOf("a${dropped}b" + Char(0xFFFD)))
    }

    @Test
    fun `the route name is trimmed of Unicode spaces but not of zero-width ones`() {
        val codes = listOf(0x20, 0x00A0, 0x1680, 0x2007, 0x2028, 0x2029, 0x202F, 0x3000)
        val spaces = codes.joinToString("") { Char(it).toString() }
        val zeroWidth = Char(0x200B)

        assertEquals("${zeroWidth}Alpha$zeroWidth", nameOf("$spaces${zeroWidth}Alpha$zeroWidth$spaces"))
    }

    @Test
    fun `a route name with nothing left gets the default`() {
        assertEquals("Mesh Route", nameOf(""))
        assertEquals("Mesh Route", nameOf(" " + Char(1) + " "))
    }

    @Test
    fun `a long route name is cut to 64 characters`() {
        val pkg = packageOf(routePacket(callsign = "x".repeat(100)))

        assertContains(pkg.kml, "<name>${"x".repeat(64)}</name>")
    }

    @Test
    fun `the route name is trimmed before it is cut`() {
        assertEquals("x".repeat(64), nameOf("  " + "x".repeat(100)))
    }

    @Test
    fun `the route name length counts UTF-16 code units`() {
        val emoji = "\uD83D\uDE00"

        assertEquals(emoji.repeat(32), nameOf(emoji.repeat(40)))
    }

    @Test
    fun `a cut through a surrogate pair drops the whole character`() {
        val head = "x".repeat(63)

        assertEquals(head, nameOf(head + "\uD83D\uDE00"))
    }

    @Test
    fun `a character past the cut is dropped`() {
        val head = "x".repeat(64)

        assertEquals(head, nameOf(head + "\uD83D\uDE00"))
    }

    @Test
    fun `a route the sender shortened says so in its name`() {
        val pkg = packageOf(routePacket(truncated = true))

        assertContains(pkg.kml, "<name>Alpha (incomplete)</name>")
    }

    @Test
    fun `the incomplete marker survives the name cut`() {
        val pkg = packageOf(routePacket(callsign = "x".repeat(100), truncated = true))

        assertContains(pkg.kml, "<name>${"x".repeat(64)} (incomplete)</name>")
    }
}
