import java.util.Locale
import org.jetbrains.kotlin.gradle.plugin.mpp.KotlinNativeTarget
import org.jetbrains.kotlin.gradle.plugin.mpp.NativeBuildType

plugins {
    id("AndroidXComposePlugin")
    id("kotlin-multiplatform")
}

kotlin {
    listOf(iosArm64(), iosSimulatorArm64()).forEach { target ->
        target.binaries.executable {
            baseName = "MetalBench"
            entryPoint = "probe.main"
            freeCompilerArgs += listOf("-Xdisable-phases=VerifyBitcode")
            linkerOpts(
                "-framework", "Metal",
                "-framework", "CoreText",
                "-framework", "CoreGraphics",
                "-framework", "QuartzCore",
                "-framework", "UIKit",
            )
        }
    }
    sourceSets {
        configureEach {
            kotlin.setSrcDirs(emptyList<String>())
            resources.setSrcDirs(emptyList<String>())
        }
        iosMain {
            kotlin.srcDir("probe")
            dependencies {
                implementation(libs.kotlinCoroutinesCore)
                implementation(project(":compose:runtime:runtime"))
                implementation(project(":compose:foundation:foundation"))
                implementation(project(":compose:foundation:foundation-layout"))
                implementation(project(":compose:ui:ui"))
                implementation(project(":compose:ui:ui-geometry"))
                implementation(project(":compose:ui:ui-graphics"))
                implementation(project(":compose:ui:ui-text"))
                implementation(project(":compose:ui:ui-unit"))
                implementation(project(":compose:ui:ui-util"))
            }
        }
    }
}

if (System.getProperty("os.name") == "Mac OS X") {
    val sdkName = System.getenv("SDK_NAME").orEmpty()
    val targetBuildDir = System.getenv("TARGET_BUILD_DIR")
    val executablePath = System.getenv("EXECUTABLE_PATH")
    val buildType = System.getenv("CONFIGURATION")
        ?.let { NativeBuildType.valueOf(it.uppercase(Locale.getDefault())) }
        ?: NativeBuildType.DEBUG

    val targetName = if (sdkName.startsWith("iphoneos")) "iosArm64" else "iosSimulatorArm64"
    val nativeTarget = kotlin.targets.getByName(targetName) as KotlinNativeTarget
    val executable = nativeTarget.binaries.getExecutable(buildType)

    if (sdkName.isBlank() || targetBuildDir == null || executablePath == null) {
        tasks.register("packForXcode") {
            doLast {
                error("packForXcode must be invoked from Xcode with SDK_NAME, TARGET_BUILD_DIR, and EXECUTABLE_PATH set")
            }
        }
    } else {
        tasks.register("packForXcode", Copy::class.java) {
            dependsOn(executable.linkTaskProvider)
            destinationDir = file(targetBuildDir)

            val dsymSource = File(executable.outputFile.absolutePath + ".dSYM")
            val dsymDestination = File(executablePath).parentFile.name + ".dSYM"
            val oldExecName = executable.outputFile.name
            val newExecName = File(executablePath).name

            from(dsymSource) {
                into(dsymDestination)
                rename(oldExecName, newExecName)
            }
            from(executable.outputFile) {
                rename { executablePath }
            }
        }
    }
}
