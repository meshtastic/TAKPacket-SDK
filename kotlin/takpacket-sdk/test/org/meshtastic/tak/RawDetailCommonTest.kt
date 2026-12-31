package org.meshtastic.tak

import kotlin.io.encoding.Base64
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertTrue

/** The shared `testdata/raw_detail/` verdicts, on every target that runs tests. */
class RawDetailCommonTest {
    private val builder = CotXmlBuilder()

    private fun build(fragment: ByteArray): String =
        builder.build(
            TakPacketV2Data(
                uid = "ALPHA-1",
                callsign = "ALPHA-1",
                payload = TakPacketV2Data.Payload.RawDetail(fragment),
            ),
        )

    private fun withoutTimes(xml: String): String = xml.replace(Regex(""" (time|start|stale)="[^"]*""""), "")

    @Test
    fun `well-formed raw detail is emitted verbatim`() {
        assertTrue(InlinedFixtures.rawDetailAccept.isNotEmpty())

        val dropped =
            InlinedFixtures.rawDetailAccept.filterValues { b64 ->
                val bytes = Base64.decode(b64)
                bytes.decodeToString() !in build(bytes)
            }

        assertEquals(emptySet(), dropped.keys)
    }

    @Test
    fun `malformed raw detail is dropped`() {
        assertTrue(InlinedFixtures.rawDetailReject.isNotEmpty())
        val empty = withoutTimes(build(ByteArray(0)))

        val kept =
            InlinedFixtures.rawDetailReject.filterValues { b64 ->
                withoutTimes(build(Base64.decode(b64))) != empty
            }

        assertEquals(emptySet(), kept.keys)
    }
}
