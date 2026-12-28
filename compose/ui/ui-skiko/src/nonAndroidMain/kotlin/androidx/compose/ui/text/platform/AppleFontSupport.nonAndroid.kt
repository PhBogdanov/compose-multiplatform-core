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

import kotlin.math.roundToInt
import kotlinx.atomicfu.locks.SynchronizedObject
import kotlinx.atomicfu.locks.synchronized
import org.jetbrains.skia.FontVariation as SkFontVariation
import org.jetbrains.skia.Typeface as SkTypeface
import org.jetbrains.skiko.kotlinBackend

/**
 * Restores CoreText point-size optical sizing (`opsz`) and default Apple `trak` point-size tracking
 * for Skia paragraphs on Apple platforms.
 *
 * Skia's CoreText port creates base `CTFont` instances at size `0` (CoreText's `12.0 pt` default),
 * pins `NSCTFontOpticalSizeAttribute` to that `12.0 pt` base size unless `'opsz'` is explicitly set
 * on the `SkTypeface`, and forces `NSCTFontUnscaledTrackingAttribute = 0`.
 */
internal object AppleFontSupport {
    private const val OPSZ_TAG = 0x6F70737A // 'opsz'
    private const val TRAK_VERSION_1_0 = 0x00010000
    private const val MAX_METADATA_CACHE_SIZE = 64
    private const val MAX_OPTICAL_TYPEFACE_CACHE_SIZE = 192
    private const val MAX_EXPLICIT_OPSZ_IDS = 64
    private const val MAX_CLAMPED_OPSZ_PT = 96f

    // Web targets running in Safari on iOS/macOS report Platform.IOS/MacOS via hostOs,
    // but render through FreeType rather than CoreText.
    internal val isCoreTextPlatform: Boolean by lazy {
        !kotlinBackend.isWeb() && currentPlatform().isApple
    }

    private val lock = SynchronizedObject()
    private val metadataCache = SimpleLruMap<Int, FontMetadata>(MAX_METADATA_CACHE_SIZE)
    private val opticalTypefaceCache = SimpleLruMap<Long, SkTypeface>(MAX_OPTICAL_TYPEFACE_CACHE_SIZE)
    private val explicitOpticalSizeIds = SimpleLruMap<Int, Boolean>(MAX_EXPLICIT_OPSZ_IDS)

    fun markExplicitOpticalSize(typefaceUniqueId: Int) {
        if (!isCoreTextPlatform) return
        synchronized(lock) {
            explicitOpticalSizeIds.put(typefaceUniqueId, true)
        }
    }

    internal class OpticalSizedFont(
        val typeface: SkTypeface,
        val alias: String?,
    )

    fun resolveOpticalSizedFont(
        baseTypeface: SkTypeface,
        fontCache: FontCache?,
        fontSizePx: Float,
        densityScale: Float,
    ): OpticalSizedFont {
        if (!isCoreTextPlatform || !fontSizePx.isFinite() || fontSizePx <= 0f) {
            return OpticalSizedFont(baseTypeface, null)
        }
        val uniqueId = baseTypeface.uniqueId
        var metadata: FontMetadata? = null
        var halfPt = 0
        var cacheKey = 0L
        var cachedTypeface: SkTypeface? = null
        synchronized(lock) {
            if (explicitOpticalSizeIds.get(uniqueId) == true) {
                return OpticalSizedFont(baseTypeface, null)
            }
            val loaded = getOrLoadMetadataLocked(baseTypeface)
            if (!loaded.hasOpticalSizeAxis) {
                return OpticalSizedFont(baseTypeface, null)
            }
            val fontSizePt = toPointSize(fontSizePx, densityScale)
            val effectiveMax = loaded.opszMax.coerceAtMost(MAX_CLAMPED_OPSZ_PT)
                .coerceAtLeast(loaded.opszMin)
            val clampedPt = fontSizePt.coerceIn(loaded.opszMin, effectiveMax)
            // Quantize to 0.5pt so animated font sizes stay within a small finite alias set.
            val hPt = (clampedPt * 2f).roundToInt()
            val key = (uniqueId.toLong() shl 32) or (hPt.toLong() and 0xFFFFFFFFL)
            cachedTypeface = opticalTypefaceCache.get(key)
            metadata = loaded
            halfPt = hPt
            cacheKey = key
        }

        val alias = "__cmp_opsz_${uniqueId}_$halfPt"
        cachedTypeface?.let { existing ->
            val registeredAlias = fontCache?.let {
                it.registerOpticalSizedTypeface(existing, alias)
                alias
            }
            return OpticalSizedFont(existing, registeredAlias)
        }

        val resolvedMetadata = metadata ?: return OpticalSizedFont(baseTypeface, null)
        val quantizedPt = halfPt / 2f
        val baseVars = resolvedMetadata.baseVariationsWithoutOpsz
        val opszVariation = SkFontVariation(OPSZ_TAG, quantizedPt)
        val cloned = if (baseVars.isEmpty()) {
            baseTypeface.makeClone(opszVariation)
        } else {
            val merged = Array(baseVars.size + 1) { index ->
                if (index < baseVars.size) baseVars[index] else opszVariation
            }
            baseTypeface.makeClone(merged)
        } ?: return OpticalSizedFont(baseTypeface, null)

        val stored = synchronized(lock) {
            opticalTypefaceCache.get(cacheKey) ?: cloned.also {
                opticalTypefaceCache.put(cacheKey, it)
            }
        }
        val registeredAlias = fontCache?.let {
            it.registerOpticalSizedTypeface(stored, alias)
            alias
        }
        return OpticalSizedFont(stored, registeredAlias)
    }

    fun resolveOpticalSizedTypeface(
        baseTypeface: SkTypeface,
        fontSizePx: Float,
        densityScale: Float,
    ): SkTypeface = resolveOpticalSizedFont(
        baseTypeface = baseTypeface,
        fontCache = null,
        fontSizePx = fontSizePx,
        densityScale = densityScale,
    ).typeface

    fun resolveTrackingPx(
        baseTypeface: SkTypeface,
        fontSizePx: Float,
        densityScale: Float,
    ): Float {
        if (!isCoreTextPlatform || !fontSizePx.isFinite() || fontSizePx <= 0f) {
            return 0f
        }
        val trakTable = synchronized(lock) {
            getOrLoadMetadataLocked(baseTypeface).trakTable
        } ?: return 0f
        return trakTable.trackingPx(
            fontSizePx = fontSizePx,
            fontSizePt = toPointSize(fontSizePx, densityScale),
        )
    }

    private fun toPointSize(fontSizePx: Float, densityScale: Float): Float =
        if (densityScale.isFinite() && densityScale > 0f) {
            fontSizePx / densityScale
        } else {
            fontSizePx
        }

    private fun getOrLoadMetadataLocked(baseTypeface: SkTypeface): FontMetadata {
        val uniqueId = baseTypeface.uniqueId
        metadataCache.get(uniqueId)?.let { return it }
        val loaded = loadMetadata(baseTypeface)
        metadataCache.put(uniqueId, loaded)
        return loaded
    }

    private fun loadMetadata(baseTypeface: SkTypeface): FontMetadata {
        val opszAxis = baseTypeface.variationAxes?.firstOrNull { it._tag == OPSZ_TAG }
        val hasOpsz = opszAxis != null && opszAxis.maxValue > opszAxis.minValue
        val baseVarsWithoutOpsz = if (hasOpsz) {
            baseTypeface.variations?.filter { it._tag != OPSZ_TAG }?.toTypedArray() ?: emptyArray()
        } else {
            emptyArray()
        }
        val trakTable = loadHorizontalTrakTable(baseTypeface)
        return FontMetadata(
            hasOpticalSizeAxis = hasOpsz,
            opszMin = opszAxis?.minValue ?: 0f,
            opszMax = opszAxis?.maxValue ?: 0f,
            baseVariationsWithoutOpsz = baseVarsWithoutOpsz,
            trakTable = trakTable,
        )
    }

    private fun loadHorizontalTrakTable(baseTypeface: SkTypeface): AppleTrakTable? {
        val unitsPerEm = baseTypeface.unitsPerEm
        if (unitsPerEm <= 0) return null
        val data = baseTypeface.getTableData("trak") ?: return null
        val bytes = try {
            data.bytes
        } finally {
            data.close()
        }
        return parseHorizontalTrakTable(bytes, unitsPerEm)
    }

    internal fun parseHorizontalTrakTable(bytes: ByteArray, unitsPerEm: Int): AppleTrakTable? {
        if (unitsPerEm <= 0 || bytes.size < 12) return null
        val version = bytes.readInt32BE(0)
        val format = bytes.readUInt16BE(4)
        if (version != TRAK_VERSION_1_0 || format != 0) return null

        val horizOffset = bytes.readUInt16BE(6)
        if (horizOffset <= 0 || horizOffset + 8 > bytes.size) return null

        val nTracks = bytes.readUInt16BE(horizOffset)
        val nSizes = bytes.readUInt16BE(horizOffset + 2)
        if (nTracks <= 0 || nSizes <= 0) return null

        val sizeTableOffsetLong = bytes.readUInt32BE(horizOffset + 4)
        val bytesSizeLong = bytes.size.toLong()
        if (sizeTableOffsetLong < 0L || sizeTableOffsetLong + nSizes.toLong() * 4L > bytesSizeLong) {
            return null
        }
        if (horizOffset.toLong() + 8L + nTracks.toLong() * 8L > bytesSizeLong) {
            return null
        }

        var normalTrackValuesOffset = -1
        for (i in 0 until nTracks) {
            val entryOffset = horizOffset + 8 + i * 8
            val trackFixed = bytes.readInt32BE(entryOffset)
            if (trackFixed == 0) {
                normalTrackValuesOffset = bytes.readUInt16BE(entryOffset + 6)
                break
            }
        }
        if (normalTrackValuesOffset < 0 ||
            normalTrackValuesOffset.toLong() + nSizes.toLong() * 2L > bytesSizeLong
        ) {
            return null
        }

        val sizeTableOffset = sizeTableOffsetLong.toInt()
        val sizesPt = FloatArray(nSizes) { i ->
            bytes.readInt32BE(sizeTableOffset + i * 4) / 65536f
        }
        for (i in 1 until nSizes) {
            if (sizesPt[i] < sizesPt[i - 1]) return null
        }
        val perEmValues = IntArray(nSizes) { i ->
            bytes.readInt16BE(normalTrackValuesOffset + i * 2)
        }
        return AppleTrakTable(
            sizesPt = sizesPt,
            perEmValues = perEmValues,
            unitsPerEm = unitsPerEm,
        )
    }

    private class FontMetadata(
        val hasOpticalSizeAxis: Boolean,
        val opszMin: Float,
        val opszMax: Float,
        val baseVariationsWithoutOpsz: Array<SkFontVariation>,
        val trakTable: AppleTrakTable?,
    )

    private class SimpleLruMap<K, V : Any>(private val maxSize: Int) {
        private val map = LinkedHashMap<K, V>()

        fun get(key: K): V? {
            val existing = map.remove(key) ?: return null
            map[key] = existing
            return existing
        }

        fun put(key: K, value: V) {
            map.remove(key)
            if (map.size >= maxSize) {
                map.remove(map.keys.first())
            }
            map[key] = value
        }
    }
}

internal class AppleTrakTable(
    private val sizesPt: FloatArray,
    private val perEmValues: IntArray,
    private val unitsPerEm: Int,
) {
    fun trackingPx(fontSizePx: Float, fontSizePt: Float): Float {
        if (!fontSizePx.isFinite() || fontSizePx <= 0f || !fontSizePt.isFinite() || fontSizePt <= 0f) {
            return 0f
        }
        val fUnits = interpolateFUnits(fontSizePt)
        if (fUnits == 0) return 0f
        return (fUnits.toFloat() / unitsPerEm.toFloat()) * fontSizePx
    }

    internal fun interpolateFUnits(fontSizePt: Float): Int {
        val lastIndex = sizesPt.lastIndex
        return when {
            fontSizePt <= sizesPt[0] -> perEmValues[0]
            fontSizePt >= sizesPt[lastIndex] -> perEmValues[lastIndex]
            else -> {
                var index = 0
                while (index < lastIndex - 1 && fontSizePt > sizesPt[index + 1]) {
                    index++
                }
                val s0 = sizesPt[index]
                val s1 = sizesPt[index + 1]
                val v0 = perEmValues[index]
                val v1 = perEmValues[index + 1]
                if (s1 <= s0) {
                    v0
                } else {
                    val fraction = (fontSizePt - s0) / (s1 - s0)
                    // CoreText truncates interpolated FUnits toward zero.
                    (v0 + (v1 - v0) * fraction).toInt()
                }
            }
        }
    }
}

private fun ByteArray.readUInt16BE(offset: Int): Int =
    ((this[offset].toInt() and 0xFF) shl 8) or
        (this[offset + 1].toInt() and 0xFF)

private fun ByteArray.readInt16BE(offset: Int): Int =
    readUInt16BE(offset).toShort().toInt()

private fun ByteArray.readInt32BE(offset: Int): Int =
    ((this[offset].toInt() and 0xFF) shl 24) or
        ((this[offset + 1].toInt() and 0xFF) shl 16) or
        ((this[offset + 2].toInt() and 0xFF) shl 8) or
        (this[offset + 3].toInt() and 0xFF)

private fun ByteArray.readUInt32BE(offset: Int): Long =
    readInt32BE(offset).toLong() and 0xFFFFFFFFL
