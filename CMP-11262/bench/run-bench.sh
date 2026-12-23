#!/usr/bin/env bash
set -euo pipefail

BENCH_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${BENCH_DIR}/../.." && pwd)"
OUT_DIR="${REPO_ROOT}/out/cmp11262-bench"
XCODEPROJ="${OUT_DIR}/MetalBench.xcodeproj"
BUNDLE_ID="org.jetbrains.compose.cmp11262.metalbench"

detect_default_sim_udid() {
  python3 - <<'PY'
import json, subprocess, sys
data = json.loads(subprocess.check_output(["xcrun", "simctl", "list", "devices", "available", "-j"]))
iphones = []
for runtime, devs in data.get("devices", {}).items():
    if "iOS" not in runtime:
        continue
    for d in devs:
        if d.get("isAvailable") and "iPhone" in d.get("name", ""):
            booted = 1 if d.get("state") == "Booted" else 0
            iphones.append((booted, runtime, d.get("name", ""), d["udid"]))
if not iphones:
    sys.exit(1)
iphones.sort(reverse=True)
print(iphones[0][3])
PY
}

usage() {
  cat <<EOF
Usage: $(basename "$0") <command> [options]

Commands:
  xcode [--open]
      Generate ${XCODEPROJ} with MetalBench-Hybrid / Surface / Legacy schemes.

  build-sim [--config Debug|Release]
      Build Kotlin/Native iosSimulatorArm64 executable and assemble MetalBench.app for iOS Simulator.

  sim [--mode hybrid|surface|legacy|all] [--scenario suite|pure|impulse|interop|toggle|touch]
      [--udid <SIM_UDID>] [--config Debug|Release] [--warmup-ms 1000] [--duration-ms 3000]
      [--interactive]
      Build, install, and run MetalBench on iOS Simulator, streaming [CMP11262_BENCH] telemetry.

  build-device [--config Release|Debug]
      Build Kotlin/Native iosArm64 executable and assemble an UNSIGNED arm64 MetalBench.app
      (CODE_SIGNING_ALLOWED=NO, zero Apple Developer registration).
EOF
}

ensure_java_home() {
  if [[ -z "${JAVA_HOME:-}" ]]; then
    export JAVA_HOME="$(/usr/libexec/java_home)"
  fi
}

generate_xcodeproj() {
  if ! command -v xcodegen >/dev/null 2>&1; then
    echo "Error: xcodegen not found (install with: brew install xcodegen)" >&2
    exit 1
  fi
  mkdir -p "${OUT_DIR}"
  local spec="${OUT_DIR}/project.generated.yml"
  sed \
    -e "s|%@BENCH_DIR@%|${BENCH_DIR}|g" \
    -e "s|%@REPO_ROOT@%|${REPO_ROOT}|g" \
    "${BENCH_DIR}/project.yml" > "${spec}"
  xcodegen generate --spec "${spec}" --project "${OUT_DIR}" >/dev/null
  echo "Generated Xcode project: ${XCODEPROJ}"
}

gradle_link() {
  local target="$1"  # IosSimulatorArm64 or IosArm64
  local config="$2"  # Debug or Release
  ensure_java_home
  local task=":cmp11262-bench:link${config}Executable${target}"
  echo "Building ${task}..."
  "${REPO_ROOT}/gradlew" --console=plain --no-scan \
    --init-script "${BENCH_DIR}/include-bench.init.gradle" \
    -p "${REPO_ROOT}" "${task}"
}

kexe_path() {
  local target_dir="$1" # iosSimulatorArm64 or iosArm64
  local config_lower="$2" # debug or release
  echo "${REPO_ROOT}/out/compose-multiplatform-core/cmp11262-bench/build/bin/${target_dir}/${config_lower}Executable/MetalBench.kexe"
}

build_sim_app() {
  local config="$1"
  local config_lower="$(echo "${config}" | tr '[:upper:]' '[:lower:]')"
  gradle_link "IosSimulatorArm64" "${config}"
  generate_xcodeproj

  local kexe="$(kexe_path "iosSimulatorArm64" "${config_lower}")"
  if [[ ! -f "${kexe}" ]]; then
    echo "Error: expected executable not found at ${kexe}" >&2
    exit 1
  fi

  local derived="${OUT_DIR}/DerivedData-sim"
  echo "Assembling Simulator .app (${config})..."
  CMP_BENCH_PREBUILT_EXEC="${kexe}" xcodebuild \
    -project "${XCODEPROJ}" \
    -scheme "MetalBench-Hybrid" \
    -configuration "${config}" \
    -destination "generic/platform=iOS Simulator" \
    -sdk iphonesimulator \
    -derivedDataPath "${derived}" \
    CODE_SIGNING_ALLOWED=NO \
    CODE_SIGNING_REQUIRED=NO \
    CODE_SIGN_IDENTITY="" \
    DEVELOPMENT_TEAM="" \
    build >/dev/null

  local app="${derived}/Build/Products/${config}-iphonesimulator/MetalBench.app"
  if [[ ! -x "${app}/MetalBench" ]]; then
    echo "Error: assembled app binary missing at ${app}/MetalBench" >&2
    exit 1
  fi
  echo "Simulator app ready: ${app}"
}

build_device_app() {
  local config="$1"
  local config_lower="$(echo "${config}" | tr '[:upper:]' '[:lower:]')"
  gradle_link "IosArm64" "${config}"
  generate_xcodeproj

  local kexe="$(kexe_path "iosArm64" "${config_lower}")"
  if [[ ! -f "${kexe}" ]]; then
    echo "Error: expected executable not found at ${kexe}" >&2
    exit 1
  fi

  local derived="${OUT_DIR}/DerivedData-device"
  echo "Assembling UNSIGNED arm64 device .app (${config})..."
  CMP_BENCH_PREBUILT_EXEC="${kexe}" xcodebuild \
    -project "${XCODEPROJ}" \
    -scheme "MetalBench-Hybrid" \
    -configuration "${config}" \
    -destination "generic/platform=iOS" \
    -sdk iphoneos \
    -derivedDataPath "${derived}" \
    CODE_SIGNING_ALLOWED=NO \
    CODE_SIGNING_REQUIRED=NO \
    CODE_SIGN_IDENTITY="" \
    DEVELOPMENT_TEAM="" \
    build

  local app="${derived}/Build/Products/${config}-iphoneos/MetalBench.app"
  if [[ ! -x "${app}/MetalBench" ]]; then
    echo "Error: assembled unsigned device binary missing at ${app}/MetalBench" >&2
    exit 1
  fi
  echo "Unsigned arm64 device app ready: ${app}"
  file "${app}/MetalBench"
  /usr/libexec/PlistBuddy -c "Print :CADisableMinimumFrameDurationOnPhone" "${app}/Info.plist" >/dev/null && \
    echo "Info.plist CADisableMinimumFrameDurationOnPhone=$(/usr/libexec/PlistBuddy -c 'Print :CADisableMinimumFrameDurationOnPhone' "${app}/Info.plist")"
}

run_sim_mode() {
  local udid="$1"
  local app="$2"
  local mode="$3"
  local scenario="$4"
  local warmup_ms="$5"
  local duration_ms="$6"
  local interactive="$7"

  mkdir -p "${OUT_DIR}/logs"
  local log_file="${OUT_DIR}/logs/sim-${mode}-${scenario}.log"

  xcrun simctl terminate "${udid}" "${BUNDLE_ID}" >/dev/null 2>&1 || true
  xcrun simctl install "${udid}" "${app}"

  echo "=== Running MetalBench on simulator ${udid} | CMP_METAL_MODE=${mode} | scenario=${scenario} ==="
  local auto_exit="1"
  if [[ "${interactive}" == "1" ]]; then
    auto_exit="0"
  fi

  if [[ "${interactive}" == "1" ]]; then
    SIMCTL_CHILD_CMP_METAL_MODE="${mode}" \
    SIMCTL_CHILD_CMP_BENCH_SCENARIO="${scenario}" \
    SIMCTL_CHILD_CMP_BENCH_WARMUP_MS="${warmup_ms}" \
    SIMCTL_CHILD_CMP_BENCH_DURATION_MS="${duration_ms}" \
    SIMCTL_CHILD_CMP_BENCH_AUTOEXIT="0" \
      xcrun simctl launch "${udid}" "${BUNDLE_ID}"
    echo "Launched interactively on simulator ${udid}."
  else
    SIMCTL_CHILD_CMP_METAL_MODE="${mode}" \
    SIMCTL_CHILD_CMP_BENCH_SCENARIO="${scenario}" \
    SIMCTL_CHILD_CMP_BENCH_WARMUP_MS="${warmup_ms}" \
    SIMCTL_CHILD_CMP_BENCH_DURATION_MS="${duration_ms}" \
    SIMCTL_CHILD_CMP_BENCH_AUTOEXIT="${auto_exit}" \
      xcrun simctl launch --console "${udid}" "${BUNDLE_ID}" 2>&1 | tee "${log_file}" | grep --line-buffered "CMP11262_BENCH" || true
    xcrun simctl terminate "${udid}" "${BUNDLE_ID}" >/dev/null 2>&1 || true
    echo "Saved full log: ${log_file}"
    if ! grep -q "CMP11262_BENCH] SUMMARY" "${log_file}"; then
      echo "ERROR: No [CMP11262_BENCH] SUMMARY found in ${log_file}! Tail of log:" >&2
      tail -n 30 "${log_file}" >&2
      exit 1
    fi
  fi
}

cmd="${1:-}"
if [[ -z "${cmd}" ]]; then
  usage
  exit 1
fi
shift

case "${cmd}" in
  xcode)
    open_xcode="0"
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --open) open_xcode="1" ;;
        *) echo "Unknown flag: $1" >&2; exit 1 ;;
      esac
      shift
    done
    generate_xcodeproj
    if [[ "${open_xcode}" == "1" ]]; then
      open "${XCODEPROJ}"
    fi
    ;;

  build-sim)
    config="Debug"
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --config) config="$2"; shift ;;
        *) echo "Unknown flag: $1" >&2; exit 1 ;;
      esac
      shift
    done
    build_sim_app "${config}"
    ;;

  build-device)
    config="Release"
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --config) config="$2"; shift ;;
        *) echo "Unknown flag: $1" >&2; exit 1 ;;
      esac
      shift
    done
    build_device_app "${config}"
    ;;

  sim)
    mode="all"
    scenario="suite"
    udid=""
    config="Debug"
    warmup_ms="800"
    duration_ms="2500"
    interactive="0"
    skip_build="0"
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --mode) mode="$2"; shift ;;
        --scenario) scenario="$2"; shift ;;
        --udid) udid="$2"; shift ;;
        --config) config="$2"; shift ;;
        --warmup-ms) warmup_ms="$2"; shift ;;
        --duration-ms) duration_ms="$2"; shift ;;
        --interactive) interactive="1" ;;
        --skip-build) skip_build="1" ;;
        *) echo "Unknown flag: $1" >&2; exit 1 ;;
      esac
      shift
    done

    if [[ -z "${udid}" ]]; then
      if ! udid="$(detect_default_sim_udid)"; then
        echo "Error: no available iPhone simulator found; pass --udid <SIM_UDID> explicitly." >&2
        exit 1
      fi
    fi

    if [[ "${skip_build}" != "1" ]]; then
      build_sim_app "${config}"
    fi

    app="${OUT_DIR}/DerivedData-sim/Build/Products/${config}-iphonesimulator/MetalBench.app"
    xcrun simctl boot "${udid}" >/dev/null 2>&1 || true
    xcrun simctl bootstatus "${udid}" -b

    if [[ "${mode}" == "all" ]]; then
      for m in hybrid surface legacy; do
        run_sim_mode "${udid}" "${app}" "${m}" "${scenario}" "${warmup_ms}" "${duration_ms}" "${interactive}"
      done
      if [[ "${interactive}" != "1" ]]; then
        echo ""
        echo "=== Side-by-side summary (${scenario}) ==="
        for m in hybrid surface legacy; do
          grep "CMP11262_BENCH] SUMMARY" "${OUT_DIR}/logs/sim-${m}-${scenario}.log" \
            | sed 's/.*\[CMP11262_BENCH\] SUMMARY /  /' || true
        done
      fi
    else
      run_sim_mode "${udid}" "${app}" "${mode}" "${scenario}" "${warmup_ms}" "${duration_ms}" "${interactive}"
    fi
    ;;

  *)
    usage
    exit 1
    ;;
esac
