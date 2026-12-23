@file:OptIn(kotlinx.cinterop.ExperimentalForeignApi::class, kotlinx.cinterop.BetaInteropApi::class)

package probe

import kotlin.math.abs
import kotlin.math.floor
import kotlin.math.max
import kotlin.math.pow
import kotlin.math.roundToInt
import kotlin.math.roundToLong
import kotlinx.cinterop.ObjCAction
import kotlinx.cinterop.alloc
import kotlinx.cinterop.memScoped
import kotlinx.cinterop.ptr
import kotlinx.cinterop.reinterpret
import kotlinx.cinterop.sizeOf
import kotlinx.cinterop.useContents
import kotlinx.cinterop.value
import platform.Foundation.NSLog
import platform.Foundation.NSProcessInfo
import platform.Foundation.NSRunLoop
import platform.Foundation.NSRunLoopCommonModes
import platform.Foundation.NSStringFromClass
import platform.Foundation.lowPowerModeEnabled
import platform.QuartzCore.CACurrentMediaTime
import platform.QuartzCore.CADisplayLink
import platform.QuartzCore.CALayer
import platform.QuartzCore.CAMetalLayer
import platform.UIKit.UIScreen
import platform.UIKit.UIView
import platform.UIKit.UIWindow
import platform.darwin.KERN_SUCCESS
import platform.darwin.NSObject
import platform.darwin.TASK_VM_INFO
import platform.darwin.integer_tVar
import platform.darwin.mach_msg_type_number_tVar
import platform.darwin.mach_task_self_
import platform.darwin.natural_t
import platform.darwin.sel_registerName
import platform.darwin.task_info
import platform.darwin.task_vm_info_data_t

data class LayerSnapshot(
    val modeEnv: String,
    val layerClass: String,
    val viewClass: String,
    val presentsWithTransaction: Boolean?,
    val opaque: Boolean,
    val viewOpaque: Boolean,
    val framebufferOnly: Boolean?,
    val maximumDrawableCount: Int?,
    val allowsNextDrawableTimeout: Boolean?,
    val drawsAsynchronously: Boolean,
    val drawableWidth: Int,
    val drawableHeight: Int,
    val contentsScale: Double,
    val maxFps: Int,
) {
    // Skia Ganesh requires framebufferOnly=false (MTLTextureUsageShaderRead) for backdrop/dst-read blends;
    // fbOnly is still logged separately for physical-device Instruments Core Animation inspection.
    val directScanoutEligible: Boolean
        get() = layerClass == "CAMetalLayer" &&
            presentsWithTransaction == false &&
            opaque

    fun compactPwt(): String = presentsWithTransaction?.toString() ?: "n/a"
    fun compactFbOnly(): String = framebufferOnly?.toString() ?: "n/a"
    fun compactMaxDrawables(): String = maximumDrawableCount?.toString() ?: "n/a"
    fun compactTimeout(): String = allowsNextDrawableTimeout?.toString() ?: "n/a"

    companion object {
        fun unknown(modeEnv: String): LayerSnapshot = LayerSnapshot(
            modeEnv = modeEnv,
            layerClass = "none",
            viewClass = "none",
            presentsWithTransaction = null,
            opaque = false,
            viewOpaque = false,
            framebufferOnly = null,
            maximumDrawableCount = null,
            allowsNextDrawableTimeout = null,
            drawsAsynchronously = false,
            drawableWidth = 0,
            drawableHeight = 0,
            contentsScale = 0.0,
            maxFps = UIScreen.mainScreen.maximumFramesPerSecond.toInt().coerceAtLeast(60),
        )
    }
}

fun inspectMetalLayer(window: UIWindow? = BenchRuntime.window): LayerSnapshot {
    val modeEnv = BenchRuntime.config.modeEnv
    val root = window?.rootViewController?.view ?: return LayerSnapshot.unknown(modeEnv)
    val metalView = findMetalView(root) ?: return LayerSnapshot.unknown(modeEnv)
    val layer = metalView.layer
    val layerClassName = objcClassName(layer)
    val viewClassName = objcClassName(metalView)
    val maxFps = if (NSProcessInfo.processInfo.lowPowerModeEnabled) {
        60
    } else {
        window.screen.maximumFramesPerSecond.toInt().coerceAtLeast(60)
    }

    val caMetalLayer = layer as? CAMetalLayer
    val (drawableW, drawableH) = if (caMetalLayer != null) {
        caMetalLayer.drawableSize.useContents { width.roundToInt() to height.roundToInt() }
    } else {
        val scale = layer.contentsScale.takeIf { it > 0.0 } ?: 1.0
        layer.bounds.useContents { (size.width * scale).roundToInt() to (size.height * scale).roundToInt() }
    }

    return LayerSnapshot(
        modeEnv = modeEnv,
        layerClass = layerClassName,
        viewClass = viewClassName,
        presentsWithTransaction = caMetalLayer?.presentsWithTransaction,
        opaque = layer.opaque,
        viewOpaque = metalView.opaque,
        framebufferOnly = caMetalLayer?.framebufferOnly,
        maximumDrawableCount = caMetalLayer?.maximumDrawableCount?.toInt(),
        allowsNextDrawableTimeout = caMetalLayer?.allowsNextDrawableTimeout,
        drawsAsynchronously = layer.drawsAsynchronously,
        drawableWidth = drawableW,
        drawableHeight = drawableH,
        contentsScale = layer.contentsScale,
        maxFps = maxFps,
    )
}

private fun findMetalView(view: UIView): UIView? {
    val layer = view.layer
    if (layer is CAMetalLayer || objcClassName(layer).contains("MetalLayer")) {
        return view
    }
    val subviews = view.subviews
    for (i in 0 until subviews.size) {
        val child = subviews[i] as? UIView ?: continue
        val found = findMetalView(child)
        if (found != null) return found
    }
    return null
}

private fun objcClassName(obj: NSObject): String =
    obj.`class`()?.let { NSStringFromClass(it) } ?: "unknown"

data class IntervalSummary(
    val samples: Int,
    val avgMs: Double,
    val fps: Double,
    val p50Ms: Double,
    val p95Ms: Double,
    val p99Ms: Double,
    val maxMs: Double,
    val droppedFrames: Int,
    val hitchCount: Int,
) {
    companion object {
        val Empty = IntervalSummary(0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, 0)
    }
}

class IntervalRecorder(initialCapacity: Int = 2048) {
    private var values = DoubleArray(initialCapacity)
    private var size = 0

    fun clear() {
        size = 0
    }

    fun record(ms: Double) {
        if (!ms.isFinite() || ms < 0.0) return
        if (size == values.size) {
            values = values.copyOf(values.size * 2)
        }
        values[size++] = ms
    }

    fun count(): Int = size

    fun summarize(targetFps: Int): IntervalSummary {
        if (size == 0) return IntervalSummary.Empty
        val sorted = values.copyOf(size)
        sorted.sort()
        var sum = 0.0
        val targetMs = 1000.0 / targetFps.coerceAtLeast(1)
        val dropThreshold = targetMs * 1.5
        var dropped = 0
        var hitches = 0
        for (i in 0 until size) {
            val v = sorted[i]
            sum += v
            if (v > dropThreshold) {
                hitches++
                val missed = floor(v / targetMs - 0.5).toInt()
                dropped += max(1, missed)
            }
        }
        val avg = sum / size
        val fps = if (avg > 0.0) 1000.0 / avg else 0.0
        return IntervalSummary(
            samples = size,
            avgMs = avg,
            fps = fps,
            p50Ms = percentile(sorted, 0.50),
            p95Ms = percentile(sorted, 0.95),
            p99Ms = percentile(sorted, 0.99),
            maxMs = sorted[size - 1],
            droppedFrames = dropped,
            hitchCount = hitches,
        )
    }

    private fun percentile(sorted: DoubleArray, p: Double): Double {
        if (sorted.isEmpty()) return 0.0
        val idx = ((sorted.size - 1) * p).roundToInt().coerceIn(0, sorted.lastIndex)
        return sorted[idx]
    }
}

class DisplayLinkTelemetry {
    private val recorder = IntervalRecorder()
    private var displayLink: CADisplayLink? = null
    private var target: DisplayLinkTarget? = null
    private var lastTickSec: Double = 0.0
    private var measureStartSec: Double = 0.0
    private var collecting: Boolean = false
    private var targetFps: Int = 60

    var totalTicks: Long = 0L
        private set

    fun start(maxFps: Int) {
        stop()
        targetFps = maxFps.coerceAtLeast(60)
        val callbackTarget = DisplayLinkTarget { onTick() }
        target = callbackTarget
        val link = CADisplayLink.displayLinkWithTarget(
            target = callbackTarget,
            selector = sel_registerName("onDisplayLinkTick")
        )
        link.preferredFramesPerSecond = targetFps.toLong()
        link.addToRunLoop(NSRunLoop.mainRunLoop, NSRunLoopCommonModes)
        displayLink = link
    }

    fun resetWindow(warmupMs: Long, maxFps: Int) {
        targetFps = maxFps.coerceAtLeast(60)
        displayLink?.preferredFramesPerSecond = targetFps.toLong()
        recorder.clear()
        lastTickSec = 0.0
        measureStartSec = CACurrentMediaTime() + (warmupMs / 1000.0)
        collecting = true
    }

    fun stopCollecting() {
        collecting = false
    }

    fun summarize(): IntervalSummary = recorder.summarize(targetFps)

    fun stop() {
        collecting = false
        displayLink?.invalidate()
        displayLink = null
        target = null
        lastTickSec = 0.0
    }

    private fun onTick() {
        totalTicks++
        val now = CACurrentMediaTime()
        if (!collecting || now < measureStartSec) {
            lastTickSec = now
            return
        }
        val prev = lastTickSec
        lastTickSec = now
        if (prev > 0.0) {
            val dtMs = (now - prev) * 1000.0
            if (dtMs in 0.1..5000.0) {
                recorder.record(dtMs)
            }
        }
    }

    private class DisplayLinkTarget(private val block: () -> Unit) : NSObject() {
        @Suppress("unused")
        @ObjCAction
        fun onDisplayLinkTick() {
            block()
        }
    }
}

object BenchLogger {
    fun log(event: String, details: String) {
        val message = "[CMP11262_BENCH] $event $details"
        NSLog("%s", message)
    }
}

fun formatFixed(value: Double, decimals: Int = 2): String {
    if (!value.isFinite()) return "NaN"
    val factor = 10.0.pow(decimals)
    val scaled = (value * factor).roundToLong()
    val sign = if (scaled < 0L) "-" else ""
    val absScaled = abs(scaled)
    val factorLong = factor.roundToLong()
    val whole = absScaled / factorLong
    val frac = (absScaled % factorLong).toString().padStart(decimals, '0')
    return if (decimals <= 0) "$sign$whole" else "$sign$whole.$frac"
}

data class ProcessMemorySnapshot(
    val physFootprintMb: Double,
    val residentMb: Double,
    val internalMb: Double,
    val externalMb: Double,
    val reusableMb: Double,
) {
    companion object {
        val Zero = ProcessMemorySnapshot(0.0, 0.0, 0.0, 0.0, 0.0)
    }
}

fun readProcessMemory(): ProcessMemorySnapshot = memScoped {
    val info = alloc<task_vm_info_data_t>()
    val count = alloc<mach_msg_type_number_tVar>()
    count.value = (sizeOf<task_vm_info_data_t>() / sizeOf<integer_tVar>()).toUInt()
    val kr = task_info(
        mach_task_self_,
        TASK_VM_INFO.toUInt(),
        info.ptr.reinterpret(),
        count.ptr,
    )
    if (kr != KERN_SUCCESS) return ProcessMemorySnapshot.Zero
    val mb = 1024.0 * 1024.0
    ProcessMemorySnapshot(
        physFootprintMb = info.phys_footprint.toDouble() / mb,
        residentMb = info.resident_size.toDouble() / mb,
        internalMb = info.internal.toDouble() / mb,
        externalMb = info.external.toDouble() / mb,
        reusableMb = info.reusable.toDouble() / mb,
    )
}

fun inspectRootMetalViewAttached(window: UIWindow? = BenchRuntime.window): Boolean {
    val root = window?.rootViewController?.view ?: return false
    val metalView = findMetalView(root) ?: return false
    return metalView.window != null
}

fun findRootMetalLayer(window: UIWindow? = BenchRuntime.window): CAMetalLayer? {
    val root = window?.rootViewController?.view ?: return null
    return findMetalView(root)?.layer as? CAMetalLayer
}
