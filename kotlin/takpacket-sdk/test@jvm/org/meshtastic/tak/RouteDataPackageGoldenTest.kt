package org.meshtastic.tak

import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Test
import java.io.File

/** The Swift suite builds from the same protobuf golden and compares against the same two files. */
class RouteDataPackageGoldenTest {
    @Test
    fun `the route fixture builds the shared package text`() {
        val packet = TakPacketV2Serializer.deserialize(File("../../testdata/protobuf/route_3wp.pb").readBytes())

        val pkg = RouteDataPackage.build(packet)!!

        assertEquals("a3f58c21-91e4-4b76-8d5f-6291704835ab-73406815.zip", pkg.fileName)
        assertEquals("a3f58c21-91e4-4b76-8d5f-6291704835ab-73406815.kml", pkg.kmlEntryName)
        assertEquals(File("../../testdata/route_package/route_3wp.kml").readText(), pkg.kml)
        assertEquals(File("../../testdata/route_package/route_3wp.manifest.xml").readText(), pkg.manifest)
    }
}
