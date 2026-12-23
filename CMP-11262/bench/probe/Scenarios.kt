@file:OptIn(kotlinx.cinterop.ExperimentalForeignApi::class, kotlinx.cinterop.BetaInteropApi::class)

package probe

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicText
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableDoubleStateOf
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.runtime.withFrameNanos
import androidx.compose.ui.Alignment
import androidx.compose.ui.FrameRateCategory
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.drawWithContent
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.input.pointer.PointerEventPass
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.preferredFrameRate
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.IntOffset
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.UIKitView
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.roundToInt
import kotlin.math.sin
import kotlinx.cinterop.CValue
import kotlinx.cinterop.readValue
import kotlinx.cinterop.useContents
import kotlinx.coroutines.delay
import platform.CoreGraphics.CGRect
import platform.CoreGraphics.CGRectMake
import platform.CoreGraphics.CGRectZero
import platform.QuartzCore.CACurrentMediaTime
import platform.UIKit.NSTextAlignmentCenter
import platform.UIKit.UIColor
import platform.UIKit.UIFont
import platform.UIKit.UILabel
import platform.UIKit.UIView
import platform.darwin.dispatch_async
import platform.darwin.dispatch_get_main_queue

class ScenarioMetrics {
    val composeIntervals = IntervalRecorder()
    val impulseLatencies = IntervalRecorder()
    val touchToDrawLatencies = IntervalRecorder()

    var measureStartSec: Double = 0.0
    var lastComposeFrameSec: Double = 0.0
    var composeFramesMeasured: Long = 0L
    var syncFramesMeasured: Long = 0L
    var asyncFramesMeasured: Long = 0L
    var surfaceFramesMeasured: Long = 0L

    // Single-frame impulse counters
    var impulsesRequested: Int = 0
    var impulsesDrawn: Int = 0
    var impulsesMissed: Int = 0
    var lastDrawnImpulseSeq: Int = 0
    var lastImpulseDrawMs: Double = 0.0

    // Continuous interop counters
    var uikitUpdates: Long = 0L
    var interopSamples: Int = 0
    var interopPwtTrueSamples: Int = 0
    var interopOpaqueFalseSamples: Int = 0
    var interopSyncMatchCount: Long = 0L
    var interopSyncMismatchCount: Long = 0L

    // Dynamic interop toggle counters
    var toggleMountChecks: Int = 0
    var toggleMountPwtTrue: Int = 0
    var toggleMountOpaqueFalse: Int = 0
    var toggleUnmountChecks: Int = 0
    var toggleUnmountPwtFalse: Int = 0
    var toggleUnmountOpaqueTrue: Int = 0

    // Touch probe counters
    var touchMovesRecorded: Int = 0
    var lastTouchDeltaMs: Double = 0.0

    fun reset(warmupMs: Long) {
        composeIntervals.clear()
        impulseLatencies.clear()
        touchToDrawLatencies.clear()
        measureStartSec = CACurrentMediaTime() + (warmupMs / 1000.0)
        lastComposeFrameSec = 0.0
        composeFramesMeasured = 0L
        syncFramesMeasured = 0L
        asyncFramesMeasured = 0L
        surfaceFramesMeasured = 0L
        impulsesRequested = 0
        impulsesDrawn = 0
        impulsesMissed = 0
        lastDrawnImpulseSeq = 0
        lastImpulseDrawMs = 0.0
        uikitUpdates = 0L
        interopSamples = 0
        interopPwtTrueSamples = 0
        interopOpaqueFalseSamples = 0
        interopSyncMatchCount = 0L
        interopSyncMismatchCount = 0L
        toggleMountChecks = 0
        toggleMountPwtTrue = 0
        toggleMountOpaqueFalse = 0
        toggleUnmountChecks = 0
        toggleUnmountPwtFalse = 0
        toggleUnmountOpaqueTrue = 0
        touchMovesRecorded = 0
        lastTouchDeltaMs = 0.0
    }

    fun onComposeFrame() {
        val now = CACurrentMediaTime()
        if (now < measureStartSec) {
            lastComposeFrameSec = now
            return
        }
        composeFramesMeasured++
        val epoch = measureStartSec
        dispatch_async(dispatch_get_main_queue()) {
            if (measureStartSec != epoch) return@dispatch_async
            val snap = inspectMetalLayer()
            when (snap.presentsWithTransaction) {
                true -> syncFramesMeasured++
                false -> asyncFramesMeasured++
                null -> if (snap.layerClass == "CMPMetalLayer") surfaceFramesMeasured++
            }
        }
        val prev = lastComposeFrameSec
        lastComposeFrameSec = now
        if (prev > 0.0) {
            val dtMs = (now - prev) * 1000.0
            if (dtMs in 0.1..5000.0) {
                composeIntervals.record(dtMs)
            }
        }
    }

    fun formatExtraSummary(scenario: BenchScenario, layer: LayerSnapshot): String = when (scenario) {
        BenchScenario.PURE_COMPOSE -> {
            val c = composeIntervals.summarize(layer.maxFps)
            "compose_frames=$composeFramesMeasured async_frames=$asyncFramesMeasured sync_frames=$syncFramesMeasured surface_frames=$surfaceFramesMeasured " +
                "compose_avg_ms=${formatFixed(c.avgMs)} compose_p95_ms=${formatFixed(c.p95Ms)} " +
                "compose_max_ms=${formatFixed(c.maxMs)} compose_dropped=${c.droppedFrames} " +
                "direct_scanout_eligible=${layer.directScanoutEligible}"
        }
        BenchScenario.SINGLE_FRAME_IMPULSE -> {
            val lat = impulseLatencies.summarize(layer.maxFps)
            "impulses_requested=$impulsesRequested impulses_drawn=$impulsesDrawn " +
                "impulses_missed=$impulsesMissed impulse_avg_draw_ms=${formatFixed(lat.avgMs)} " +
                "impulse_max_draw_ms=${formatFixed(lat.maxMs)}"
        }
        BenchScenario.CONTINUOUS_INTEROP -> {
            val c = composeIntervals.summarize(layer.maxFps)
            "compose_frames=$composeFramesMeasured async_frames=$asyncFramesMeasured sync_frames=$syncFramesMeasured surface_frames=$surfaceFramesMeasured " +
                "compose_avg_ms=${formatFixed(c.avgMs)} compose_p95_ms=${formatFixed(c.p95Ms)} uikit_updates=$uikitUpdates " +
                "sync_matches=$interopSyncMatchCount sync_mismatches=$interopSyncMismatchCount " +
                "pwt_true=$interopPwtTrueSamples/$interopSamples opaque_false=$interopOpaqueFalseSamples/$interopSamples"
        }
        BenchScenario.DYNAMIC_INTEROP_TOGGLE -> {
            val c = composeIntervals.summarize(layer.maxFps)
            val restored = if (layer.layerClass == "CAMetalLayer") {
                toggleUnmountChecks > 0 &&
                    toggleUnmountPwtFalse == toggleUnmountChecks &&
                    toggleUnmountOpaqueTrue == toggleUnmountChecks
            } else {
                toggleUnmountChecks > 0
            }
            "compose_frames=$composeFramesMeasured async_frames=$asyncFramesMeasured sync_frames=$syncFramesMeasured surface_frames=$surfaceFramesMeasured " +
                "compose_avg_ms=${formatFixed(c.avgMs)} " +
                "mount_checks=$toggleMountChecks mount_pwt_true=$toggleMountPwtTrue mount_opaque_false=$toggleMountOpaqueFalse " +
                "unmount_checks=$toggleUnmountChecks unmount_pwt_false=$toggleUnmountPwtFalse unmount_opaque_true=$toggleUnmountOpaqueTrue " +
                "restored_async_opaque=$restored"
        }
        BenchScenario.TOUCH_LATENCY -> {
            val td = touchToDrawLatencies.summarize(layer.maxFps)
            "touch_samples=${td.samples} async_frames=$asyncFramesMeasured sync_frames=$syncFramesMeasured surface_frames=$surfaceFramesMeasured " +
                "touch_to_draw_avg_ms=${formatFixed(td.avgMs)} touch_to_draw_p50_ms=${formatFixed(td.p50Ms)} " +
                "touch_to_draw_p95_ms=${formatFixed(td.p95Ms)} touch_to_draw_max_ms=${formatFixed(td.maxMs)}"
        }
        BenchScenario.HEAVY_GPU -> {
            val c = composeIntervals.summarize(layer.maxFps)
            val mem = readProcessMemory()
            "compose_frames=$composeFramesMeasured async_frames=$asyncFramesMeasured sync_frames=$syncFramesMeasured surface_frames=$surfaceFramesMeasured " +
                "compose_fps=${formatFixed(c.fps, 1)} compose_avg_ms=${formatFixed(c.avgMs)} compose_p50_ms=${formatFixed(c.p50Ms)} " +
                "compose_p95_ms=${formatFixed(c.p95Ms)} compose_max_ms=${formatFixed(c.maxMs)} compose_dropped=${c.droppedFrames} " +
                "phys_mb=${formatFixed(mem.physFootprintMb, 1)} direct_scanout_eligible=${layer.directScanoutEligible}"
        }
        BenchScenario.VRAM_LIFECYCLE, BenchScenario.REAL_UI -> {
            val mem = readProcessMemory()
            "phys_mb=${formatFixed(mem.physFootprintMb, 1)} resident_mb=${formatFixed(mem.residentMb, 1)}"
        }
    }
}

@Composable
fun PureComposeScenario(
    metrics: ScenarioMetrics,
    runId: Int,
) {
    var frameCounter by remember(runId) { mutableLongStateOf(0L) }
    var elapsedSec by remember(runId) { mutableDoubleStateOf(0.0) }

    LaunchedEffect(runId) {
        var startNanos = 0L
        while (true) {
            withFrameNanos { frameNanos ->
                if (startNanos == 0L) startNanos = frameNanos
                elapsedSec = (frameNanos - startNanos) / 1_000_000_000.0
                frameCounter++
                metrics.onComposeFrame()
            }
        }
    }

    val phase = ((elapsedSec * 0.85) % 2.0).let { if (it <= 1.0) it else 2.0 - it }.toFloat()
    val parity = (frameCounter and 1L) == 0L

    Column(
        modifier = Modifier
            .fillMaxSize()
            .preferredFrameRate(FrameRateCategory.High)
            .background(Color(0xFF0A0E14))
            .padding(horizontal = 12.dp, vertical = 8.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            BasicText(
                text = "FRAME #${frameCounter.toString().padStart(6, '0')}",
                style = TextStyle(
                    color = Color(0xFF00F0FF),
                    fontSize = 20.sp,
                    fontWeight = FontWeight.Bold,
                    fontFamily = FontFamily.Monospace,
                ),
            )
            Box(
                modifier = Modifier
                    .background(if (parity) Color(0xFFFFFFFF) else Color(0xFF1F2937), RoundedCornerShape(4.dp))
                    .padding(horizontal = 10.dp, vertical = 4.dp),
            ) {
                BasicText(
                    text = if (parity) "EVEN" else "ODD ",
                    style = TextStyle(
                        color = if (parity) Color.Black else Color.White,
                        fontSize = 12.sp,
                        fontWeight = FontWeight.Bold,
                        fontFamily = FontFamily.Monospace,
                    ),
                )
            }
            BasicText(
                text = "T=${formatFixed(elapsedSec, 2)}s",
                style = TextStyle(
                    color = Color(0xFF9CA3AF),
                    fontSize = 13.sp,
                    fontFamily = FontFamily.Monospace,
                ),
            )
        }

        // High-contrast 120 Hz sweep bar + frame-parity tick strip
        Canvas(
            modifier = Modifier
                .fillMaxWidth()
                .height(84.dp)
                .background(Color(0xFF111827), RoundedCornerShape(8.dp)),
        ) {
            val w = size.width
            val h = size.height
            val gridSteps = 8
            for (i in 1 until gridSteps) {
                val gx = w * i / gridSteps
                drawLine(Color(0xFF1F2937), Offset(gx, 0f), Offset(gx, h), strokeWidth = 1.5f)
            }
            val barW = 28f
            val x = phase * (w - barW)
            drawRect(Color(0xFF00E5FF), topLeft = Offset(x, 6f), size = Size(barW, h - 12f))
            drawRect(Color.White, topLeft = Offset(x + barW / 2f - 2f, 0f), size = Size(4f, h))
        }

        // 16-slot rolling frame-step indicator (dropped frame shows as skipped slot)
        Row(
            modifier = Modifier.fillMaxWidth().height(16.dp),
            horizontalArrangement = Arrangement.spacedBy(4.dp),
        ) {
            val activeSlot = (frameCounter % 16L).toInt()
            for (slot in 0 until 16) {
                Box(
                    modifier = Modifier
                        .weight(1f)
                        .fillMaxHeight()
                        .background(
                            if (slot == activeSlot) Color(0xFF39FF14) else Color(0xFF1E293B),
                            RoundedCornerShape(3.dp),
                        ),
                )
            }
        }

        // Deterministic animated card stack (realistic Skia/Metal draw workload)
        val palette = remember {
            listOf(
                Color(0xFF0EA5E9),
                Color(0xFF10B981),
                Color(0xFFF59E0B),
                Color(0xFFEC4899),
                Color(0xFF8B5CF6),
                Color(0xFFEF4444),
                Color(0xFF14B8A6),
                Color(0xFF6366F1),
            )
        }
        BoxWithConstraints(
            modifier = Modifier
                .fillMaxWidth()
                .weight(1f)
                .background(Color(0xFF0F172A), RoundedCornerShape(8.dp))
                .padding(horizontal = 14.dp, vertical = 8.dp),
        ) {
            val density = LocalDensity.current
            val maxShiftPx = with(density) { 10.dp.toPx() }
            Column(
                modifier = Modifier.fillMaxSize(),
                verticalArrangement = Arrangement.spacedBy(6.dp),
            ) {
                for (i in 0 until 8) {
                    val cardWave = (0.5 + 0.5 * sin(elapsedSec * 3.0 + i * 0.75)).toFloat()
                    val shiftPx = ((cardWave - 0.5f) * 2f * maxShiftPx).roundToInt()
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .weight(1f)
                            .offset { IntOffset(shiftPx, 0) }
                            .background(Color(0xFF1E293B), RoundedCornerShape(6.dp))
                            .padding(horizontal = 10.dp, vertical = 4.dp),
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(10.dp),
                    ) {
                        Box(
                            modifier = Modifier
                                .size(18.dp)
                                .background(palette[i], RoundedCornerShape(4.dp)),
                        )
                        BasicText(
                            text = "CARD ${i + 1}",
                            style = TextStyle(
                                color = Color.White,
                                fontSize = 12.sp,
                                fontWeight = FontWeight.SemiBold,
                                fontFamily = FontFamily.Monospace,
                            ),
                        )
                        Box(
                            modifier = Modifier
                                .weight(1f)
                                .height(10.dp)
                                .background(Color(0xFF0F172A), RoundedCornerShape(5.dp)),
                        ) {
                            Box(
                                modifier = Modifier
                                    .fillMaxHeight()
                                    .fillMaxWidth(cardWave.coerceIn(0.05f, 1f))
                                    .background(palette[i], RoundedCornerShape(5.dp)),
                            )
                        }
                        BasicText(
                            text = "${(cardWave * 100f).roundToInt().toString().padStart(3, ' ')}%",
                            style = TextStyle(
                                color = Color(0xFFCBD5E1),
                                fontSize = 11.sp,
                                fontFamily = FontFamily.Monospace,
                            ),
                        )
                    }
                }
            }
        }
    }
}

@Composable
fun SingleFrameImpulseScenario(
    metrics: ScenarioMetrics,
    runId: Int,
    onImpulseDrawn: () -> Unit,
) {
    // Intentionally NO continuous withFrameNanos loop: scene stays idle between isolated 1-frame impulses.
    var seq by remember(runId) { mutableIntStateOf(0) }
    var autoEnabled by remember(runId) { mutableStateOf(true) }
    val requestedAtHolder = remember(runId) { DoubleArray(1) }
    val lastRecordedDrawSeq = remember(runId) { IntArray(1) }

    fun fireImpulse() {
        val now = CACurrentMediaTime()
        if (seq > 0 && lastRecordedDrawSeq[0] < seq && now >= metrics.measureStartSec) {
            metrics.impulsesMissed++
        }
        val next = seq + 1
        requestedAtHolder[0] = now
        if (now >= metrics.measureStartSec) {
            metrics.impulsesRequested++
        }
        seq = next
    }

    LaunchedEffect(runId, autoEnabled) {
        if (!autoEnabled) return@LaunchedEffect
        while (true) {
            delay(280L)
            fireImpulse()
        }
    }

    val tileColors = remember {
        listOf(
            Color(0xFFF59E0B),
            Color(0xFF06B6D4),
            Color(0xFF10B981),
            Color(0xFFEC4899),
        )
    }
    val tileColor = tileColors[seq % tileColors.size]

    Column(
        modifier = Modifier
            .fillMaxSize()
            .background(Color(0xFF0A0E14))
            .padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(16.dp),
    ) {
        BasicText(
            text = "ISOLATED 1-FRAME IMPULSE (IDLE BETWEEN EVENTS)",
            style = TextStyle(
                color = Color(0xFF94A3B8),
                fontSize = 12.sp,
                fontWeight = FontWeight.Bold,
                fontFamily = FontFamily.Monospace,
            ),
        )

        Box(
            modifier = Modifier
                .fillMaxWidth()
                .height(180.dp)
                .background(tileColor, RoundedCornerShape(14.dp))
                .drawWithContent {
                    drawContent()
                    if (seq > 0 && seq > lastRecordedDrawSeq[0]) {
                        lastRecordedDrawSeq[0] = seq
                        val now = CACurrentMediaTime()
                        val reqAt = requestedAtHolder[0]
                        val drawMs = (now - reqAt) * 1000.0
                        metrics.lastImpulseDrawMs = drawMs
                        if (now >= metrics.measureStartSec && reqAt >= metrics.measureStartSec) {
                            metrics.impulsesDrawn++
                            metrics.lastDrawnImpulseSeq = seq
                            metrics.impulseLatencies.record(drawMs)
                        }
                        onImpulseDrawn()
                    }
                },
            contentAlignment = Alignment.Center,
        ) {
            Column(horizontalAlignment = Alignment.CenterHorizontally) {
                BasicText(
                    text = "SEQ ${seq.toString().padStart(4, '0')}",
                    style = TextStyle(
                        color = Color.Black,
                        fontSize = 44.sp,
                        fontWeight = FontWeight.ExtraBold,
                        fontFamily = FontFamily.Monospace,
                    ),
                )
                BasicText(
                    text = "last=${formatFixed(metrics.lastImpulseDrawMs, 1)}ms missed=${metrics.impulsesMissed}",
                    style = TextStyle(
                        color = Color(0xFF111827),
                        fontSize = 13.sp,
                        fontWeight = FontWeight.Bold,
                        fontFamily = FontFamily.Monospace,
                    ),
                )
            }
        }

        // 12-slot discrete step indicator (1 slot per isolated impulse)
        Row(
            modifier = Modifier.fillMaxWidth().height(28.dp),
            horizontalArrangement = Arrangement.spacedBy(5.dp),
        ) {
            val activeSlot = seq % 12
            for (slot in 0 until 12) {
                Box(
                    modifier = Modifier
                        .weight(1f)
                        .fillMaxHeight()
                        .background(
                            if (slot == activeSlot) Color.White else Color(0xFF1E293B),
                            RoundedCornerShape(4.dp),
                        ),
                )
            }
        }

        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.spacedBy(10.dp),
        ) {
            Box(
                modifier = Modifier
                    .weight(1f)
                    .height(48.dp)
                    .background(Color(0xFF2563EB), RoundedCornerShape(8.dp))
                    .clickable { fireImpulse() },
                contentAlignment = Alignment.Center,
            ) {
                BasicText(
                    text = "+1 MANUAL IMPULSE",
                    style = TextStyle(
                        color = Color.White,
                        fontSize = 14.sp,
                        fontWeight = FontWeight.Bold,
                        fontFamily = FontFamily.Monospace,
                    ),
                )
            }
            Box(
                modifier = Modifier
                    .height(48.dp)
                    .background(
                        if (autoEnabled) Color(0xFF059669) else Color(0xFF334155),
                        RoundedCornerShape(8.dp),
                    )
                    .clickable { autoEnabled = !autoEnabled }
                    .padding(horizontal = 16.dp),
                contentAlignment = Alignment.Center,
            ) {
                BasicText(
                    text = if (autoEnabled) "AUTO: ON" else "AUTO: OFF",
                    style = TextStyle(
                        color = Color.White,
                        fontSize = 13.sp,
                        fontWeight = FontWeight.Bold,
                        fontFamily = FontFamily.Monospace,
                    ),
                )
            }
        }

        BasicText(
            text = "No background animation runs here. Any stuck sequence number or skipped step indicates a dropped single-frame presentation.",
            style = TextStyle(
                color = Color(0xFF64748B),
                fontSize = 12.sp,
            ),
        )
    }
}

private class InteropSyncProbeView : UIView(frame = CGRectZero.readValue()) {
    private val hairline = UIView(frame = CGRectZero.readValue())
    private val label = UILabel(frame = CGRectZero.readValue())
    var lastFrameIndex: Long = -1L
        private set

    init {
        backgroundColor = UIColor.colorWithRed(0.86, 0.15, 0.47, 1.0)
        layer.borderWidth = 2.0
        layer.borderColor = UIColor.colorWithRed(1.0, 0.92, 0.23, 1.0).CGColor

        hairline.backgroundColor = UIColor.whiteColor
        addSubview(hairline)

        label.textColor = UIColor.whiteColor
        label.font = UIFont.monospacedSystemFontOfSize(13.0, 0.7)
        label.textAlignment = NSTextAlignmentCenter
        label.text = "U#0"
        addSubview(label)
    }

    override fun layoutSubviews() {
        super.layoutSubviews()
        bounds.useContents {
            val w = size.width
            val h = size.height
            hairline.setFrame(CGRectMake(w / 2.0 - 1.0, 0.0, 2.0, h))
            label.setFrame(CGRectMake(0.0, 0.0, w, h))
        }
    }

    fun updateSync(frameIndex: Long) {
        lastFrameIndex = frameIndex
        label.text = "U#$frameIndex"
    }
}

@Composable
fun ContinuousInteropScenario(
    metrics: ScenarioMetrics,
    runId: Int,
) {
    var frameCounter by remember(runId) { mutableLongStateOf(0L) }
    var elapsedSec by remember(runId) { mutableDoubleStateOf(0.0) }

    LaunchedEffect(runId) {
        var startNanos = 0L
        while (true) {
            withFrameNanos { frameNanos ->
                if (startNanos == 0L) startNanos = frameNanos
                elapsedSec = (frameNanos - startNanos) / 1_000_000_000.0
                frameCounter++
                metrics.onComposeFrame()
            }
        }
    }

    // Periodically sample layer invariants during active interop
    LaunchedEffect(runId) {
        while (true) {
            delay(150L)
            if (CACurrentMediaTime() >= metrics.measureStartSec) {
                val snap = inspectMetalLayer()
                metrics.interopSamples++
                if (snap.presentsWithTransaction == true) metrics.interopPwtTrueSamples++
                if (!snap.opaque) metrics.interopOpaqueFalseSamples++
            }
        }
    }

    val fraction = (0.5 + 0.5 * sin(elapsedSec * 2.6)).toFloat()

    Column(
        modifier = Modifier
            .fillMaxSize()
            .preferredFrameRate(FrameRateCategory.High)
            .background(Color(0xFF0A0E14))
            .padding(12.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        BasicText(
            text = "CONTINUOUS UIKitView SYNC — WHITE HAIRLINE MUST STAY UNBROKEN",
            style = TextStyle(
                color = Color(0xFFFDE047),
                fontSize = 11.sp,
                fontWeight = FontWeight.Bold,
                fontFamily = FontFamily.Monospace,
            ),
        )

        BoxWithConstraints(
            modifier = Modifier
                .fillMaxWidth()
                .weight(1f)
                .background(Color(0xFF111827), RoundedCornerShape(10.dp))
                .padding(vertical = 12.dp),
        ) {
            val density = LocalDensity.current
            val boxWidthDp = 116.dp
            val boxWidthPx = with(density) { boxWidthDp.toPx() }
            val totalWidthPx = with(density) { maxWidth.toPx() }
            val travelPx = (totalWidthPx - boxWidthPx).coerceAtLeast(0f)
            val leftPx = (fraction * travelPx).roundToInt()
            val centerX = leftPx + boxWidthPx / 2f

            Column(modifier = Modifier.fillMaxSize()) {
                // Top Compose alignment band
                Box(modifier = Modifier.fillMaxWidth().weight(1f)) {
                    Canvas(modifier = Modifier.fillMaxSize()) {
                        drawRect(
                            color = Color(0xFF0284C7),
                            topLeft = Offset(leftPx.toFloat(), 8f),
                            size = Size(boxWidthPx, size.height - 8f),
                        )
                        drawLine(
                            color = Color.White,
                            start = Offset(centerX, 0f),
                            end = Offset(centerX, size.height),
                            strokeWidth = with(density) { 2.dp.toPx() },
                        )
                    }
                    Box(
                        modifier = Modifier
                            .offset { IntOffset(leftPx, 0) }
                            .width(boxWidthDp)
                            .fillMaxHeight(),
                        contentAlignment = Alignment.Center,
                    ) {
                        BasicText(
                            text = "C#$frameCounter",
                            style = TextStyle(
                                color = Color.White,
                                fontSize = 13.sp,
                                fontWeight = FontWeight.Bold,
                                fontFamily = FontFamily.Monospace,
                            ),
                        )
                    }
                }

                // Middle UIKitView coupled to exact same Compose layout offset + frame number
                Box(
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(92.dp)
                        .border(1.dp, Color(0xFF334155)),
                ) {
                    UIKitView(
                        factory = { InteropSyncProbeView() },
                        modifier = Modifier
                            .offset { IntOffset(leftPx, 0) }
                            .width(boxWidthDp)
                            .fillMaxHeight(),
                        update = { view ->
                            view.updateSync(frameCounter)
                            if (CACurrentMediaTime() >= metrics.measureStartSec) {
                                metrics.uikitUpdates++
                                if (view.lastFrameIndex == frameCounter) {
                                    metrics.interopSyncMatchCount++
                                } else {
                                    metrics.interopSyncMismatchCount++
                                }
                            }
                        },
                    )
                }

                // Bottom Compose alignment band
                Canvas(modifier = Modifier.fillMaxWidth().weight(1f)) {
                    drawRect(
                        color = Color(0xFF059669),
                        topLeft = Offset(leftPx.toFloat(), 0f),
                        size = Size(boxWidthPx, size.height - 8f),
                    )
                    drawLine(
                        color = Color.White,
                        start = Offset(centerX, 0f),
                        end = Offset(centerX, size.height),
                        strokeWidth = with(density) { 2.dp.toPx() },
                    )
                }
            }
        }
    }
}

private class ToggleProbeUIView : UIView(frame = CGRectZero.readValue()) {
    private val label = UILabel(frame = CGRectZero.readValue())

    init {
        backgroundColor = UIColor.colorWithRed(0.92, 0.35, 0.05, 1.0)
        layer.cornerRadius = 8.0
        label.textColor = UIColor.whiteColor
        label.font = UIFont.monospacedSystemFontOfSize(14.0, 0.7)
        label.textAlignment = NSTextAlignmentCenter
        label.text = "UIKitView MOUNTED (Synced)"
        addSubview(label)
    }

    override fun layoutSubviews() {
        super.layoutSubviews()
        label.setFrame(bounds)
    }
}

@Composable
fun DynamicInteropToggleScenario(
    metrics: ScenarioMetrics,
    runId: Int,
) {
    var frameCounter by remember(runId) { mutableLongStateOf(0L) }
    var elapsedSec by remember(runId) { mutableDoubleStateOf(0.0) }
    var showUIKit by remember(runId) { mutableStateOf(false) }
    var autoToggle by remember(runId) { mutableStateOf(true) }
    var transitionLog by remember(runId) { mutableStateOf(listOf<String>()) }

    LaunchedEffect(runId) {
        var startNanos = 0L
        while (true) {
            withFrameNanos { frameNanos ->
                if (startNanos == 0L) startNanos = frameNanos
                elapsedSec = (frameNanos - startNanos) / 1_000_000_000.0
                frameCounter++
                metrics.onComposeFrame()
            }
        }
    }

    LaunchedEffect(runId, autoToggle) {
        if (!autoToggle) return@LaunchedEffect
        while (true) {
            delay(750L)
            showUIKit = !showUIKit
        }
    }

    // Verify layer properties after each mount/unmount settles across a couple frames
    LaunchedEffect(runId, showUIKit) {
        delay(180L)
        val snap = inspectMetalLayer()
        val now = CACurrentMediaTime()
        val tag = if (showUIKit) "MOUNT" else "UNMOUNT"
        val entry = "$tag pwt=${snap.compactPwt()} opq=${snap.opaque}"
        transitionLog = (transitionLog + entry).takeLast(6)
        if (now >= metrics.measureStartSec) {
            if (showUIKit) {
                metrics.toggleMountChecks++
                if (snap.presentsWithTransaction == true) metrics.toggleMountPwtTrue++
                if (!snap.opaque) metrics.toggleMountOpaqueFalse++
            } else {
                metrics.toggleUnmountChecks++
                if (snap.presentsWithTransaction == false) metrics.toggleUnmountPwtFalse++
                if (snap.opaque) metrics.toggleUnmountOpaqueTrue++
            }
            BenchLogger.log(
                "TOGGLE",
                "state=$tag mode=${snap.modeEnv} layer=${snap.layerClass} " +
                    "pwt=${snap.compactPwt()} opaque=${snap.opaque} fbOnly=${snap.compactFbOnly()}",
            )
        }
    }

    val phase = ((elapsedSec * 1.1) % 2.0).let { if (it <= 1.0) it else 2.0 - it }.toFloat()

    Column(
        modifier = Modifier
            .fillMaxSize()
            .preferredFrameRate(FrameRateCategory.High)
            .background(Color(0xFF0A0E14))
            .padding(12.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        // Continuous Compose sweep so any flicker/stall during mount/unmount is visible
        Canvas(
            modifier = Modifier
                .fillMaxWidth()
                .height(64.dp)
                .background(Color(0xFF111827), RoundedCornerShape(8.dp)),
        ) {
            val barW = 24f
            val x = phase * (size.width - barW)
            drawRect(Color(0xFF22D3EE), topLeft = Offset(x, 6f), size = Size(barW, size.height - 12f))
        }

        // Dynamic mount/unmount slot
        Box(
            modifier = Modifier
                .fillMaxWidth()
                .height(100.dp)
                .background(Color(0xFF111827), RoundedCornerShape(8.dp))
                .border(
                    width = 2.dp,
                    color = if (showUIKit) Color(0xFFF97316) else Color(0xFF10B981),
                    shape = RoundedCornerShape(8.dp),
                )
                .padding(8.dp),
            contentAlignment = Alignment.Center,
        ) {
            if (showUIKit) {
                UIKitView(
                    factory = { ToggleProbeUIView() },
                    modifier = Modifier.fillMaxSize(),
                )
            } else {
                BasicText(
                    text = "PURE COMPOSE (NO UIKitView) — ASYNC DIRECT PATH",
                    style = TextStyle(
                        color = Color(0xFF34D399),
                        fontSize = 13.sp,
                        fontWeight = FontWeight.Bold,
                        fontFamily = FontFamily.Monospace,
                    ),
                )
            }
        }

        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            Box(
                modifier = Modifier
                    .weight(1f)
                    .height(42.dp)
                    .background(Color(0xFF2563EB), RoundedCornerShape(8.dp))
                    .clickable { showUIKit = !showUIKit },
                contentAlignment = Alignment.Center,
            ) {
                BasicText(
                    text = if (showUIKit) "UNMOUNT UIKitView" else "MOUNT UIKitView",
                    style = TextStyle(
                        color = Color.White,
                        fontSize = 13.sp,
                        fontWeight = FontWeight.Bold,
                        fontFamily = FontFamily.Monospace,
                    ),
                )
            }
            Box(
                modifier = Modifier
                    .height(42.dp)
                    .background(
                        if (autoToggle) Color(0xFF059669) else Color(0xFF334155),
                        RoundedCornerShape(8.dp),
                    )
                    .clickable { autoToggle = !autoToggle }
                    .padding(horizontal = 14.dp),
                contentAlignment = Alignment.Center,
            ) {
                BasicText(
                    text = if (autoToggle) "AUTO: ON" else "AUTO: OFF",
                    style = TextStyle(
                        color = Color.White,
                        fontSize = 12.sp,
                        fontWeight = FontWeight.Bold,
                        fontFamily = FontFamily.Monospace,
                    ),
                )
            }
        }

        Column(
            modifier = Modifier
                .fillMaxWidth()
                .weight(1f)
                .background(Color(0xFF0F172A), RoundedCornerShape(8.dp))
                .padding(10.dp),
            verticalArrangement = Arrangement.spacedBy(4.dp),
        ) {
            BasicText(
                text = "TRANSITION HISTORY (F#$frameCounter):",
                style = TextStyle(
                    color = Color(0xFF94A3B8),
                    fontSize = 11.sp,
                    fontWeight = FontWeight.Bold,
                    fontFamily = FontFamily.Monospace,
                ),
            )
            transitionLog.forEach { line ->
                val ok = (line.startsWith("MOUNT") && line.contains("pwt=true") && line.contains("opq=false")) ||
                    (line.startsWith("UNMOUNT") && line.contains("pwt=false") && line.contains("opq=true")) ||
                    line.contains("pwt=n/a")
                BasicText(
                    text = line,
                    style = TextStyle(
                        color = if (ok) Color(0xFF4ADE80) else Color(0xFFF87171),
                        fontSize = 12.sp,
                        fontFamily = FontFamily.Monospace,
                    ),
                )
            }
        }
    }
}

@Composable
fun TouchLatencyProbeScenario(
    metrics: ScenarioMetrics,
    runId: Int,
    autoSweepFallback: Boolean,
) {
    var pointerX by remember(runId) { mutableFloatStateOf(-1f) }
    var pointerY by remember(runId) { mutableFloatStateOf(-1f) }
    var prevPointerX by remember(runId) { mutableFloatStateOf(-1f) }
    var prevPointerY by remember(runId) { mutableFloatStateOf(-1f) }
    var pointerSeq by remember(runId) { mutableLongStateOf(0L) }
    var syntheticMode by remember(runId) { mutableStateOf(autoSweepFallback) }
    var frameCounter by remember(runId) { mutableLongStateOf(0L) }

    val lastTouchTimeSec = remember(runId) { DoubleArray(1) }
    val lastConsumedSeq = remember(runId) { LongArray(1) }
    var canvasWidthPx by remember(runId) { mutableFloatStateOf(0f) }
    var canvasHeightPx by remember(runId) { mutableFloatStateOf(0f) }

    LaunchedEffect(runId, syntheticMode) {
        if (!syntheticMode) return@LaunchedEffect
        var startNanos = 0L
        while (true) {
            withFrameNanos { frameNanos ->
                if (startNanos == 0L) startNanos = frameNanos
                val t = (frameNanos - startNanos) / 1_000_000_000.0
                if (canvasWidthPx > 0f && canvasHeightPx > 0f) {
                    prevPointerX = pointerX
                    prevPointerY = pointerY
                    pointerX = (0.5 + 0.4 * sin(t * 2.2 * PI / 1.5)).toFloat() * canvasWidthPx
                    pointerY = (0.5 + 0.35 * sin(t * 1.7)).toFloat() * canvasHeightPx
                    lastTouchTimeSec[0] = CACurrentMediaTime()
                    pointerSeq++
                }
                frameCounter++
                metrics.onComposeFrame()
            }
        }
    }

    Column(
        modifier = Modifier
            .fillMaxSize()
            .preferredFrameRate(FrameRateCategory.High)
            .background(Color(0xFF05070B)),
    ) {
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .background(Color(0xFF0F172A))
                .padding(horizontal = 12.dp, vertical = 6.dp),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            BasicText(
                text = "DRAG FINGER | #${pointerSeq} dT=${formatFixed(metrics.lastTouchDeltaMs, 2)}ms n=${metrics.touchMovesRecorded}",
                style = TextStyle(
                    color = Color(0xFF38BDF8),
                    fontSize = 12.sp,
                    fontWeight = FontWeight.Bold,
                    fontFamily = FontFamily.Monospace,
                ),
            )
            Box(
                modifier = Modifier
                    .background(
                        if (syntheticMode) Color(0xFF059669) else Color(0xFF334155),
                        RoundedCornerShape(4.dp),
                    )
                    .clickable { syntheticMode = !syntheticMode }
                    .padding(horizontal = 8.dp, vertical = 4.dp),
            ) {
                BasicText(
                    text = if (syntheticMode) "SIM: ON" else "SIM: OFF",
                    style = TextStyle(
                        color = Color.White,
                        fontSize = 11.sp,
                        fontWeight = FontWeight.Bold,
                        fontFamily = FontFamily.Monospace,
                    ),
                )
            }
        }

        Box(
            modifier = Modifier
                .fillMaxSize()
                .pointerInput(runId) {
                    awaitPointerEventScope {
                        while (true) {
                            val event = awaitPointerEvent(PointerEventPass.Initial)
                            val change = event.changes.firstOrNull() ?: continue
                            if (change.pressed) {
                                if (syntheticMode) syntheticMode = false
                                prevPointerX = pointerX
                                prevPointerY = pointerY
                                pointerX = change.position.x
                                pointerY = change.position.y
                                lastTouchTimeSec[0] = CACurrentMediaTime()
                                pointerSeq++
                                frameCounter++
                                metrics.onComposeFrame()
                                change.consume()
                            }
                        }
                    }
                }
                .drawWithContent {
                    canvasWidthPx = size.width
                    canvasHeightPx = size.height
                    drawContent()
                    val seqNow = pointerSeq
                    if (seqNow > 0L && seqNow > lastConsumedSeq[0]) {
                        lastConsumedSeq[0] = seqNow
                        val now = CACurrentMediaTime()
                        val deltaMs = (now - lastTouchTimeSec[0]) * 1000.0
                        metrics.lastTouchDeltaMs = deltaMs
                        if (now >= metrics.measureStartSec && deltaMs in 0.0..500.0) {
                            metrics.touchMovesRecorded++
                            metrics.touchToDrawLatencies.record(deltaMs)
                        }
                    }
                },
        ) {
            Canvas(modifier = Modifier.fillMaxSize()) {
                val step = 40.dp.toPx()
                var gx = step
                while (gx < size.width) {
                    drawLine(Color(0xFF162032), Offset(gx, 0f), Offset(gx, size.height), strokeWidth = 1f)
                    gx += step
                }
                var gy = step
                while (gy < size.height) {
                    drawLine(Color(0xFF162032), Offset(0f, gy), Offset(size.width, gy), strokeWidth = 1f)
                    gy += step
                }

                val cx = if (pointerX >= 0f) pointerX else size.width / 2f
                val cy = if (pointerY >= 0f) pointerY else size.height / 2f

                // Previous-frame ghost bar for visual spacing / velocity reference
                if (prevPointerY >= 0f && abs(prevPointerY - cy) > 0.5f) {
                    drawRect(
                        color = Color(0x44FF3B30),
                        topLeft = Offset(0f, prevPointerY - 12f),
                        size = Size(size.width, 24f),
                    )
                }

                // High-contrast touch-follow horizontal bar + crosshair directly under finger
                drawRect(
                    color = Color(0xFF00F0FF),
                    topLeft = Offset(0f, cy - 14f),
                    size = Size(size.width, 28f),
                )
                drawLine(Color.White, Offset(0f, cy), Offset(size.width, cy), strokeWidth = 2f)
                drawLine(Color.White, Offset(cx, 0f), Offset(cx, size.height), strokeWidth = 2f)
                drawCircle(Color(0xFFFACC15), radius = 16f, center = Offset(cx, cy))
            }
        }
    }
}
