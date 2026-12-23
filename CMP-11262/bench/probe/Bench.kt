@file:OptIn(kotlinx.cinterop.ExperimentalForeignApi::class)

package probe

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicText
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.delay
import platform.posix.exit

private enum class RunPhase(val label: String) {
    WARMUP("WARMUP"),
    MEASURING("BENCH"),
    IDLE("LIVE"),
}

@Composable
fun Bench() {
    val config = remember { BenchRuntime.config }
    var activeScenario by remember { mutableStateOf(config.initialScenario) }
    var suiteRunning by remember { mutableStateOf(config.runFullSuite) }
    var runId by remember { mutableIntStateOf(1) }
    var phase by remember { mutableStateOf(RunPhase.WARMUP) }
    var minimalHud by remember { mutableStateOf(false) }

    val displayLink = remember { DisplayLinkTelemetry() }
    val metrics = remember { ScenarioMetrics() }

    var hudLayer by remember { mutableStateOf(LayerSnapshot.unknown(config.modeEnv)) }
    var hudStats by remember { mutableStateOf(IntervalSummary.Empty) }
    var lastSummaryLine by remember { mutableStateOf("") }

    DisposableEffect(Unit) {
        val initialLayer = inspectMetalLayer()
        hudLayer = initialLayer
        displayLink.start(initialLayer.maxFps)
        BenchLogger.log(
            "START",
            "mode=${config.modeEnv} scenario=${if (config.runFullSuite) "suite" else config.initialScenario.id} " +
                "warmup_ms=${config.warmupMs} duration_ms=${config.durationMs} maxFps=${initialLayer.maxFps}",
        )
        onDispose {
            displayLink.stop()
        }
    }

    // Periodic HUD refresh (disabled during Single-Frame Impulse so Compose stays genuinely idle)
    LaunchedEffect(activeScenario, runId) {
        if (activeScenario == BenchScenario.SINGLE_FRAME_IMPULSE) return@LaunchedEffect
        while (true) {
            delay(250L)
            hudLayer = inspectMetalLayer()
            hudStats = displayLink.summarize()
        }
    }

    // Timed warmup + measurement orchestrator (runs automatically in suite mode or timed single-scenario mode)
    LaunchedEffect(activeScenario, runId, suiteRunning) {
        val initialLayer = inspectMetalLayer()
        hudLayer = initialLayer
        metrics.reset(config.warmupMs)
        displayLink.resetWindow(config.warmupMs, initialLayer.maxFps)
        phase = RunPhase.WARMUP

        delay(config.warmupMs)
        phase = RunPhase.MEASURING

        val shouldEmitTimedSummary = suiteRunning || config.autoMeasureSingle
        if (shouldEmitTimedSummary) {
            delay(config.durationMs)
            displayLink.stopCollecting()
            val layer = inspectMetalLayer()
            val dl = displayLink.summarize()
            hudLayer = layer
            hudStats = dl
            phase = RunPhase.IDLE

            val extra = metrics.formatExtraSummary(activeScenario, layer)
            val summary = "scenario=${activeScenario.id} mode=${layer.modeEnv} " +
                "layer=${layer.layerClass} view=${layer.viewClass} " +
                "pwt=${layer.compactPwt()} opaque=${layer.opaque} viewOpaque=${layer.viewOpaque} " +
                "fbOnly=${layer.compactFbOnly()} maxDrawables=${layer.compactMaxDrawables()} " +
                "timeout=${layer.compactTimeout()} drawable=${layer.drawableWidth}x${layer.drawableHeight}@${formatFixed(layer.contentsScale, 1)} " +
                "maxFps=${layer.maxFps} " +
                "dl_samples=${dl.samples} dl_fps=${formatFixed(dl.fps, 1)} " +
                "dl_avg_ms=${formatFixed(dl.avgMs)} dl_p50_ms=${formatFixed(dl.p50Ms)} " +
                "dl_p95_ms=${formatFixed(dl.p95Ms)} dl_p99_ms=${formatFixed(dl.p99Ms)} " +
                "dl_max_ms=${formatFixed(dl.maxMs)} dl_dropped=${dl.droppedFrames} dl_hitches=${dl.hitchCount} " +
                extra
            lastSummaryLine = summary
            BenchLogger.log("SUMMARY", summary)

            if (suiteRunning) {
                val all = BenchScenario.defaultSuiteEntries
                val nextIndex = all.indexOf(activeScenario) + 1
                if (nextIndex < all.size) {
                    activeScenario = all[nextIndex]
                    runId++
                } else {
                    BenchLogger.log("SUITE_DONE", "mode=${layer.modeEnv} scenarios=${all.size}")
                    if (config.autoExit) {
                        delay(150L)
                        exit(0)
                    }
                    suiteRunning = false
                }
            } else if (config.autoExit && activeScenario != BenchScenario.VRAM_LIFECYCLE) {
                delay(200L)
                exit(0)
            }
        }
    }

    Column(
        modifier = Modifier
            .fillMaxSize()
            .background(Color(0xFF0A0E14))
            .statusBarsPadding(),
    ) {
        if (minimalHud) {
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .background(Color(0xCC0F172A))
                    .padding(horizontal = 10.dp, vertical = 4.dp),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically,
            ) {
                BasicText(
                    text = "${hudLayer.modeEnv} | ${hudLayer.layerClass} | pwt=${hudLayer.compactPwt()} opq=${hudLayer.opaque} | ${formatFixed(hudStats.fps, 1)}fps",
                    style = TextStyle(
                        color = Color(0xFFE2E8F0),
                        fontSize = 11.sp,
                        fontFamily = FontFamily.Monospace,
                    ),
                )
                HudChip("HUD", Color(0xFF334155)) { minimalHud = false }
            }
        } else {
            HudPanel(
                layer = hudLayer,
                stats = hudStats,
                activeScenario = activeScenario,
                phase = phase,
                suiteRunning = suiteRunning,
                onSelectScenario = { target ->
                    suiteRunning = false
                    activeScenario = target
                    runId++
                },
                onRunSuite = {
                    suiteRunning = true
                    activeScenario = BenchScenario.PURE_COMPOSE
                    runId++
                },
                onReset = {
                    runId++
                },
                onMinimize = {
                    minimalHud = true
                },
            )
        }

        Box(modifier = Modifier.fillMaxWidth().weight(1f)) {
            when (activeScenario) {
                BenchScenario.PURE_COMPOSE -> PureComposeScenario(metrics = metrics, runId = runId)
                BenchScenario.SINGLE_FRAME_IMPULSE -> SingleFrameImpulseScenario(
                    metrics = metrics,
                    runId = runId,
                    onImpulseDrawn = {
                        // Refresh layer snapshot on impulse without starting a periodic timer
                        hudLayer = inspectMetalLayer()
                    },
                )
                BenchScenario.CONTINUOUS_INTEROP -> ContinuousInteropScenario(metrics = metrics, runId = runId)
                BenchScenario.DYNAMIC_INTEROP_TOGGLE -> DynamicInteropToggleScenario(metrics = metrics, runId = runId)
                BenchScenario.TOUCH_LATENCY -> TouchLatencyProbeScenario(
                    metrics = metrics,
                    runId = runId,
                    autoSweepFallback = suiteRunning || config.autoMeasureSingle,
                )
                BenchScenario.HEAVY_GPU -> HeavyGpuStressScenario(
                    metrics = metrics,
                    runId = runId,
                    initialLayers = config.heavyLayers,
                    initialToggleInterop = config.heavyToggleInterop,
                )
                BenchScenario.VRAM_LIFECYCLE -> VramLifecycleScenario(
                    runId = runId,
                    autoRun = config.autoMeasureSingle,
                    autoExit = config.autoExit,
                )
                BenchScenario.REAL_UI -> RealUiPlaygroundScenario(runId = runId)
            }
        }
    }
}

@Composable
private fun HudPanel(
    layer: LayerSnapshot,
    stats: IntervalSummary,
    activeScenario: BenchScenario,
    phase: RunPhase,
    suiteRunning: Boolean,
    onSelectScenario: (BenchScenario) -> Unit,
    onRunSuite: () -> Unit,
    onReset: () -> Unit,
    onMinimize: () -> Unit,
) {
    val pathBadgeText: String
    val pathBadgeColor: Color
    when {
        layer.layerClass == "CMPMetalLayer" -> {
            pathBadgeText = "IOSURFACE"
            pathBadgeColor = Color(0xFF7C3AED)
        }
        layer.directScanoutEligible -> {
            pathBadgeText = "ASYNC-OPQ"
            pathBadgeColor = Color(0xFF059669)
        }
        layer.presentsWithTransaction == true -> {
            pathBadgeText = "SYNCED"
            pathBadgeColor = Color(0xFFD97706)
        }
        else -> {
            pathBadgeText = "ASYNC-TRANS"
            pathBadgeColor = Color(0xFFDC2626)
        }
    }

    Column(
        modifier = Modifier
            .fillMaxWidth()
            .background(Color(0xFF111827))
            .padding(horizontal = 10.dp, vertical = 6.dp),
        verticalArrangement = Arrangement.spacedBy(4.dp),
    ) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            BasicText(
                text = "MODE:${layer.modeEnv} | ${layer.layerClass} | ${layer.maxFps}Hz | ${phase.label}",
                style = TextStyle(
                    color = Color.White,
                    fontSize = 11.sp,
                    fontWeight = FontWeight.Bold,
                    fontFamily = FontFamily.Monospace,
                ),
            )
            Box(
                modifier = Modifier
                    .background(pathBadgeColor, RoundedCornerShape(4.dp))
                    .padding(horizontal = 6.dp, vertical = 2.dp),
            ) {
                BasicText(
                    text = pathBadgeText,
                    style = TextStyle(
                        color = Color.White,
                        fontSize = 10.sp,
                        fontWeight = FontWeight.ExtraBold,
                        fontFamily = FontFamily.Monospace,
                    ),
                )
            }
        }

        BasicText(
            text = "pwt=${layer.compactPwt()} opq=${layer.opaque} fbOnly=${layer.compactFbOnly()} " +
                "maxDraw=${layer.compactMaxDrawables()} ${layer.drawableWidth}x${layer.drawableHeight}",
            style = TextStyle(
                color = Color(0xFF93C5FD),
                fontSize = 10.sp,
                fontFamily = FontFamily.Monospace,
            ),
        )

        BasicText(
            text = "DL ${formatFixed(stats.fps, 1)}fps avg=${formatFixed(stats.avgMs, 1)} " +
                "p50=${formatFixed(stats.p50Ms, 1)} p95=${formatFixed(stats.p95Ms, 1)} " +
                "p99=${formatFixed(stats.p99Ms, 1)} max=${formatFixed(stats.maxMs, 1)} drop=${stats.droppedFrames}",
            style = TextStyle(
                color = Color(0xFF86EFAC),
                fontSize = 10.sp,
                fontFamily = FontFamily.Monospace,
            ),
        )

        // Scenario selector tabs (row 1: core 5 suite scenarios, row 2: stress/VRAM/real UI)
        val primaryTabs = BenchScenario.defaultSuiteEntries
        val extraTabs = BenchScenario.entries.filterNot { it.inDefaultSuite }
        listOf(primaryTabs, extraTabs).forEach { rowEntries ->
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.spacedBy(4.dp),
            ) {
                rowEntries.forEach { scenario ->
                    val selected = scenario == activeScenario
                    Box(
                        modifier = Modifier
                            .weight(1f)
                            .background(
                                if (selected) Color(0xFF2563EB) else Color(0xFF1F2937),
                                RoundedCornerShape(4.dp),
                            )
                            .clickable { onSelectScenario(scenario) }
                            .padding(vertical = 5.dp),
                        contentAlignment = Alignment.Center,
                    ) {
                        BasicText(
                            text = scenario.label,
                            style = TextStyle(
                                color = if (selected) Color.White else Color(0xFF9CA3AF),
                                fontSize = 10.sp,
                                fontWeight = if (selected) FontWeight.Bold else FontWeight.Normal,
                                fontFamily = FontFamily.Monospace,
                            ),
                        )
                    }
                }
            }
        }

        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.spacedBy(6.dp),
        ) {
            HudChip(
                text = if (suiteRunning) "Suite..." else "Run Suite",
                bg = if (suiteRunning) Color(0xFF059669) else Color(0xFF1D4ED8),
                onClick = onRunSuite,
            )
            HudChip("Reset", Color(0xFF334155), onReset)
            Spacer(modifier = Modifier.weight(1f))
            HudChip("Min HUD", Color(0xFF334155), onMinimize)
        }
    }
}

@Composable
private fun HudChip(
    text: String,
    bg: Color,
    onClick: () -> Unit,
) {
    Box(
        modifier = Modifier
            .background(bg, RoundedCornerShape(4.dp))
            .clickable(onClick = onClick)
            .padding(horizontal = 8.dp, vertical = 4.dp),
    ) {
        BasicText(
            text = text,
            style = TextStyle(
                color = Color.White,
                fontSize = 10.sp,
                fontWeight = FontWeight.Bold,
                fontFamily = FontFamily.Monospace,
            ),
        )
    }
}
