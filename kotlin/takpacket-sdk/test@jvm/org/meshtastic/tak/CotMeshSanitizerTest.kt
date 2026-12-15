package org.meshtastic.tak

import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import java.io.File

private const val REGENERATE = "REGENERATE_SANITIZER_GOLDENS"

/**
 * Canonical tests for [CotMeshSanitizer]. The shared golden `.out.xml` outputs under
 * `testdata/sanitizer`, which the Swift / Python / TypeScript / C# suites also assert
 * against byte-for-byte, are checked every run and rewritten from Kotlin with
 * `REGENERATE_SANITIZER_GOLDENS=1 ./kotlin test -m takpacket-sdk -p jvm --include-classes org.meshtastic.tak.CotMeshSanitizerTest`.
 */
class CotMeshSanitizerTest {
    private val dir = File("../../testdata/sanitizer")

    @Test
    fun `strip preserves TAK-Talk voice + marti and removes non-essentials`() {
        val input = File(dir, "strip.in.xml").readText()
        val out = CotMeshSanitizer.stripNonEssentialForMesh(input)
        matchGolden("strip.out.xml", out)

        // TAK-Talk essentials MUST survive (the regression that motivated this).
        assertTrue(out.contains("<voice/>"), "voice PTT marker must survive")
        assertTrue(
            out.contains("<marti>") && out.contains("dest callsign=\"ETHEL\""),
            "marti directed-routing must survive",
        )
        // Other must-keep content.
        assertTrue(out.contains("point=\"33.1300,-107.2500\""), "route waypoint point must survive")
        assertTrue(out.contains("callsign=\"ASPEN\""), "populated contact callsign must survive")
        assertTrue(out.contains("uid=\"SANITIZER-TEST\""), "event uid must survive (only <link> uids stripped)")
        // The detection annotation survives whole: none of its names is one the strip rules match.
        assertTrue(
            out.contains(
                """<__detection kind="uas" sources="remote_id rf" confidence="87" state="active" """ +
                    """trend="closing" count="2" sensorAnchored="true" cep="12" rssi="-71" """ +
                    """uasId="ZZZZ8TEST0001" uasIdType="serial_number" uasStatus="airborne"/>""",
            ),
            "detection annotation must survive unchanged",
        )

        // Non-essentials removed.
        listOf(
            "<takv",
            "<precisionlocation",
            "<creator",
            "<archive",
            "<tog",
            "<__geofence",
            "<__shapeExtras",
            "<strokeStyle",
            "<remarks>",
            "readiness=\"???\"",
            "uid=\"LINK-UUID",
            "routetype=",
            "order=",
            "color=",
            "callsign=\"\"",
            "phone=\"\"",
            "access=",
        ).forEach { gone -> assertFalse(out.contains(gone), "should be stripped: $gone") }
    }

    @Test
    fun `normalize drops xml declaration and collapses inter-tag whitespace`() {
        val input = File(dir, "normalize.in.xml").readText()
        val out = CotMeshSanitizer.normalizeCotXml(input)
        matchGolden("normalize.out.xml", out)

        assertFalse(out.contains("<?xml"), "xml declaration must be dropped")
        assertFalse(Regex(">\\s+<").containsMatchIn(out), "inter-tag whitespace must be collapsed")
        assertTrue(out.contains("<text>Hello world from ASPEN</text>"), "text-node whitespace preserved")
        assertTrue(out.startsWith("<event"), "must start at <event>")
    }

    @Test
    fun `link uid is stripped only where point is a whole attribute name`() {
        val input = """<detail><link uid="A" point="1,2"/><link uid="B" waypoint="3,4"/><dest uid="C" point="5,6"/></detail>"""
        assertEquals(
            """<detail><link point="1,2"/><link uid="B" waypoint="3,4"/><dest uid="C" point="5,6"/></detail>""",
            CotMeshSanitizer.stripNonEssentialForMesh(input),
        )
    }

    @Test
    fun `display attributes strip whole with any spacing, and populated callsign and phone stay`() {
        val input =
            """<link routetype = "On Road" order ="A" color= "-1" access  =  "Undefined" callsign = "" phone =""/>""" +
                """<contact callsign="ASPEN" phone="555-0100"/>"""
        assertEquals(
            """<link/><contact callsign="ASPEN" phone="555-0100"/>""",
            CotMeshSanitizer.stripNonEssentialForMesh(input),
        )
    }

    private fun matchGolden(
        name: String,
        out: String,
    ) {
        val golden = File(dir, name)
        if (System.getenv(REGENERATE) == "1") {
            golden.writeText(out)
        } else {
            assertEquals(golden.readText(), out, "$name differs; regenerate with $REGENERATE=1 if the change is intended")
        }
    }
}
