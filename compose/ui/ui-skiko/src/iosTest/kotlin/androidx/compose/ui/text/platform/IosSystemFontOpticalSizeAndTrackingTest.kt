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

import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.ExperimentalTextApi
import androidx.compose.ui.text.Paragraph
import androidx.compose.ui.text.SkikoComposeTestBase
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontVariation
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.font.createFontFamilyResolver
import androidx.compose.ui.text.resolveDefaults
import androidx.compose.ui.text.withStyle
import androidx.compose.ui.unit.Constraints
import androidx.compose.ui.unit.Density
import androidx.compose.ui.unit.LayoutDirection
import androidx.compose.ui.unit.TextUnit
import androidx.compose.ui.unit.sp
import kotlin.math.abs
import kotlin.math.roundToInt
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertTrue
import kotlinx.cinterop.ExperimentalForeignApi
import kotlinx.cinterop.interpretCPointer
import platform.CoreFoundation.CFAttributedStringRef
import platform.CoreFoundation.CFRelease
import platform.CoreText.CTLineCreateWithAttributedString
import platform.CoreText.CTLineGetTypographicBounds
import platform.Foundation.CFBridgingRetain
import platform.Foundation.NSAttributedString
import platform.Foundation.create
import platform.UIKit.NSFontAttributeName
import platform.UIKit.UIFont
import platform.UIKit.UIFontWeightBold
import platform.UIKit.UIFontWeightRegular

@OptIn(ExperimentalForeignApi::class, ExperimentalTextApi::class)
class IosSystemFontOpticalSizeAndTrackingTest : SkikoComposeTestBase() {

    private data class WidthSample(
        val sizePt: Float,
        val weight: FontWeight,
        val text: String,
    )

    private val samples = listOf(
        WidthSample(13f, FontWeight.Normal, "Settings"),
        WidthSample(13f, FontWeight.Normal, "Balance $12,345.67"),
        WidthSample(13f, FontWeight.Normal, "The quick brown fox"),
        WidthSample(17f, FontWeight.Normal, "Settings"),
        WidthSample(17f, FontWeight.Normal, "Balance $12,345.67"),
        WidthSample(17f, FontWeight.Normal, "The quick brown fox"),
        WidthSample(22f, FontWeight.Normal, "Settings"),
        WidthSample(22f, FontWeight.Normal, "Balance $12,345.67"),
        WidthSample(22f, FontWeight.Normal, "The quick brown fox"),
        WidthSample(28f, FontWeight.Normal, "Settings"),
        WidthSample(28f, FontWeight.Normal, "Balance $12,345.67"),
        WidthSample(28f, FontWeight.Normal, "The quick brown fox"),
        WidthSample(28f, FontWeight.Bold, "Settings"),
        WidthSample(28f, FontWeight.Bold, "Balance $12,345.67"),
        WidthSample(28f, FontWeight.Bold, "The quick brown fox"),
        WidthSample(34f, FontWeight.Bold, "Settings"),
        WidthSample(34f, FontWeight.Bold, "Balance $12,345.67"),
        WidthSample(34f, FontWeight.Bold, "The quick brown fox"),
        WidthSample(34f, FontWeight.Normal, "Settings"),
        WidthSample(34f, FontWeight.Normal, "Balance $12,345.67"),
        WidthSample(34f, FontWeight.Normal, "The quick brown fox"),
        WidthSample(48f, FontWeight.Normal, "Settings"),
        WidthSample(48f, FontWeight.Normal, "Balance $12,345.67"),
        WidthSample(48f, FontWeight.Normal, "The quick brown fox"),
    )

    @Test
    fun defaultSystemFont_matchesNativeCoreTextTypographicWidthAcrossPointSizesAndDensities() {
        val resolver = createFontFamilyResolver()
        val failures = mutableListOf<String>()

        for (densityScale in listOf(1f, 2f, 3f)) {
            val density = Density(density = densityScale)
            for (sample in samples) {
                val nativeWidthPt = measureCoreTextSystemFontWidthPt(
                    text = sample.text,
                    sizePt = sample.sizePt,
                    weight = sample.weight,
                )
                val styles = listOf(
                    TextStyle(
                        fontFamily = FontFamily.Default,
                        fontSize = sample.sizePt.sp,
                        fontWeight = sample.weight,
                    ),
                    resolveDefaults(
                        TextStyle(
                            fontSize = sample.sizePt.sp,
                            fontWeight = sample.weight,
                        ),
                        LayoutDirection.Ltr,
                    ),
                )
                for (style in styles) {
                    val composeWidthPt = measureComposeLineWidthPt(
                        resolver = resolver,
                        density = density,
                        text = sample.text,
                        style = style,
                    )
                    val deltaPt = composeWidthPt - nativeWidthPt
                    val deltaPct = (deltaPt / nativeWidthPt) * 100f
                    if (abs(deltaPt) >= 0.5f || abs(deltaPct) >= 0.3f) {
                        failures += "@${densityScale.toInt()}x ${sample.sizePt}pt ${sample.weight} " +
                            "'${sample.text}': compose=${fmt2(composeWidthPt)}pt vs native=${fmt2(nativeWidthPt)}pt " +
                            "(delta=${fmtSigned2(deltaPt)}pt / ${fmtSigned2(deltaPct)}%)"
                    }
                }
            }
        }

        assertTrue(
            failures.isEmpty(),
            "Compose SF Pro line widths diverged from native CoreText:\n" + failures.joinToString("\n")
        )
    }

    @Test
    fun explicitLetterSpacing_overridesDefaultTrackingWithoutBeingClobbered() {
        val resolver = createFontFamilyResolver()
        val density = Density(density = 3f)
        val text = "Settings"

        val nativeDefault17Pt = measureCoreTextSystemFontWidthPt(text, 17f, FontWeight.Normal)
        val widthUnspecified = measureComposeLineWidthPt(
            resolver = resolver,
            density = density,
            text = text,
            style = TextStyle(
                fontFamily = FontFamily.Default,
                fontSize = 17.sp,
                letterSpacing = TextUnit.Unspecified,
            ),
        )
        val widthResolvedDefaults = measureComposeLineWidthPt(
            resolver = resolver,
            density = density,
            text = text,
            style = resolveDefaults(TextStyle(fontSize = 17.sp), LayoutDirection.Ltr),
        )
        val widthTwoSp = measureComposeLineWidthPt(
            resolver = resolver,
            density = density,
            text = text,
            style = resolveDefaults(
                TextStyle(fontSize = 17.sp, letterSpacing = 2.sp),
                LayoutDirection.Ltr,
            ),
        )

        assertTrue(abs(widthUnspecified - nativeDefault17Pt) < 0.05f)
        assertEquals(widthUnspecified, widthResolvedDefaults, 0.01f)

        val untracked17Pt = nativeDefault17Pt - text.length * (-52f / 2048f) * 17f
        val expectedTwoSp = untracked17Pt + text.length * 2f
        assertTrue(
            abs(widthTwoSp - expectedTwoSp) < 0.05f,
            "Expected explicit 2.sp width ($widthTwoSp pt) to replace trak ($expectedTwoSp pt)"
        )
    }

    @Test
    fun nonTrakFontAndExplicitOpticalSizeVariation_remainUntouched() {
        val resolver = createFontFamilyResolver()
        val density = Density(density = 3f)
        val text = "Balance $12,345.67"

        val helveticaFamily = FontFamily(SystemFont("Helvetica Neue"))
        val helveticaUnspecified = measureComposeLineWidthPt(
            resolver = resolver,
            density = density,
            text = text,
            style = TextStyle(
                fontFamily = helveticaFamily,
                fontSize = 34.sp,
                letterSpacing = TextUnit.Unspecified,
            ),
        )
        val helveticaZeroSp = measureComposeLineWidthPt(
            resolver = resolver,
            density = density,
            text = text,
            style = TextStyle(
                fontFamily = helveticaFamily,
                fontSize = 34.sp,
                letterSpacing = 0.sp,
            ),
        )
        val nativeHelvetica = measureCoreTextNamedFontWidthPt("HelveticaNeue", text, 34f)
        assertEquals(helveticaZeroSp, helveticaUnspecified, 0.01f)
        assertTrue(
            abs(helveticaUnspecified - nativeHelvetica) < 0.25f,
            "Helvetica Neue should match CoreText ($nativeHelvetica pt), got $helveticaUnspecified pt"
        )

        val pinnedOpsz17Family = FontFamily(
            SystemFont(
                identity = ".AppleSystemUIFont",
                variationSettings = FontVariation.Settings(FontVariation.Setting("opsz", 17f)),
            )
        )
        val pinnedAt34 = measureComposeLineWidthPt(
            resolver = resolver,
            density = density,
            text = "The quick brown fox",
            style = TextStyle(
                fontFamily = pinnedOpsz17Family,
                fontSize = 34.sp,
                letterSpacing = 0.sp,
            ),
        )
        val autoAt34 = measureComposeLineWidthPt(
            resolver = resolver,
            density = density,
            text = "The quick brown fox",
            style = TextStyle(
                fontFamily = FontFamily.Default,
                fontSize = 34.sp,
                letterSpacing = 0.sp,
            ),
        )
        assertTrue(
            pinnedAt34 > autoAt34 + 30f,
            "Explicit opsz=17 at 34.sp ($pinnedAt34 pt) should stay wider than auto opsz=34 ($autoAt34 pt)"
        )
    }

    @Test
    fun multiSpanAndAnimatedFontSizes_applyPerSpanOpticalSizeAndStayStableAcrossCacheEviction() {
        val resolver = createFontFamilyResolver()
        val density = Density(density = 3f)

        val annotated: AnnotatedString = buildAnnotatedString {
            append("Settings")
            withStyle(SpanStyle(fontSize = 34.sp, fontWeight = FontWeight.Bold)) {
                append("Balance")
            }
        }
        val multiSpanParagraph = Paragraph(
            text = annotated.text,
            style = TextStyle(fontFamily = FontFamily.Default, fontSize = 17.sp),
            spanStyles = annotated.spanStyles,
            constraints = Constraints(),
            density = density,
            fontFamilyResolver = resolver,
        )
        val expectedCombinedPt =
            measureCoreTextSystemFontWidthPt("Settings", 17f, FontWeight.Normal) +
                measureCoreTextSystemFontWidthPt("Balance", 34f, FontWeight.Bold)
        val actualCombinedPt = multiSpanParagraph.getLineWidth(0) / density.density
        assertTrue(
            abs(actualCombinedPt - expectedCombinedPt) < 0.5f,
            "Multi-span 17pt+34pt Bold width ($actualCombinedPt pt) should match CoreText sum ($expectedCombinedPt pt)"
        )

        for (step in 0 until 250) {
            val sizePt = 12f + step * 0.2f
            val widthPt = measureComposeLineWidthPt(
                resolver = resolver,
                density = density,
                text = "Settings",
                style = TextStyle(fontFamily = FontFamily.Default, fontSize = sizePt.sp),
            )
            assertTrue(widthPt > 0f)
        }
        val postSweep34Pt = measureComposeLineWidthPt(
            resolver = resolver,
            density = density,
            text = "Balance $12,345.67",
            style = TextStyle(fontFamily = FontFamily.Default, fontSize = 34.sp, fontWeight = FontWeight.Bold),
        )
        val native34Pt = measureCoreTextSystemFontWidthPt("Balance $12,345.67", 34f, FontWeight.Bold)
        assertTrue(abs(postSweep34Pt - native34Pt) < 0.1f)
    }

    private fun measureComposeLineWidthPt(
        resolver: FontFamily.Resolver,
        density: Density,
        text: String,
        style: TextStyle,
    ): Float {
        val paragraph = Paragraph(
            text = text,
            style = style,
            constraints = Constraints(),
            density = density,
            fontFamilyResolver = resolver,
        )
        return paragraph.getLineWidth(0) / density.density
    }

    private fun measureCoreTextSystemFontWidthPt(
        text: String,
        sizePt: Float,
        weight: FontWeight,
    ): Float {
        val uiWeight = if (weight >= FontWeight.Bold) UIFontWeightBold else UIFontWeightRegular
        val uiFont = UIFont.systemFontOfSize(sizePt.toDouble(), weight = uiWeight)
        return measureCoreTextUIFontWidthPt(uiFont, text)
    }

    private fun measureCoreTextNamedFontWidthPt(
        name: String,
        text: String,
        sizePt: Float,
    ): Float {
        val uiFont = requireNotNull(UIFont.fontWithName(name, size = sizePt.toDouble())) {
            "Missing iOS font: $name"
        }
        return measureCoreTextUIFontWidthPt(uiFont, text)
    }

    private fun measureCoreTextUIFontWidthPt(uiFont: UIFont, text: String): Float {
        val attributed = NSAttributedString.create(
            string = text,
            attributes = mapOf(NSFontAttributeName to uiFont),
        )
        val cfPtr = CFBridgingRetain(attributed)
        val cfAttrStr: CFAttributedStringRef = interpretCPointer(cfPtr!!.rawValue)!!
        val ctLine = try {
            CTLineCreateWithAttributedString(cfAttrStr)
        } finally {
            CFRelease(cfPtr)
        }
        return try {
            CTLineGetTypographicBounds(ctLine, null, null, null).toFloat()
        } finally {
            if (ctLine != null) {
                CFRelease(ctLine)
            }
        }
    }

    private fun fmt2(value: Float): String {
        val scaled = (value * 100f).roundToInt()
        val absScaled = abs(scaled)
        val prefix = if (scaled < 0) "-" else ""
        val whole = absScaled / 100
        val frac = (absScaled % 100).toString().padStart(2, '0')
        return "$prefix$whole.$frac"
    }

    private fun fmtSigned2(value: Float): String =
        if (value >= 0f) "+${fmt2(value)}" else fmt2(value)
}
