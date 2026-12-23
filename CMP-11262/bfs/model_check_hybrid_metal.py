#!/usr/bin/env python3
"""
Faithful Python BFS State-Space Model Checker ("TLA+ для бедных")
for CMP-11262 Hybrid Metal — Carbon Fix Commit 52781034039
(codex/CMP-11262-ios-hybrid-metal, parent fa29f3b317c).

Literally models EVERY state transition of 52781034039:
  - HybridMetalRedrawer.ios.kt (L1-L1145)
  - HybridMetalView.ios.kt (L1-L305)
  - ComposeContainerView.ios.kt (L1-L376)
  - ComposeLayersViewController.ios.kt (L1-L433)
  - MetalRedrawer.ios.kt (L1-L337)
  - CMPMetalDrawablesHandler.m

Key Carbon-fix behaviors explicitly modeled:
  1. #64 P0 #1: Skia `~GrDirectContext()` flushing unflushed GrOpsTasks on `context.close()`
     -> models `context_dirty` + `dirty_drawable_released` so any close of a dirty context
     in background triggers I3 (SIGKILL) and any close after releasing its target drawable
     triggers I8 (write-after-release into recycled CAMetalDrawable)!
     Models widened `submitLock` across async `resetContextIfNeededWithNoInflight()` ->
     `makeMetalTexture` -> `getOrCreateContext()` -> `makeSurface` -> `drawPicture` ->
     `submit` -> `commit`, `isInBackground` guards on `resetContextIfNeededWithNoInflight()`
     & `releaseRenderingResources()`, and `PendingForegroundContextDisposal`.
  2. #62 P0 #1: `setAttachedToWindow(false)` under `submitLock`, and `ComposeContainerView`
     `lastWindowScene` fallback so detached views still receive scene background notifications
     and run `setInBackground(true)` + `awaitRenderingCompletion()`.
  3. #63 P0 #1: `MetalRedrawer.onDraw` `hasNewDrawInvalidation` separating `scene.hasPendingDraw`
     from `interopContainer.hasPendingFrameSynchronizedUpdates` + `MAX_RETRY_COUNT = 5`.
  4. #62 P1 #2: Removal of `scheduleDeferredDisablePresentsWithTransaction`: `presentsWithTransaction`
     NEVER flips to false before VSync/next pure-Compose draw (I5a), and cleanly returns to
     false on the next pure-Compose async draw (I5b).
  5. #62 P1 #3: Synchronous draw on re-attach (`ComposeLayersViewController.show()` and
     `ComposeContainerView.didMoveToWindow()` with `!inBackground && needsRedraw`) +
     cancellable 500ms off-window 1x1 VRAM purge timer + memory-warning purge.
  6. #62 P1 #4: `MTLCommandBufferStatusError` after `waitUntilScheduled()`, after
     `waitUntilCompleted()`, and in `addCompletedHandler` (BOTH scheduled-first and
     completed-before-scheduled orderings!) + `scheduleErrorRecoveryRetry` +
     `lastHandledErrorFrameId` + `retryCount = 0` only on clean GPU completion.
  7. #62 P1 #5: `traitCollectionDidChange` scale sync without `didMoveToWindow`.
  8. #63 P1 #4: `ComposeLayersViewController.detach()` (`if (transaction.hasPendingActions)`)
     and `retrieveAndMergeInteropTransactions()` computing `isInteropActive` solely from
     active layers.
  9. #64 P2 #3: Re-entrant `dispose()` during `draw(canvas)` (`isPictureRecorderCloseDeferred`)
     and during `transaction.performTransaction()`.
 10. #63 P1 #3 / #62 P2 #6 / #64 P2 #5: Sub-pixel & 0x0 bounds (`isEmptyBounds`,
     `hasValidDrawableSize`, 1x1 purge, `render()` draining `recordPicture(0f, 0f)` & interop
     without touching Metal, `ComposeZeroSizeContainerTest`).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple


# ---------------------------------------------------------------------------
# Constants matching HybridMetalRedrawer.ios.kt:1077-1081
# ---------------------------------------------------------------------------

MAX_DRAWABLES = 3
MAX_INFLIGHT_ASYNC_FRAMES = 2
MAX_RETRY_COUNT = 5

# RenderQueue worker PCs
RQ_IDLE = "RQ_IDLE"
RQ_WAIT_GATE = "RQ_WAIT_GATE"
RQ_POPPED = "RQ_POPPED"
RQ_BEFORE_NEXT_DRAWABLE = "RQ_BEFORE_ND"
RQ_IN_NEXT_DRAWABLE_BLOCKED = "RQ_ND_BLOCKED"
RQ_AFTER_NEXT_DRAWABLE = "RQ_AFTER_ND"
RQ_HANDOFF_ENCODE = "RQ_HANDOFF_ENCODE"
RQ_BEFORE_SUBMIT_LOCK = "RQ_BEFORE_SLOCK"
RQ_IN_SUBMIT_LOCK_ENCODE = "RQ_IN_SLOCK_ENCODE"
RQ_IN_SUBMIT_LOCK_COMMIT = "RQ_IN_SLOCK_COMMIT"
RQ_REDISPATCH_PENDING = "RQ_REDISPATCH"

# Main-thread blocked states
MT_IDLE = "MT_IDLE"
MT_WAIT_SUBMIT_LOCK_BG = "MT_WAIT_SLOCK_BG"
MT_WAIT_SUBMIT_LOCK_DETACH = "MT_WAIT_SLOCK_DETACH"
MT_WAIT_BARRIER_SYNC_DRAW = "MT_WAIT_BARRIER_SYNC"
MT_WAIT_BARRIER_BG = "MT_WAIT_BARRIER_BG"
MT_WAIT_BARRIER_RELEASE = "MT_WAIT_BARRIER_RELEASE"
MT_WAIT_BARRIER_OFFWIN_PURGE = "MT_WAIT_BARRIER_OFFWIN_PURGE"
MT_WAIT_BARRIER_MEMWARN_PURGE = "MT_WAIT_BARRIER_MEMWARN_PURGE"
MT_WAIT_BARRIER_DISPOSE = "MT_WAIT_BARRIER_DISPOSE"

MT_WAIT_INFLIGHT_SYNC = "MT_WAIT_INFLIGHT_SYNC"
MT_WAIT_INFLIGHT_SYNC_RESET = "MT_WAIT_INFLIGHT_SYNC_RESET"
MT_WAIT_INFLIGHT_BG = "MT_WAIT_INFLIGHT_BG"
MT_WAIT_INFLIGHT_RELEASE = "MT_WAIT_INFLIGHT_RELEASE"
MT_WAIT_INFLIGHT_OFFWIN_PURGE = "MT_WAIT_INFLIGHT_OFFWIN_PURGE"
MT_WAIT_INFLIGHT_MEMWARN_PURGE = "MT_WAIT_INFLIGHT_MEMWARN_PURGE"
MT_WAIT_INFLIGHT_DISPOSE = "MT_WAIT_INFLIGHT_DISPOSE"
MT_DISPOSE_FINALIZE_LOCK = "MT_DISPOSE_FINALIZE_LOCK"


@dataclass(frozen=True)
class ScenarioConfig:
    name: str
    description: str
    # Initial conditions
    initial_needs_sync_draw: bool = False
    initial_attached: bool = True
    initial_in_bg: bool = False
    initial_bounds_size: int = 2     # 0=empty, -1=subpixel(!CGRectIsEmpty, 0px), >=2=normal (>1px)
    initial_scale: int = 1
    initial_can_be_opaque: bool = True
    initial_interop_mounted: bool = False
    initial_forced_pwt_anim: bool = False
    # Event budgets
    scene_invalidations: int = 0
    post_idle_pure_compose_frame: bool = False  # Inject 1 pure-Compose frame after initial/unmount/anim settles to test I5b
    sync_draw_requests: int = 0
    interop_toggle_ops: Tuple[str, ...] = ()
    allow_background_cycle: int = 0
    allow_bg_stay: int = 0                      # Enter background and stay (e.g. dispose-in-bg / detached-bg tests)
    allow_bg_invalidation: bool = False
    allow_detach_reattach: int = 0
    allow_detach_stay: int = 0                  # Detach and stay detached (e.g. #62 P0 #1 detached + bg)
    allow_detach_while_bg_same_scene: bool = False
    allow_scale_change_on_attach: bool = False
    allow_trait_scale_change: int = 0           # #62 P1 #5 Stage Manager traitCollectionDidChange
    allow_resize_ops: int = 0
    allow_zero_bounds_pulse: int = 0
    allow_zero_bounds_stay: int = 0
    allow_subpixel_bounds_pulse: int = 0        # #63 P1 #3 sub-pixel 0.1pt bounds
    allow_zero_bounds_with_invalidation: bool = False
    allow_offwindow_purge_timer: bool = False   # #62 P1 #3 500ms off-window 1x1 purge timer
    allow_memory_warning: int = 0
    allow_dispose: int = 0
    allow_reentrant_dispose_in_draw: int = 0    # #64 P2 #3 re-entrant dispose() during draw(canvas)
    allow_reentrant_dispose_in_draw_throw: int = 0
    allow_reentrant_dispose_in_tx: int = 0
    # Detached interop layer scenario (#63 P1 #4)
    detached_interop_layer_mode: str = ""       # "" | "pending_actions" | "no_pending_actions"
    # Scoped fault injection budgets
    nil_drawable_budget: int = 0
    max_nil_per_scene_ver: int = 5
    permanent_nil_drawable: bool = False        # #63 P0 #1 infinite retry termination test!
    null_cb_budget: int = 0
    null_surface_budget: int = 0
    wait_timeout_budget: int = 0
    allow_sync_completed_in_commit: bool = False
    # MTLCommandBufferStatusError budgets (#62 P1 #4)
    tx_scheduled_error_budget: int = 0          # Transacted CB fails at waitUntilScheduled()
    tx_completed_error_budget: int = 0          # Transacted CB fails AFTER present (at waitUntilCompleted / completedHandler)
    async_completed_error_budget: int = 0       # Async CB fails in addCompletedHandler
    allow_completed_before_scheduled_on_error: bool = False  # Explore Metal driver reordering on error!
    skip_scheduled_on_error: bool = False                    # Explore Metal skipping scheduledHandler on error!
    allow_draw_exception: int = 0
    allow_next_drawable_exc_tx: int = 0
    allow_encode_exception_transacted: int = 0
    allow_post_commit_exc_tx: int = 0
    allow_encode_exception_async: int = 0
    allow_submit_exception_async: int = 0
    fault_only_before_ver: Optional[int] = None
    allow_interop_tx_exception: int = 0
    # Invariant flags
    check_invariants: Tuple[str, ...] = ("I1", "I2", "I3", "I4", "I5", "I6", "I7", "I8")
    check_barrier_nd_stall_i4: bool = False
    check_retry_sync_preservation_i6: bool = False
    check_retry_termination_i1: bool = False    # #63 P0 #1: verify retryCount <= MAX_RETRY_COUNT and loop terminates!
    check_no_stale_reattach_flash: bool = False # #62 P1 #3: re-attach with needsRedraw presents transacted!
    m12_fresh_after_max_retries: bool = False
    max_states: int = 250_000


@dataclass(frozen=True)
class State:
    # --- Scene & UIKit Host ---
    scene_ver: int
    needs_compose_draw: bool          # scene.hasPendingDraw (cleared by draw(canvas))
    scene_in_foreground: bool
    bg_suspended: bool                # True AFTER didEnterBackground returned (Apple forbids ALL GPU submit/exec!)
    attached: bool
    has_last_window_scene: bool       # ComposeContainerView.lastWindowScene (retained across detach!)
    superlayer_present: bool
    bounds_size: int                  # 0 = CGRectEmpty, -1 = sub-pixel (!CGRectEmpty, 0px), >=2 = normal
    scale: int
    ca_needs_display: bool
    ccv_is_display_requested: bool
    ccv_needs_sync_draw: bool
    ccv_needs_disable_pwt: bool
    pending_sync_retry_expected: bool
    reattach_needs_sync_check: bool   # #62 P1 #3: tracks expected sync draw after detach+needsRedraw reattach

    # --- Interop Container ---
    interop_mounted: bool
    interop_pending_actions: int      # interopContainer.hasPendingFrameSynchronizedUpdates!
    interop_pending_view_only: bool
    interop_tx_is_active: bool
    interop_tx_applied_ver: int
    interop_step_idx: int
    # #63 P1 #4 ComposeLayersViewController multi-layer interop state
    detached_layer_phase: int         # 0=idle, 1=layer2 mounted, 2=layer2 detached (layer1 remains), 3=done
    removed_layers_tx_pending: bool
    removed_layers_tx_interop_active: bool

    # --- CAMetalLayer properties ---
    layer_drawable_px: int
    layer_pwt: bool
    layer_opaque: bool
    layer_fb_only: bool
    # #62 P1 #2: True while a transacted wait=False CB is still uncompleted on GPU (no premature PWT flip!)
    tx_latch_pending: bool

    # --- HybridMetalView ---
    view_is_disposed: bool
    view_has_valid_drawable_size: bool
    offwindow_purge_timer_active: bool
    mem_listener_active: bool

    # --- Locks ---
    submit_lock_owner: Optional[str]

    # --- HybridMetalRedrawer stateCondition-protected fields ---
    next_frame_slot: Optional[Tuple[int, int, int, int, int, int]]
    is_render_loop_scheduled: bool
    inflight_cbs: int
    is_attached_to_window: bool
    is_in_background: bool
    is_barrier_active: bool
    is_disposed: bool
    needs_redraw_flag: bool
    needs_context_reset: bool
    retry_count: int
    pending_deferred_dispose_ctx: bool
    pending_deferred_dispose_queue: bool

    # --- HybridMetalRedrawer main-thread / atomic fields ---
    dispose_barrier_completed: bool
    dispose_saved_ctx: bool
    dispose_saved_ctx_dirty: bool
    is_draw_recursive_call: bool
    is_pic_recorder_close_deferred: bool
    is_empty_bounds: bool
    is_interop_active: bool
    can_be_opaque: bool
    is_forced_pwt: bool
    current_pwt: bool
    latest_req_fid: int
    last_handled_error_fid: int
    highest_res_fid: int
    size_gen: int
    cancel_gen: int
    has_gpu_context_flag: bool
    is_retry_draw_scheduled: bool
    pending_sync_retry: bool
    pending_retry_timer: Optional[int]
    context_alive: bool
    context_dirty: bool                # True iff Skia GrDrawingManager has unflushed GrOpsTasks!
    dirty_drawable_released: bool      # True iff dirty GrOpsTasks target a CAMetalDrawable already released to pool!
    pic_recorder_open: bool
    inflight_group_count: int
    queue_release_count: int
    # PendingForegroundContextDisposal queue entries: Tuple[(ctx_dirty, dirty_drw_rel)]
    pending_fg_disposals: Tuple[Tuple[bool, bool], ...]

    # --- Queues & Pending Main-Queue Async Blocks ---
    rq_queue: Tuple[str, ...]
    rq_pc: str
    rq_frame: Optional[Tuple[int, int, int, int, int, int]]
    rq_drawable: Optional[Tuple[int, int]]
    rq_entered_inflight: bool
    rq_drew_into_surface: bool
    rq_handed_off: bool

    mt_async_blocks: Tuple[Tuple[Any, ...], ...]
    mt_pc: str
    mt_pending_sync_frame: Optional[Tuple[int, int, bool, bool]]

    # GPU CBs: (cb_id, fid, scene_ver, kind, scheduled, completed, did_or_0, presented, in_group, will_error, err_completed_first)
    gpu_cbs: Tuple[Tuple[int, int, int, str, bool, bool, int, bool, bool, bool, bool], ...]

    # --- Accounting ---
    next_pic_id: int
    open_pics: Tuple[int, ...]
    next_drawable_id: int
    held_drawables: Tuple[int, ...]
    next_cb_id: int
    presented_ver: int
    presented_count: int
    last_presented_pure_compose: bool
    max_observed_retry_count: int
    total_retry_fires: int
    m28_phase: int
    nil_count_for_ver: Tuple[int, int]
    m12_v2_injected: bool
    post_idle_frame_injected: bool

    # --- Budgets ---
    rem_invalidations: int
    rem_sync_draws: int
    rem_bg_cycles: int
    rem_bg_stay: int
    rem_detach_cycles: int
    rem_detach_stay: int
    rem_trait_scale_changes: int
    rem_resizes: int
    rem_zero_pulses: int
    rem_zero_stay: int
    rem_subpixel_pulses: int
    rem_mem_warnings: int
    rem_disposes: int
    rem_reentrant_dispose_draw: int
    rem_reentrant_dispose_draw_throw: int
    rem_reentrant_dispose_tx: int
    rem_nil_drawables: int
    rem_null_cbs: int
    rem_null_surfaces: int
    rem_wait_timeouts: int
    rem_tx_sched_err: int
    rem_tx_comp_err: int
    rem_async_comp_err: int
    rem_draw_exc: int
    rem_next_drawable_exc_tx: int
    rem_encode_exc_tx: int
    rem_post_commit_exc_tx: int
    rem_encode_exc_async: int
    rem_submit_exc_async: int
    rem_interop_exc: int

    # --- Safety violations ---
    violations: Tuple[Tuple[str, str], ...]


def make_initial_state(cfg: ScenarioConfig) -> State:
    px = cfg.initial_bounds_size * cfg.initial_scale if cfg.initial_bounds_size > 0 else 0
    interop_active = cfg.initial_interop_mounted
    start_draw = cfg.initial_needs_sync_draw or cfg.initial_forced_pwt_anim
    return State(
        scene_ver=1 if (start_draw or (cfg.scene_invalidations == 0 and cfg.detached_interop_layer_mode == "")) else 0,
        needs_compose_draw=start_draw,
        scene_in_foreground=not cfg.initial_in_bg,
        bg_suspended=cfg.initial_in_bg,
        attached=cfg.initial_attached,
        has_last_window_scene=cfg.initial_attached,
        superlayer_present=True,
        bounds_size=cfg.initial_bounds_size,
        scale=cfg.initial_scale,
        ca_needs_display=start_draw,
        ccv_is_display_requested=start_draw,
        ccv_needs_sync_draw=start_draw,
        ccv_needs_disable_pwt=cfg.initial_forced_pwt_anim,
        pending_sync_retry_expected=False,
        reattach_needs_sync_check=False,
        interop_mounted=interop_active,
        interop_pending_actions=1 if interop_active else 0,
        interop_pending_view_only=False,
        interop_tx_is_active=interop_active,
        interop_tx_applied_ver=0,
        interop_step_idx=0,
        detached_layer_phase=0,
        removed_layers_tx_pending=False,
        removed_layers_tx_interop_active=False,
        layer_drawable_px=px,
        layer_pwt=cfg.initial_forced_pwt_anim,
        layer_opaque=(not interop_active) and cfg.initial_can_be_opaque,
        layer_fb_only=False,
        tx_latch_pending=False,
        view_is_disposed=False,
        view_has_valid_drawable_size=(px > 0),
        offwindow_purge_timer_active=False,
        mem_listener_active=True,
        submit_lock_owner=None,
        next_frame_slot=None,
        is_render_loop_scheduled=False,
        inflight_cbs=0,
        is_attached_to_window=cfg.initial_attached,
        is_in_background=cfg.initial_in_bg,
        is_barrier_active=False,
        is_disposed=False,
        needs_redraw_flag=False,
        needs_context_reset=False,
        retry_count=0,
        pending_deferred_dispose_ctx=False,
        pending_deferred_dispose_queue=False,
        dispose_barrier_completed=False,
        dispose_saved_ctx=False,
        dispose_saved_ctx_dirty=False,
        is_draw_recursive_call=False,
        is_pic_recorder_close_deferred=False,
        is_empty_bounds=(px <= 0),
        is_interop_active=False,
        can_be_opaque=cfg.initial_can_be_opaque,
        is_forced_pwt=cfg.initial_forced_pwt_anim,
        current_pwt=cfg.initial_forced_pwt_anim,
        latest_req_fid=0,
        last_handled_error_fid=0,
        highest_res_fid=0,
        size_gen=0,
        cancel_gen=0,
        has_gpu_context_flag=False,
        is_retry_draw_scheduled=False,
        pending_sync_retry=False,
        pending_retry_timer=None,
        context_alive=False,
        context_dirty=False,
        dirty_drawable_released=False,
        pic_recorder_open=True,
        inflight_group_count=0,
        queue_release_count=0,
        pending_fg_disposals=(),
        rq_queue=(),
        rq_pc=RQ_IDLE,
        rq_frame=None,
        rq_drawable=None,
        rq_entered_inflight=False,
        rq_drew_into_surface=False,
        rq_handed_off=False,
        mt_async_blocks=(),
        mt_pc=MT_IDLE,
        mt_pending_sync_frame=None,
        gpu_cbs=(),
        next_pic_id=1,
        open_pics=(),
        next_drawable_id=1,
        held_drawables=(),
        next_cb_id=1,
        presented_ver=0,
        presented_count=0,
        last_presented_pure_compose=False,
        max_observed_retry_count=0,
        total_retry_fires=0,
        m28_phase=0,
        nil_count_for_ver=(0, 0),
        m12_v2_injected=False,
        post_idle_frame_injected=False,
        rem_invalidations=cfg.scene_invalidations,
        rem_sync_draws=cfg.sync_draw_requests,
        rem_bg_cycles=cfg.allow_background_cycle * 2,
        rem_bg_stay=cfg.allow_bg_stay,
        rem_detach_cycles=cfg.allow_detach_reattach * 2,
        rem_detach_stay=cfg.allow_detach_stay,
        rem_trait_scale_changes=cfg.allow_trait_scale_change,
        rem_resizes=cfg.allow_resize_ops,
        rem_zero_pulses=cfg.allow_zero_bounds_pulse * 2,
        rem_zero_stay=cfg.allow_zero_bounds_stay,
        rem_subpixel_pulses=cfg.allow_subpixel_bounds_pulse * 2,
        rem_mem_warnings=cfg.allow_memory_warning,
        rem_disposes=cfg.allow_dispose,
        rem_reentrant_dispose_draw=cfg.allow_reentrant_dispose_in_draw,
        rem_reentrant_dispose_draw_throw=cfg.allow_reentrant_dispose_in_draw_throw,
        rem_reentrant_dispose_tx=cfg.allow_reentrant_dispose_in_tx,
        rem_nil_drawables=cfg.nil_drawable_budget,
        rem_null_cbs=cfg.null_cb_budget,
        rem_null_surfaces=cfg.null_surface_budget,
        rem_wait_timeouts=cfg.wait_timeout_budget,
        rem_tx_sched_err=cfg.tx_scheduled_error_budget,
        rem_tx_comp_err=cfg.tx_completed_error_budget,
        rem_async_comp_err=cfg.async_completed_error_budget,
        rem_draw_exc=cfg.allow_draw_exception,
        rem_next_drawable_exc_tx=cfg.allow_next_drawable_exc_tx,
        rem_encode_exc_tx=cfg.allow_encode_exception_transacted,
        rem_post_commit_exc_tx=cfg.allow_post_commit_exc_tx,
        rem_encode_exc_async=cfg.allow_encode_exception_async,
        rem_submit_exc_async=cfg.allow_submit_exception_async,
        rem_interop_exc=cfg.allow_interop_tx_exception,
        violations=(),
    )


def replace(s: State, **kwargs: Any) -> State:
    d = s.__dict__.copy()
    d.update(kwargs)
    return State(**d)


def add_violation(s: State, inv: str, msg: str) -> State:
    v = (inv, msg)
    if v in s.violations:
        return s
    return replace(s, violations=s.violations + (v,))


def close_pic(s: State, pic_id: int) -> State:
    if pic_id not in s.open_pics:
        return add_violation(s, "I4", f"Double-close of Picture #{pic_id}")
    return replace(s, open_pics=tuple(p for p in s.open_pics if p != pic_id))


def release_drawable(s: State, did: int) -> State:
    if did == 0:
        return s
    if did not in s.held_drawables:
        return add_violation(s, "I4", f"Double-release of CAMetalDrawable #{did}")
    ns = replace(s, held_drawables=tuple(d for d in s.held_drawables if d != did))
    if ns.context_dirty:
        ns = replace(ns, dirty_drawable_released=True)
    return ns


def resolve_frame(s: State, fid: int) -> State:
    if fid > s.highest_res_fid:
        return replace(s, highest_res_fid=fid)
    return s


def has_invalidations(s: State) -> bool:
    return s.highest_res_fid < s.latest_req_fid


def needs_interop_sync(s: State) -> bool:
    return (
        s.interop_mounted
        or s.interop_pending_actions > 0
        or s.interop_pending_view_only
        or s.removed_layers_tx_pending
    )


def needs_draw_flag(s: State) -> bool:
    """Matches ComposeSceneMediator.needsComposeSceneDraw: scene.hasPendingDraw || interop.hasPendingFrameSynchronizedUpdates."""
    return s.needs_compose_draw or s.interop_pending_actions > 0 or s.removed_layers_tx_pending


def update_layer_opacity(s: State, is_interop_active: Optional[bool] = None) -> State:
    ia = s.is_interop_active if is_interop_active is None else is_interop_active
    return replace(s, is_interop_active=ia, layer_opaque=(not ia) and s.can_be_opaque)


def set_presents_with_transaction(s: State, enabled: bool, from_display_layer: bool = False) -> State:
    """Matches HybridMetalRedrawer.setPresentsWithTransaction (L184-188)."""
    if s.current_pwt == enabled:
        return s
    if (not enabled) and s.tx_latch_pending and (not from_display_layer):
        s = add_violation(
            s, "I5",
            "Premature presentsWithTransaction=false flip outside next draw while transacted drawable VSync latch still pending (#62 P1 #2)!"
        )
    return replace(s, layer_pwt=enabled, current_pwt=enabled)


def ccv_request_display(s: State) -> State:
    if s.ccv_is_display_requested:
        return s
    # Core Animation ignores setNeedsDisplay() ONLY when CGRectIsEmpty(bounds) (bounds_size == 0).
    # For sub-pixel bounds (bounds_size == -1), !CGRectIsEmpty(bounds) -> CA DOES fire displayLayer!
    if s.bounds_size == 0:
        return replace(s, ca_needs_display=False, ccv_is_display_requested=False)
    return replace(s, ca_needs_display=True, ccv_is_display_requested=True)


def view_request_container_display(s: State) -> Tuple[State, bool]:
    if s.view_is_disposed or not s.superlayer_present:
        return s, False
    if s.bounds_size == 0:
        return replace(s, ca_needs_display=False, ccv_is_display_requested=False), False
    return replace(s, ca_needs_display=True, ccv_is_display_requested=True), True


def cancel_pending_retry_timer(s: State) -> State:
    return replace(s, pending_retry_timer=None, is_retry_draw_scheduled=False)


def close_gpu_context_checked(
    s: State,
    where: str,
    ctx_dirty: Optional[bool] = None,
    dirty_drw_rel: Optional[bool] = None,
    update_fields: bool = True,
) -> State:
    """
    Models Skia `~GrDirectContext()` (`GpuContext.close()`) per #64 P0 #1:
    1. Must never close while GPU command buffers are executing (I8 UAF).
    2. If `GrDrawingManager` has unflushed `GrOpsTask`s (`ctx_dirty == True`),
       `~GrDirectContext()` unconditionally flushes and calls `[MTLCommandBuffer commit]`:
       - If app is in background (`bg_suspended || is_in_background`) -> I3 SIGKILL!
       - If target `CAMetalDrawable` was already released -> I8 write-after-release!
    """
    dirty = s.context_dirty if ctx_dirty is None else ctx_dirty
    drw_rel = s.dirty_drawable_released if dirty_drw_rel is None else dirty_drw_rel

    uncompleted = [cb for cb in s.gpu_cbs if not cb[5]]
    if uncompleted:
        s = add_violation(
            s, "I8",
            f"GpuContext.close() in {where} while GPU CBs {[(cb[0], cb[3]) for cb in uncompleted]} still executing!"
        )
    if dirty:
        if s.bg_suspended or s.is_in_background:
            s = add_violation(
                s, "I3",
                f"#64 P0 #1: ~GrDirectContext() in {where} flushed unflushed GrOpsTasks -> Metal commit() IN BACKGROUND (SIGKILL)!"
            )
        if drw_rel:
            s = add_violation(
                s, "I8",
                f"#64 P0 #1: ~GrDirectContext() in {where} flushed unflushed GrOpsTasks into ALREADY-RELEASED CAMetalDrawable!"
            )
    if update_fields:
        return replace(
            s,
            context_alive=False,
            has_gpu_context_flag=False,
            context_dirty=False,
            dirty_drawable_released=False,
        )
    return s


def reset_context_if_needed_no_inflight(
    s: State,
    where: str = "resetContextIfNeededWithNoInflight",
    on_main_thread: bool = True,
) -> State:
    """Matches HybridMetalRedrawer.resetContextIfNeededWithNoInflight (3b3a021ce2f L205-216)."""
    app_in_bg = on_main_thread and (not s.scene_in_foreground)
    if s.needs_context_reset and s.inflight_cbs == 0 and (not s.is_in_background) and (not app_in_bg):
        ns = replace(s, needs_context_reset=False)
        if ns.context_alive:
            ns = close_gpu_context_checked(ns, where)
        return ns
    return s


def check_gpu_submit_safety(s: State, where: str) -> State:
    if s.bg_suspended or s.is_in_background:
        s = add_violation(
            s, "I3",
            f"GPU submission ({where}) executed after setInBackground(true) / in background!"
        )
    if s.dispose_barrier_completed:
        s = add_violation(
            s, "I8",
            f"GPU submission ({where}) executed after dispose() barrier!"
        )
    if s.context_dirty:
        s = add_violation(
            s, "I8",
            f"GPU submission ({where}) on dirty GpuContext with unflushed GrOpsTasks!"
        )
    return s


def can_inject_nil_for_ver(s: State, cfg: ScenarioConfig, sver: int) -> bool:
    if cfg.permanent_nil_drawable:
        return True
    if s.rem_nil_drawables <= 0:
        return False
    prev_ver, prev_cnt = s.nil_count_for_ver
    cur_cnt = prev_cnt if prev_ver == sver else 0
    return cur_cnt < cfg.max_nil_per_scene_ver


def consume_nil_for_ver(s: State, cfg: ScenarioConfig, sver: int) -> State:
    prev_ver, prev_cnt = s.nil_count_for_ver
    new_cnt = (prev_cnt + 1) if prev_ver == sver else 1
    rem = s.rem_nil_drawables if cfg.permanent_nil_drawable else (s.rem_nil_drawables - 1)
    return replace(s, rem_nil_drawables=rem, nil_count_for_ver=(sver, new_cnt))


def can_inject_exc_for_ver(cfg: ScenarioConfig, sver: int) -> bool:
    if cfg.fault_only_before_ver is None:
        return True
    return sver <= cfg.fault_only_before_ver


def is_retry_stale(s: State, fid: int) -> bool:
    """Matches HybridMetalRedrawer.isRetryStale (L229-230)."""
    return s.is_disposed or fid != s.latest_req_fid or fid <= s.highest_res_fid


def can_attempt_retry_locked(s: State, increment_count: bool) -> Tuple[State, bool]:
    """Matches HybridMetalRedrawer.canAttemptRetryLocked (L232-240)."""
    ns = replace(s, needs_redraw_flag=True)
    if (not ns.is_attached_to_window) or ns.is_in_background or (ns.retry_count >= MAX_RETRY_COUNT):
        return replace(ns, retry_count=0), False
    if increment_count:
        new_rc = ns.retry_count + 1
        ns = replace(
            ns,
            retry_count=new_rc,
            max_observed_retry_count=max(ns.max_observed_retry_count, new_rc),
        )
    return ns, True


def schedule_retry(s: State, fid: int, is_sync_draw: bool, on_main_thread: bool) -> State:
    """Matches HybridMetalRedrawer.scheduleRetry (L242-282)."""
    if not on_main_thread:
        return replace(s, mt_async_blocks=s.mt_async_blocks + (("retry", fid, is_sync_draw),))
    if is_retry_stale(s, fid):
        return s
    if is_sync_draw:
        s = replace(s, pending_sync_retry=True)
    s, can_retry = can_attempt_retry_locked(s, increment_count=False)
    s = cancel_pending_retry_timer(s)
    if not can_retry:
        return resolve_frame(s, fid)
    return replace(s, pending_retry_timer=fid)


def schedule_error_recovery_retry(s: State, failed_fid: int, on_main_thread: bool, is_sync_draw: bool = False) -> State:
    """Literally mirrors HybridMetalRecovery.scheduleErrorRecoveryRetry."""
    if not on_main_thread:
        return replace(s, mt_async_blocks=s.mt_async_blocks + (("error_retry", failed_fid, is_sync_draw),))
    if (
        s.is_disposed
        or failed_fid == 0
        or failed_fid != s.latest_req_fid
        or failed_fid == s.last_handled_error_fid
        or s.pending_retry_timer is not None
        or s.is_retry_draw_scheduled
    ):
        return s
    ns = s
    if (not ns.needs_redraw_flag) or (not ns.is_attached_to_window) or ns.is_in_background:
        return resolve_frame(ns, failed_fid)
    if ns.retry_count >= MAX_RETRY_COUNT:
        ns = replace(ns, retry_count=0)
        return resolve_frame(ns, failed_fid)
    retry_fid = ns.latest_req_fid + 1
    ns = replace(ns, last_handled_error_fid=failed_fid, latest_req_fid=retry_fid)
    return schedule_retry(ns, retry_fid, is_sync_draw=is_sync_draw, on_main_thread=True)


def on_inflight_cb_finished(
    s: State,
    had_error: bool = False,
    completed_successfully: bool = False,
    frame_id: int = 0,
    on_main_thread: bool = False,
    is_sync_draw: bool = False,
) -> State:
    """Literally mirrors HybridMetalRedrawer.onInflightCommandBufferFinished (L421-462)."""
    new_inflight = s.inflight_cbs - 1
    new_group = s.inflight_group_count - 1
    if new_inflight < 0 or new_group < 0:
        s = add_violation(s, "I4", f"Underflow inflight={new_inflight}, group={new_group}")
    ns = replace(s, inflight_cbs=new_inflight, inflight_group_count=new_group)
    should_sched_err_retry = False
    if completed_successfully:
        ns = replace(ns, retry_count=0)
    elif had_error:
        ns = replace(ns, needs_context_reset=True)
        if not ns.is_disposed:
            ns = replace(ns, needs_redraw_flag=True)
            should_sched_err_retry = ns.is_attached_to_window and (not ns.is_in_background)

    deferred_ctx = False
    deferred_q = False
    should_guard_bg_close = False
    if new_inflight == 0 and ns.is_disposed:
        deferred_ctx = ns.pending_deferred_dispose_ctx
        deferred_q = ns.pending_deferred_dispose_queue
        should_guard_bg_close = ns.needs_context_reset
        ns = replace(
            ns,
            pending_deferred_dispose_ctx=False,
            pending_deferred_dispose_queue=False,
        )

    if should_sched_err_retry:
        ns = schedule_error_recovery_retry(ns, frame_id, on_main_thread=False, is_sync_draw=is_sync_draw)

    if deferred_ctx or deferred_q:
        blk = ("deferred_dispose", deferred_ctx, deferred_q, should_guard_bg_close)
        ns = replace(ns, mt_async_blocks=ns.mt_async_blocks + (blk,))
    return ns


def suspend_pending_frames(s: State, **flag_updates: Any) -> State:
    """Matches HybridMetalRedrawer.suspendPendingFrames with cancelGeneration++ and nextFrame drop."""
    had_inv = has_invalidations(s)
    had_slot = s.next_frame_slot is not None
    if had_slot:
        s = close_pic(s, s.next_frame_slot[4])
    updates = dict(flag_updates)
    updates["cancel_gen"] = s.cancel_gen + 1
    updates["next_frame_slot"] = None
    if had_inv or had_slot:
        updates["needs_redraw_flag"] = True
        updates["retry_count"] = 0
    s = replace(s, **updates)
    if had_inv:
        s = resolve_frame(s, s.latest_req_fid)
    return s


def on_empty_bounds(s: State) -> State:
    """Matches HybridMetalRedrawer.onEmptyBounds (L377-391)."""
    if s.is_disposed:
        return s
    ns = cancel_pending_retry_timer(s)
    if ns.next_frame_slot is not None:
        ns = close_pic(ns, ns.next_frame_slot[4])
    ns = replace(
        ns,
        is_empty_bounds=True,
        size_gen=ns.size_gen + 1,
        next_frame_slot=None,
        needs_redraw_flag=True,
        retry_count=0,
    )
    return resolve_frame(ns, ns.latest_req_fid)


def submit_next_frame_for_render_loop(s: State, frame: Tuple[int, int, int, int, int, int]) -> Tuple[State, bool]:
    if s.next_frame_slot is not None:
        s = close_pic(s, s.next_frame_slot[4])
    s = replace(s, next_frame_slot=frame)
    if not s.is_render_loop_scheduled:
        s = replace(s, is_render_loop_scheduled=True)
        return s, True
    return s, False


def should_abort_async_locked(s: State) -> Tuple[State, bool]:
    if s.is_disposed or s.is_barrier_active:
        return s, True
    if s.is_in_background or not s.is_attached_to_window:
        return replace(s, needs_redraw_flag=True), True
    return s, False


def enqueue_barrier(s: State, next_mt_pc: str) -> State:
    if s.next_frame_slot is not None:
        s = close_pic(s, s.next_frame_slot[4])
    return replace(
        s,
        next_frame_slot=None,
        is_barrier_active=True,
        rq_queue=s.rq_queue + ("BARRIER",),
        mt_pc=next_mt_pc,
    )


def begin_drain_rendering_pipeline(s: State, next_mt_pc: str) -> State:
    ns = cancel_pending_retry_timer(s)
    if has_invalidations(ns):
        ns = replace(ns, needs_redraw_flag=True, retry_count=0)
    return enqueue_barrier(ns, next_mt_pc)


def run_reentrant_dispose_sync(s: State, from_where: str) -> State:
    """
    Literally mirrors HybridMetalRedrawer.dispose() when called re-entrantly during draw(canvas)
    or transaction.performTransaction() on Main Thread!
    Note: inside draw() on async path or transacted path, renderingQueue may have queued frames,
    so in the simplified synchronous re-entrant model we verify the pictureRecorder deferral &
    context/queue cleanup invariants (assuming no inflight CBs when re-entering on transacted or
    draining immediately if RQ idle).
    """
    ns = replace(
        s,
        view_is_disposed=True,
        offwindow_purge_timer_active=False,
        mem_listener_active=False,
        is_disposed=True,
        needs_redraw_flag=False,
        dispose_barrier_completed=True,
    )
    ns = cancel_pending_retry_timer(ns)
    if ns.next_frame_slot is not None:
        ns = close_pic(ns, ns.next_frame_slot[4])
        ns = replace(ns, next_frame_slot=None)
    ns = resolve_frame(ns, ns.latest_req_fid)

    if ns.is_draw_recursive_call:
        ns = replace(ns, is_pic_recorder_close_deferred=True)
    else:
        if not ns.pic_recorder_open:
            ns = add_violation(ns, "I8", f"Double-close of pictureRecorder in reentrant dispose ({from_where})!")
        ns = replace(ns, pic_recorder_open=False)

    had_ctx = ns.context_alive
    had_ctx_dirty = ns.context_dirty
    had_drw_rel = ns.dirty_drawable_released
    ns = replace(ns, context_alive=False, has_gpu_context_flag=False)

    if ns.inflight_cbs == 0:
        app_in_bg = not ns.scene_in_foreground
        if (ns.is_in_background or app_in_bg) and ns.needs_context_reset and had_ctx:
            ns = replace(
                ns,
                needs_context_reset=False,
                pending_fg_disposals=ns.pending_fg_disposals + ((had_ctx_dirty, had_drw_rel),),
            )
        else:
            if had_ctx:
                ns = close_gpu_context_checked(
                    ns, f"reentrant_dispose({from_where})",
                    ctx_dirty=had_ctx_dirty, dirty_drw_rel=had_drw_rel, update_fields=False,
                )
            ns = replace(
                ns,
                needs_context_reset=False,
                context_dirty=False,
                dirty_drawable_released=False,
                queue_release_count=ns.queue_release_count + 1,
            )
    else:
        ns = replace(
            ns,
            pending_deferred_dispose_ctx=had_ctx,
            pending_deferred_dispose_queue=True,
            dispose_saved_ctx_dirty=had_ctx_dirty,
        )
    return ns


def finalize_render_try_finally(s: State) -> State:
    """Matches HybridMetalRedrawer.render()'s finally block (L673-678)."""
    ns = replace(s, is_draw_recursive_call=False)
    if ns.is_pic_recorder_close_deferred:
        if not ns.pic_recorder_open:
            ns = add_violation(ns, "I8", "Double-close of pictureRecorder in render() finally!")
        ns = replace(ns, is_pic_recorder_close_deferred=False, pic_recorder_open=False)
    return ns


def encode_and_commit_finally(
    s: State,
    frame_id: int,
    transacted: bool,
    wait_until_completion: bool,
    entered_inflight: bool,
    committed: bool,
    drew_into_surface: bool,
    owned_drawable: int,
    pic_id: int,
    picture_closed: bool,
    presented: bool,
    should_retry: bool,
) -> State:
    """Literally mirrors HybridMetalRedrawer.encodeAndCommitDrawable's finally block (L899-912)."""
    if entered_inflight and not committed:
        s = on_inflight_cb_finished(s, on_main_thread=transacted)
    if drew_into_surface:
        s = replace(s, needs_context_reset=True)
    if owned_drawable != 0:
        s = release_drawable(s, owned_drawable)
    if not picture_closed:
        s = close_pic(s, pic_id)
    if presented:
        s = resolve_frame(s, frame_id)
        # #62 P1 #2: NO scheduleDeferredDisablePresentsWithTransaction!
    elif (not transacted) and committed:
        pass  # Resolved by addScheduledHandler
    elif should_retry:
        s = schedule_retry(s, frame_id, is_sync_draw=transacted and wait_until_completion, on_main_thread=transacted)
    else:
        s = resolve_frame(s, frame_id)
    return s


def perform_interop_tx_on_present(
    s: State,
    cfg: ScenarioConfig,
    scene_ver: int,
    sync_done_in_commit: bool,
) -> List[Tuple[str, State]]:
    """
    Models retrieveInteropTransaction() + performTransaction() + isInteropActive update,
    including #63 P1 #4 ComposeLayersViewController detached-layer merge semantics AND
    optional re-entrant dispose() / exception inside performTransaction()!
    """
    # Compute active vs removed transactions per ComposeLayersViewController.ios.kt:346-360
    if cfg.detached_interop_layer_mode != "":
        # activeTransactions = [layer1] (pure Compose -> isInteropActive = false)
        # when detached_layer_phase == 2, removedLayersTransactions has layer2's tx
        active_tx_is_interop = s.interop_mounted
        had_pending_tx = s.interop_pending_actions > 0 or s.interop_pending_view_only or s.removed_layers_tx_pending
        merged_is_interop_active = active_tx_is_interop  # Fixed #63 P1 #4: ignores removed_layers_tx_interop_active!
    else:
        merged_is_interop_active = s.interop_tx_is_active
        had_pending_tx = s.interop_pending_actions > 0 or s.interop_pending_view_only

    out: List[Tuple[str, State]] = []

    if had_pending_tx and s.rem_interop_exc > 0 and not sync_done_in_commit:
        s_exc = replace(
            s,
            rem_interop_exc=s.rem_interop_exc - 1,
            interop_pending_actions=0,
            interop_pending_view_only=False,
            removed_layers_tx_pending=False,
            removed_layers_tx_interop_active=False,
            interop_tx_is_active=s.interop_mounted,
        )
        if not merged_is_interop_active:
            s_exc = update_layer_opacity(s_exc, is_interop_active=False)
        out.append(("interop_tx_exc", s_exc))

    if s.rem_reentrant_dispose_tx > 0 and not sync_done_in_commit:
        s_rd = replace(
            s,
            rem_reentrant_dispose_tx=s.rem_reentrant_dispose_tx - 1,
            interop_pending_actions=0,
            interop_pending_view_only=False,
            removed_layers_tx_pending=False,
            removed_layers_tx_interop_active=False,
            interop_tx_is_active=s.interop_mounted,
            interop_tx_applied_ver=scene_ver if had_pending_tx else s.interop_tx_applied_ver,
        )
        s_rd = run_reentrant_dispose_sync(s_rd, "performTransaction")
        if not merged_is_interop_active:
            s_rd = update_layer_opacity(s_rd, is_interop_active=False)
        out.append(("reentrant_dispose_in_tx", s_rd))

    s_ok = replace(
        s,
        interop_pending_actions=0,
        interop_pending_view_only=False,
        removed_layers_tx_pending=False,
        removed_layers_tx_interop_active=False,
        interop_tx_is_active=s.interop_mounted,
        interop_tx_applied_ver=scene_ver if had_pending_tx else s.interop_tx_applied_ver,
    )
    if not merged_is_interop_active:
        s_ok = update_layer_opacity(s_ok, is_interop_active=False)
    out.append(("ok", s_ok))
    return out


# ---------------------------------------------------------------------------
# Transacted rendering on Main Thread: renderTransactedOnMainThread +
# encodeAndCommitDrawable(transacted=True) (HybridMetalRedrawer.ios.kt:685-835)
# ---------------------------------------------------------------------------

def render_transacted_on_main_thread(
    s: State,
    cfg: ScenarioConfig,
    scene_ver: int,
    pic_id: int,
    wait_until_completion: bool,
    has_interop: bool,
) -> List[Tuple[str, State]]:
    out: List[Tuple[str, State]] = []

    if has_interop:
        s = update_layer_opacity(s, is_interop_active=True)

    fid = s.latest_req_fid + 1
    s = replace(s, latest_req_fid=fid)

    # renderTransactedOnMainThread: try { nextDrawable() } catch { picture.close(); resolveFrame(frameId); throw }
    if s.rem_next_drawable_exc_tx > 0 and can_inject_exc_for_ver(cfg, scene_ver):
        s_nd_exc = replace(s, rem_next_drawable_exc_tx=s.rem_next_drawable_exc_tx - 1)
        s_nd_exc = close_pic(s_nd_exc, pic_id)
        s_nd_exc = resolve_frame(s_nd_exc, fid)
        s_nd_exc = finalize_render_try_finally(s_nd_exc)
        out.append((f"MT:transacted(fid={fid})->nextDrawable_exception->close+resolve", s_nd_exc))

    pool_full = len(s.held_drawables) >= MAX_DRAWABLES
    prev_v, prev_c = s.nil_count_for_ver
    cur_nil_c = prev_c if prev_v == scene_ver else 0
    if pool_full:
        if cfg.permanent_nil_drawable or cur_nil_c < cfg.max_nil_per_scene_ver:
            s_nil = replace(
                s,
                nil_count_for_ver=(scene_ver, cur_nil_c + 1),
                pending_sync_retry_expected=s.pending_sync_retry_expected or wait_until_completion,
            )
            s_nil = encode_and_commit_finally(
                s_nil, fid, transacted=True, wait_until_completion=wait_until_completion,
                entered_inflight=False, committed=False, drew_into_surface=False,
                owned_drawable=0, pic_id=pic_id, picture_closed=False,
                presented=False, should_retry=True,
            )
            s_nil = finalize_render_try_finally(s_nil)
            out.append((f"MT:transacted(fid={fid},v={scene_ver},wait={wait_until_completion})->pool_full_nil->retry", s_nil))
        return out

    if can_inject_nil_for_ver(s, cfg, scene_ver):
        s_nil = consume_nil_for_ver(s, cfg, scene_ver)
        s_nil = replace(
            s_nil,
            pending_sync_retry_expected=s_nil.pending_sync_retry_expected or wait_until_completion,
        )
        s_nil = encode_and_commit_finally(
            s_nil, fid, transacted=True, wait_until_completion=wait_until_completion,
            entered_inflight=False, committed=False, drew_into_surface=False,
            owned_drawable=0, pic_id=pic_id, picture_closed=False,
            presented=False, should_retry=True,
        )
        s_nil = finalize_render_try_finally(s_nil)
        out.append((f"MT:transacted(fid={fid},v={scene_ver},wait={wait_until_completion})->nextDrawable=nil->retry", s_nil))
        if cfg.permanent_nil_drawable:
            return out

    did = s.next_drawable_id
    s_ok = replace(s, next_drawable_id=did + 1, held_drawables=s.held_drawables + (did,))

    # queue.commandBuffer() == null
    if s_ok.rem_null_cbs > 0:
        s_ncb = replace(
            s_ok,
            rem_null_cbs=s_ok.rem_null_cbs - 1,
            pending_sync_retry_expected=s_ok.pending_sync_retry_expected or wait_until_completion,
        )
        s_ncb = encode_and_commit_finally(
            s_ncb, fid, transacted=True, wait_until_completion=wait_until_completion,
            entered_inflight=False, committed=False, drew_into_surface=False,
            owned_drawable=did, pic_id=pic_id, picture_closed=False,
            presented=False, should_retry=True,
        )
        s_ncb = finalize_render_try_finally(s_ncb)
        out.append((f"MT:transacted(fid={fid})->cb=null_before_submit->release+retry", s_ncb))

    # gpuContext.makeSurface(backendTexture) == null
    if s_ok.rem_null_surfaces > 0:
        s_ns = replace(
            s_ok,
            rem_null_surfaces=s_ok.rem_null_surfaces - 1,
            context_alive=True,
            has_gpu_context_flag=True,
            pending_sync_retry_expected=s_ok.pending_sync_retry_expected or wait_until_completion,
        )
        s_ns = encode_and_commit_finally(
            s_ns, fid, transacted=True, wait_until_completion=wait_until_completion,
            entered_inflight=False, committed=False, drew_into_surface=False,
            owned_drawable=did, pic_id=pic_id, picture_closed=False,
            presented=False, should_retry=True,
        )
        s_ns = finalize_render_try_finally(s_ns)
        out.append((f"MT:transacted(fid={fid})->makeSurface=null->release+retry", s_ns))

    # drawPicture(picture) throws before picture.close()
    if s_ok.rem_encode_exc_tx > 0 and can_inject_exc_for_ver(cfg, scene_ver):
        s_exc = replace(
            s_ok,
            rem_encode_exc_tx=s_ok.rem_encode_exc_tx - 1,
            context_alive=True,
            has_gpu_context_flag=True,
            context_dirty=True,
        )
        s_exc = encode_and_commit_finally(
            s_exc, fid, transacted=True, wait_until_completion=wait_until_completion,
            entered_inflight=False, committed=False, drew_into_surface=True,
            owned_drawable=did, pic_id=pic_id, picture_closed=False,
            presented=False, should_retry=False,
        )
        s_exc = finalize_render_try_finally(s_exc)
        out.append((f"MT:transacted(fid={fid})->drawPicture_exception->needsContextReset+release+resolve", s_exc))

    s_ok = replace(s_ok, context_alive=True, has_gpu_context_flag=True)
    s_ok = close_pic(s_ok, pic_id)
    s_ok = check_gpu_submit_safety(s_ok, f"transacted submit+commit(fid={fid},v={scene_ver})")

    if not s_ok.layer_pwt:
        s_ok = add_violation(
            s_ok, "I6",
            f"Transacted present(fid={fid}) with metalLayer.presentsWithTransaction == false"
        )

    # #62 P1 #4: MTLCommandBufferStatusError after waitUntilScheduled()!
    if s_ok.rem_tx_sched_err > 0 and can_inject_exc_for_ver(cfg, scene_ver):
        cb_id_err = s_ok.next_cb_id
        for sync_err in ([False, True] if cfg.allow_sync_completed_in_commit else [False]):
            s_err = replace(
                s_ok,
                rem_tx_sched_err=s_ok.rem_tx_sched_err - 1,
                next_cb_id=cb_id_err + 1,
                inflight_cbs=s_ok.inflight_cbs + 1,
                inflight_group_count=s_ok.inflight_group_count + 1,
                pending_sync_retry_expected=s_ok.pending_sync_retry_expected or wait_until_completion,
            )
            if sync_err:
                # Completed handler fired synchronously inside commit() with error!
                s_err = on_inflight_cb_finished(
                    s_err, had_error=True, completed_successfully=False, frame_id=fid, on_main_thread=True
                )
            else:
                new_cb_err = (cb_id_err, fid, scene_ver, "transacted", True, False, 0, False, True, True, False)
                s_err = replace(s_err, gpu_cbs=s_err.gpu_cbs + (new_cb_err,))
            # L804-812: commandBuffer.status == MTLCommandBufferStatusError -> skip presentDrawable & interop tx!
            s_err = replace(
                s_err,
                last_handled_error_fid=fid,
                needs_redraw_flag=True,
                needs_context_reset=True,
            )
            s_err = encode_and_commit_finally(
                s_err, fid, transacted=True, wait_until_completion=wait_until_completion,
                entered_inflight=True, committed=True, drew_into_surface=False,
                owned_drawable=did, pic_id=pic_id, picture_closed=True,
                presented=False, should_retry=True,
            )
            s_err = finalize_render_try_finally(s_err)
            tag_e = "syncErr" if sync_err else "asyncErr"
            out.append((f"MT:transacted(fid={fid},v={scene_ver})->waitUntilScheduled_ERROR({tag_e})->skipPresent+retry", s_err))

    # Post-commit exception BEFORE presentDrawable (e.g. waitUntilScheduled throws):
    if s_ok.rem_post_commit_exc_tx > 0 and can_inject_exc_for_ver(cfg, scene_ver):
        cb_id_exc = s_ok.next_cb_id
        new_cb_exc = (cb_id_exc, fid, scene_ver, "transacted", True, False, 0, False, True, False, False)
        s_pce = replace(
            s_ok,
            rem_post_commit_exc_tx=s_ok.rem_post_commit_exc_tx - 1,
            next_cb_id=cb_id_exc + 1,
            inflight_cbs=s_ok.inflight_cbs + 1,
            inflight_group_count=s_ok.inflight_group_count + 1,
            gpu_cbs=s_ok.gpu_cbs + (new_cb_exc,),
        )
        s_pce = encode_and_commit_finally(
            s_pce, fid, transacted=True, wait_until_completion=wait_until_completion,
            entered_inflight=True, committed=True, drew_into_surface=False,
            owned_drawable=did, pic_id=pic_id, picture_closed=True,
            presented=False, should_retry=False,
        )
        s_pce = finalize_render_try_finally(s_pce)
        out.append((f"MT:transacted(fid={fid})->post_commit_exc_before_present->release+resolve", s_pce))

    # Normal waitUntilScheduled() succeeded -> presentDrawable()!
    s_ok = replace(s_ok, pending_sync_retry_expected=False, reattach_needs_sync_check=False)
    if scene_ver < s_ok.presented_ver:
        s_ok = add_violation(
            s_ok, "I2",
            f"Stale transacted frame v={scene_ver} presented AFTER newer v={s_ok.presented_ver}"
        )

    cb_id = s_ok.next_cb_id
    # Explore normal completion AND (if budgeted) post-present GPU completion error (#62 P1 #4)
    err_branches = [False]
    if s_ok.rem_tx_comp_err > 0 and can_inject_exc_for_ver(cfg, scene_ver):
        err_branches.append(True)

    for post_present_err in err_branches:
        s_e = replace(s_ok, rem_tx_comp_err=s_ok.rem_tx_comp_err - (1 if post_present_err else 0))
        sync_complete_branches = [False]
        if cfg.allow_sync_completed_in_commit and (not wait_until_completion) and (not post_present_err):
            sync_complete_branches.append(True)

        for sync_done_in_commit in sync_complete_branches:
            s_b = s_e
            if wait_until_completion or sync_done_in_commit:
                s_w = replace(
                    s_b,
                    next_cb_id=cb_id + 1,
                    presented_ver=max(s_b.presented_ver, scene_ver) if not post_present_err else s_b.presented_ver,
                    presented_count=s_b.presented_count + (0 if post_present_err else 1),
                    last_presented_pure_compose=False,
                    pending_sync_retry=False,
                    tx_latch_pending=False,
                )
                for ecb in s_w.gpu_cbs:
                    ecid, efid, esver, ekind, esched, ecomp, edid, epres, eingrp, eerr, _ = ecb
                    if not esched and ekind == "async":
                        s_w = resolve_frame(s_w, efid)
                    if eingrp:
                        s_w = on_inflight_cb_finished(
                            s_w, had_error=eerr, completed_successfully=not eerr, frame_id=efid, on_main_thread=False
                        )
                    if edid != 0:
                        s_w = release_drawable(s_w, edid)
                    if ekind == "async" and not epres and not eerr and esver < s_w.presented_ver:
                        s_w = add_violation(
                            s_w, "I2",
                            f"Stale async v={esver} (cb#{ecid}) presented AFTER transacted v={s_w.presented_ver}!"
                        )
                s_w = release_drawable(s_w, did)
                s_w = replace(s_w, gpu_cbs=())
                if post_present_err:
                    # waitUntilCompleted() returned with MTLCommandBufferStatusError:
                    s_w = replace(
                        s_w,
                        needs_redraw_flag=True,
                        needs_context_reset=True,
                        pending_sync_retry=True if wait_until_completion else s_w.pending_sync_retry,
                        pending_sync_retry_expected=s_w.pending_sync_retry_expected or wait_until_completion,
                    )
                    if (not s_w.is_disposed) and s_w.is_attached_to_window and (not s_w.is_in_background):
                        s_w = schedule_error_recovery_retry(s_w, fid, on_main_thread=False, is_sync_draw=wait_until_completion)
                else:
                    # Completed cleanly -> retryCount = 0
                    s_w = replace(s_w, retry_count=0)
                s_b = s_w
            else:
                new_cb = (cb_id, fid, scene_ver, "transacted", True, False, did, True, True, post_present_err, False)
                s_b = replace(
                    s_b,
                    next_cb_id=cb_id + 1,
                    inflight_cbs=s_b.inflight_cbs + 1,
                    inflight_group_count=s_b.inflight_group_count + 1,
                    gpu_cbs=s_b.gpu_cbs + (new_cb,),
                    presented_ver=max(s_b.presented_ver, scene_ver) if not post_present_err else s_b.presented_ver,
                    presented_count=s_b.presented_count + (0 if post_present_err else 1),
                    last_presented_pure_compose=False,
                    pending_sync_retry=False,
                    tx_latch_pending=True,
                )

            for tx_tag, s_tx in perform_interop_tx_on_present(s_b, cfg, scene_ver, sync_done_in_commit):
                s_fin = encode_and_commit_finally(
                    s_tx, fid, transacted=True, wait_until_completion=wait_until_completion,
                    entered_inflight=True, committed=True, drew_into_surface=False,
                    owned_drawable=0, pic_id=pic_id, picture_closed=True,
                    presented=True, should_retry=False,
                )
                s_fin = finalize_render_try_finally(s_fin)
                err_tag = "_postPresentERR" if post_present_err else ""
                tag = "syncCompleteInCommit" if sync_done_in_commit else f"wait={wait_until_completion}"
                out.append((f"MT:transacted(fid={fid},v={scene_ver},{tag}{err_tag},{tx_tag})->presented", s_fin))

    return out


# ---------------------------------------------------------------------------
# Transition function
# ---------------------------------------------------------------------------

def step(s: State, cfg: ScenarioConfig) -> List[Tuple[str, State]]:
    transitions: List[Tuple[str, State]] = []

    # =========================================================================
    # 1. GPU PROGRESS (scheduled -> completed, including MTLCommandBufferStatusError)
    # =========================================================================
    for idx, cb in enumerate(s.gpu_cbs):
        cb_id, fid, sver, kind, scheduled, completed, did, presented, in_group, will_err, err_comp_first = cb

        if not scheduled:
            # Normal scheduled handler fires before completed
            if not err_comp_first:
                if not (will_err and cfg.skip_scheduled_on_error):
                    ns = resolve_frame(s, fid) if kind == "async" else s
                    new_cb = (cb_id, fid, sver, kind, True, completed, did, presented, in_group, will_err, False)
                    new_cbs = ns.gpu_cbs[:idx] + (new_cb,) + ns.gpu_cbs[idx + 1:]
                    ns = replace(ns, gpu_cbs=new_cbs)
                    transitions.append((f"GPU:cb#{cb_id}({kind},fid={fid},v={sver})->scheduled", ns))
            elif completed:
                # Completed-with-error already ran first; now late addScheduledHandler fires resolveFrame(fid)!
                ns = resolve_frame(s, fid) if kind == "async" else s
                new_cbs = ns.gpu_cbs[:idx] + ns.gpu_cbs[idx + 1:]
                ns = replace(ns, gpu_cbs=new_cbs)
                transitions.append((f"GPU:cb#{cb_id}({kind},fid={fid},v={sver})->late_scheduled_after_err", ns))

            # #62 P1 #4: On error, Metal can invoke completedHandler BEFORE scheduledHandler finishes (or skip scheduled)!
            if will_err and (not completed) and (cfg.allow_completed_before_scheduled_on_error or cfg.skip_scheduled_on_error):
                earlier_uncompleted = any(not c[5] for c in s.gpu_cbs[:idx])
                if not earlier_uncompleted:
                    ns = release_drawable(s, did)
                    if in_group:
                        ns = on_inflight_cb_finished(
                            ns, had_error=True, completed_successfully=False, frame_id=fid, on_main_thread=False
                        )
                    if cfg.skip_scheduled_on_error:
                        new_cbs = ns.gpu_cbs[:idx] + ns.gpu_cbs[idx + 1:]
                        ns = replace(ns, gpu_cbs=new_cbs)
                        transitions.append((f"GPU:cb#{cb_id}({kind},fid={fid},v={sver})->completed_ERROR_no_scheduled", ns))
                    else:
                        new_cb = (cb_id, fid, sver, kind, False, True, 0, presented, False, True, True)
                        new_cbs = ns.gpu_cbs[:idx] + (new_cb,) + ns.gpu_cbs[idx + 1:]
                        ns = replace(ns, gpu_cbs=new_cbs)
                        transitions.append((f"GPU:cb#{cb_id}({kind},fid={fid},v={sver})->completed_ERROR_before_scheduled", ns))

        elif not completed:
            earlier_uncompleted = any(not c[5] for c in s.gpu_cbs[:idx])
            if not earlier_uncompleted:
                ns = release_drawable(s, did)
                if kind == "async" and not presented and not will_err:
                    if sver < ns.presented_ver:
                        ns = add_violation(
                            ns, "I2",
                            f"Stale async frame v={sver} (cb#{cb_id}) completed/presented AFTER newer frame v={ns.presented_ver}!"
                        )
                    ns = replace(
                        ns,
                        presented_ver=max(ns.presented_ver, sver),
                        presented_count=ns.presented_count + 1,
                        last_presented_pure_compose=True,
                    )
                if in_group:
                    ns = on_inflight_cb_finished(
                        ns, had_error=will_err, completed_successfully=not will_err, frame_id=fid, on_main_thread=False
                    )
                new_cbs = ns.gpu_cbs[:idx] + ns.gpu_cbs[idx + 1:]
                still_tx_pending = any(c[3] == "transacted" and not c[5] for c in new_cbs)
                ns = replace(ns, gpu_cbs=new_cbs, tx_latch_pending=still_tx_pending)
                err_s = "ERROR" if will_err else "ok"
                transitions.append((f"GPU:cb#{cb_id}({kind},fid={fid},v={sver})->completed_{err_s}(inflight={ns.inflight_cbs})", ns))

    # =========================================================================
    # 2. RENDERING QUEUE ACTOR (strict FIFO serial queue: 'LOOP' and 'BARRIER')
    # =========================================================================
    if s.rq_pc == RQ_IDLE:
        if s.rq_queue:
            head = s.rq_queue[0]
            rest_q = s.rq_queue[1:]
            if head == "LOOP":
                ns = replace(s, rq_queue=rest_q, rq_pc=RQ_WAIT_GATE)
                transitions.append(("RQ:startRenderLoop->enter_acquire", ns))
            elif head == "BARRIER":
                ns = replace(s, rq_queue=rest_q, is_barrier_active=False)
                ns = resolve_frame(ns, ns.latest_req_fid)
                if ns.mt_pc == MT_WAIT_BARRIER_SYNC_DRAW:
                    ns = replace(ns, mt_pc=MT_WAIT_INFLIGHT_SYNC)
                elif ns.mt_pc == MT_WAIT_BARRIER_BG:
                    ns = replace(ns, mt_pc=MT_WAIT_INFLIGHT_BG)
                elif ns.mt_pc == MT_WAIT_BARRIER_RELEASE:
                    ns = replace(ns, mt_pc=MT_WAIT_INFLIGHT_RELEASE)
                elif ns.mt_pc == MT_WAIT_BARRIER_OFFWIN_PURGE:
                    ns = replace(ns, mt_pc=MT_WAIT_INFLIGHT_OFFWIN_PURGE)
                elif ns.mt_pc == MT_WAIT_BARRIER_MEMWARN_PURGE:
                    ns = replace(ns, mt_pc=MT_WAIT_INFLIGHT_MEMWARN_PURGE)
                elif ns.mt_pc == MT_WAIT_BARRIER_DISPOSE:
                    # dispose(): if (isDrawRecursiveCall) ... else pictureRecorder.close();
                    # val deferredContext = context; context = null; hasGpuContextFlag.value = false;
                    # waitForInflightCommandBuffers()
                    ns = replace(
                        ns,
                        mt_pc=MT_WAIT_INFLIGHT_DISPOSE,
                        dispose_barrier_completed=True,
                        pic_recorder_open=False,
                        dispose_saved_ctx=ns.context_alive,
                        dispose_saved_ctx_dirty=ns.context_dirty,
                        has_gpu_context_flag=False,
                    )
                transitions.append((f"RQ:BARRIER_done({s.mt_pc},res_fid={ns.highest_res_fid})", ns))

    elif s.rq_pc == RQ_WAIT_GATE:
        if s.next_frame_slot is None:
            ns = replace(s, is_render_loop_scheduled=False, rq_pc=RQ_IDLE, rq_frame=None, rq_drawable=None, rq_handed_off=False)
            transitions.append(("RQ:acquire->empty->exit_loop", ns))
        else:
            aborting = s.is_disposed or s.is_barrier_active or s.is_in_background or (not s.is_attached_to_window)
            has_capacity = (s.inflight_cbs == 0) if s.needs_context_reset else (s.inflight_cbs < MAX_INFLIGHT_ASYNC_FRAMES)
            if aborting or has_capacity:
                f = s.next_frame_slot
                ns = replace(s, next_frame_slot=None, rq_frame=f, rq_drawable=None, rq_handed_off=False, rq_pc=RQ_POPPED)
                lbl_kind = "abort_pop" if aborting else f"pop(inflight={s.inflight_cbs})"
                transitions.append((f"RQ:acquire->{lbl_kind}(fid={f[0]},v={f[1]})", ns))

    elif s.rq_pc == RQ_POPPED:
        f = s.rq_frame
        assert f is not None
        fid, sver, f_sgen, f_px, pic_id, f_cgen = f
        ns, aborted = should_abort_async_locked(s)
        if aborted or f_cgen != ns.cancel_gen:
            ns = close_pic(ns, pic_id)
            ns = resolve_frame(ns, fid)
            ns = replace(ns, rq_frame=None, rq_drawable=None, rq_pc=RQ_WAIT_GATE)
            transitions.append((f"RQ:check1_abort(fid={fid})->resolve", ns))
        elif f_sgen != ns.size_gen:
            ns = close_pic(ns, pic_id)
            ns = schedule_retry(ns, fid, is_sync_draw=False, on_main_thread=False)
            ns = replace(ns, rq_frame=None, rq_drawable=None, rq_pc=RQ_WAIT_GATE)
            transitions.append((f"RQ:check1_sizeGen_mismatch(fid={fid})->async_retry", ns))
        else:
            # Note: in 52781034039, resetContextIfNeededWithNoInflight() moved inside submitLock!
            ns = replace(ns, rq_pc=RQ_BEFORE_NEXT_DRAWABLE)
            transitions.append((f"RQ:check1_ok(fid={fid},v={sver})", ns))

    elif s.rq_pc == RQ_BEFORE_NEXT_DRAWABLE:
        f = s.rq_frame
        assert f is not None
        fid, sver, f_sgen, f_px, pic_id, f_cgen = f
        pool_full = len(s.held_drawables) >= MAX_DRAWABLES

        if pool_full:
            ns_block = replace(s, rq_pc=RQ_IN_NEXT_DRAWABLE_BLOCKED)
            if cfg.check_barrier_nd_stall_i4 and s.mt_pc.startswith("MT_WAIT_BARRIER"):
                ns_block = add_violation(
                    ns_block, "I4",
                    f"Main thread barrier ({s.mt_pc}) stalled behind un-cancellable nextDrawable()!"
                )
            transitions.append((f"RQ:nextDrawable(fid={fid})->BLOCKED(pool_full=3)", ns_block))

            ns_nil = close_pic(s, pic_id)
            ns_nil = schedule_retry(ns_nil, fid, is_sync_draw=False, on_main_thread=False)
            ns_nil = replace(ns_nil, rq_frame=None, rq_drawable=None, rq_pc=RQ_WAIT_GATE)
            transitions.append((f"RQ:nextDrawable(fid={fid})->timeout_nil->async_retry", ns_nil))
        else:
            if can_inject_nil_for_ver(s, cfg, sver):
                ns_nil = consume_nil_for_ver(s, cfg, sver)
                ns_nil = close_pic(ns_nil, pic_id)
                ns_nil = schedule_retry(ns_nil, fid, is_sync_draw=False, on_main_thread=False)
                ns_nil = replace(ns_nil, rq_frame=None, rq_drawable=None, rq_pc=RQ_WAIT_GATE)
                transitions.append((f"RQ:nextDrawable(fid={fid},v={sver})->nil->async_retry", ns_nil))
                if cfg.permanent_nil_drawable:
                    return transitions

            did = s.next_drawable_id
            ns_ok = replace(
                s,
                next_drawable_id=did + 1,
                held_drawables=s.held_drawables + (did,),
                rq_drawable=(did, s.layer_drawable_px),
                rq_pc=RQ_AFTER_NEXT_DRAWABLE,
            )
            transitions.append((f"RQ:nextDrawable(fid={fid})->ok(d#{did},px={s.layer_drawable_px})", ns_ok))

    elif s.rq_pc == RQ_IN_NEXT_DRAWABLE_BLOCKED:
        f = s.rq_frame
        assert f is not None
        fid, sver, f_sgen, f_px, pic_id, f_cgen = f
        if cfg.check_barrier_nd_stall_i4 and s.mt_pc.startswith("MT_WAIT_BARRIER"):
            ns_v = add_violation(s, "I4", f"Main thread barrier ({s.mt_pc}) stalled behind un-cancellable nextDrawable()!")
            if ns_v is not s:
                transitions.append(("CHECK:barrier_stalled_on_nextDrawable", ns_v))
        if len(s.held_drawables) < MAX_DRAWABLES:
            did = s.next_drawable_id
            ns_ok = replace(
                s,
                next_drawable_id=did + 1,
                held_drawables=s.held_drawables + (did,),
                rq_drawable=(did, s.layer_drawable_px),
                rq_pc=RQ_AFTER_NEXT_DRAWABLE,
            )
            transitions.append((f"RQ:nextDrawable_unblocked(fid={fid})->ok(d#{did})", ns_ok))
        ns_nil = close_pic(s, pic_id)
        ns_nil = schedule_retry(ns_nil, fid, is_sync_draw=False, on_main_thread=False)
        ns_nil = replace(ns_nil, rq_frame=None, rq_drawable=None, rq_pc=RQ_WAIT_GATE)
        transitions.append((f"RQ:nextDrawable_blocked(fid={fid})->timeout_nil->async_retry", ns_nil))

    elif s.rq_pc == RQ_AFTER_NEXT_DRAWABLE:
        f = s.rq_frame
        drw = s.rq_drawable
        assert f is not None and drw is not None
        did, d_px = drw

        ns, aborted = should_abort_async_locked(s)
        swapped = False
        if (not aborted) and ns.next_frame_slot is not None:
            newer = ns.next_frame_slot
            ns = close_pic(ns, f[4])
            f = newer
            ns = replace(ns, next_frame_slot=None, rq_frame=f)
            swapped = True

        fid, sver, f_sgen, f_px, pic_id, f_cgen = f
        if aborted or f_cgen != ns.cancel_gen:
            ns = release_drawable(ns, did)
            ns = close_pic(ns, pic_id)
            ns = resolve_frame(ns, fid)
            ns = replace(ns, rq_frame=None, rq_drawable=None, rq_pc=RQ_WAIT_GATE)
            transitions.append((f"RQ:check2_abort(fid={fid})->release+resolve", ns))
        elif f_sgen != ns.size_gen:
            ns = release_drawable(ns, did)
            ns = close_pic(ns, pic_id)
            ns = schedule_retry(ns, fid, is_sync_draw=False, on_main_thread=False)
            ns = replace(ns, rq_frame=None, rq_drawable=None, rq_pc=RQ_WAIT_GATE)
            transitions.append((f"RQ:check2_sizeGen_mismatch(fid={fid},swap={swapped})->release+async_retry", ns))
        else:
            ns = replace(ns, rq_handed_off=True, rq_pc=RQ_HANDOFF_ENCODE)
            transitions.append((f"RQ:handoff_encodeAndCommit(fid={fid},v={sver},swap={swapped})", ns))

    elif s.rq_pc == RQ_HANDOFF_ENCODE:
        # encodeAndCommitDrawable(asyncFrame != null) BEFORE submitLock: sizeValid, queue.commandBuffer()
        f = s.rq_frame
        drw = s.rq_drawable
        assert f is not None and drw is not None
        fid, sver, f_sgen, f_px, pic_id, f_cgen = f
        did, d_px = drw

        if d_px != f_px:
            ns_sz = encode_and_commit_finally(
                s, fid, transacted=False, wait_until_completion=False,
                entered_inflight=False, committed=False, drew_into_surface=False,
                owned_drawable=did, pic_id=pic_id, picture_closed=False,
                presented=False, should_retry=True,
            )
            ns_sz = replace(ns_sz, rq_frame=None, rq_drawable=None, rq_handed_off=False, rq_pc=RQ_WAIT_GATE)
            transitions.append((f"RQ:encode_texSize_mismatch(fid={fid},dpx={d_px}!=fpx={f_px})->release+async_retry", ns_sz))
        else:
            if s.rem_null_cbs > 0:
                ns_ncb = replace(s, rem_null_cbs=s.rem_null_cbs - 1)
                ns_ncb = encode_and_commit_finally(
                    ns_ncb, fid, transacted=False, wait_until_completion=False,
                    entered_inflight=False, committed=False, drew_into_surface=False,
                    owned_drawable=did, pic_id=pic_id, picture_closed=False,
                    presented=False, should_retry=True,
                )
                ns_ncb = replace(ns_ncb, rq_frame=None, rq_drawable=None, rq_handed_off=False, rq_pc=RQ_WAIT_GATE)
                transitions.append((f"RQ:encode_cb=null_before_submit(fid={fid})->release+async_retry", ns_ncb))

            ns_ok = replace(s, rq_pc=RQ_BEFORE_SUBMIT_LOCK)
            transitions.append((f"RQ:cb_allocated_before_submitLock(fid={fid},v={sver})", ns_ok))

    elif s.rq_pc == RQ_BEFORE_SUBMIT_LOCK:
        # #64 P0 #1: Acquire submitLock BEFORE resetContext / makeSurface / drawPicture / submit / commit!
        if s.submit_lock_owner is None:
            f = s.rq_frame
            drw = s.rq_drawable
            assert f is not None and drw is not None
            fid, sver, f_sgen, f_px, pic_id, f_cgen = f
            did, d_px = drw

            ns = replace(s, submit_lock_owner="RQ")
            ns, aborted = should_abort_async_locked(ns)
            if aborted or f_cgen != ns.cancel_gen:
                # Normal abort BEFORE drawPicture -> ZERO unflushed GrOpsTasks!
                ns = replace(ns, submit_lock_owner=None)
                ns = encode_and_commit_finally(
                    ns, fid, transacted=False, wait_until_completion=False,
                    entered_inflight=False, committed=False, drew_into_surface=False,
                    owned_drawable=did, pic_id=pic_id, picture_closed=False,
                    presented=False, should_retry=False,
                )
                ns = replace(ns, rq_handed_off=False, rq_frame=None, rq_drawable=None, rq_pc=RQ_WAIT_GATE)
                transitions.append((f"RQ:submitLock+canSubmit_abort(fid={fid})->clean_release_no_dirty_ctx", ns))
            elif f_sgen != ns.size_gen:
                ns = replace(ns, submit_lock_owner=None)
                ns = encode_and_commit_finally(
                    ns, fid, transacted=False, wait_until_completion=False,
                    entered_inflight=False, committed=False, drew_into_surface=False,
                    owned_drawable=did, pic_id=pic_id, picture_closed=False,
                    presented=False, should_retry=True,
                )
                ns = replace(ns, rq_handed_off=False, rq_frame=None, rq_drawable=None, rq_pc=RQ_WAIT_GATE)
                transitions.append((f"RQ:submitLock+canSubmit_sizeGen(fid={fid})->clean_release+async_retry", ns))
            elif ns.needs_context_reset and ns.inflight_cbs != 0:
                ns = replace(ns, submit_lock_owner=None)
                ns = encode_and_commit_finally(
                    ns, fid, transacted=False, wait_until_completion=False,
                    entered_inflight=False, committed=False, drew_into_surface=False,
                    owned_drawable=did, pic_id=pic_id, picture_closed=False,
                    presented=False, should_retry=True,
                )
                ns = replace(ns, rq_handed_off=False, rq_frame=None, rq_drawable=None, rq_pc=RQ_WAIT_GATE)
                transitions.append((f"RQ:submitLock+needsReset_inflight(fid={fid})->clean_release+async_retry", ns))
            else:
                # Inside submitLock (on renderingQueue, NOT main thread): resetContextIfNeededWithNoInflight()
                ns = reset_context_if_needed_no_inflight(ns, "async_submitLock_reset", on_main_thread=False)
                ns = replace(ns, rq_pc=RQ_IN_SUBMIT_LOCK_ENCODE)
                transitions.append((f"RQ:submitLock_acquired+canSubmit_ok(fid={fid},v={sver})", ns))

    elif s.rq_pc == RQ_IN_SUBMIT_LOCK_ENCODE:
        # Holding submitLock: makeSurface + drawPicture(picture) + picture.close()
        f = s.rq_frame
        drw = s.rq_drawable
        assert f is not None and drw is not None
        fid, sver, f_sgen, f_px, pic_id, f_cgen = f
        did, d_px = drw

        if s.rem_null_surfaces > 0:
            ns_ns = replace(
                s,
                rem_null_surfaces=s.rem_null_surfaces - 1,
                context_alive=True,
                has_gpu_context_flag=True,
                submit_lock_owner=None,
            )
            ns_ns = encode_and_commit_finally(
                ns_ns, fid, transacted=False, wait_until_completion=False,
                entered_inflight=False, committed=False, drew_into_surface=False,
                owned_drawable=did, pic_id=pic_id, picture_closed=False,
                presented=False, should_retry=True,
            )
            ns_ns = replace(ns_ns, rq_handed_off=False, rq_frame=None, rq_drawable=None, rq_pc=RQ_WAIT_GATE)
            transitions.append((f"RQ:inSubmitLock_makeSurface=null(fid={fid})->release+async_retry", ns_ns))

        if s.rem_encode_exc_async > 0 and can_inject_exc_for_ver(cfg, sver):
            ns_exc = replace(
                s,
                rem_encode_exc_async=s.rem_encode_exc_async - 1,
                context_alive=True,
                has_gpu_context_flag=True,
                context_dirty=True,
                submit_lock_owner=None,
            )
            ns_exc = encode_and_commit_finally(
                ns_exc, fid, transacted=False, wait_until_completion=False,
                entered_inflight=False, committed=False, drew_into_surface=True,
                owned_drawable=did, pic_id=pic_id, picture_closed=False,
                presented=False, should_retry=False,
            )
            if ns_exc.next_frame_slot is not None and not ns_exc.is_disposed:
                ns_exc = replace(ns_exc, rq_frame=None, rq_drawable=None, rq_handed_off=False, rq_pc=RQ_REDISPATCH_PENDING)
                transitions.append((f"RQ:drawPicture_exc(fid={fid},v={sver})->startRenderLoop_finally(redispatch)", ns_exc))
            else:
                ns_exc = replace(
                    ns_exc,
                    is_render_loop_scheduled=False,
                    rq_frame=None,
                    rq_drawable=None,
                    rq_handed_off=False,
                    rq_pc=RQ_IDLE,
                )
                transitions.append((f"RQ:drawPicture_exc(fid={fid},v={sver})->startRenderLoop_finally(isSched=False)", ns_exc))

        ns = replace(
            s,
            context_alive=True,
            has_gpu_context_flag=True,
            context_dirty=True,
            rq_drew_into_surface=True,
            rq_pc=RQ_IN_SUBMIT_LOCK_COMMIT,
        )
        ns = close_pic(ns, pic_id)
        transitions.append((f"RQ:inSubmitLock_drawPicture(fid={fid},v={sver})", ns))

    elif s.rq_pc == RQ_REDISPATCH_PENDING:
        ns = replace(s, rq_queue=s.rq_queue + ("LOOP",), rq_pc=RQ_IDLE)
        transitions.append(("RQ:startRenderLoop_finally->redispatch_LOOP", ns))

    elif s.rq_pc == RQ_IN_SUBMIT_LOCK_COMMIT:
        # Still holding submitLock: gpuContext.submit() -> enter inflight -> scheduleDrawablePresentation -> commit()
        f = s.rq_frame
        drw = s.rq_drawable
        assert f is not None and drw is not None
        fid, sver, f_sgen, f_px, pic_id, f_cgen = f
        did, d_px = drw

        if s.rem_submit_exc_async > 0 and can_inject_exc_for_ver(cfg, sver):
            ns_exc = replace(s, rem_submit_exc_async=s.rem_submit_exc_async - 1, submit_lock_owner=None)
            ns_exc = encode_and_commit_finally(
                ns_exc, fid, transacted=False, wait_until_completion=False,
                entered_inflight=False, committed=False, drew_into_surface=True,
                owned_drawable=did, pic_id=pic_id, picture_closed=True,
                presented=False, should_retry=False,
            )
            ns_exc = replace(ns_exc, rq_entered_inflight=False, rq_drew_into_surface=False, rq_handed_off=False)
            if ns_exc.next_frame_slot is not None and not ns_exc.is_disposed:
                ns_exc = replace(ns_exc, rq_frame=None, rq_drawable=None, rq_pc=RQ_REDISPATCH_PENDING)
                transitions.append((f"RQ:submit_exc(fid={fid},v={sver})->needsReset+redispatch", ns_exc))
            else:
                ns_exc = replace(
                    ns_exc,
                    is_render_loop_scheduled=False,
                    rq_frame=None,
                    rq_drawable=None,
                    rq_pc=RQ_IDLE,
                )
                transitions.append((f"RQ:submit_exc(fid={fid},v={sver})->needsReset+isSched=False", ns_exc))

        err_branches = [False]
        if s.rem_async_comp_err > 0 and can_inject_exc_for_ver(cfg, sver):
            err_branches.append(True)

        for will_err in err_branches:
            sync_branches = [False, True] if (cfg.allow_sync_completed_in_commit and not will_err) else [False]
            for sync_done_in_commit in sync_branches:
                ns = replace(
                    s,
                    rem_async_comp_err=s.rem_async_comp_err - (1 if will_err else 0),
                    context_dirty=False,
                    dirty_drawable_released=False,
                    rq_drew_into_surface=False,
                )
                ns = check_gpu_submit_safety(ns, f"async submit+commit(fid={fid},v={sver})")
                if f_cgen < ns.cancel_gen:
                    ns = add_violation(ns, "I2", f"Astra #2: Cancelled pre-detach/pre-bg async frame fid={fid} (cgen={f_cgen} < {ns.cancel_gen}) committed to GPU!")
                ns = replace(
                    ns,
                    inflight_cbs=ns.inflight_cbs + 1,
                    inflight_group_count=ns.inflight_group_count + 1,
                )
                cb_id = ns.next_cb_id
                if sync_done_in_commit:
                    ns = resolve_frame(ns, fid)
                    ns = release_drawable(ns, did)
                    if sver < ns.presented_ver:
                        ns = add_violation(
                            ns, "I2",
                            f"Stale async frame v={sver} (cb#{cb_id}) completed/presented AFTER newer v={ns.presented_ver}!"
                        )
                    ns = replace(
                        ns,
                        next_cb_id=cb_id + 1,
                        presented_ver=max(ns.presented_ver, sver),
                        presented_count=ns.presented_count + 1,
                        last_presented_pure_compose=True,
                    )
                    ns = on_inflight_cb_finished(
                        ns, had_error=False, completed_successfully=True, frame_id=fid, on_main_thread=False
                    )
                    ns = encode_and_commit_finally(
                        ns, fid, transacted=False, wait_until_completion=False,
                        entered_inflight=True, committed=True, drew_into_surface=False,
                        owned_drawable=0, pic_id=pic_id, picture_closed=True,
                        presented=False, should_retry=False,
                    )
                    ns = replace(
                        ns,
                        submit_lock_owner=None,
                        rq_entered_inflight=False,
                        rq_handed_off=False,
                        rq_frame=None,
                        rq_drawable=None,
                        rq_pc=RQ_WAIT_GATE,
                    )
                    transitions.append((f"RQ:submit+cb#{cb_id}.commit(syncCompleteInCommit,fid={fid},v={sver})", ns))
                else:
                    new_cb = (cb_id, fid, sver, "async", False, False, did, False, True, will_err, False)
                    ns = replace(
                        ns,
                        next_cb_id=cb_id + 1,
                        gpu_cbs=ns.gpu_cbs + (new_cb,),
                    )
                    ns = encode_and_commit_finally(
                        ns, fid, transacted=False, wait_until_completion=False,
                        entered_inflight=True, committed=True, drew_into_surface=False,
                        owned_drawable=0, pic_id=pic_id, picture_closed=True,
                        presented=False, should_retry=False,
                    )
                    ns = replace(
                        ns,
                        submit_lock_owner=None,
                        rq_entered_inflight=False,
                        rq_handed_off=False,
                        rq_frame=None,
                        rq_drawable=None,
                        rq_pc=RQ_WAIT_GATE,
                    )
                    e_tag = ",willErr" if will_err else ""
                    transitions.append((f"RQ:submit+cb#{cb_id}.commit(async,fid={fid},v={sver}{e_tag},inflight={ns.inflight_cbs})", ns))

    # =========================================================================
    # 3. MAIN THREAD BLOCKED CONTINUATIONS
    # =========================================================================
    if s.mt_pc != MT_IDLE:
        if s.mt_pc == MT_WAIT_SUBMIT_LOCK_BG:
            if s.submit_lock_owner is None:
                ns = suspend_pending_frames(s, is_in_background=True)
                ns = begin_drain_rendering_pipeline(ns, MT_WAIT_BARRIER_BG)
                transitions.append(("MT:setInBg(true)_got_submitLock->drainPipeline", ns))

        elif s.mt_pc == MT_WAIT_SUBMIT_LOCK_DETACH:
            # #62 P0 #1: setAttachedToWindow(false) acquires submitLock!
            if s.submit_lock_owner is None:
                ns = suspend_pending_frames(s, is_attached_to_window=False)
                ns = replace(ns, mt_pc=MT_IDLE)
                if cfg.allow_offwindow_purge_timer:
                    ns = replace(ns, offwindow_purge_timer_active=True)
                transitions.append(("MT:setAttached(false)_got_submitLock->done", ns))

        elif s.mt_pc.startswith("MT_WAIT_BARRIER"):
            pass

        elif s.mt_pc == MT_DISPOSE_FINALIZE_LOCK:
            # 52781034039 L534-558: unified post-wait check + PendingForegroundContextDisposal
            ns = replace(s, mt_pc=MT_IDLE, attached=False, superlayer_present=False)
            had_ctx = ns.dispose_saved_ctx
            had_dirty = ns.dispose_saved_ctx_dirty
            had_drw_rel = ns.dirty_drawable_released
            if ns.inflight_cbs == 0:
                app_in_bg = not ns.scene_in_foreground
                if (ns.is_in_background or app_in_bg) and ns.needs_context_reset and had_ctx:
                    ns = replace(
                        ns,
                        needs_context_reset=False,
                        dispose_saved_ctx=False,
                        dispose_saved_ctx_dirty=False,
                        context_alive=False,
                        context_dirty=False,
                        dirty_drawable_released=False,
                        pending_fg_disposals=ns.pending_fg_disposals + ((had_dirty, had_drw_rel),),
                    )
                    transitions.append(("MT:dispose_finalize->PendingForegroundContextDisposal.enqueue", ns))
                else:
                    if had_ctx:
                        ns = close_gpu_context_checked(
                            ns, "dispose(releaseNow)",
                            ctx_dirty=had_dirty, dirty_drw_rel=had_drw_rel, update_fields=False,
                        )
                    ns = replace(
                        ns,
                        needs_context_reset=False,
                        context_alive=False,
                        context_dirty=False,
                        dirty_drawable_released=False,
                        dispose_saved_ctx=False,
                        dispose_saved_ctx_dirty=False,
                        queue_release_count=ns.queue_release_count + 1,
                    )
                    transitions.append(("MT:dispose_finalize->releaseNow(inflight==0)", ns))
            else:
                ns = replace(
                    ns,
                    dispose_saved_ctx=False,
                    pending_deferred_dispose_ctx=had_ctx,
                    pending_deferred_dispose_queue=True,
                )
                transitions.append((f"MT:dispose_finalize->deferred(inflight={ns.inflight_cbs})", ns))

        elif s.mt_pc.startswith("MT_WAIT_INFLIGHT"):
            can_finish_normal = (s.inflight_group_count == 0 and s.inflight_cbs == 0)
            can_timeout = (s.rem_wait_timeouts > 0 and (s.inflight_group_count > 0 or s.inflight_cbs > 0))

            for timed_out in ([False] if can_finish_normal else []) + ([True] if can_timeout else []):
                tag = "timeout_1s" if timed_out else "completed_zero"
                ns = replace(s, mt_pc=MT_IDLE)
                if timed_out:
                    ns = replace(ns, rem_wait_timeouts=ns.rem_wait_timeouts - 1)

                if s.mt_pc == MT_WAIT_INFLIGHT_BG:
                    if not timed_out:
                        ns = reset_context_if_needed_no_inflight(ns, "awaitRenderingCompletion(bg)")
                    ns = replace(ns, bg_suspended=True)
                    uncompleted = [cb for cb in ns.gpu_cbs if not cb[5]]
                    if uncompleted and not timed_out:
                        ns = add_violation(
                            ns, "I3",
                            f"didEnterBackground returned ({tag}) while GPU CBs {[(cb[0], cb[3]) for cb in uncompleted]} still executing!"
                        )
                    transitions.append((f"MT:awaitRenderingCompletion_done({tag},bg_suspended=True)", ns))

                elif s.mt_pc == MT_WAIT_INFLIGHT_OFFWIN_PURGE:
                    # HybridMetalView.releaseOffWindowDrawables (L187-199)
                    if not timed_out:
                        ns = reset_context_if_needed_no_inflight(ns, "releaseOffWindowDrawables")
                    if ns.layer_drawable_px > 1:
                        ns = replace(ns, view_has_valid_drawable_size=False, layer_drawable_px=1)
                        ns = on_empty_bounds(ns)
                    transitions.append((f"MT:releaseOffWindowDrawables_done({tag},px={ns.layer_drawable_px})", ns))

                elif s.mt_pc == MT_WAIT_INFLIGHT_MEMWARN_PURGE:
                    # MemoryWarningListener: releaseOffWindowDrawables() THEN releaseRenderingResources()
                    if not timed_out:
                        ns = reset_context_if_needed_no_inflight(ns, "memWarn_releaseOffWindowDrawables")
                    if ns.layer_drawable_px > 1:
                        ns = replace(ns, view_has_valid_drawable_size=False, layer_drawable_px=1)
                        ns = on_empty_bounds(ns)
                    ns = begin_drain_rendering_pipeline(ns, MT_WAIT_BARRIER_RELEASE)
                    transitions.append((f"MT:memWarn_offWinPurge_done({tag})->releaseRenderingResources", ns))

                elif s.mt_pc == MT_WAIT_INFLIGHT_RELEASE:
                    app_in_bg = not ns.scene_in_foreground
                    if timed_out:
                        ns = replace(ns, needs_context_reset=True)
                        transitions.append(("MT:releaseRenderingResources_timeout->defer_needsContextReset", ns))
                    elif (ns.is_in_background or app_in_bg) and ns.needs_context_reset:
                        # #64 P0 #1: Never invoke ~GrDirectContext() in background while needsContextReset!
                        transitions.append(("MT:releaseRenderingResources_skipped_bg_dirty", ns))
                    else:
                        if ns.context_alive:
                            ns = close_gpu_context_checked(ns, f"releaseRenderingResources({tag})")
                        ns = replace(ns, needs_context_reset=False)
                        transitions.append((f"MT:releaseRenderingResources_done({tag})", ns))

                elif s.mt_pc == MT_WAIT_INFLIGHT_DISPOSE:
                    ns = replace(ns, mt_pc=MT_DISPOSE_FINALIZE_LOCK)
                    transitions.append((f"MT:dispose_wait_done({tag})->enter_finalize_lock", ns))

                elif s.mt_pc in (MT_WAIT_INFLIGHT_SYNC, MT_WAIT_INFLIGHT_SYNC_RESET):
                    pending = ns.mt_pending_sync_frame
                    assert pending is not None
                    sver, pic_id, wait_comp, has_interop = pending
                    ns = replace(ns, mt_pending_sync_frame=None)
                    if timed_out:
                        ns = close_pic(ns, pic_id)
                        fid = ns.latest_req_fid + 1
                        ns = replace(
                            ns,
                            latest_req_fid=fid,
                            pending_sync_retry_expected=ns.pending_sync_retry_expected or wait_comp,
                        )
                        ns = schedule_retry(ns, fid, is_sync_draw=wait_comp, on_main_thread=True)
                        ns = finalize_render_try_finally(ns)
                        transitions.append((f"MT:sync_wait_timeout->defer_retry(fid={fid})", ns))
                    else:
                        ns = reset_context_if_needed_no_inflight(ns, "render_transacted_reset")
                        if s.mt_pc == MT_WAIT_INFLIGHT_SYNC:
                            ns = set_presents_with_transaction(ns, True)
                        for lbl, s_after in render_transacted_on_main_thread(
                            ns, cfg, sver, pic_id, wait_comp, has_interop
                        ):
                            transitions.append((f"MT:inflight_done({tag})->{lbl}", s_after))

        return transitions

    # =========================================================================
    # 4. MAIN THREAD PENDING WORK (CA displayLayer, NSTimers, dispatch_async)
    # =========================================================================

    if s.ca_needs_display:
        ns = replace(s, ca_needs_display=False, ccv_is_display_requested=False, tx_latch_pending=False)
        needs_sync = ns.ccv_needs_sync_draw
        ns = replace(ns, ccv_needs_sync_draw=False)
        disable_pwt_after = ns.ccv_needs_disable_pwt
        if disable_pwt_after:
            ns = replace(ns, ccv_needs_disable_pwt=False)

        # #63 P0 #1: MetalRedrawer.onDraw distinguishes needsDraw vs hasNewDrawInvalidation!
        needs_draw = needs_draw_flag(ns)
        has_new_invalidation = ns.needs_compose_draw
        if needs_draw or needs_sync or ns.needs_redraw_flag:
            if has_new_invalidation or needs_sync:
                if not ns.is_disposed:
                    ns = replace(ns, retry_count=0)
            for lbl, s_after in _mt_render(ns, cfg, wait_until_completion=needs_sync):
                if disable_pwt_after and s_after.is_forced_pwt:
                    s_after = replace(s_after, is_forced_pwt=False)
                transitions.append((f"CA:displayLayer(sync={needs_sync},newInv={has_new_invalidation})->{lbl}", s_after))
        else:
            if ns.interop_pending_view_only and ns.interop_pending_actions == 0:
                ns = replace(ns, interop_pending_view_only=False)
            if disable_pwt_after and ns.is_forced_pwt:
                ns = replace(ns, is_forced_pwt=False)
            transitions.append(("CA:displayLayer->performTransaction_only", ns))

    if s.pending_retry_timer is not None:
        t_fid = s.pending_retry_timer
        ns = replace(s, pending_retry_timer=None, total_retry_fires=s.total_retry_fires + 1)
        if cfg.check_retry_termination_i1 and ns.total_retry_fires > MAX_RETRY_COUNT + 2:
            ns = add_violation(
                ns, "I1",
                f"#63 P0 #1: Infinite retry loop detected! total_retry_fires={ns.total_retry_fires} > MAX_RETRY_COUNT={MAX_RETRY_COUNT}!"
            )
            transitions.append((f"TIMER:INFINITE_RETRY_LOOP(fires={ns.total_retry_fires})", ns))
        elif is_retry_stale(ns, t_fid):
            transitions.append((f"TIMER:NSTimer(fid={t_fid})->stale_noop", ns))
        else:
            ns, can_retry = can_attempt_retry_locked(ns, increment_count=True)
            if not can_retry:
                ns = resolve_frame(ns, t_fid)
                transitions.append((f"TIMER:NSTimer(fid={t_fid})->give_up->resolve", ns))
            else:
                ns = replace(ns, is_retry_draw_scheduled=True)
                ns, accepted = view_request_container_display(ns)
                if not accepted:
                    ns = replace(ns, is_retry_draw_scheduled=False, needs_redraw_flag=True, retry_count=0)
                    ns = resolve_frame(ns, t_fid)
                    transitions.append((f"TIMER:NSTimer(fid={t_fid})->requestDisplay_false->resolve", ns))
                else:
                    transitions.append((f"TIMER:NSTimer(fid={t_fid},rc={ns.retry_count})->requestDisplay_ok", ns))

    if s.offwindow_purge_timer_active:
        ns = replace(s, offwindow_purge_timer_active=False)
        if (not ns.view_is_disposed) and (not ns.attached):
            ns = begin_drain_rendering_pipeline(ns, MT_WAIT_BARRIER_OFFWIN_PURGE)
            transitions.append(("TIMER:offWindowPurge(500ms)->awaitRenderingCompletion", ns))
        else:
            transitions.append(("TIMER:offWindowPurge(500ms)->noop", ns))

    if s.mt_async_blocks:
        blk = s.mt_async_blocks[0]
        rest_blks = s.mt_async_blocks[1:]
        ns = replace(s, mt_async_blocks=rest_blks)
        if blk[0] == "retry":
            _, r_fid, r_sync = blk
            ns = schedule_retry(ns, r_fid, r_sync, on_main_thread=True)
            transitions.append((f"MT_ASYNC:scheduleRetry(fid={r_fid},sync={r_sync})", ns))
        elif blk[0] == "error_retry":
            _, err_fid, err_sync = blk
            ns = schedule_error_recovery_retry(ns, err_fid, on_main_thread=True, is_sync_draw=err_sync)
            transitions.append((f"MT_ASYNC:scheduleErrorRecoveryRetry(fid={err_fid},sync={err_sync})", ns))
        elif blk[0] == "deferred_dispose":
            _, close_ctx, rel_q, should_guard_bg_close = blk
            app_in_bg = not ns.scene_in_foreground
            if should_guard_bg_close and close_ctx and rel_q and app_in_bg:
                ns = replace(
                    ns,
                    pending_fg_disposals=ns.pending_fg_disposals + ((ns.dispose_saved_ctx_dirty, ns.dirty_drawable_released),),
                    context_alive=False,
                    context_dirty=False,
                    dirty_drawable_released=False,
                    dispose_saved_ctx_dirty=False,
                )
                transitions.append(("MT_ASYNC:deferredDispose->PendingForegroundContextDisposal.enqueue(liveAppBg=True)", ns))
            else:
                if close_ctx and ns.context_alive:
                    ns = close_gpu_context_checked(
                        ns, "deferred_dispose_main_queue",
                        ctx_dirty=ns.dispose_saved_ctx_dirty or ns.context_dirty,
                        dirty_drw_rel=ns.dirty_drawable_released,
                        update_fields=True,
                    )
                    ns = replace(ns, dispose_saved_ctx_dirty=False)
                if rel_q:
                    ns = replace(ns, queue_release_count=ns.queue_release_count + 1)
                transitions.append((f"MT_ASYNC:deferredDispose(ctx={close_ctx},q={rel_q},guardBg={should_guard_bg_close},appBg={app_in_bg})", ns))

    # =========================================================================
    # 5. EXTERNAL / LIFECYCLE EVENTS
    # =========================================================================
    if not s.is_disposed:
        # #62 P1 #2: Inject a follow-up pure-Compose frame once initial/unmount/anim settles to verify I5b!
        if (
            cfg.post_idle_pure_compose_frame
            and (not s.post_idle_frame_injected)
            and is_runtime_settled(s)
            and s.scene_in_foreground
            and s.attached
            and s.bounds_size > 0
            and (not s.interop_mounted)
            and (not s.is_forced_pwt)
            and s.interop_pending_actions == 0
            and (not s.removed_layers_tx_pending)
            and s.interop_step_idx == len(cfg.interop_toggle_ops)
            and (cfg.detached_interop_layer_mode == "" or s.detached_layer_phase == 2)
            and s.rem_invalidations == 0
            and s.rem_sync_draws == 0
            and s.rem_bg_cycles == 0
            and s.rem_detach_cycles == 0
            and s.rem_resizes == 0
            and s.presented_count > 0
        ):
            ns = replace(
                s,
                post_idle_frame_injected=True,
                detached_layer_phase=3 if cfg.detached_interop_layer_mode != "" else s.detached_layer_phase,
                scene_ver=s.scene_ver + 1,
                needs_compose_draw=True,
            )
            ns = ccv_request_display(ns)
            transitions.append((f"EXT:post_idle_pureCompose_frame(v={ns.scene_ver})->verify_pwt_returns_false", ns))

        # #63 P1 #4: ComposeLayersViewController multi-layer detach scenario
        if cfg.detached_interop_layer_mode != "" and s.scene_in_foreground:
            if s.detached_layer_phase == 0:
                # layer1 (pure Compose) + layer2 (UIKitView) mounted!
                ns = replace(
                    s,
                    detached_layer_phase=1,
                    scene_ver=s.scene_ver + 1,
                    needs_compose_draw=True,
                    interop_mounted=True,
                    interop_pending_actions=1,
                    interop_tx_is_active=True,
                )
                ns = ccv_request_display(ns)
                transitions.append((f"LAYERS:attach_layer2_with_UIKitView(v={ns.scene_ver})", ns))
            elif s.detached_layer_phase == 1 and is_runtime_settled(s) and s.presented_count > 0:
                # detach(layer2) while layer1 (pure Compose) stays!
                has_pending = (cfg.detached_interop_layer_mode == "pending_actions")
                ns = replace(
                    s,
                    detached_layer_phase=2,
                    scene_ver=s.scene_ver + 1,
                    needs_compose_draw=True,  # invalidateLayerStackDraw()
                    interop_mounted=False,    # only layer1 remains (no interop!)
                    interop_tx_is_active=False,
                    removed_layers_tx_pending=has_pending,
                    removed_layers_tx_interop_active=True if has_pending else False,
                )
                ns = ccv_request_display(ns)
                transitions.append((f"LAYERS:detach_layer2(pendingActions={has_pending},v={ns.scene_ver})", ns))

        if cfg.m12_fresh_after_max_retries and (not s.m12_v2_injected) and s.retry_count == MAX_RETRY_COUNT and s.is_retry_draw_scheduled:
            ns = replace(
                s,
                m12_v2_injected=True,
                scene_ver=s.scene_ver + 1,
                needs_compose_draw=True,
            )
            ns = ccv_request_display(ns)
            transitions.append((f"M12:fresh_invalidateDraw(v={ns.scene_ver})_while_rc=={MAX_RETRY_COUNT}", ns))

        if s.rem_invalidations > 0 and (s.scene_in_foreground or cfg.allow_bg_invalidation):
            ns = replace(
                s,
                rem_invalidations=s.rem_invalidations - 1,
                scene_ver=s.scene_ver + 1,
                needs_compose_draw=True,
            )
            ns = ccv_request_display(ns)
            transitions.append((f"EXT:invalidateDraw(v={ns.scene_ver},fg={ns.scene_in_foreground})", ns))

        if s.rem_sync_draws > 0 and s.scene_in_foreground:
            ns = replace(
                s,
                rem_sync_draws=s.rem_sync_draws - 1,
                scene_ver=s.scene_ver + 1,
                needs_compose_draw=True,
                ccv_needs_sync_draw=True,
            )
            ns = ccv_request_display(ns)
            transitions.append((f"EXT:syncDrawRequest(v={ns.scene_ver})", ns))

        if s.interop_step_idx < len(cfg.interop_toggle_ops) and s.scene_in_foreground:
            op = cfg.interop_toggle_ops[s.interop_step_idx]
            if op == "mount":
                ns = replace(
                    s,
                    interop_step_idx=s.interop_step_idx + 1,
                    scene_ver=s.scene_ver + 1,
                    needs_compose_draw=True,
                    interop_mounted=True,
                    interop_pending_actions=s.interop_pending_actions + 1,
                    interop_tx_is_active=True,
                )
                ns = ccv_request_display(ns)
                transitions.append((f"EXT:UIKitView_mount(v={ns.scene_ver})", ns))
            elif op == "update_view":
                ns = replace(
                    s,
                    interop_step_idx=s.interop_step_idx + 1,
                    interop_pending_view_only=True,
                )
                ns = ccv_request_display(ns)
                transitions.append(("EXT:UIKitView_updateViewOnly", ns))
            elif op == "unmount":
                ns = replace(
                    s,
                    interop_step_idx=s.interop_step_idx + 1,
                    scene_ver=s.scene_ver + 1,
                    needs_compose_draw=True,
                    interop_mounted=False,
                    interop_pending_actions=s.interop_pending_actions + 1,
                    interop_tx_is_active=False,
                )
                ns = ccv_request_display(ns)
                transitions.append((f"EXT:UIKitView_unmount(v={ns.scene_ver})", ns))

        if s.rem_bg_cycles > 0:
            if s.scene_in_foreground and (s.rem_bg_cycles % 2 == 0):
                ns = replace(s, scene_in_foreground=False, rem_bg_cycles=s.rem_bg_cycles - 1)
                # #62 P0 #1: getScene = { window?.windowScene ?: lastWindowScene?.get() }
                if ns.attached or ns.has_last_window_scene:
                    ns = cancel_pending_retry_timer(ns)
                    if ns.submit_lock_owner is None:
                        ns = suspend_pending_frames(ns, is_in_background=True)
                        ns = begin_drain_rendering_pipeline(ns, MT_WAIT_BARRIER_BG)
                        transitions.append((f"LIFECYCLE:didEnterBackground(att={ns.attached})->setInBg(true)+drainPipeline", ns))
                    else:
                        ns = replace(ns, mt_pc=MT_WAIT_SUBMIT_LOCK_BG)
                        transitions.append((f"LIFECYCLE:didEnterBackground(att={ns.attached})->wait_submitLock", ns))
                else:
                    ns = replace(ns, bg_suspended=True)
                    uncompleted = [cb for cb in ns.gpu_cbs if not cb[5]]
                    if uncompleted:
                        ns = add_violation(
                            ns, "I3",
                            f"#62 P0 #1: didEnterBackground ignored (no scene) while GPU CBs {[(cb[0], cb[3]) for cb in uncompleted]} still executing in background!"
                        )
                    transitions.append(("LIFECYCLE:didEnterBackground(no_scene_ignored)", ns))
            elif (not s.scene_in_foreground) and (s.rem_bg_cycles % 2 == 1):
                ns = replace(s, scene_in_foreground=True, bg_suspended=False, rem_bg_cycles=s.rem_bg_cycles - 1)
                # Flush PendingForegroundContextDisposal on willEnterForeground
                ns = _flush_pending_fg_disposals(ns)
                if ns.attached or ns.has_last_window_scene:
                    ns = replace(ns, is_in_background=False)
                    if ns.attached and ns.needs_redraw_flag:
                        ns = ccv_request_display(ns)
                    transitions.append((f"LIFECYCLE:willEnterForeground(att={ns.attached},nr={ns.needs_redraw_flag})", ns))
                else:
                    transitions.append(("LIFECYCLE:willEnterForeground(no_scene_ignored)", ns))

        if s.rem_bg_stay > 0 and s.scene_in_foreground:
            ns = replace(s, scene_in_foreground=False, rem_bg_stay=s.rem_bg_stay - 1)
            if ns.attached or ns.has_last_window_scene:
                ns = cancel_pending_retry_timer(ns)
                if ns.submit_lock_owner is None:
                    ns = suspend_pending_frames(ns, is_in_background=True)
                    ns = begin_drain_rendering_pipeline(ns, MT_WAIT_BARRIER_BG)
                    transitions.append((f"LIFECYCLE:didEnterBackground_stay(att={ns.attached})->drainPipeline", ns))
                else:
                    ns = replace(ns, mt_pc=MT_WAIT_SUBMIT_LOCK_BG)
                    transitions.append((f"LIFECYCLE:didEnterBackground_stay(att={ns.attached})->wait_submitLock", ns))
            else:
                ns = replace(ns, bg_suspended=True)
                uncompleted = [cb for cb in ns.gpu_cbs if not cb[5]]
                if uncompleted:
                    ns = add_violation(
                        ns, "I3",
                        f"#62 P0 #1: didEnterBackground ignored (no scene) while GPU CBs {[(cb[0], cb[3]) for cb in uncompleted]} still executing in background!"
                    )
                transitions.append(("LIFECYCLE:didEnterBackground_stay(no_scene_ignored)", ns))

        if cfg.allow_detach_while_bg_same_scene:
            if s.m28_phase == 0 and s.scene_in_foreground and s.attached:
                ns = replace(s, scene_in_foreground=False, m28_phase=1)
                ns = cancel_pending_retry_timer(ns)
                if ns.submit_lock_owner is None:
                    ns = suspend_pending_frames(ns, is_in_background=True)
                    ns = begin_drain_rendering_pipeline(ns, MT_WAIT_BARRIER_BG)
                    transitions.append(("M28:1_didEnterBackground(sceneA)", ns))
                else:
                    ns = replace(ns, mt_pc=MT_WAIT_SUBMIT_LOCK_BG)
                    transitions.append(("M28:1_didEnterBackground(sceneA)->wait_submitLock", ns))
            elif s.m28_phase == 1 and not s.scene_in_foreground and s.attached:
                ns = replace(s, attached=False, m28_phase=2)
                ns = cancel_pending_retry_timer(ns)
                if ns.submit_lock_owner is None:
                    ns = suspend_pending_frames(ns, is_attached_to_window=False)
                    transitions.append(("M28:2_detach_while_bg", ns))
                else:
                    ns = replace(ns, mt_pc=MT_WAIT_SUBMIT_LOCK_DETACH)
                    transitions.append(("M28:2_detach_while_bg->wait_submitLock", ns))
            elif s.m28_phase == 2 and not s.scene_in_foreground and not s.attached:
                # With #62 P0 #1 lastWindowScene, listener DOES receive willEnterForeground while detached!
                ns = replace(s, scene_in_foreground=True, bg_suspended=False, m28_phase=3, is_in_background=False)
                ns = _flush_pending_fg_disposals(ns)
                transitions.append(("M28:3_willEnterForeground_while_detached(lastWindowScene->inBg=False)", ns))
            elif s.m28_phase == 3 and s.scene_in_foreground and not s.attached:
                in_bg_now = not s.scene_in_foreground
                ns = replace(
                    s,
                    attached=True,
                    has_last_window_scene=True,
                    m28_phase=4,
                    is_attached_to_window=True,
                    is_in_background=in_bg_now,
                )
                if (not in_bg_now) and ns.needs_redraw_flag:
                    ns = replace(ns, ccv_needs_sync_draw=True)
                    ns = ccv_request_display(ns)
                ns = replace(ns, scene_ver=ns.scene_ver + 1, needs_compose_draw=True)
                ns = ccv_request_display(ns)
                transitions.append(("M28:4_reattach_same_sceneA->syncInBg(False)+invalidate", ns))

        if s.rem_detach_cycles > 0:
            if s.attached and (s.rem_detach_cycles % 2 == 0):
                ns = replace(s, attached=False, rem_detach_cycles=s.rem_detach_cycles - 1)
                ns = cancel_pending_retry_timer(ns)
                # #62 P0 #1: setAttachedToWindow(false) acquires submitLock!
                if ns.submit_lock_owner is None:
                    ns = suspend_pending_frames(ns, is_attached_to_window=False)
                    if cfg.allow_offwindow_purge_timer:
                        ns = replace(ns, offwindow_purge_timer_active=True)
                    transitions.append(("LIFECYCLE:didMoveToWindow(nil)->setAttached(false)_under_submitLock", ns))
                else:
                    ns = replace(ns, mt_pc=MT_WAIT_SUBMIT_LOCK_DETACH)
                    transitions.append(("LIFECYCLE:didMoveToWindow(nil)->wait_submitLock", ns))
            elif (not s.attached) and (s.rem_detach_cycles % 2 == 1):
                # UIKit order: ComposeContainerView.didMoveToWindow() runs BEFORE HybridMetalView.didMoveToWindow()!
                ns = replace(
                    s,
                    attached=True,
                    has_last_window_scene=True,
                    rem_detach_cycles=s.rem_detach_cycles - 1,
                    offwindow_purge_timer_active=False,
                )
                in_bg_now = not ns.scene_in_foreground
                ns = replace(ns, is_in_background=in_bg_now)
                if (not in_bg_now) and ns.needs_redraw_flag:
                    # #62 P1 #3: ComposeContainerView.didMoveToWindow() calls setNeedsSynchronousDraw()!
                    ns = replace(ns, ccv_needs_sync_draw=True, reattach_needs_sync_check=True)
                    ns = ccv_request_display(ns)

                # HybridMetalView.didMoveToWindow()
                size_changed = False
                if cfg.allow_scale_change_on_attach and ns.scale == 1:
                    ns = replace(ns, scale=2)
                if ns.bounds_size > 0:
                    new_px = ns.bounds_size * ns.scale
                    was_invalid = not ns.view_has_valid_drawable_size
                    ns = replace(ns, view_has_valid_drawable_size=True)
                    if was_invalid or new_px != ns.layer_drawable_px:
                        ns = replace(
                            ns,
                            is_empty_bounds=False,
                            size_gen=ns.size_gen + 1,
                            needs_redraw_flag=True,
                            layer_drawable_px=new_px,
                        )
                        size_changed = True
                ns = replace(ns, is_attached_to_window=True)
                if ns.view_has_valid_drawable_size and (size_changed or ns.needs_redraw_flag):
                    ns, _ = view_request_container_display(ns)
                transitions.append((f"LIFECYCLE:didMoveToWindow(win,scale={ns.scale},szChg={size_changed},sync={ns.ccv_needs_sync_draw})", ns))

        if s.rem_detach_stay > 0 and s.attached:
            ns = replace(s, attached=False, rem_detach_stay=s.rem_detach_stay - 1)
            ns = cancel_pending_retry_timer(ns)
            if ns.submit_lock_owner is None:
                ns = suspend_pending_frames(ns, is_attached_to_window=False)
                if cfg.allow_offwindow_purge_timer:
                    ns = replace(ns, offwindow_purge_timer_active=True)
                transitions.append(("LIFECYCLE:detach_stay->setAttached(false)_under_submitLock", ns))
            else:
                ns = replace(ns, mt_pc=MT_WAIT_SUBMIT_LOCK_DETACH)
                transitions.append(("LIFECYCLE:detach_stay->wait_submitLock", ns))

        if s.rem_trait_scale_changes > 0 and s.attached and s.scale == 1:
            # #62 P1 #5: Stage Manager / external display traitCollectionDidChange without didMoveToWindow!
            new_scale = 2
            ns = replace(s, rem_trait_scale_changes=s.rem_trait_scale_changes - 1, scale=new_scale)
            size_changed = False
            if ns.bounds_size > 0:
                new_px = ns.bounds_size * new_scale
                was_invalid = not ns.view_has_valid_drawable_size
                ns = replace(ns, view_has_valid_drawable_size=True)
                if was_invalid or new_px != ns.layer_drawable_px:
                    ns = replace(
                        ns,
                        is_empty_bounds=False,
                        size_gen=ns.size_gen + 1,
                        needs_redraw_flag=True,
                        layer_drawable_px=new_px,
                    )
                    size_changed = True
            if ns.attached and ns.view_has_valid_drawable_size and (size_changed or ns.needs_redraw_flag):
                ns, _ = view_request_container_display(ns)
            transitions.append((f"LIFECYCLE:traitCollectionDidChange(scale=1->2,px={ns.layer_drawable_px})", ns))

        if s.rem_resizes > 0 and s.bounds_size == 2:
            new_bounds = 3
            new_px = new_bounds * s.scale
            ns = replace(
                s,
                rem_resizes=s.rem_resizes - 1,
                scene_ver=s.scene_ver + 1,
                needs_compose_draw=True,
                bounds_size=new_bounds,
                ccv_needs_sync_draw=True,
            )
            ns = ccv_request_display(ns)
            was_invalid = not ns.view_has_valid_drawable_size
            ns = replace(ns, view_has_valid_drawable_size=True)
            if was_invalid or new_px != ns.layer_drawable_px:
                ns = replace(
                    ns,
                    is_empty_bounds=False,
                    size_gen=ns.size_gen + 1,
                    needs_redraw_flag=True,
                    layer_drawable_px=new_px,
                )
            transitions.append((f"EXT:resize(bounds=2->3,v={ns.scene_ver},sgen={ns.size_gen})", ns))

        if s.rem_zero_pulses > 0:
            if s.bounds_size > 0 and (s.rem_zero_pulses % 2 == 0):
                # HybridMetalView.updateMetalLayerSize(): hasValidDrawableSize=false, drawableSize=1x1, onEmptyBounds()
                ns = replace(
                    s,
                    bounds_size=0,
                    rem_zero_pulses=s.rem_zero_pulses - 1,
                    ca_needs_display=False,
                    ccv_is_display_requested=False,
                    view_has_valid_drawable_size=False,
                    layer_drawable_px=1 if s.layer_drawable_px > 1 else s.layer_drawable_px,
                )
                ns = on_empty_bounds(ns)
                transitions.append(("EXT:bounds_collapse_to_0x0->1x1+onEmptyBounds", ns))
            elif s.bounds_size == 0 and (s.rem_zero_pulses % 2 == 1):
                new_px = 2 * s.scale
                ns = replace(
                    s,
                    bounds_size=2,
                    rem_zero_pulses=s.rem_zero_pulses - 1,
                    ccv_needs_sync_draw=True,
                    view_has_valid_drawable_size=True,
                    is_empty_bounds=False,
                    size_gen=s.size_gen + 1,
                    needs_redraw_flag=True,
                    layer_drawable_px=new_px,
                )
                ns = ccv_request_display(ns)
                transitions.append(("EXT:bounds_restore_2x2", ns))

        if s.rem_subpixel_pulses > 0:
            if s.bounds_size > 0 and (s.rem_subpixel_pulses % 2 == 0):
                # #63 P1 #3: Sub-pixel non-empty bounds (0.1pt x 200pt -> !CGRectIsEmpty, widthPx == 0)!
                # CA DOES fire displayLayer because !CGRectIsEmpty(bounds)!
                ns = replace(
                    s,
                    bounds_size=-1,
                    rem_subpixel_pulses=s.rem_subpixel_pulses - 1,
                    scene_ver=s.scene_ver + 1,
                    needs_compose_draw=True,
                    ccv_needs_sync_draw=True,
                    view_has_valid_drawable_size=False,
                    layer_drawable_px=1 if s.layer_drawable_px > 1 else s.layer_drawable_px,
                )
                ns = on_empty_bounds(ns)
                ns = ccv_request_display(ns)
                transitions.append(("EXT:bounds_subpixel_0.1pt->1x1+onEmptyBounds+displayLayer", ns))
            elif s.bounds_size == -1 and (s.rem_subpixel_pulses % 2 == 1):
                new_px = 2 * s.scale
                ns = replace(
                    s,
                    bounds_size=2,
                    rem_subpixel_pulses=s.rem_subpixel_pulses - 1,
                    ccv_needs_sync_draw=True,
                    view_has_valid_drawable_size=True,
                    is_empty_bounds=False,
                    size_gen=s.size_gen + 1,
                    needs_redraw_flag=True,
                    layer_drawable_px=new_px,
                )
                ns = ccv_request_display(ns)
                transitions.append(("EXT:bounds_subpixel_restore_2x2", ns))

        if s.rem_zero_stay > 0 and s.bounds_size > 0:
            ns = replace(
                s,
                bounds_size=0,
                rem_zero_stay=s.rem_zero_stay - 1,
                view_has_valid_drawable_size=False,
                layer_drawable_px=1 if s.layer_drawable_px > 1 else s.layer_drawable_px,
            )
            if cfg.allow_zero_bounds_with_invalidation:
                # Models ComposeZeroSizeContainerTest (e.g. Wx0 or 0x0 frame triggering displayLayer)
                ns = replace(
                    ns,
                    scene_ver=ns.scene_ver + 1,
                    needs_compose_draw=True,
                    ca_needs_display=True,
                    ccv_needs_sync_draw=True,
                )
            else:
                ns = replace(ns, ca_needs_display=False, ccv_is_display_requested=False)
            ns = on_empty_bounds(ns)
            transitions.append(("EXT:bounds_collapse_stay_0x0->1x1+onEmptyBounds", ns))

        if s.rem_mem_warnings > 0 and s.mem_listener_active:
            ns = replace(s, rem_mem_warnings=s.rem_mem_warnings - 1)
            if (not ns.view_is_disposed) and (not ns.attached):
                # HybridMetalView.memoryWarningListener: cancelOffWindowDrawableRelease(), releaseOffWindowDrawables(), releaseRenderingResources()
                ns = replace(ns, offwindow_purge_timer_active=False)
                ns = begin_drain_rendering_pipeline(ns, MT_WAIT_BARRIER_MEMWARN_PURGE)
                transitions.append(("LIFECYCLE:memoryWarning(offWindow)->purgeDrawables+releaseResources", ns))
            else:
                transitions.append(("LIFECYCLE:memoryWarning(attached)->noop", ns))

        if s.rem_disposes > 0:
            ns = replace(
                s,
                rem_disposes=s.rem_disposes - 1,
                view_is_disposed=True,
                offwindow_purge_timer_active=False,
                mem_listener_active=False,
                is_disposed=True,
                needs_redraw_flag=False,
            )
            ns = cancel_pending_retry_timer(ns)
            ns = enqueue_barrier(ns, MT_WAIT_BARRIER_DISPOSE)
            transitions.append(("LIFECYCLE:dispose()->awaitBarrier", ns))

    else:
        # Even AFTER dispose(), the app/scene can STILL transition between foreground & background!
        # (Tests PendingForegroundContextDisposal flush AND checks whether deferred dispose in BG is safe!)
        if s.rem_bg_cycles > 0:
            if s.scene_in_foreground and (s.rem_bg_cycles % 2 == 0):
                # Note: setInBackground(true) returns immediately when isDisposed == true!
                ns = replace(
                    s,
                    scene_in_foreground=False,
                    bg_suspended=True,
                    rem_bg_cycles=s.rem_bg_cycles - 1,
                )
                transitions.append(("LIFECYCLE:didEnterBackground_after_dispose(isDisposed=True_noop!)", ns))
            elif (not s.scene_in_foreground) and (s.rem_bg_cycles % 2 == 1):
                ns = replace(
                    s,
                    scene_in_foreground=True,
                    bg_suspended=False,
                    rem_bg_cycles=s.rem_bg_cycles - 1,
                )
                ns = _flush_pending_fg_disposals(ns)
                transitions.append(("LIFECYCLE:willEnterForeground_after_dispose->flushPendingFgDisposals", ns))

        if s.rem_bg_stay > 0 and s.scene_in_foreground:
            ns = replace(
                s,
                scene_in_foreground=False,
                bg_suspended=True,
                rem_bg_stay=s.rem_bg_stay - 1,
            )
            transitions.append(("LIFECYCLE:didEnterBackground_stay_after_dispose(isDisposed=True_noop!)", ns))

    return transitions


def _flush_pending_fg_disposals(s: State) -> State:
    """Matches PendingForegroundContextDisposal.flush() (L1121-1144)."""
    if not s.pending_fg_disposals:
        return s
    ns = s
    for ctx_dirty, drw_rel in s.pending_fg_disposals:
        ns = close_gpu_context_checked(
            ns, "PendingForegroundContextDisposal.flush",
            ctx_dirty=ctx_dirty, dirty_drw_rel=drw_rel, update_fields=False,
        )
        ns = replace(ns, queue_release_count=ns.queue_release_count + 1)
    return replace(ns, pending_fg_disposals=())


def _mt_render(s: State, cfg: ScenarioConfig, wait_until_completion: bool) -> List[Tuple[str, State]]:
    """Literally mirrors HybridMetalRedrawer.render (52781034039 L581-679)."""
    if s.is_disposed:
        return [("render(disposed_noop)", s)]

    ns = replace(s, is_draw_recursive_call=True)
    is_retry = ns.is_retry_draw_scheduled
    ns = cancel_pending_retry_timer(ns)

    if not is_retry:
        ns = replace(ns, retry_count=0)
    if ns.is_in_background:
        ns = replace(ns, needs_redraw_flag=True)
        if wait_until_completion:
            ns = replace(ns, pending_sync_retry=True, pending_sync_retry_expected=True)
        ns = resolve_frame(ns, ns.latest_req_fid)
        ns = finalize_render_try_finally(ns)
        return [("render(inBackground)->skip+needsRedraw=True", ns)]

    # Empty / sub-pixel bounds path (L616-637): drains draw(canvas) & interop WITHOUT touching Metal!
    if ns.is_empty_bounds or ns.layer_drawable_px <= 0:
        if not ns.pic_recorder_open:
            ns = add_violation(ns, "I8", "pictureRecorder used after close() in empty-bounds render!")
            ns = finalize_render_try_finally(ns)
            return [("render(emptyBounds)->UAF_pictureRecorder", ns)]
        ns = replace(ns, needs_compose_draw=False)
        # Drain interop if needed
        if needs_interop_sync(ns) or ns.is_interop_active:
            for tx_tag, s_tx in perform_interop_tx_on_present(ns, cfg, ns.scene_ver, sync_done_in_commit=False):
                if s_tx.is_disposed:
                    s_tx = finalize_render_try_finally(s_tx)
                    return [(f"render(emptyBounds)->{tx_tag}->disposed_abort", s_tx)]
                ns = s_tx
        ns = replace(ns, needs_redraw_flag=True, retry_count=0)
        if wait_until_completion:
            ns = replace(ns, pending_sync_retry=True, pending_sync_retry_expected=True)
        ns = resolve_frame(ns, ns.latest_req_fid)
        ns = finalize_render_try_finally(ns)
        return [("render(isEmptyBounds)->drainDraw+interop_noMetal+resolve", ns)]

    if not ns.pic_recorder_open:
        ns = add_violation(ns, "I8", "pictureRecorder used after close()!")
        ns = finalize_render_try_finally(ns)
        return [("render->UAF_pictureRecorder", ns)]

    out: List[Tuple[str, State]] = []

    # #64 P2 #3: Re-entrant dispose() during draw(canvas) — normal return!
    if ns.rem_reentrant_dispose_draw > 0 and ns.rq_pc == RQ_IDLE and len(ns.rq_queue) == 0:
        ns_rd = replace(ns, rem_reentrant_dispose_draw=ns.rem_reentrant_dispose_draw - 1, needs_compose_draw=False)
        ns_rd = run_reentrant_dispose_sync(ns_rd, "draw(canvas)")
        # Back in recordPicture(): pictureRecorder.finishRecordingAsPicture() runs!
        if not ns_rd.pic_recorder_open:
            ns_rd = add_violation(ns_rd, "I8", "#64 P2 #3: EXC_BAD_ACCESS — pictureRecorder closed BEFORE finishRecordingAsPicture()!")
        # recordPicture() checks if (isDisposed) { picture.close(); null } -> returns null -> render() finally closes pictureRecorder!
        ns_rd = finalize_render_try_finally(ns_rd)
        out.append(("render->reentrant_dispose_in_draw->deferred_close_ok", ns_rd))

    # #64 P2 #3: Re-entrant dispose() during draw(canvas) AND draw() throws!
    if ns.rem_reentrant_dispose_draw_throw > 0 and ns.rq_pc == RQ_IDLE and len(ns.rq_queue) == 0:
        ns_rdt = replace(ns, rem_reentrant_dispose_draw_throw=ns.rem_reentrant_dispose_draw_throw - 1, needs_compose_draw=False)
        ns_rdt = run_reentrant_dispose_sync(ns_rdt, "draw(canvas)+throw")
        if not ns_rdt.pic_recorder_open:
            ns_rdt = add_violation(ns_rdt, "I8", "#64 P2 #3: EXC_BAD_ACCESS — pictureRecorder closed BEFORE catch finishRecordingAsPicture()!")
        ns_rdt = resolve_frame(ns_rdt, ns_rdt.latest_req_fid)
        ns_rdt = finalize_render_try_finally(ns_rdt)
        out.append(("render->reentrant_dispose_in_draw_throw->deferred_close_ok", ns_rdt))

    if ns.rem_draw_exc > 0 and can_inject_exc_for_ver(cfg, ns.scene_ver):
        ns_exc = replace(ns, rem_draw_exc=ns.rem_draw_exc - 1)
        ns_exc = resolve_frame(ns_exc, ns_exc.latest_req_fid)
        ns_exc = finalize_render_try_finally(ns_exc)
        out.append(("render->draw_exception(clean_reset+resolve)", ns_exc))

    pic_id = ns.next_pic_id
    sver = ns.scene_ver
    ns = replace(
        ns,
        next_pic_id=pic_id + 1,
        open_pics=ns.open_pics + (pic_id,),
        needs_compose_draw=False,
        needs_redraw_flag=False,
    )

    eff_wait = wait_until_completion or ns.pending_sync_retry
    if cfg.check_retry_sync_preservation_i6 and ns.pending_sync_retry_expected and (not eff_wait):
        ns = add_violation(ns, "I6", "Astra #4: Failed synchronous draw retried without waitUntilCompletion=true (lost sync retry)!")
    has_interop = needs_interop_sync(ns)
    use_transacted = eff_wait or ns.is_forced_pwt or ns.is_interop_active or has_interop

    if not use_transacted:
        if cfg.check_retry_sync_preservation_i6 and ns.pending_sync_retry_expected:
            ns = add_violation(ns, "I6", "Failed synchronous draw retried on ASYNC path!")
        if cfg.check_no_stale_reattach_flash and ns.reattach_needs_sync_check:
            ns = add_violation(ns, "I6", "#62 P1 #3: Stale front-buffer flash — re-attach with needsRedraw rendered ASYNC instead of transacted!")
        ns = set_presents_with_transaction(ns, False, from_display_layer=True)
        fid = ns.latest_req_fid + 1
        frame = (fid, sver, ns.size_gen, ns.layer_drawable_px, pic_id, ns.cancel_gen)
        ns = replace(ns, latest_req_fid=fid, pending_sync_retry_expected=False, reattach_needs_sync_check=False)
        ns, should_dispatch = submit_next_frame_for_render_loop(ns, frame)
        if should_dispatch:
            ns = replace(ns, rq_queue=ns.rq_queue + ("LOOP",))
        ns = finalize_render_try_finally(ns)
        out.append((f"render_async(fid={fid},v={sver},dispatch={should_dispatch})", ns))
    else:
        needs_switch = not ns.current_pwt
        if needs_switch or ns.needs_context_reset:
            if needs_switch:
                ns = enqueue_barrier(ns, MT_WAIT_BARRIER_SYNC_DRAW)
                ns = replace(ns, mt_pending_sync_frame=(sver, pic_id, eff_wait, has_interop))
                out.append((f"render_transacted(v={sver},effWait={eff_wait})->switch_pwt_awaitBarrier", ns))
            else:
                ns = replace(
                    ns,
                    mt_pc=MT_WAIT_INFLIGHT_SYNC_RESET,
                    mt_pending_sync_frame=(sver, pic_id, eff_wait, has_interop),
                )
                out.append((f"render_transacted(v={sver})->wait_for_context_reset", ns))
        else:
            for lbl, s_after in render_transacted_on_main_thread(
                ns, cfg, sver, pic_id, eff_wait, has_interop
            ):
                out.append((lbl, s_after))

    return out


# ---------------------------------------------------------------------------
# Invariant Checker
# ---------------------------------------------------------------------------

def is_runtime_settled(s: State) -> bool:
    return (
        s.mt_pc == MT_IDLE
        and s.rq_pc == RQ_IDLE
        and len(s.rq_queue) == 0
        and not s.ca_needs_display
        and s.pending_retry_timer is None
        and not s.offwindow_purge_timer_active
        and len(s.mt_async_blocks) == 0
        and len(s.gpu_cbs) == 0
    )


def are_cycles_done(s: State, cfg: ScenarioConfig) -> bool:
    m28_done = (not cfg.allow_detach_while_bg_same_scene) or (s.m28_phase == 4)
    post_idle_done = (not cfg.post_idle_pure_compose_frame) or s.post_idle_frame_injected
    det_layer_done = (cfg.detached_interop_layer_mode == "") or (s.detached_layer_phase >= 2)
    return (
        m28_done
        and post_idle_done
        and det_layer_done
        and s.rem_invalidations == 0
        and s.rem_sync_draws == 0
        and s.rem_bg_cycles == 0
        and s.rem_bg_stay == 0
        and s.rem_detach_cycles == 0
        and s.rem_detach_stay == 0
        and s.rem_trait_scale_changes == 0
        and s.rem_resizes == 0
        and s.rem_zero_pulses == 0
        and s.rem_zero_stay == 0
        and s.rem_subpixel_pulses == 0
        and s.rem_mem_warnings == 0
        and s.rem_disposes == 0
        and s.interop_step_idx == len(cfg.interop_toggle_ops)
    )


def check_state_invariants(s: State, cfg: ScenarioConfig, is_dead_end: bool) -> List[Tuple[str, str]]:
    found: List[Tuple[str, str]] = []
    enabled = set(cfg.check_invariants)

    for inv, msg in s.violations:
        if inv in enabled:
            found.append((inv, msg))

    if "I4" in enabled:
        if len(s.held_drawables) > MAX_DRAWABLES:
            found.append(("I4", f"Drawable pool overflow: {len(s.held_drawables)} > {MAX_DRAWABLES}"))
        if s.inflight_group_count < 0 or s.inflight_cbs < 0:
            found.append(("I4", f"Negative inflight count: cbs={s.inflight_cbs}, group={s.inflight_group_count}"))

    if is_dead_end and "I4" in enabled:
        if s.mt_pc != MT_IDLE or s.rq_pc != RQ_IDLE or s.submit_lock_owner is not None:
            found.append(("I4", f"DEADLOCK! mt_pc={s.mt_pc}, rq_pc={s.rq_pc}, submitLock={s.submit_lock_owner}, inflight={s.inflight_cbs}"))

    settled = is_runtime_settled(s)
    cycles_done = are_cycles_done(s, cfg)

    if settled and (is_dead_end or cycles_done):
        if "I4" in enabled:
            if s.open_pics:
                found.append(("I4", f"Leaked unclosed Picture(s) at quiescence: {s.open_pics}"))
            if s.held_drawables:
                found.append(("I4", f"Leaked CAMetalDrawable(s) at quiescence: {s.held_drawables}"))
            if s.inflight_group_count != 0 or s.inflight_cbs != 0:
                found.append(("I4", f"Unbalanced inflight at quiescence: cbs={s.inflight_cbs}, group={s.inflight_group_count}"))
            if s.next_frame_slot is not None:
                found.append(("I4", f"Stranded nextFrameForRenderLoop={s.next_frame_slot} at quiescence!"))
            if s.submit_lock_owner is not None:
                found.append(("I4", f"Leaked submitLock held by {s.submit_lock_owner} at quiescence!"))

        if s.is_disposed:
            if "I8" in enabled:
                if has_invalidations(s):
                    found.append(("I8", f"hasInvalidations==true after dispose (res={s.highest_res_fid} < req={s.latest_req_fid})"))
                if s.pic_recorder_open:
                    found.append(("I8", "pictureRecorder still open after dispose settled!"))
                if s.context_alive:
                    found.append(("I8", "GpuContext still alive after dispose settled!"))
                if s.scene_in_foreground and s.pending_fg_disposals:
                    found.append(("I8", f"PendingForegroundContextDisposal never flushed after returning to foreground! ({len(s.pending_fg_disposals)} entries)"))
                expected_q_rel = 1 if (s.scene_in_foreground or not s.pending_fg_disposals) else 0
                if s.queue_release_count != expected_q_rel:
                    found.append(("I8", f"CachedMetalCommandQueue.release count={s.queue_release_count} != {expected_q_rel} after dispose settled!"))
                if s.pending_retry_timer is not None:
                    found.append(("I8", f"Retry NSTimer still active after dispose: {s.pending_retry_timer}"))
                if s.offwindow_purge_timer_active:
                    found.append(("I8", "Off-window drawable release NSTimer still active after dispose!"))
                if s.pending_deferred_dispose_ctx or s.pending_deferred_dispose_queue:
                    found.append(("I8", "Pending deferred dispose never executed!"))
        else:
            if s.bounds_size <= 0:
                if "I4" in enabled and has_invalidations(s):
                    found.append(("I4", f"PERMANENT hasInvalidations==true HANG while bounds<=0! (res={s.highest_res_fid} < req={s.latest_req_fid})"))
                if cfg.allow_zero_bounds_with_invalidation and s.needs_compose_draw:
                    found.append(("I1", "ComposeZeroSizeContainerTest HANG: mediator.needsComposeSceneDraw never cleared after resize to 0x0!"))
            elif cfg.check_retry_termination_i1:
                if "I1" in enabled:
                    if has_invalidations(s):
                        found.append(("I1", f"Retry termination failed: hasInvalidations still TRUE (res={s.highest_res_fid} < req={s.latest_req_fid})"))
                    if s.retry_count != 0:
                        found.append(("I1", f"Retry termination failed: retry_count={s.retry_count} != 0 after giving up"))
                    if cfg.permanent_nil_drawable and s.max_observed_retry_count != MAX_RETRY_COUNT:
                        found.append(("I1", f"Expected max_observed_retry_count == {MAX_RETRY_COUNT}, got {s.max_observed_retry_count}"))
            elif s.scene_in_foreground and s.attached and s.bounds_size > 0 and s.layer_drawable_px > 0:
                if "I1" in enabled:
                    if s.is_in_background:
                        found.append(("I1", "FROZEN IN BACKGROUND! isInBackground stuck TRUE while scene is in foreground and view is attached!"))
                    if s.presented_ver < s.scene_ver:
                        found.append((
                            "I1",
                            f"LOST FRAME! Quiescent with presented_ver={s.presented_ver} < scene_ver={s.scene_ver} "
                            f"(needsRedraw={s.needs_redraw_flag}, inBg={s.is_in_background}, hasInv={has_invalidations(s)}, "
                            f"isSched={s.is_render_loop_scheduled}, res={s.highest_res_fid}, req={s.latest_req_fid})"
                        ))
                    if has_invalidations(s):
                        found.append(("I1", f"PERMANENT hasInvalidations==true HANG! res={s.highest_res_fid} < req={s.latest_req_fid}"))
                if "I7" in enabled and cfg.scene_invalidations == 1 and s.scene_ver >= 1:
                    if s.presented_ver < s.scene_ver:
                        found.append(("I7", f"DROPPED SINGLE-FRAME IMPULSE! presented_ver={s.presented_ver} < scene_ver={s.scene_ver}"))
                if "I6" in enabled:
                    if s.interop_pending_actions > 0 or s.interop_pending_view_only or s.removed_layers_tx_pending:
                        found.append(("I6", f"STRANDED UIKit interop transaction! pending={s.interop_pending_actions}"))
                if "I5" in enabled:
                    if (not s.interop_mounted) and (not s.is_forced_pwt) and s.interop_pending_actions == 0 and s.presented_count > 0:
                        # #62 P1 #2: Direct scanout invariant:
                        # - metalLayer.opaque MUST match canBeOpaque immediately after interop ends
                        # - framebufferOnly MUST be false (#21)
                        # - presentsWithTransaction MUST be false whenever the last presented frame was
                        #   a pure-Compose frame (post_idle_pure_compose_frame verifies return to false!)
                        if s.last_presented_pure_compose and s.layer_pwt:
                            found.append(("I5", "Direct scanout broken: presentsWithTransaction stuck TRUE on pure-Compose frame!"))
                        if cfg.post_idle_pure_compose_frame and s.post_idle_frame_injected and s.layer_pwt:
                            found.append(("I5", "Direct scanout broken: follow-up pure-Compose frame did NOT return presentsWithTransaction to FALSE!"))
                        if cfg.post_idle_pure_compose_frame and s.post_idle_frame_injected and (not s.last_presented_pure_compose):
                            found.append(("I5", "Direct scanout broken: follow-up pure-Compose frame was forced onto TRANSACTED path (isInteropActive leaked?)!"))
                        if s.layer_opaque != s.can_be_opaque:
                            found.append(("I5", f"Direct scanout broken: metalLayer.opaque={s.layer_opaque} != canBeOpaque={s.can_be_opaque}"))
                        if s.layer_fb_only:
                            found.append(("I5", "Skia corruption risk (#21): metalLayer.framebufferOnly == TRUE!"))

    return found


def run_bfs(cfg: ScenarioConfig) -> Dict[str, Any]:
    init = make_initial_state(cfg)
    queue: deque[State] = deque([init])
    parent: Dict[State, Optional[Tuple[State, str]]] = {init: None}
    depth_map: Dict[State, int] = {init: 0}

    first_by_inv: Dict[str, Tuple[int, str, List[str], State]] = {}

    states_explored = 0
    transitions_explored = 0
    truncated = False

    while queue:
        if states_explored >= cfg.max_states:
            truncated = True
            break
        cur = queue.popleft()
        cur_d = depth_map[cur]
        states_explored += 1

        nexts = step(cur, cfg)
        transitions_explored += len(nexts)
        is_dead_end = (len(nexts) == 0)

        viols = check_state_invariants(cur, cfg, is_dead_end)
        if viols:
            trace = _reconstruct_trace(cur, parent)
            for inv, msg in viols:
                if inv not in first_by_inv:
                    first_by_inv[inv] = (cur_d, msg, trace, cur)
            if cur.violations:
                continue

        for lbl, nxt in nexts:
            if nxt not in parent:
                parent[nxt] = (cur, lbl)
                depth_map[nxt] = cur_d + 1
                queue.append(nxt)

    return {
        "name": cfg.name,
        "description": cfg.description,
        "states": states_explored,
        "transitions": transitions_explored,
        "truncated": truncated,
        "first_by_inv": first_by_inv,
    }


def _reconstruct_trace(s: State, parent: Dict[State, Optional[Tuple[State, str]]]) -> List[str]:
    steps: List[str] = []
    cur: Optional[State] = s
    while cur is not None:
        p = parent[cur]
        if p is None:
            break
        prev, lbl = p
        steps.append(lbl)
        cur = prev
    steps.reverse()
    return steps


# ---------------------------------------------------------------------------
# Full 53-Model Exhaustive Suite for Carbon Fix Commit 52781034039
# (All 40 prior models M01-M37 + 13 Carbon bug-class models M38-M50)
# ---------------------------------------------------------------------------

SCENARIOS: List[ScenarioConfig] = [
    # --- Original 40 models (M01-M37), updated for #62 P1 #2 (post_idle_pure_compose_frame) ---
    ScenarioConfig(
        name="M01_initial_sync_launch_then_pure_compose",
        description="Initial sync launch keeps pwt=true across commit, then next pure-Compose frame flips pwt=false -> I1, I5, I7",
        initial_needs_sync_draw=True,
        post_idle_pure_compose_frame=True,
    ),
    ScenarioConfig(
        name="M02_pure_async_single_frame_impulse",
        description="Steady-state pure Compose single-frame impulse -> I1, I5, I7",
        scene_invalidations=1,
    ),
    ScenarioConfig(
        name="M03_async_burst_coalescing",
        description="3-frame pure Compose async burst -> coalescing, fresher-frame swap, Picture ownership, monotonic delivery",
        scene_invalidations=3,
    ),
    ScenarioConfig(
        name="M04_async_then_sync_monotonic",
        description="Async v1 inflight + sync draw v2 + pure-Compose v3 -> I2 monotonic & I5 pwt returns false",
        scene_invalidations=1,
        sync_draw_requests=1,
        post_idle_pure_compose_frame=True,
    ),
    ScenarioConfig(
        name="M05_async_then_interop_mount_monotonic",
        description="Async v1 inflight + UIKitView mount (wait=False) -> I2 monotonic & I6 interop sync",
        scene_invalidations=1,
        interop_toggle_ops=("mount",),
    ),
    ScenarioConfig(
        name="M06_bg_during_async_submit_lock_window",
        description="didEnterBackground at EVERY RQ PC (incl. contending on widened submitLock) + FG return -> I1, I3, I4",
        scene_invalidations=1,
        allow_background_cycle=1,
    ),
    ScenarioConfig(
        name="M07_bg_after_transacted_wait_false",
        description="didEnterBackground while transacted wait=False CB is scheduled-not-completed -> I3 zero BG GPU execution",
        interop_toggle_ops=("mount",),
        allow_background_cycle=1,
    ),
    ScenarioConfig(
        name="M08_bg_with_invalidation_and_retry_timer",
        description="Invalidation/retry firing while backgrounded + FG return -> I1, I3, I4",
        scene_invalidations=1,
        allow_background_cycle=1,
        allow_bg_invalidation=True,
        nil_drawable_budget=1,
    ),
    ScenarioConfig(
        name="M09_nil_drawable_transient_5_retries_ok",
        description="Transient 5 nil drawables (within MAX_RETRY_COUNT=5) then recovery -> I1, I4, I7",
        scene_invalidations=1,
        nil_drawable_budget=5,
        max_nil_per_scene_ver=5,
    ),
    ScenarioConfig(
        name="M11_nil_drawable_then_zero_bounds_stay",
        description="Nil drawable -> bounds collapse to 0x0 and stay 0x0 -> verify I4 zero hasInvalidations hang",
        scene_invalidations=1,
        nil_drawable_budget=1,
        allow_zero_bounds_stay=1,
        check_invariants=("I4", "I8"),
    ),
    ScenarioConfig(
        name="M11b_nil_drawable_zero_bounds_pulse_recovery",
        description="Nil drawable -> bounds collapse 0x0 -> bounds restore 2x2 -> full I1, I4, I7 recovery",
        scene_invalidations=1,
        nil_drawable_budget=1,
        allow_zero_bounds_pulse=1,
    ),
    ScenarioConfig(
        name="M12_stale_retry_count_fresh_invalidation",
        description="v1 exhausts 5 nil retries (rc=5) -> fresh scene invalidation v2 arrives before displayLayer -> v2 gets full 5-retry budget via hasNewDrawInvalidation (I1, I4)!",
        scene_invalidations=1,
        nil_drawable_budget=10,
        max_nil_per_scene_ver=5,
        m12_fresh_after_max_retries=True,
        check_invariants=("I1", "I4"),
        max_states=200_000,
    ),
    ScenarioConfig(
        name="M13_nil_drawable_transacted_interop_3_retries",
        description="UIKitView mount/unmount with 3 transient nil drawables per version + follow-up pure Compose -> I1, I5, I6 recovery",
        interop_toggle_ops=("mount", "unmount"),
        post_idle_pure_compose_frame=True,
        nil_drawable_budget=3,
        max_nil_per_scene_ver=3,
    ),
    ScenarioConfig(
        name="M14_detach_reattach_same_bounds",
        description="Single-frame impulse -> detach & reattach with unchanged bounds -> sync draw on needsRedraw (I1, I4, I6, I7, I8)",
        scene_invalidations=1,
        allow_detach_reattach=1,
        check_no_stale_reattach_flash=True,
    ),
    ScenarioConfig(
        name="M15_scale_change_on_reattach",
        description="Single-frame impulse -> detach & reattach with screen.scale 1x->2x -> I1, I4, I7",
        scene_invalidations=1,
        allow_detach_reattach=1,
        allow_scale_change_on_attach=True,
    ),
    ScenarioConfig(
        name="M16_memory_warning_off_window_mid_flight",
        description="Async frame + detach + MemoryWarning purging drawables & releasing GpuContext + reattach -> I1, I4, I8",
        scene_invalidations=1,
        allow_detach_reattach=1,
        allow_memory_warning=1,
    ),
    ScenarioConfig(
        name="M17_uikit_interop_mount_update_unmount_then_async",
        description="Mount UIKitView -> update -> unmount -> follow-up pure Compose frame -> I1, I4, I5 (pwt=false), I6",
        interop_toggle_ops=("mount", "update_view", "unmount"),
        post_idle_pure_compose_frame=True,
    ),
    ScenarioConfig(
        name="M18_animate_size_transition_finish_then_pure_compose",
        description="animateSizeTransition finishes (no premature pwt flip) -> next pure-Compose frame flips pwt=false -> I5",
        initial_forced_pwt_anim=True,
        post_idle_pure_compose_frame=True,
    ),
    ScenarioConfig(
        name="M19_dispose_at_every_pc_normal",
        description="dispose() + removeFromSuperview() at every PC (normal GPU completion) -> I4, I8",
        scene_invalidations=1,
        nil_drawable_budget=1,
        allow_dispose=1,
        check_invariants=("I4", "I8"),
    ),
    ScenarioConfig(
        name="M19b_dispose_with_1s_wait_timeout_deferred",
        description="dispose() hitting 1s timeout while GPU CB executing -> verify deferred context.close() & queue.release()==1 (I4, I8)!",
        scene_invalidations=1,
        allow_dispose=1,
        wait_timeout_budget=1,
        check_invariants=("I4", "I8"),
    ),
    ScenarioConfig(
        name="M20_release_resources_with_1s_wait_timeout",
        description="MemoryWarning releaseRenderingResources() hitting 1s timeout -> deferred needsContextReset (I1, I4, I8)",
        scene_invalidations=1,
        allow_detach_reattach=1,
        allow_memory_warning=1,
        wait_timeout_budget=1,
        check_invariants=("I1", "I4", "I8"),
    ),
    ScenarioConfig(
        name="M21a_exception_transacted_and_interop",
        description="Exceptions in transacted drawPicture & interop performTransaction -> zero leak, needsContextReset, isInteropActive reset",
        interop_toggle_ops=("mount", "unmount"),
        allow_encode_exception_transacted=1,
        allow_interop_tx_exception=1,
        fault_only_before_ver=2,
        check_invariants=("I4", "I5"),
    ),
    ScenarioConfig(
        name="M21b_exception_async_render_loop_recovery",
        description="Exception in renderAndPresentAsync(v1) + new invalidation v2 -> startRenderLoop finally recovers & presents v2 (I1, I4)!",
        scene_invalidations=2,
        allow_encode_exception_async=1,
        fault_only_before_ver=1,
        check_invariants=("I1", "I4"),
    ),
    ScenarioConfig(
        name="M21c_exception_async_with_concurrent_barrier_redispatch",
        description="Exception in renderAndPresentAsync(v1) while v2 queued + concurrent sync barrier racing with startRenderLoop redispatch (I1, I2, I4, I5)!",
        scene_invalidations=2,
        sync_draw_requests=1,
        allow_encode_exception_async=1,
        fault_only_before_ver=1,
        check_invariants=("I1", "I2", "I4", "I5"),
        max_states=150_000,
    ),
    ScenarioConfig(
        name="M22_backpressure_drawable_starvation",
        description="4 rapid async frames + sync draw barrier with 3-drawable pool -> MAX_INFLIGHT=2 prevents nextDrawable() stall (I1, I2, I4, I5)",
        scene_invalidations=4,
        sync_draw_requests=1,
        check_invariants=("I1", "I2", "I4", "I5"),
        check_barrier_nd_stall_i4=True,
        max_states=150_000,
    ),
    ScenarioConfig(
        name="M23_null_commandBuffer_pre_submit",
        description="queue.commandBuffer()==null (pre-submit) + detach + MemoryWarning -> zero orphan GPU CB (I1, I4, I8)",
        scene_invalidations=1,
        null_cb_budget=1,
        allow_detach_reattach=1,
        allow_memory_warning=1,
        check_invariants=("I1", "I4", "I8"),
    ),
    ScenarioConfig(
        name="M24_failed_sync_draw_preserves_sync_retry",
        description="needsSynchronousDraw=true fails nextDrawable() -> retry stays on transacted sync path + pure-Compose frame flips pwt=false (I1, I4, I5, I6)",
        initial_needs_sync_draw=True,
        post_idle_pure_compose_frame=True,
        nil_drawable_budget=1,
        check_invariants=("I1", "I4", "I5", "I6"),
        check_retry_sync_preservation_i6=True,
    ),
    ScenarioConfig(
        name="M25_resize_during_async_draw",
        description="Async frame at S2 + concurrent resize S2->S3 at every RQ PC + pure-Compose follow-up -> I1, I2, I4, I5",
        scene_invalidations=1,
        allow_resize_ops=1,
        post_idle_pure_compose_frame=True,
    ),
    ScenarioConfig(
        name="M26_sync_flip_transient_timeout_recovery",
        description="Async v1 inflight + sync v2 hitting 2 transient 1s waitForInflightCommandBuffers timeouts -> recovers cleanly (I1, I2, I4, I5, I7)",
        scene_invalidations=1,
        sync_draw_requests=1,
        wait_timeout_budget=2,
        post_idle_pure_compose_frame=True,
    ),
    ScenarioConfig(
        name="M27_sync_completed_handler_inside_commit_no_deadlock",
        description="#25 P0 #1: Metal invokes addCompletedHandler synchronously inside commit() on async & transacted + concurrent BG -> zero deadlock, zero BG submit!",
        scene_invalidations=1,
        interop_toggle_ops=("mount", "unmount"),
        allow_background_cycle=1,
        allow_sync_completed_in_commit=True,
        post_idle_pure_compose_frame=True,
    ),
    ScenarioConfig(
        name="M28_bg_detach_fg_reattach_same_scene",
        description="#25 P0 #2 + #62 P0 #1: bg -> detach -> fg (via lastWindowScene) -> reattach same UIWindowScene -> unfreezes & renders cleanly!",
        scene_invalidations=1,
        allow_detach_while_bg_same_scene=True,
    ),
    ScenarioConfig(
        name="M29_compose_zero_size_container_clears_invalidations",
        description="#27 regression: non-zero container resizes to 0x0/Wx0 -> recordPicture(0,0) clears needsComposeSceneDraw & zero hang (I1, I4)!",
        scene_invalidations=0,
        allow_zero_bounds_stay=1,
        allow_zero_bounds_with_invalidation=True,
        check_invariants=("I1", "I4"),
    ),
    ScenarioConfig(
        name="M30_async_submit_exception_rollback_and_recover",
        description="gpuContext.submit() throws inside submitLock on v1 -> needsContextReset + v2 renders cleanly (I1, I4)!",
        scene_invalidations=2,
        allow_submit_exception_async=1,
        fault_only_before_ver=1,
        check_invariants=("I1", "I4"),
    ),
    ScenarioConfig(
        name="M31_async_exception_redispatch_races_with_dispose",
        description="startRenderLoop exception redispatch racing with dispose() + 1s timeout -> zero leaks, zero UAF, queue released once (I4)!",
        scene_invalidations=2,
        allow_encode_exception_async=1,
        allow_dispose=1,
        wait_timeout_budget=1,
        fault_only_before_ver=1,
        check_invariants=("I4",),
    ),
    ScenarioConfig(
        name="M32_draw_exception_resets_recorder_and_recovers",
        description="draw(canvas) throws on v1 -> PictureRecorder resets & v2 renders cleanly with zero leaks (I1, I4, I5)!",
        scene_invalidations=2,
        allow_draw_exception=1,
        fault_only_before_ver=1,
    ),
    ScenarioConfig(
        name="M33_combined_chaos_interop_bg_resize_nil",
        description="Combined chaos: async v1 + UIKitView mount/unmount + BG/FG + resize + transient nil drawable -> verify all I1-I8!",
        scene_invalidations=1,
        interop_toggle_ops=("mount", "unmount"),
        allow_background_cycle=1,
        allow_resize_ops=1,
        nil_drawable_budget=1,
        max_nil_per_scene_ver=5,
        max_states=250_000,
    ),
    ScenarioConfig(
        name="M34_combined_chaos_async_sync_detach_memwarn_timeout",
        description="Combined chaos: 2 async frames + sync draw + detach/reattach + MemoryWarning + 1s timeout -> verify all I1-I8!",
        scene_invalidations=2,
        sync_draw_requests=1,
        allow_detach_reattach=1,
        allow_memory_warning=1,
        wait_timeout_budget=1,
        max_states=250_000,
    ),
    ScenarioConfig(
        name="M35_compacted_nextDrawable_exc_and_makeSurface_null",
        description="Transacted nextDrawable() throw + makeSurface==null on async/transacted -> zero leaks, clean retry & recovery!",
        scene_invalidations=1,
        sync_draw_requests=2,
        null_surface_budget=1,
        allow_next_drawable_exc_tx=1,
        fault_only_before_ver=2,
        check_invariants=("I1", "I2", "I4", "I5", "I6"),
    ),
    ScenarioConfig(
        name="M36_compacted_transacted_post_commit_exc_before_present",
        description="Transacted exception after commit() before presentDrawable() -> !transacted && committed guard still resolves frameId!",
        sync_draw_requests=2,
        allow_post_commit_exc_tx=1,
        fault_only_before_ver=1,
        check_invariants=("I1", "I2", "I4", "I5"),
    ),
    ScenarioConfig(
        name="M37_compacted_dispose_finalize_lock_race_after_timeout",
        description="dispose() unified post-wait finalize lock when GPU CB finishes after waitForInflightCommandBuffers timeout -> queue.release==1, zero UAF!",
        scene_invalidations=2,
        allow_dispose=1,
        wait_timeout_budget=1,
        allow_sync_completed_in_commit=True,
        check_invariants=("I4", "I8"),
    ),

    # =========================================================================
    # NEW CARBON BUG-CLASS MODELS (M38 - M50)
    # =========================================================================
    ScenarioConfig(
        name="M38_carbon_skia_close_context_bg_abort_no_bg_commit",
        description="#64 P0 #1: Async frame + didEnterBackground at EVERY RQ PC + MemoryWarning + dispose -> 0 ~GrDirectContext() BG commits & 0 write-after-release!",
        scene_invalidations=1,
        allow_background_cycle=1,
        allow_memory_warning=1,
        allow_dispose=1,
        check_invariants=("I3", "I4", "I8"),
        max_states=250_000,
    ),
    ScenarioConfig(
        name="M39_carbon_skia_close_context_resize_detach_barrier_no_war",
        description="#64 P0 #1: Async frame + live resize / sync barrier / detach at EVERY RQ PC -> 0 unflushed GrOpsTasks & 0 write-after-release on context.close()!",
        scene_invalidations=2,
        sync_draw_requests=1,
        allow_resize_ops=1,
        allow_detach_reattach=1,
        check_invariants=("I1", "I2", "I3", "I4", "I8"),
        max_states=250_000,
    ),
    ScenarioConfig(
        name="M40_carbon_detached_view_bg_notification_lastWindowScene",
        description="#62 P0 #1: Async frame in submitLock/inflight -> setAttachedToWindow(false) under submitLock -> UISceneDidEnterBackground via lastWindowScene -> 0 BG commits & 0 inflight CBs!",
        scene_invalidations=2,
        allow_detach_stay=1,
        allow_bg_stay=1,
        check_invariants=("I3", "I4"),
        max_states=150_000,
    ),
    ScenarioConfig(
        name="M41_carbon_failed_interop_frame_retry_terminates_at_max",
        description="#63 P0 #1: Interop mount fails permanently (nil drawable) while hasPendingFrameSynchronizedUpdates stays TRUE -> retryCount strictly hits MAX_RETRY_COUNT=5 and terminates!",
        interop_toggle_ops=("mount",),
        permanent_nil_drawable=True,
        check_retry_termination_i1=True,
        check_invariants=("I1", "I4"),
    ),
    ScenarioConfig(
        name="M42_carbon_mtl_cb_error_transacted_waitUntilScheduled",
        description="#62 P1 #4: Transacted sync+interop frame hits MTLCommandBufferStatusError after waitUntilScheduled() (both async & sync completedHandler) -> skips present/interop, preserves pendingSyncRetry, recovers!",
        initial_needs_sync_draw=True,
        interop_toggle_ops=("mount", "unmount"),
        tx_scheduled_error_budget=1,
        allow_sync_completed_in_commit=True,
        post_idle_pure_compose_frame=True,
        check_retry_sync_preservation_i6=True,
        max_states=200_000,
    ),
    ScenarioConfig(
        name="M43a_carbon_mtl_cb_error_async_scheduled_first",
        description="#62 P1 #4: Async pure-Compose frame hits MTLCommandBufferStatusError in addCompletedHandler (scheduled before completed) -> marks needsContextReset & recovers!",
        scene_invalidations=1,
        async_completed_error_budget=1,
        fault_only_before_ver=1,
        allow_completed_before_scheduled_on_error=False,
    ),
    ScenarioConfig(
        name="M43b_carbon_mtl_cb_error_async_completed_before_scheduled",
        description="#62 P1 #4 race: Async frame hits MTLCommandBufferStatusError where addCompletedHandler runs BEFORE addScheduledHandler finishes resolveFrame()!",
        scene_invalidations=1,
        async_completed_error_budget=1,
        fault_only_before_ver=1,
        allow_completed_before_scheduled_on_error=True,
    ),
    ScenarioConfig(
        name="M43c_carbon_mtl_cb_error_after_max_retries_no_scheduled_resolves",
        description="#62 P1 #4 edge: Async frame exhausts MAX_RETRY_COUNT=5 nil drawables, then 6th attempt commits CB that fails with MTLCommandBufferStatusError without addScheduledHandler -> resolves frameId & resets retryCount!",
        scene_invalidations=1,
        nil_drawable_budget=5,
        max_nil_per_scene_ver=5,
        async_completed_error_budget=1,
        skip_scheduled_on_error=True,
        check_retry_termination_i1=True,
        check_invariants=("I1", "I4"),
    ),
    ScenarioConfig(
        name="M44_carbon_mtl_cb_error_transacted_post_present_and_bg",
        description="#62 P1 #4: Transacted wait=False & wait=True frames hit MTLCommandBufferStatusError AFTER waitUntilScheduled() + BG/FG cycle -> recovers cleanly!",
        initial_needs_sync_draw=True,
        interop_toggle_ops=("mount",),
        tx_completed_error_budget=1,
        allow_background_cycle=1,
        max_states=200_000,
    ),
    ScenarioConfig(
        name="M45_carbon_pwt_no_premature_flip_and_clean_return_false",
        description="#62 P1 #2: Interop unmount + animateSizeTransition finish keeps pwt=true across GPU latch (zero <0.1ms race) & returns pwt=false on next pure-Compose frame!",
        initial_forced_pwt_anim=True,
        interop_toggle_ops=("mount", "unmount"),
        post_idle_pure_compose_frame=True,
    ),
    ScenarioConfig(
        name="M46_carbon_reentrant_dispose_during_draw_and_tx",
        description="#64 P2 #3: Re-entrant dispose() during draw(canvas) (normal return & throw) AND inside transaction.performTransaction() -> zero pictureRecorder UAF/double-close!",
        interop_toggle_ops=("mount",),
        allow_reentrant_dispose_in_draw=1,
        allow_reentrant_dispose_in_draw_throw=1,
        allow_reentrant_dispose_in_tx=1,
        check_invariants=("I4", "I8"),
    ),
    ScenarioConfig(
        name="M47a_carbon_detached_interop_layer_pending_actions_no_leak",
        description="#63 P1 #4: [layer1 pure-Compose, layer2 UIKitView] -> detach(layer2) with pending actions -> layer1 follow-up pure-Compose runs async with pwt=false!",
        detached_interop_layer_mode="pending_actions",
        post_idle_pure_compose_frame=True,
    ),
    ScenarioConfig(
        name="M47b_carbon_detached_interop_layer_no_pending_actions_no_leak",
        description="#63 P1 #4: [layer1 pure-Compose, layer2 UIKitView] -> detach(layer2) with no pending actions -> layer1 follow-up pure-Compose runs async with pwt=false!",
        detached_interop_layer_mode="no_pending_actions",
        post_idle_pure_compose_frame=True,
    ),
    ScenarioConfig(
        name="M48_carbon_subpixel_and_offwindow_vram_purge_recovery",
        description="#62 P1 #3 + #63 P1 #3 + #64 P2 #5: Sub-pixel 0.1pt bounds + 500ms off-window 1x1 VRAM purge + re-attach synchronous draw -> zero stale flash, zero hang, full recovery!",
        scene_invalidations=1,
        allow_detach_reattach=1,
        allow_offwindow_purge_timer=True,
        allow_subpixel_bounds_pulse=1,
        check_no_stale_reattach_flash=True,
        max_states=200_000,
    ),
    ScenarioConfig(
        name="M49_carbon_dispose_fg_timeout_then_bg_dirty_context",
        description="#64 P0 #1 edge: Foreground dispose() times out while CB#1 inflight + dirty GpuContext (drawPicture exc on v2), then app enters BG while CB#1 finishes -> checks ~GrDirectContext() in BG!",
        scene_invalidations=2,
        allow_encode_exception_async=1,
        allow_dispose=1,
        wait_timeout_budget=1,
        allow_bg_stay=1,
        check_invariants=("I3", "I4"),
        max_states=200_000,
    ),
    ScenarioConfig(
        name="M49b_carbon_dispose_bg_timeout_then_fg_before_main_block",
        description="#64 P0 #1 reverse TOCTOU: BG dispose() times out while CB#1 inflight + needsContextReset -> CB#1 completes -> app returns to FG BEFORE deferred_dispose main-queue block runs -> checks PendingForegroundContextDisposal leak!",
        scene_invalidations=1,
        async_completed_error_budget=1,
        allow_background_cycle=1,
        allow_dispose=1,
        wait_timeout_budget=2,
        check_invariants=("I3", "I4", "I8"),
        max_states=200_000,
    ),
    ScenarioConfig(
        name="M50_carbon_stage_manager_trait_collection_scale_change",
        description="#62 P1 #5: traitCollectionDidChange updates scale 1x->2x without didMoveToWindow -> updates drawableSize & redraws cleanly!",
        scene_invalidations=1,
        allow_trait_scale_change=1,
    ),
    ScenarioConfig(
        name="M51_astra_detach_reattach_before_submit_no_cancelled_commit",
        description="Astra P1 #2 (13-step BFS): Async frame paused before submitLock + detach & reattach with same bounds -> 0 cancelled GPU commits + fresh sync redraw!",
        scene_invalidations=1,
        allow_detach_reattach=1,
        check_no_stale_reattach_flash=True,
        check_invariants=("I1", "I2", "I4", "I5", "I6", "I7"),
    ),
    ScenarioConfig(
        name="M52_astra_late_sync_completion_error_preserves_sync_retry",
        description="Astra P2 #4 (6-step BFS): Sync draw (wait=True) succeeds waitUntilScheduled() then fails at waitUntilCompleted/completedHandler -> retry stays synchronous!",
        initial_needs_sync_draw=True,
        tx_completed_error_budget=1,
        post_idle_pure_compose_frame=True,
        check_retry_sync_preservation_i6=True,
        check_invariants=("I1", "I4", "I5", "I6"),
    ),
]


def main() -> None:
    total_states = 0
    total_transitions = 0
    total_failures = 0
    truncated_models = 0

    print("=" * 96)
    print("CMP-11262 Hybrid Metal Exhaustive BFS Model Checker — Astra Review Fix")
    print("=" * 96)

    for cfg in SCENARIOS:
        res = run_bfs(cfg)
        total_states += res["states"]
        total_transitions += res["transitions"]
        viols = res["first_by_inv"]
        status = "PASS" if not viols else f"FAIL ({', '.join(sorted(viols.keys()))})"
        trunc_str = " [TRUNCATED]" if res["truncated"] else " [EXHAUSTIVE 100%]"
        if res["truncated"]:
            truncated_models += 1
        print(f"\n[{status}] {cfg.name}{trunc_str}")
        print(f"  Desc: {cfg.description}")
        print(f"  Explored: {res['states']:,} states, {res['transitions']:,} transitions")

        if viols:
            total_failures += len(viols)
            for inv in sorted(viols.keys()):
                depth, msg, trace, _ = viols[inv]
                print(f"  >>> VIOLATION {inv} (shortest trace: {depth} steps):")
                print(f"      Reason: {msg}")
                for i, t in enumerate(trace, 1):
                    print(f"        {i:2d}. {t}")

    print("\n" + "=" * 96)
    print(
        f"SUMMARY: {len(SCENARIOS)} models | {total_states:,} states | {total_transitions:,} transitions | "
        f"TRUNCATED: {truncated_models} | VIOLATIONS: {total_failures}"
    )
    print("=" * 96)


if __name__ == "__main__":
    main()
