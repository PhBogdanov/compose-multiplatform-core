# CMP-11262 · Hybrid Metal

[Задача и исходное предложение](https://youtrack.jetbrains.com/issue/CMP-11262#focus=Comments-27-14820659.0-0) · [Результаты тестов и замеров](tests.txt) · [Бенчмарк-приложение](bench)

Ветка с кодом рендера — `codex/CMP-11262-ios-hybrid-metal`, коммит `c5d4d5867f9` на базе `jb-main` (`6296e8bcba1`, 17 файлов; строго opt-in через `CMP_METAL_MODE=hybrid` при `parallelRendering = true`, без публичного API и с полной изоляцией штатных `Surface` и `Legacy`). Ветка `codex/CMP-11262-hybrid-validation` базируется на `c5d4d5867f9` и добавляет только папку `CMP-11262/` (`bench/`, `bfs/`, `analyze_traces.py`, `additional-tests-jb-main-6296e8bc.patch`). Для PR в JetBrains нужна только ветка рендера.

## Что реализовано

Режим выбирается через `MetalRenderingMode` (`metalRenderingModeOverride` в тестах и кешированный `CMP_METAL_MODE`: `hybrid`, `surface` или `legacy`; без переменной сохраняется штатный выбор, и во всех режимах учитывается `parallelRendering = false`).

- **Асинхронный путь для чистого Compose:** кадр кодируется в фоновой очереди `HybridRenderingDispatchQueue` и выводится через `CAMetalLayer` с `presentsWithTransaction = false` и `opaque = true`. Ограничение `MAX_INFLIGHT_ASYNC_FRAMES = 2` через `NSCondition` не даёт фоновой очереди уходить в блокирующий `nextDrawable()`, а свежий кадр подменяет устаревший после получения буфера.
- **Синхронный путь для `UIKitView`, ресайза и повторного показа слоёв:** при активном UIKit-интеропе, синхронной отрисовке или повторном присоединении `ComposeLayersViewController` / контейнера с `needsRedraw` `HybridMetalRedrawer` дожидается завершения GPU-буферов (`addCompletedHandler`), переключает `presentsWithTransaction = true`, делает слой прозрачным до получения буфера и применяет `InteropSyncTransaction` после `presentDrawable`. `presentsWithTransaction` остаётся `true` в простое и возвращается в `false` на следующем чисто Compose-кадре (без преждевременного переключения до VSync). При `MTLCommandBufferStatusError` после `waitUntilScheduled()` презентация и `InteropSyncTransaction` пропускаются с постановкой `needsRedraw`/`needsContextReset` и повтором; ошибка в `addCompletedHandler` также инициирует асинхронное восстановление.
- **Фон, повторы и освобождение ресурсов:** `submitLock -> stateCondition` сериализует всю async-кодировку и отправку Metal-команд против `setInBackground(true)` и `setAttachedToWindow(false)` (с инкрементом `cancelGeneration` и сбросом ожидающего `AsyncFrame`, чтобы быстрый `detach + reattach` с тем же размером никогда не коммитил отменённый кадр; отсоединённые `Hybrid`-вью дренятся в фоне через `lastWindowScene`, а `Surface`/`Legacy` сохраняют штатный синхронный drain при `detach`), поэтому в фоне не записываются и не коммитятся GPU-команды, а закрытие грязного `GpuContext` (`~GrDirectContext()`) в фоне откладывается до `PendingForegroundContextDisposal` на входе в foreground. При `nextDrawable() == nil` и ошибках `MTLCommandBufferStatusError` (включая позднюю ошибку после `waitUntilScheduled()`) запускается отменяемый `NSTimer` с ограниченным экспоненциальным backoff (до 5 попыток `32..500 мс`, с сохранением `pendingSyncRetry` для sync-кадров, без бесконечного сброса `retryCount` на невыполненных interop-обновлениях). Вне окна swapchain-буферы сжимаются через 500 мс (или по memory warning с одиночным барьером, а при таймауте ожидания длинного GPU-буфера — одним отложенным повтором по завершении последнего in-flight буфера) до `drawableSize = 1×1`, при этом `GpuContext` остаётся тёплым до `didReceiveMemoryWarning` вне окна или `dispose()`.
- **Масштаб экрана, `0×0`/sub-pixel и `framebufferOnly = false`:** `HybridMetalView` привязывает масштаб `contentScaleFactor`/`contentsScale` строго к `window.screen.scale` синхронно с `WindowContext` и `ComposeSceneMediator` (без неявных анимаций Core Animation и без рассинхрона при `traitOverrides.setDisplayScale`), корректно сбрасывает `drawableSize` при пустых/sub-pixel границах и использует общий `CachedMetalCommandQueue` (вместе с `LegacyMetalRedrawer` и `SurfaceMetalRedrawer`). При `framebufferOnly = false` Skia Ganesh корректно рендерит `Modifier.blur` и прямые dst-read бленды (`BlendMode.Difference`/`Overlay`/`ColorBurn`), не мешая аппаратному Direct-to-Display на физическом iPhone 13 Pro (`600/600`, 100.0%).

## Аппаратные замеры на iPhone 13 Pro (120 Hz ProMotion, iOS 26.6.2, коммит `c5d4d5867f9`)

Release-сборка `MetalBench` на `c5d4d5867f9`, Instruments (`Metal System Trace` + `Animation Hitches`, единое окно `[0.5s, 5.5s)` во всех таблицах, тепловое состояние `Nominal` во всех 16 прогонах, `framebufferOnly = false`):

| Сценарий / метрика (`[0.5s, 5.5s)`) | `hybrid` (`CAMetalLayer`) | `surface` (`CMPMetalLayer`) | `legacy` (`CAMetalLayer`) | Разница (`hybrid` vs `surface`) |
| --- | --- | --- | --- | --- |
| **`pure` · Direct to Display** | **100.0% (`600/600`, `0` >12ms)** | 0.0% (`0/597`) | 100.0% (`596/596`, `4` >12ms) | Аппаратный Direct Scanout работает с `framebufferOnly = false` |
| **`pure` · Frame Lifetime (med)** | **8.71 ms** (`hitches = 0`, `0` CA updates) | 25.02 ms (`hitches = 1`, `600` CA updates) | — | **`-16.31 ms` (`-2 кадра` при 120 Hz)** |
| **`pure` · `swap - gen` / `swap.delay` (med)** | **7.97 ms / 6.50 ms** (`CPU→Display` **14.22 ms**) | 16.28 ms / 14.05 ms (`CPU→Display` `<sentinel/>` в 596/597) | 7.67 ms / 6.29 ms (`CPU→Display` 15.56 ms) | **`-8.31 ms` `swap - gen`** (`-1.34 ms` `CPU→Display` vs `legacy`) |
| **`pure` · GPU на кадр (avg / med)** | **0.38 ms / 0.36 ms** | 1.43 ms / 1.43 ms | — | **`-75%` нагрузки GPU на кадр** |
| **`pure` · 5 с `Vertex + Fragment` GPU (app + `BB`)** | **888 ms** (`825` + **`63`**) | 1839 ms (`965` + **`874`**) | 883 ms (`816` + `66`) | **`-52%` суммарно, в `14.0×` меньше GPU в `backboardd`** |
| **`pure` · `nextDrawable` wait** | **`0` на Main** (`20×` BG, med `0.08 ms`, max `0.23 ms`) | `0` (`IOSurface`) | **`598×` на Main** (med `4.82 ms`, max `14.66 ms`) | Main-поток не блокируется (`2.94 с` простоев UI в `legacy` убраны) |
| **`impulse` · Direct / CPU→Display (`n=18`)** | **100% (`18/18`)**, **12.78 ms**, GPU **19.5 ms** | 0% (`0/19`), 29.09 ms, GPU 41.6 ms (`23.3 ms` BB) | 100% (`18/18`), 13.03 ms, GPU 19.5 ms | **`-16.31 ms` (`-2.0 кадра`), `-53%` GPU** |
| **`interop` · Frame Lifetime / GPU** | **25.02 ms**, GPU **1.11 ms**, update `3.38 ms`, `0` hitches | 25.02 ms, GPU 1.48 ms, update `2.77 ms`, `1` hitch | Несинхронный `pwt=false` при динамическом mount | Синхронизация в `CATransaction` (`-25%` GPU на кадр) |
| **`toggle` · Direct Scanout & переходы** | **46.8% (`275/588`)**, `True ↔ False` каждые 750 мс, GPU `1196 ms` | 0.0% Direct | Разрывы при динамическом mount | Чистый возврат в Direct Scanout после unmount |
| **`heavy24` (`24×` fullscreen `blur`, `> 8.33 ms` GPU/кадр, `Nominal`)** | `346` кадров (`~69 fps`, `100%` Direct), `swap - gen` **8.37 ms** (`346/346`), CPU→Display **23.92 ms** (`346/346`), GPU **3084 ms** (`21 ms` BB), **`0` Main waits** | **`444` кадра (`~89 fps`, `0%` Direct)**, `swap - gen` 16.45 ms (`443/444`; частичный CPU→Display 39.62 ms на `108/444`), GPU 4659 ms (`430 ms` BB) | `359` кадров (`~72 fps`, `100%` Direct), `swap - gen` 11.51 ms (`359/359`), CPU→Display 24.32 ms, **`365×` Main waits** (max `62.5 ms`) | Размен при перегрузе GPU: `-22%` FPS против **`-8.08 ms` `swap - gen` (`443/444` vs `346/346`) и `-34%` GPU** |
| **`I3` · Фон и блокировка на реальном ядре iOS 26.6.2** | Многократные свайпы на рабочий стол (`pure` + `toggle`) и lock/unlock на 120 Гц (+ прод KMP-приложение): **0 крашей `gpus_ReturnNotPermittedKillClient`** | — | — | Тот же процесс выживает и сразу возвращается на 120 Гц |

## Проверки на `c5d4d5867f9` (23 декабря 2026 года)

iOS Simulator 26.5 (`iPhone 17` / `iPhone 17 Pro`, arm64, `IPHONEOS_DEPLOYMENT_TARGET=15.0`, строго 1 попытка на тест — без скрытых ретраев).

| Проверка | `hybrid` | `surface` | `legacy` |
| --- | --- | --- | --- |
| Формальная BFS-модель (`CMP-11262/bfs/`, `I1`–`I8`, `M01`–`M52`, 0 усечений) | 59 моделей, 101 713 состояний, 194 234 перехода, 0 нарушений, 18/18 мутаций пойманы | — | — |
| Default CI Mode (без `CMP_METAL_MODE`, `HybridMetalRedrawerStressTest` 24 + `LayersRenderingTest` 5) | 29/29 | — | — |
| `CMPUIKitUtils` XCTests (ObjC/Swift) | 51/51 | 51/51 | 51/51 |
| `:compose:ui:ui:iosSimulatorArm64Test` + `klibApiCheck` (`ui`, `ui-uikit`) | 293/293 + PASS | — | — |
| Базовая 3-режимная матрица `uikitInstrumentedTest` (`Stress`, `Layers`, `Interop`, `MemoryLeaks`, `ZeroSize`, `Scroll`, `Launch` и др.) | 103/103* | 103/103* | 103/103* |
| `MTL_DEBUG_LAYER=1` (+ `MTL_DEBUG_LAYER_VALIDATE_LOAD_ACTIONS=1`) | 57/57 (0 Metal-ошибок) | — | — |
| 5× soak (`Stress` + `Layers` + `Interop`, 0 флейков) | 185/185 (`37 × 5`) | — | — |
| Диагностические fault-injection + cold-review тесты (`additional-tests-jb-main-6296e8bc.patch`, вкл. `HybridColdReviewTest` 5/5) | 73/73 | — | — |
| Полный прогон `uikitInstrumentedTest` (все 15 пакетов, подтверждён на `e5d3cd02b15`) | 758/758 runnable** | — | — |
| Компиляция `iosArm64` + безподписная Release-сборка `MetalBench.app` (`CODE_SIGNING_ALLOWED=NO`) | OK (`Mach-O arm64`) | OK | OK |

\* В `HybridMetalRedrawerStressTest` и `testDialogDrawsAfterMemoryWarningReleasedHybridLayersView` режим фиксируется через `metalRenderingModeOverride` (23 теста на `Hybrid`, 1 тест `testSurfaceDetachmentResolvesPendingFrameImmediately` на `Surface`), остальные 79 тестов исполняются в выбранном `CMP_METAL_MODE`.
\*\* Один тест в upstream пропущен (`skipped`); единичный таймаут буфера обмена симулятора в `SelectionContainerInteractionTest.testSelectionContainer_CopyCopiesExactSelectedText` прошёл 3/3 на `hybrid`, 1/1 на `surface` и 1/1 на `legacy`.

## Бенчмарк-приложение (`CMP-11262/bench`)

Приложение собирается без правок вне `CMP-11262/bench/` через Gradle init-скрипт `include-bench.init.gradle` и включает 5 детерминированных сценариев с прогревом, HUD поверх Compose (без дополнительных UIKit-слоёв) и структурированными логами `[CMP11262_BENCH]` через `NSLog`:

1. **`Pure 120Hz` (`pure`)** — высококонтрастная полоса, чередование чётных/нечётных кадров, 16-шаговая шкала, счётчик кадров и 8 анимированных карточек; проверяет путь чистого Compose (`CAMetalLayer`, `pwt=false`, `opaque=true`).
2. **`1-Frame` (`impulse`)** — изолированные 1-кадровые обновления в простое (авто каждые 280 мс и ручная кнопка `+1`), без фоновых анимаций и таймеров HUD, для прямого отлова пропущенных одиночных кадров.
3. **`UIKit Sync` (`interop`)** — `UIKitView` с центральной белой линией и счётчиком `U#N`, синхронно двигающийся между двумя полосами Compose (`C#N`); любой рассинхрон на 1 кадр рвёт вертикальную линию.
4. **`Toggle` (`toggle`)** — периодическое добавление и удаление `UIKitView` поверх непрерывной анимации Compose; проверяет переключение `pwt`/`opaque` в обе стороны и возврат на async-путь.
5. **`Touch` (`touch`)** — перекрестие и горизонтальная полоса за пальцем без сглаживания, призрак прошлого кадра и замер `touch_to_draw` (`CACurrentMediaTime`) для съёмки 240 fps на физическом iPhone.
6. **`Heavy GPU` (`heavy`, вне авто-`suite`)** — настраиваемая стопка полноэкранных `Modifier.blur(18..30.dp)` (`8/16/24/36/48`), радиальных градиентов и прямых dst-read `BlendMode.Difference`/`Overlay` с опциональным `UIKitView`-переключателем.
7. **`VRAM` (`vram`, вне авто-`suite`)** — автоматическая проверка `phys_footprint` (`task_vm_info`) при уходе off-window (>500 мс), 20 циклах `Dialog` (`ComposeLayersViewController`) и `UIApplicationDidReceiveMemoryWarningNotification`.
8. **`Real UI` (`realui`, вне авто-`suite`)** — интерактивный стенд для физического iPhone: `BasicTextField` + клавиатура (`imePadding`), поворот `portrait ↔ landscape`, `Dialog`, `Popup`, нативный `UINavigationController` со свайпом назад, `UIActivityViewController` (Share Sheet) и проверка 60 Гц (Low Power Mode).

### Результаты Release-прогона на симуляторе (`iPhone 17`, iOS 26.5)

Прогрев 1000 мс + замер 3000 мс на сценарий (`run-bench.sh sim --mode all --scenario suite --config Release`).

| Сценарий | `hybrid` (`CAMetalLayer`) | `surface` (`CMPMetalLayer`) | `legacy` (`CAMetalLayer`) |
| --- | --- | --- | --- |
| `pure` | 60.0 fps, avg 16.67 / p99 17.46 ms, drop 0, `pwt=false`, `opq=true`, async 180/180 | 60.0 fps, avg 16.67 / p99 18.99 ms, drop 0, `opq=true`, surface 180 | 60.0 fps, avg 16.67 / p99 17.39 ms, drop 0, `pwt=false`, `opq=true`, async 180/180 |
| `impulse` | 60.0 fps, drop 0, impulses **11/11** (`missed=0`), avg draw 10.08 ms | 60.0 fps, drop 0, impulses **11/11** (`missed=0`), avg draw 9.92 ms | 60.0 fps, drop 0, impulses **11/11** (`missed=0`), avg draw 10.24 ms |
| `interop` | 60.0 fps, p99 17.10 ms, drop 0, sync 180/180, `pwt=true` 20/20, `opq=false` 20/20 | 60.0 fps, p99 17.23 ms, drop 0, surface 180, `opq=false` 20/20 | 60.0 fps, p99 16.90 ms, drop 0, sync 180/180, `pwt=true` 20/20, `opq=false` 20/20 |
| `toggle` | 59.7 fps, drop 1, async 87 / sync 92, mount `pwt=T/opq=F` 2/2, unmount `pwt=F/opq=T` 2/2 | 60.0 fps, drop 0, surface 180, mount `opq=F` 2/2, unmount `opq=T` 2/2 | 60.0 fps, drop 0, async 175 / sync 5, mount `pwt=F/opq=F` 2/2, unmount `pwt=F/opq=T` 2/2 |
| `touch` | 60.0 fps, drop 0, async 180/180, `touch_to_draw` avg 1.04 / p95 1.62 ms | 60.0 fps, drop 0, surface 180, `touch_to_draw` avg 1.00 / p95 1.54 ms | 60.0 fps, drop 0, async 180/180, `touch_to_draw` avg 0.89 / p95 1.68 ms |

## Запуск бенчмарка и профилирование на физическом 120 Hz iPhone

### 1. Симулятор (все три режима автоматически)

```sh
CMP-11262/bench/run-bench.sh sim --mode all --scenario suite --config Release
```

Скрипт автоматически выбирает загруженный или доступный симулятор `iPhone` (при необходимости можно передать `--udid <SIM_UDID>`). Отдельный интерактивный режим: `CMP-11262/bench/run-bench.sh sim --mode hybrid --scenario pure --interactive`.

### 2. Безподписная сборка `arm64` для устройства (проверка компоновки)

```sh
CMP-11262/bench/run-bench.sh build-device --config Release
```

Собирает `out/cmp11262-bench/DerivedData-device/Build/Products/Release-iphoneos/MetalBench.app` с `CODE_SIGNING_ALLOWED=NO` (без регистрации в Apple Developer).

### 3. Профилирование на физическом iPhone с ProMotion 120 Hz (Xcode + Instruments)

Симулятор не воспроизводит 120 Hz ProMotion, аппаратный direct scanout и реальную задержку «стекло-к-стеклу». Чтобы воспроизвести аппаратные замеры:

1. Сгенерировать и открыть Xcode-проект (лежит в `out/cmp11262-bench/MetalBench.xcodeproj`, рабочее дерево git остаётся чистым):
   ```sh
   CMP-11262/bench/run-bench.sh xcode --open
   ```
2. В Xcode выбрать таргет `MetalBench` → **Signing & Capabilities** → указать свою локальную Team (Bundle ID можно сменить при необходимости).
3. Подключить физический iPhone 13 Pro / 14 Pro / 15 Pro / 16 Pro / 17 Pro по кабелю. В верхнем тулбаре доступны три готовые схемы с преднастроенным `CMP_METAL_MODE` (конфигурация `Profile` уже настроена на `Release`):
   - `MetalBench-Hybrid` (`CMP_METAL_MODE=hybrid`)
   - `MetalBench-Surface` (`CMP_METAL_MODE=surface`)
   - `MetalBench-Legacy` (`CMP_METAL_MODE=legacy`)
4. Нажать **Product → Profile (`Cmd+I`)** и снять по очереди три режима на сценариях `Pure 120Hz`, `1-Frame`, `UIKit Sync`, `Toggle`:
   - **Instruments → Metal System Trace** (+ **Points of Interest** — приложение включает `enableTraceOSLog()`, поэтому в трассе видны знаки `HybridMetalRedrawer:draw`, `pictureRecording`, `nextDrawable`, `encodeAndPresent`, `waitTransaction`): сравнить `Direct to Display`, `CPU to Display Latency`, `surface-swap delay` и суммарные `metal-gpu-intervals`.
   - **Instruments → Animation Hitches / Core Animation**: сравнить `Frame Lifetime`, `Frame Wait`, `GPU` и `Hitches` в `Pure 120Hz` и `UIKit Sync`.
   - **Стекло-к-стеклу (240 fps камера):** открыть вкладку `Touch`, нажать `Min HUD`, снять быстрое движение пальца вверх-вниз на камеру 240 fps во всех трёх схемах и посчитать число кадров (шаг 4.17 мс) между касанием и голубой полосой под пальцем; на `UIKit Sync` проверить на стоп-кадрах 240 fps, что белая вертикальная линия остаётся прямой и `C#N == U#N`.

## Воспроизведение диагностических тестов

Патч [additional-tests-jb-main-6296e8bc.patch](additional-tests-jb-main-6296e8bc.patch) применяется чисто поверх `c5d4d5867f9` и добавляет локальные fault-injection и cold-review проверки (`73/73`). Рядом лежат BFS-чекер (`CMP-11262/bfs/{model_check_hybrid_metal.py,verify_mutations.py}`) и анализатор трасс (`CMP-11262/analyze_traces.py` с единым окном `[0.5s, 5.5s)`):

```sh
git apply --check CMP-11262/additional-tests-jb-main-6296e8bc.patch
git apply CMP-11262/additional-tests-jb-main-6296e8bc.patch
./gradlew --console=plain --no-scan :compose:ui:ui:compileInstrumentedTestKotlinIosSimulatorArm64
```

Фильтр схемы `Launcher` для диагностического прогона (`71/71`):

```text
CMP_METAL_MODE=hybrid
KotlinNativeTestArgs=--ktest_filter=*HybridColdReviewTest*:*HybridMetalRedrawerStressTest*:*HybridMetalDiagnosticAdversarialTest*:*InteropRenderingTest*:*InteropInsidePopupsTest*:*LayersRenderingTest*:*MemoryLeaksTest*:*HybridMetalReviewTest*:*HybridMetalScreenReviewTest*
```

Для версии 1.13.0 в этой папке сохранены исторические патчи [hybrid-metal-v1.13.0.patch](hybrid-metal-v1.13.0.patch), [hybrid-metal-v1.13.0-update.patch](hybrid-metal-v1.13.0-update.patch) и [additional-tests-v1.13.0.patch](additional-tests-v1.13.0.patch).
