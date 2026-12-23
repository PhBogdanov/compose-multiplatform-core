@file:OptIn(kotlinx.cinterop.ExperimentalForeignApi::class, kotlinx.cinterop.BetaInteropApi::class)

package probe

import androidx.compose.ui.util.enableTraceOSLog
import androidx.compose.ui.window.ComposeUIViewController
import kotlinx.cinterop.BetaInteropApi
import kotlinx.cinterop.autoreleasepool
import kotlinx.cinterop.cstr
import kotlinx.cinterop.memScoped
import kotlinx.cinterop.toCValues
import platform.Foundation.NSProcessInfo
import platform.Foundation.NSStringFromClass
import platform.UIKit.UIApplication
import platform.UIKit.UIApplicationDelegateProtocol
import platform.UIKit.UIApplicationDelegateProtocolMeta
import platform.UIKit.UIApplicationMain
import platform.UIKit.UIResponder
import platform.UIKit.UIResponderMeta
import platform.UIKit.UIScene
import platform.UIKit.UISceneConfiguration
import platform.UIKit.UISceneConnectionOptions
import platform.UIKit.UISceneDelegateProtocol
import platform.UIKit.UISceneSession
import platform.UIKit.UIViewController
import platform.UIKit.UIWindow
import platform.UIKit.UIWindowScene
import platform.UIKit.UIWindowSceneDelegateProtocol

enum class BenchScenario(val id: String, val label: String, val inDefaultSuite: Boolean = true) {
    PURE_COMPOSE("pure", "Pure 120Hz"),
    SINGLE_FRAME_IMPULSE("impulse", "1-Frame"),
    CONTINUOUS_INTEROP("interop", "UIKit Sync"),
    DYNAMIC_INTEROP_TOGGLE("toggle", "Toggle"),
    TOUCH_LATENCY("touch", "Touch"),
    HEAVY_GPU("heavy", "Heavy GPU", inDefaultSuite = false),
    VRAM_LIFECYCLE("vram", "VRAM", inDefaultSuite = false),
    REAL_UI("realui", "Real UI", inDefaultSuite = false),
    ;

    companion object {
        val defaultSuiteEntries: List<BenchScenario>
            get() = entries.filter { it.inDefaultSuite }

        fun fromId(raw: String?): BenchScenario? = when (raw?.lowercase()) {
            "pure", "pure_compose" -> PURE_COMPOSE
            "impulse", "single_frame", "single_frame_impulse" -> SINGLE_FRAME_IMPULSE
            "interop", "continuous_interop" -> CONTINUOUS_INTEROP
            "toggle", "dynamic_toggle", "dynamic_interop_toggle" -> DYNAMIC_INTEROP_TOGGLE
            "touch", "touch_latency" -> TOUCH_LATENCY
            "heavy", "heavy_gpu" -> HEAVY_GPU
            "vram", "vram_lifecycle", "memory" -> VRAM_LIFECYCLE
            "realui", "real_ui", "interactive" -> REAL_UI
            else -> null
        }
    }
}

data class BenchLaunchConfig(
    val modeEnv: String,
    val initialScenario: BenchScenario,
    val runFullSuite: Boolean,
    val autoMeasureSingle: Boolean,
    val warmupMs: Long,
    val durationMs: Long,
    val autoExit: Boolean,
    val heavyLayers: Int,
    val heavyToggleInterop: Boolean,
) {
    companion object {
        fun fromEnvironment(): BenchLaunchConfig {
            val env = NSProcessInfo.processInfo.environment
            val mode = env["CMP_METAL_MODE"]?.toString()?.ifBlank { "default" } ?: "default"
            val scenarioRaw = env["CMP_BENCH_SCENARIO"]?.toString()?.trim()?.lowercase()
            val runSuite = scenarioRaw == "suite" || scenarioRaw == "all"
            val parsedScenario = BenchScenario.fromId(scenarioRaw) ?: BenchScenario.PURE_COMPOSE
            val autoRunFlag = env["CMP_BENCH_AUTORUN"]?.toString()?.lowercase() in setOf("1", "true", "yes")
            val warmupMs = env["CMP_BENCH_WARMUP_MS"]?.toString()?.toLongOrNull()?.coerceAtLeast(0L) ?: 1000L
            val durationMs = env["CMP_BENCH_DURATION_MS"]?.toString()?.toLongOrNull()?.coerceAtLeast(500L) ?: 3000L
            val autoExit = env["CMP_BENCH_AUTOEXIT"]?.toString()?.lowercase() in setOf("1", "true", "yes")
            val heavyLayers = env["CMP_BENCH_HEAVY_LAYERS"]?.toString()?.toIntOrNull()?.coerceIn(4, 64) ?: 24
            val heavyToggleInterop = env["CMP_BENCH_HEAVY_TOGGLE"]?.toString()?.lowercase() in setOf("1", "true", "yes")
            return BenchLaunchConfig(
                modeEnv = mode,
                initialScenario = parsedScenario,
                runFullSuite = runSuite,
                autoMeasureSingle = !runSuite && (autoRunFlag || scenarioRaw != null),
                warmupMs = warmupMs,
                durationMs = durationMs,
                autoExit = autoExit,
                heavyLayers = heavyLayers,
                heavyToggleInterop = heavyToggleInterop,
            )
        }
    }
}

object BenchRuntime {
    var window: UIWindow? = null
    val config: BenchLaunchConfig by lazy { BenchLaunchConfig.fromEnvironment() }
}

fun main() {
    enableTraceOSLog()
    UIKitMain { ComposeUIViewController { Bench() } }
}

private lateinit var MakeRootViewController: () -> UIViewController

@OptIn(BetaInteropApi::class)
private fun UIKitMain(makeRootViewController: () -> UIViewController) {
    MakeRootViewController = makeRootViewController
    memScoped {
        val argc = 1
        val argv = arrayOf("MetalBench").map { it.cstr.ptr }.toCValues()
        autoreleasepool {
            UIApplicationMain(argc, argv, null, NSStringFromClass(AppDelegate))
        }
    }
}

private class AppDelegate : UIResponder, UIApplicationDelegateProtocol {
    companion object Companion : UIResponderMeta(), UIApplicationDelegateProtocolMeta

    @Suppress("unused")
    @OptIn(BetaInteropApi::class)
    @OverrideInit
    constructor() : super()

    override fun application(
        application: UIApplication,
        didFinishLaunchingWithOptions: Map<Any?, *>?
    ): Boolean = true

    @OptIn(BetaInteropApi::class)
    override fun application(
        application: UIApplication,
        configurationForConnectingSceneSession: UISceneSession,
        options: UISceneConnectionOptions
    ): UISceneConfiguration {
        val config = UISceneConfiguration(
            name = null,
            sessionRole = configurationForConnectingSceneSession.role
        )
        config.delegateClass = SceneDelegate.`class`()
        config.sceneClass = UIWindowScene.`class`()
        return config
    }
}

private class SceneDelegate : UIResponder, UIWindowSceneDelegateProtocol, UISceneDelegateProtocol {
    companion object Companion : UIResponderMeta(), UIApplicationDelegateProtocolMeta

    @Suppress("unused")
    @OptIn(BetaInteropApi::class)
    @OverrideInit
    constructor() : super()

    private var _window: UIWindow? = null
    override fun window() = _window

    override fun scene(
        scene: UIScene,
        willConnectToSession: UISceneSession,
        options: UISceneConnectionOptions
    ) {
        scene as UIWindowScene
        val win = UIWindow(windowScene = scene)
        BenchRuntime.window = win
        win.rootViewController = MakeRootViewController()
        win.makeKeyAndVisible()
        _window = win
    }
}
