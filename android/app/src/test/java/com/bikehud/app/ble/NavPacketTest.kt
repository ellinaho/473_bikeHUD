package com.bikehud.app.ble

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Test

// packet tests, no ble or google stuff
class NavPacketTest {
    private fun hex(s: String) = s.split(" ").map { it.toInt(16).toByte() }.toByteArray()

    @Test
    fun matchesReadmeExample() {
        val p = NavPacket.pack(NavPacket.TURN_LEFT, 150, "State St", 1200)
        assertArrayEquals(hex("01 02 96 00 B0 04 08 53 74 61 74 65 20 53 74"), p)
    }

    @Test
    fun speedGoesAfterName() {
        // 5.25 m/s = 525 cm/s = 0x020D
        val p = NavPacket.pack(NavPacket.TURN_LEFT, 150, "State St", 1200, speedCms = 525)
        assertArrayEquals(hex("01 02 96 00 B0 04 08 53 74 61 74 65 20 53 74 0D 02"), p)
    }

    @Test
    fun clampsDistances() {
        val p = NavPacket.pack(NavPacket.TURN_RIGHT, 99999, "", -5)
        assertEquals(0xFF.toByte(), p[2])
        assertEquals(0xFF.toByte(), p[3])
        assertEquals(0.toByte(), p[4])
        assertEquals(0.toByte(), p[5])
    }

    @Test
    fun truncatesNameWithoutSplittingChars() {
        // é is 2 bytes, 30 of them is 60 bytes, cut to 40 should be 20 chars
        val p = NavPacket.pack(NavPacket.TURN_LEFT, 10, "é".repeat(30))
        assertEquals(40, p[6].toInt())
        assertEquals("é".repeat(20), String(p, NavPacket.HEADER_SIZE, 40, Charsets.UTF_8))

        // 39 lands in the middle of a char so it should back up to 38
        val q = NavPacket.pack(NavPacket.TURN_LEFT, 10, "é".repeat(30), maxNameBytes = 39)
        assertEquals(38, q[6].toInt())
    }
}
