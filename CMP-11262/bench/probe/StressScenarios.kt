@file:OptIn(kotlinx.cinterop.ExperimentalForeignApi::class, kotlinx.cinterop.BetaInteropApi::class)

package probe

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicText
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableDoubleStateOf
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.runtime.withFrameNanos
import androidx.compose.ui.Alignment
import androidx.compose.ui.FrameRateCategory
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.blur
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.BlendMode
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.preferredFrameRate
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.UIKitView
import androidx.compose.ui.window.ComposeUIViewController
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.Popup
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.sin
import kotlinx.cinterop.autoreleasepool
import kotlinx.cinterop.readValue
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import platform.CoreGraphics.CGRectZero
import platform.Foundation.NSNotificationCenter
import platform.QuartzCore.CATransaction
import platform.UIKit.NSTextAlignmentCenter
import platform.UIKit.UIActivityViewController
import platform.UIKit.UIApplication
import platform.UIKit.UIApplicationDidReceiveMemoryWarningNotification
import platform.UIKit.UIColor
import platform.UIKit.UIFont
import platform.UIKit.UILabel
import platform.UIKit.UIModalPresentationFullScreen
import platform.UIKit.UINavigationController
import platform.UIKit.UIViewController
import platform.posix.exit

/**
 * Heavy GPU stress scenario (>8.33 ms per frame on A15 Bionic when layers >= 20):
 * stacks large overlapping Modifier.blur(24.dp) render passes, radial gradients, and
 * BlendMode.Difference/Overlay dst-read draws (exercising framebufferOnly=false) with an
 * optional periodic UIKitView mount/unmount toggle.
 */
@Composable
fun HeavyGpuStressScenario(
    metrics: ScenarioMetrics,
    runId: Int,
    initialLayers: Int,
    initialToggleInterop: Boolean,
) {
    var blurLayerCount by remember(runId) { mutableIntStateOf(initialLayers) }
    var toggleInterop by remember(runId) { mutableStateOf(initialToggleInterop) }
    var mountInterop by remember(runId) { mutableStateOf(false) }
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

    LaunchedEffect(runId, toggleInterop) {
        if (!toggleInterop) {
            mountInterop = false
            return@LaunchedEffect
        }
        while (true) {
            delay(900L)
            mountInterop = !mountInterop
        }
    }

    Column(
        modifier = Modifier
            .fillMaxSize()
            .preferredFrameRate(FrameRateCategory.High)
            .padding(8.dp),
        verticalArrangement = Arrangement.spacedBy(6.dp),
    ) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.spacedBy(6.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            listOf(8, 16, 24, 36).forEach { count ->
                val selected = blurLayerCount == count
                Box(
                    modifier = Modifier
                        .background(
                            if (selected) Color(0xFF2563EB) else Color(0xFF1F2937),
                            RoundedCornerShape(4.dp),
                        )
                        .clickable { blurLayerCount = count }
                        .padding(horizontal = 8.dp, vertical = 4.dp),
                ) {
                    BasicText(
                        text = "${count}xBlur",
                        style = TextStyle(
                            color = Color.White,
                            fontSize = 10.sp,
                            fontWeight = FontWeight.Bold,
                            fontFamily = FontFamily.Monospace,
                        ),
                    )
                }
            }
            Spacer(modifier = Modifier.weight(1f))
            Box(
                modifier = Modifier
                    .background(
                        if (toggleInterop) Color(0xFFD97706) else Color(0xFF334155),
                        RoundedCornerShape(4.dp),
                    )
                    .clickable { toggleInterop = !toggleInterop }
                    .padding(horizontal = 8.dp, vertical = 4.dp),
            ) {
                BasicText(
                    text = if (toggleInterop) "UIKit:ON" else "UIKit:OFF",
                    style = TextStyle(
                        color = Color.White,
                        fontSize = 10.sp,
                        fontWeight = FontWeight.Bold,
                        fontFamily = FontFamily.Monospace,
                    ),
                )
            }
        }

        Box(
            modifier = Modifier
                .fillMaxWidth()
                .weight(1f)
                .clip(RoundedCornerShape(12.dp))
                .background(Color(0xFF090D16)),
        ) {
            // Multiple overlapping large blurred gradient layers force real multi-pass Skia GPU blur work.
            val t = elapsedSec.toFloat()
            for (i in 0 until blurLayerCount) {
                val angle = (t * (0.9f + (i % 5) * 0.25f) + i * 0.55f).toDouble()
                val fracX = (0.5 + 0.36 * cos(angle)).toFloat()
                val fracY = (0.5 + 0.36 * sin(angle * 1.17)).toFloat()
                val primary = when (i % 4) {
                    0 -> Color(0xCC38BDF8)
                    1 -> Color(0xCCF472B6)
                    2 -> Color(0xCCA78BFA)
                    else -> Color(0xCC34D399)
                }
                val secondary = when (i % 3) {
                    0 -> Color(0x881E3A8A)
                    1 -> Color(0x887C2D12)
                    else -> Color(0x88065F46)
                }
                Canvas(
                    modifier = Modifier
                        .fillMaxSize()
                        .blur(radius = (18 + (i % 3) * 6).dp),
                ) {
                    val cx = size.width * fracX
                    val cy = size.height * fracY
                    val radius = size.minDimension * (0.42f + (i % 4) * 0.08f)
                    drawCircle(
                        brush = Brush.radialGradient(
                            colors = listOf(primary, secondary, Color.Transparent),
                            center = Offset(cx, cy),
                            radius = radius,
                        ),
                        radius = radius,
                        center = Offset(cx, cy),
                    )
                }
            }

            // Root-canvas dst-read BlendMode.Difference + Overlay check (verifies framebufferOnly=false visually).
            Canvas(modifier = Modifier.fillMaxSize()) {
                val sweepX = ((t * 0.7f) % 1f) * size.width
                drawRect(
                    color = Color(0xFF38BDF8),
                    topLeft = Offset(sweepX - 36f, 0f),
                    size = androidx.compose.ui.geometry.Size(72f, size.height),
                    blendMode = BlendMode.Difference,
                )
                drawCircle(
                    color = Color(0xFFF59E0B),
                    radius = size.minDimension * 0.22f,
                    center = Offset(
                        size.width * (0.5f + 0.25f * sin((t * 1.4).toDouble()).toFloat()),
                        size.height * 0.5f,
                    ),
                    blendMode = BlendMode.Overlay,
                )
            }

            if (mountInterop) {
                Box(
                    modifier = Modifier
                        .align(Alignment.BottomCenter)
                        .padding(16.dp)
                        .fillMaxWidth()
                        .height(52.dp),
                ) {
                    UIKitView(
                        modifier = Modifier.fillMaxSize(),
                        factory = {
                            UILabel(frame = CGRectZero.readValue()).apply {
                                backgroundColor = UIColor.colorWithRed(0.08, 0.35, 0.65, 0.92)
                                textColor = UIColor.whiteColor
                                textAlignment = NSTextAlignmentCenter
                                font = UIFont.monospacedSystemFontOfSize(13.0, 0.6)
                                text = "UIKitView over Heavy Blur"
                            }
                        },
                        update = { label ->
                            label.text = "UIKitView over Heavy Blur  #$frameCounter"
                        },
                    )
                }
            }

            BasicText(
                text = "layers=$blurLayerCount | frame=$frameCounter | interop=$mountInterop",
                modifier = Modifier
                    .align(Alignment.TopStart)
                    .padding(10.dp)
                    .background(Color(0xBB000000), RoundedCornerShape(6.dp))
                    .padding(horizontal = 8.dp, vertical = 4.dp),
                style = TextStyle(
                    color = Color.White,
                    fontSize = 11.sp,
                    fontFamily = FontFamily.Monospace,
                ),
            )
        }
    }
}

/**
 * Hardware VRAM / IOAccelerator lifecycle scenario:
 * 1) Renders active full-resolution swapchain frames (allocates 3x full-res CAMetalDrawables).
 * 2) Presents a full-screen UIViewController (detaches root MetalView -> triggers 500ms 1x1 purge).
 * 3) Dismisses & verifies synchronous reattach + full-res restore.
 * 4) Opens & closes a Compose Dialog (ComposeLayersViewController) 20 times in a row.
 * 5) Detaches + posts UIApplicationDidReceiveMemoryWarningNotification -> verifies purge + recovery.
 */
@Composable
fun VramLifecycleScenario(
    runId: Int,
    autoRun: Boolean,
    autoExit: Boolean,
) {
    val scope = rememberCoroutineScope()
    var running by remember(runId) { mutableStateOf(false) }
    var showDialog by remember(runId) { mutableStateOf(false) }
    var dialogIndex by remember(runId) { mutableIntStateOf(0) }
    var tick by remember(runId) { mutableIntStateOf(0) }
    val logs = remember(runId) { mutableStateListOf<String>() }

    fun sample(step: String) {
        val mem = readProcessMemory()
        val layer = inspectMetalLayer()
        val attached = inspectRootMetalViewAttached()
        val line = "step=$step mode=${layer.modeEnv} attached=$attached " +
            "drawable=${layer.drawableWidth}x${layer.drawableHeight} " +
            "phys_mb=${formatFixed(mem.physFootprintMb, 2)} resident_mb=${formatFixed(mem.residentMb, 2)} " +
            "internal_mb=${formatFixed(mem.internalMb, 2)} external_mb=${formatFixed(mem.externalMb, 2)}"
        BenchLogger.log("VRAM", line)
        logs.add(line)
    }

    suspend fun pumpFrames(count: Int) {
        repeat(count) {
            withFrameNanos { tick++ }
        }
    }

    suspend fun runSequence() {
        if (running) return
        running = true
        logs.clear()

        // Step 1: Warm active full-res swapchain
        pumpFrames(30)
        delay(200L)
        sample("01_active_fullres")

        // Step 2: Present full-screen modal VC so root MetalView leaves window (didMoveToWindow(nil))
        val rootVc = BenchRuntime.window?.rootViewController
        val coverVc = UIViewController().apply {
            view.backgroundColor = UIColor.colorWithRed(0.05, 0.08, 0.14, 1.0)
            modalPresentationStyle = UIModalPresentationFullScreen
        }
        rootVc?.presentViewController(coverVc, animated = false, completion = null)
        delay(150L)
        sample("02_offwindow_150ms")
        delay(650L) // total 800 ms off-window (> 500 ms purge timer)
        sample("03_offwindow_800ms_after_purge")
        delay(700L) // total 1500 ms off-window (let Jetsam/IOSurface accounting settle)
        sample("04_offwindow_1500ms_settled")

        // Step 3: Dismiss cover & re-attach
        rootVc?.dismissViewControllerAnimated(false, completion = null)
        delay(150L)
        pumpFrames(20)
        sample("05_reattached_fullres")

        // Step 4: 20x Compose Dialog open/close cycles
        for (i in 1..20) {
            dialogIndex = i
            showDialog = true
            delay(100L)
            pumpFrames(4)
            if (i == 1 || i == 10 || i == 20) {
                sample("06_dialog_open_$i")
            }
            showDialog = false
            delay(80L)
            pumpFrames(2)
        }
        delay(800L)
        pumpFrames(10)
        sample("07_after_20_dialogs_settled")

        // Step 5: Off-window + UIApplicationDidReceiveMemoryWarningNotification
        val coverVc2 = UIViewController().apply {
            view.backgroundColor = UIColor.colorWithRed(0.08, 0.05, 0.12, 1.0)
            modalPresentationStyle = UIModalPresentationFullScreen
        }
        rootVc?.presentViewController(coverVc2, animated = false, completion = null)
        delay(150L)
        NSNotificationCenter.defaultCenter.postNotificationName(
            aName = UIApplicationDidReceiveMemoryWarningNotification,
            `object` = UIApplication.sharedApplication,
        )
        delay(450L)
        sample("08_offwindow_after_memwarn")

        // Step 6: Return from memory warning and verify clean recovery
        rootVc?.dismissViewControllerAnimated(false, completion = null)
        delay(150L)
        pumpFrames(25)
        sample("09_recovered_after_memwarn")
        BenchLogger.log("VRAM_DONE", "mode=${BenchRuntime.config.modeEnv} steps=${logs.size}")

        running = false
        if (autoExit) {
            delay(250L)
            exit(0)
        }
    }

    LaunchedEffect(runId, autoRun) {
        if (autoRun) {
            delay(500L)
            runSequence()
        }
    }

    Column(
        modifier = Modifier
            .fillMaxSize()
            .padding(10.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.spacedBy(8.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Box(
                modifier = Modifier
                    .background(if (running) Color(0xFF059669) else Color(0xFF2563EB), RoundedCornerShape(6.dp))
                    .clickable { scope.launch { runSequence() } }
                    .padding(horizontal = 12.dp, vertical = 6.dp),
            ) {
                BasicText(
                    text = if (running) "Running VRAM test..." else "Run VRAM Sequence",
                    style = TextStyle(color = Color.White, fontSize = 11.sp, fontWeight = FontWeight.Bold, fontFamily = FontFamily.Monospace),
                )
            }
            BasicText(
                text = "tick=$tick",
                style = TextStyle(color = Color(0xFF94A3B8), fontSize = 11.sp, fontFamily = FontFamily.Monospace),
            )
        }

        LazyColumn(
            modifier = Modifier
                .fillMaxWidth()
                .weight(1f)
                .background(Color(0xFF0F172A), RoundedCornerShape(8.dp))
                .padding(8.dp),
            verticalArrangement = Arrangement.spacedBy(4.dp),
        ) {
            items(logs.size) { idx ->
                BasicText(
                    text = logs[idx],
                    style = TextStyle(
                        color = Color(0xFF86EFAC),
                        fontSize = 10.sp,
                        fontFamily = FontFamily.Monospace,
                    ),
                )
            }
        }
    }

    if (showDialog) {
        Dialog(onDismissRequest = { showDialog = false }) {
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .background(Color(0xFF1E293B), RoundedCornerShape(16.dp))
                    .border(1.dp, Color(0xFF38BDF8), RoundedCornerShape(16.dp))
                    .padding(20.dp),
                verticalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                BasicText(
                    text = "ComposeLayersViewController Dialog #$dialogIndex",
                    style = TextStyle(color = Color.White, fontSize = 14.sp, fontWeight = FontWeight.Bold),
                )
                BasicText(
                    text = "Allocates a secondary Metal layer; closed cleanly on dismiss (tick=$tick).",
                    style = TextStyle(color = Color(0xFFCBD5E1), fontSize = 12.sp),
                )
            }
        }
    }
}

/**
 * Interactive real-world iOS UIKit + Compose playground for manual physical iPhone verification:
 * - BasicTextField + system keyboard live resize (imePadding)
 * - Portrait <-> Landscape rotation (animateSizeTransition)
 * - Compose Dialog & Popup (ComposeLayersViewController)
 * - Native UINavigationController push + interactive edge swipe-back gesture
 * - Native UIActivityViewController (Share Sheet -> willResignActive / modal)
 * - Live phys_footprint, drawableSize, and maxFps readout (checks 60 Hz Low Power Mode too)
 */
@Composable
fun RealUiPlaygroundScenario(runId: Int) {
    val focusManager = LocalFocusManager.current
    var inputText by remember(runId) { mutableStateOf("Tap here to test keyboard + resize") }
    var showDialog by remember(runId) { mutableStateOf(false) }
    var showPopup by remember(runId) { mutableStateOf(false) }
    var memInfo by remember(runId) { mutableStateOf(readProcessMemory()) }

    LaunchedEffect(runId) {
        while (true) {
            memInfo = readProcessMemory()
            delay(400L)
        }
    }

    Column(
        modifier = Modifier
            .fillMaxSize()
            .imePadding()
            .padding(10.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        BasicText(
            text = "phys=${formatFixed(memInfo.physFootprintMb, 1)}MB | Rotate phone, open keyboard, pull Control Center, or enable Low Power Mode (60Hz)",
            style = TextStyle(color = Color(0xFF93C5FD), fontSize = 10.sp, fontFamily = FontFamily.Monospace),
        )

        // TextField for real UITextInput + animated keyboard bounds resize
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.spacedBy(6.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Box(
                modifier = Modifier
                    .weight(1f)
                    .background(Color(0xFF1E293B), RoundedCornerShape(8.dp))
                    .border(1.dp, Color(0xFF38BDF8), RoundedCornerShape(8.dp))
                    .padding(horizontal = 12.dp, vertical = 10.dp),
            ) {
                BasicTextField(
                    value = inputText,
                    onValueChange = { inputText = it },
                    modifier = Modifier.fillMaxWidth(),
                    singleLine = true,
                    keyboardOptions = KeyboardOptions(imeAction = ImeAction.Done),
                    keyboardActions = KeyboardActions(onDone = { focusManager.clearFocus() }),
                    textStyle = TextStyle(color = Color.White, fontSize = 14.sp),
                    cursorBrush = SolidColor(Color(0xFF38BDF8)),
                )
            }
            PlaygroundButton("Hide KB", Color(0xFF334155)) {
                focusManager.clearFocus()
            }
        }

        // Action chips for real UIKit transitions
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.spacedBy(6.dp),
        ) {
            PlaygroundButton("Dialog", Color(0xFF2563EB)) { showDialog = true }
            PlaygroundButton("Popup", Color(0xFF7C3AED)) { showPopup = !showPopup }
            PlaygroundButton("Nav SwipeBack", Color(0xFF059669)) { presentNativeNavDemo() }
            PlaygroundButton("Share", Color(0xFFD97706)) { presentShareSheet() }
            PlaygroundButton("MemWarn", Color(0xFFDC2626)) {
                NSNotificationCenter.defaultCenter.postNotificationName(
                    aName = UIApplicationDidReceiveMemoryWarningNotification,
                    `object` = UIApplication.sharedApplication,
                )
            }
        }

        // 120 Hz scrollable LazyColumn with blur/gradient cards
        LazyColumn(
            modifier = Modifier
                .fillMaxWidth()
                .weight(1f),
            verticalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            items(80) { index ->
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .background(
                            Brush.horizontalGradient(
                                listOf(
                                    Color(0xFF1E293B),
                                    if (index % 2 == 0) Color(0xFF1E3A5F) else Color(0xFF2E1F47),
                                ),
                            ),
                            RoundedCornerShape(10.dp),
                        )
                        .padding(12.dp),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Column(verticalArrangement = Arrangement.spacedBy(2.dp)) {
                        BasicText(
                            text = "Card #$index · Smooth 120Hz Scroll",
                            style = TextStyle(color = Color.White, fontSize = 13.sp, fontWeight = FontWeight.Bold),
                        )
                        BasicText(
                            text = "Text='$inputText'".take(42),
                            style = TextStyle(color = Color(0xFF94A3B8), fontSize = 11.sp),
                        )
                    }
                    Box(
                        modifier = Modifier
                            .size(34.dp)
                            .clip(CircleShape)
                            .background(if (index % 2 == 0) Color(0xFF38BDF8) else Color(0xFFF472B6))
                            .blur(6.dp),
                    )
                }
            }
        }
    }

    if (showPopup) {
        Popup(alignment = Alignment.Center, onDismissRequest = { showPopup = false }) {
            Box(
                modifier = Modifier
                    .background(Color(0xEE1E293B), RoundedCornerShape(12.dp))
                    .border(1.dp, Color(0xFFA78BFA), RoundedCornerShape(12.dp))
                    .clickable { showPopup = false }
                    .padding(16.dp),
            ) {
                BasicText(
                    text = "Compose Popup (tap to dismiss)",
                    style = TextStyle(color = Color.White, fontSize = 13.sp, fontWeight = FontWeight.Bold),
                )
            }
        }
    }

    if (showDialog) {
        Dialog(onDismissRequest = { showDialog = false }) {
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .background(Color(0xFF1E293B), RoundedCornerShape(16.dp))
                    .border(1.dp, Color(0xFF38BDF8), RoundedCornerShape(16.dp))
                    .padding(20.dp),
                verticalArrangement = Arrangement.spacedBy(12.dp),
            ) {
                BasicText(
                    text = "Compose Dialog",
                    style = TextStyle(color = Color.White, fontSize = 15.sp, fontWeight = FontWeight.Bold),
                )
                BasicText(
                    text = "Close and re-open quickly to verify zero stale-frame flash.",
                    style = TextStyle(color = Color(0xFFCBD5E1), fontSize = 12.sp),
                )
                PlaygroundButton("Close", Color(0xFF2563EB)) { showDialog = false }
            }
        }
    }
}

@Composable
private fun PlaygroundButton(text: String, bg: Color, onClick: () -> Unit) {
    Box(
        modifier = Modifier
            .background(bg, RoundedCornerShape(6.dp))
            .clickable(onClick = onClick)
            .padding(horizontal = 8.dp, vertical = 6.dp),
    ) {
        BasicText(
            text = text,
            style = TextStyle(color = Color.White, fontSize = 10.sp, fontWeight = FontWeight.Bold, fontFamily = FontFamily.Monospace),
        )
    }
}

private fun presentNativeNavDemo() {
    val rootVc = BenchRuntime.window?.rootViewController ?: return
    lateinit var nav: UINavigationController
    val firstVc = ComposeUIViewController {
        Column(
            modifier = Modifier
                .fillMaxSize()
                .background(Color(0xFF0F172A))
                .padding(24.dp),
            verticalArrangement = Arrangement.spacedBy(16.dp, Alignment.CenterVertically),
            horizontalAlignment = Alignment.CenterHorizontally,
        ) {
            BasicText(
                text = "Screen 1 (Root of UINavigationController)",
                style = TextStyle(color = Color.White, fontSize = 15.sp, fontWeight = FontWeight.Bold),
            )
            PlaygroundButton("Push Screen 2 ->", Color(0xFF2563EB)) {
                val secondVc = ComposeUIViewController {
                    Column(
                        modifier = Modifier
                            .fillMaxSize()
                            .background(Color(0xFF172554))
                            .padding(24.dp),
                        verticalArrangement = Arrangement.spacedBy(16.dp, Alignment.CenterVertically),
                        horizontalAlignment = Alignment.CenterHorizontally,
                    ) {
                        BasicText(
                            text = "Screen 2 — Swipe from LEFT EDGE to pop!",
                            style = TextStyle(color = Color.White, fontSize = 15.sp, fontWeight = FontWeight.Bold),
                        )
                        BasicText(
                            text = "Try dragging halfway back and releasing (cancel interactive pop).",
                            style = TextStyle(color = Color(0xFF93C5FD), fontSize = 12.sp),
                        )
                        PlaygroundButton("Pop Back", Color(0xFF059669)) {
                            nav.popViewControllerAnimated(true)
                        }
                    }
                }
                nav.pushViewController(secondVc, animated = true)
            }
            PlaygroundButton("Close Nav Demo", Color(0xFFDC2626)) {
                rootVc.dismissViewControllerAnimated(true, completion = null)
            }
        }
    }
    nav = UINavigationController(rootViewController = firstVc).apply {
        modalPresentationStyle = UIModalPresentationFullScreen
    }
    rootVc.presentViewController(nav, animated = true, completion = null)
}

private fun presentShareSheet() {
    val rootVc = BenchRuntime.window?.rootViewController ?: return
    val sheet = UIActivityViewController(
        activityItems = listOf("CMP-11262 Hybrid Metal live iOS check"),
        applicationActivities = null,
    )
    rootVc.presentViewController(sheet, animated = true, completion = null)
}
