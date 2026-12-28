/*
 * Copyright 2026 The Android Open Source Project
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *      http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

package androidx.compose.ui.text.platform

import kotlin.math.abs
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue

class AppleTrakTableTest {

    @Test
    fun parsesNormalTrackAndInterpolatesFUnitsLikeCoreText() {
        val bytes = buildTrakTable(
            tracks = listOf(
                -0x00010000 to intArrayOf(10, -80, -34, -2, -7),
                0x00000000 to intArrayOf(38, -52, 6, 26, 21),
                0x00010000 to intArrayOf(66, -24, 34, 54, 49),
            ),
            sizesPt = floatArrayOf(9f, 17f, 24f, 32f, 36f),
        )

        val table = assertNotNull(AppleFontSupport.parseHorizontalTrakTable(bytes, unitsPerEm = 2048))

        assertEquals(38, table.interpolateFUnits(6f))
        assertEquals(38, table.interpolateFUnits(9f))
        assertEquals(21, table.interpolateFUnits(36f))
        assertEquals(21, table.interpolateFUnits(96f))

        assertEquals(-52, table.interpolateFUnits(17f))
        assertEquals(23, table.interpolateFUnits(34f))
        assertEquals(-46, table.interpolateFUnits(16.5f))

        val expected17PtAt3xPx = (-52f / 2048f) * 51f
        assertTrue(abs(table.trackingPx(fontSizePx = 51f, fontSizePt = 17f) - expected17PtAt3xPx) < 1e-5f)
    }

    @Test
    fun rejectsMalformedOrMissingNormalTrackTables() {
        val withoutZeroTrack = buildTrakTable(
            tracks = listOf(-0x00010000 to intArrayOf(10, -20)),
            sizesPt = floatArrayOf(12f, 24f),
        )
        assertNull(AppleFontSupport.parseHorizontalTrakTable(withoutZeroTrack, unitsPerEm = 2048))

        val unsortedSizes = buildTrakTable(
            tracks = listOf(0x00000000 to intArrayOf(0, -20)),
            sizesPt = floatArrayOf(24f, 12f),
        )
        assertNull(AppleFontSupport.parseHorizontalTrakTable(unsortedSizes, unitsPerEm = 2048))

        val valid = buildTrakTable(
            tracks = listOf(0x00000000 to intArrayOf(0, -20)),
            sizesPt = floatArrayOf(12f, 24f),
        )
        assertNull(AppleFontSupport.parseHorizontalTrakTable(valid, unitsPerEm = 0))
        assertNull(AppleFontSupport.parseHorizontalTrakTable(valid.copyOf(10), unitsPerEm = 2048))
        assertNull(AppleFontSupport.parseHorizontalTrakTable(valid.copyOf(valid.size - 2), unitsPerEm = 2048))
    }

    private fun buildTrakTable(
        tracks: List<Pair<Int, IntArray>>,
        sizesPt: FloatArray,
    ): ByteArray {
        val version1_0 = 0x00010000
        val format0 = 0
        val nTracks = tracks.size
        val nSizes = sizesPt.size
        val horizOffset = 12
        val sizeTableOffset = horizOffset + 8 + nTracks * 8
        val valuesStartOffset = sizeTableOffset + nSizes * 4
        val totalSize = valuesStartOffset + nTracks * nSizes * 2
        val out = ByteArray(totalSize)

        out.writeInt32BE(0, version1_0)
        out.writeUInt16BE(4, format0)
        out.writeUInt16BE(6, horizOffset)
        out.writeUInt16BE(8, 0)
        out.writeUInt16BE(10, 0)

        out.writeUInt16BE(horizOffset, nTracks)
        out.writeUInt16BE(horizOffset + 2, nSizes)
        out.writeInt32BE(horizOffset + 4, sizeTableOffset)

        tracks.forEachIndexed { index, (trackFixed, _) ->
            val entryOffset = horizOffset + 8 + index * 8
            val valuesOffset = valuesStartOffset + index * nSizes * 2
            out.writeInt32BE(entryOffset, trackFixed)
            out.writeUInt16BE(entryOffset + 4, 256 + index)
            out.writeUInt16BE(entryOffset + 6, valuesOffset)
        }

        sizesPt.forEachIndexed { index, sizePt ->
            out.writeInt32BE(sizeTableOffset + index * 4, (sizePt * 65536f).toInt())
        }

        tracks.forEachIndexed { trackIndex, (_, values) ->
            val baseOffset = valuesStartOffset + trackIndex * nSizes * 2
            values.forEachIndexed { sizeIndex, fUnits ->
                out.writeUInt16BE(baseOffset + sizeIndex * 2, fUnits and 0xFFFF)
            }
        }
        return out
    }

    private fun ByteArray.writeUInt16BE(offset: Int, value: Int) {
        this[offset] = ((value ushr 8) and 0xFF).toByte()
        this[offset + 1] = (value and 0xFF).toByte()
    }

    private fun ByteArray.writeInt32BE(offset: Int, value: Int) {
        this[offset] = ((value ushr 24) and 0xFF).toByte()
        this[offset + 1] = ((value ushr 16) and 0xFF).toByte()
        this[offset + 2] = ((value ushr 8) and 0xFF).toByte()
        this[offset + 3] = (value and 0xFF).toByte()
    }
}
