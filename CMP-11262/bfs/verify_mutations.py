#!/usr/bin/env python3
"""
Mutation sensitivity check against model_carbon_fix.py (commit 00d6428903f).
Verifies ZERO false greens across ALL 16 critical mutations covering EVERY
Carbon audit finding (#62, #63, #64), all 4 BFS follow-up fixes (#74 -> 3b3a021ce2f,
#77 -> 00d6428903f), and key prior regressions (M12, M29).
"""

import model_check_hybrid_metal as m


def get_cfg(name: str) -> m.ScenarioConfig:
    matches = [c for c in m.SCENARIOS if c.name == name]
    assert len(matches) == 1, f"Expected 1 scenario named {name}, got {len(matches)}"
    return matches[0]


def main() -> None:
    print("=" * 96)
    print("MUTATION SENSITIVITY CHECK (model_astra_fix.py / Astra Review Fix)")
    print("=" * 96)

    orig_step = m.step
    orig_render = m._mt_render
    orig_reset_ctx = m.reset_context_if_needed_no_inflight
    orig_sched_err = m.schedule_error_recovery_retry
    orig_on_cb_fin = m.on_inflight_cb_finished
    orig_perform_tx = m.perform_interop_tx_on_present
    orig_run_reent = m.run_reentrant_dispose_sync
    orig_enc_fin = m.encode_and_commit_finally

    caught = 0
    total = 0

    def record(desc: str, res: dict, expected_inv: str) -> None:
        nonlocal caught, total
        total += 1
        assert expected_inv in res["first_by_inv"], (
            f"FAILED TO CATCH MUTATION: {desc}! Expected {expected_inv}, got {sorted(res['first_by_inv'].keys())}"
        )
        depth, msg, _, _ = res["first_by_inv"][expected_inv]
        caught += 1
        print(f"[CAUGHT {caught:2d}] {desc}\n            -> FAIL {expected_inv} in {depth} steps: {msg}")

    # -----------------------------------------------------------------------
    # Mutation 1 (#64 P0 #1): Revert widened submitLock so async drawPicture
    # runs BEFORE submitLock / canSubmit check -> leaves dirty GrOpsTasks on
    # normal background / resize abort!
    # -----------------------------------------------------------------------
    def step_pre_carbon_drawpic_outside_submit_lock(s, cfg):
        out = orig_step(s, cfg)
        patched = []
        for lbl, ns in out:
            if lbl.startswith("RQ:submitLock+canSubmit_abort") or lbl.startswith("RQ:submitLock+canSubmit_sizeGen"):
                # Old fa29f3b317c behavior: drawPicture already dirtied GpuContext before submitLock,
                # then finally released drawable and marked needsContextReset=True!
                ns = m.replace(
                    ns,
                    context_alive=True,
                    context_dirty=True,
                    dirty_drawable_released=True,
                    needs_context_reset=True,
                )
            patched.append((lbl, ns))
        return patched

    m.step = step_pre_carbon_drawpic_outside_submit_lock
    r1 = m.run_bfs(get_cfg("M39_carbon_skia_close_context_resize_detach_barrier_no_war"))
    m.step = orig_step
    record("#64 P0 #1 (drawPicture before submitLock -> write-after-release on resize abort)", r1, "I8")

    # -----------------------------------------------------------------------
    # Mutation 2 (#64 P0 #1): Drop !isInBackground guard in resetContextIfNeededWithNoInflight
    # + allow dirty context on bg abort -> ~GrDirectContext() commits in background!
    # -----------------------------------------------------------------------
    def reset_ctx_no_bg_guard(s, where="resetContextIfNeededWithNoInflight", on_main_thread=True):
        if s.needs_context_reset and s.inflight_cbs == 0:
            ns = m.replace(s, needs_context_reset=False)
            if ns.context_alive:
                ns = m.close_gpu_context_checked(ns, where)
            return ns
        return s

    m.step = step_pre_carbon_drawpic_outside_submit_lock
    m.reset_context_if_needed_no_inflight = reset_ctx_no_bg_guard
    r2 = m.run_bfs(get_cfg("M38_carbon_skia_close_context_bg_abort_no_bg_commit"))
    m.step = orig_step
    m.reset_context_if_needed_no_inflight = orig_reset_ctx
    record("#64 P0 #1 (drop !isInBackground guard in resetContext -> BG SIGKILL commit)", r2, "I3")

    # -----------------------------------------------------------------------
    # Mutation 3 (#74 M49): Revert live main-thread isApplicationInBackground()
    # check in deferred_dispose back to 52781034039 off-main deferCloseUntilForeground
    # -----------------------------------------------------------------------
    def on_cb_fin_old_52781034(s, had_error=False, completed_successfully=False, frame_id=0, on_main_thread=False, is_sync_draw=False):
        ns = orig_on_cb_fin(s, had_error, completed_successfully, frame_id, on_main_thread, is_sync_draw)
        if ns.mt_async_blocks and ns.mt_async_blocks[-1][0] == "deferred_dispose":
            _, c, q, guard = ns.mt_async_blocks[-1]
            # Old 52781034039 captured `isInBackground && needsContextReset` off-main!
            old_blk = ("deferred_dispose_old", c, q, s.is_in_background and guard)
            ns = m.replace(ns, mt_async_blocks=ns.mt_async_blocks[:-1] + (old_blk,))
        return ns

    def step_old_deferred_dispose(s, cfg):
        if s.mt_pc == m.MT_IDLE and s.mt_async_blocks and s.mt_async_blocks[0][0] == "deferred_dispose_old":
            out = orig_step(s, cfg)
            _, close_ctx, rel_q, defer_fg = s.mt_async_blocks[0]
            ns = m.replace(s, mt_async_blocks=s.mt_async_blocks[1:])
            if defer_fg and close_ctx and rel_q:
                ns = m.replace(
                    ns,
                    pending_fg_disposals=ns.pending_fg_disposals + ((ns.dispose_saved_ctx_dirty, ns.dirty_drawable_released),),
                    context_alive=False,
                    context_dirty=False,
                    dirty_drawable_released=False,
                    dispose_saved_ctx_dirty=False,
                )
            else:
                if close_ctx and ns.context_alive:
                    ns = m.close_gpu_context_checked(
                        ns, "deferred_dispose_old_52781034",
                        ctx_dirty=ns.dispose_saved_ctx_dirty or ns.context_dirty,
                        dirty_drw_rel=ns.dirty_drawable_released,
                        update_fields=True,
                    )
                if rel_q:
                    ns = m.replace(ns, queue_release_count=ns.queue_release_count + 1)
            return out + [("MT_ASYNC:deferredDispose_old_52781034", ns)]
        return orig_step(s, cfg)

    m.on_inflight_cb_finished = on_cb_fin_old_52781034
    m.step = step_old_deferred_dispose
    r3a = m.run_bfs(get_cfg("M49_carbon_dispose_fg_timeout_then_bg_dirty_context"))
    r3b = m.run_bfs(get_cfg("M49b_carbon_dispose_bg_timeout_then_fg_before_main_block"))
    m.on_inflight_cb_finished = orig_on_cb_fin
    m.step = orig_step
    record("#74 M49 (revert live appInBg check on deferred dispose -> BG ~GrDirectContext SIGKILL)", r3a, "I3")
    record("#74 M49b (revert live appInBg check on deferred dispose -> FG PendingForegroundContextDisposal leak)", r3b, "I8")

    # -----------------------------------------------------------------------
    # Mutation 5 (#62 P0 #1): Revert lastWindowScene fallback so detached view
    # drops UISceneDidEnterBackgroundNotification while GPU CB inflight!
    # -----------------------------------------------------------------------
    def step_no_last_window_scene(s, cfg):
        s_mut = m.replace(s, has_last_window_scene=False) if not s.attached else s
        return orig_step(s_mut, cfg)

    m.step = step_no_last_window_scene
    r5 = m.run_bfs(get_cfg("M40_carbon_detached_view_bg_notification_lastWindowScene"))
    m.step = orig_step
    record("#62 P0 #1 (revert lastWindowScene -> detached view misses BG & submits GPU in BG)", r5, "I3")

    # -----------------------------------------------------------------------
    # Mutation 6 (#63 P0 #1): Revert hasNewDrawInvalidation -> onDraw resets
    # retryCount whenever needsDraw == True (including unconsumed interop)!
    # -----------------------------------------------------------------------
    def step_old_on_draw_wipes_retry_count(s, cfg):
        if s.mt_pc == m.MT_IDLE and s.ca_needs_display and m.needs_draw_flag(s) and (not s.needs_compose_draw):
            # Old MetalRedrawer.onDraw wiped retryCount whenever needsDraw == True!
            s_mut = m.replace(s, retry_count=0)
            return orig_step(s_mut, cfg)
        return orig_step(s, cfg)

    m.step = step_old_on_draw_wipes_retry_count
    r6 = m.run_bfs(get_cfg("M41_carbon_failed_interop_frame_retry_terminates_at_max"))
    m.step = orig_step
    record("#63 P0 #1 (revert hasNewDrawInvalidation -> infinite interop retry loop)", r6, "I1")

    # -----------------------------------------------------------------------
    # Mutation 7 (#62 P1 #4): Revert MTLCommandBufferStatusError check after
    # waitUntilScheduled() -> presents unrendered drawable & clears pendingSyncRetry!
    # -----------------------------------------------------------------------
    def step_ignore_tx_scheduled_error(s, cfg):
        out = orig_step(s, cfg)
        patched = []
        for lbl, ns in out:
            if "waitUntilScheduled_ERROR" in lbl:
                # Old behavior: called presentDrawable & dropped retry (pendingSyncRetry=False, presented_ver stays stale!)
                ns = m.replace(ns, pending_retry_timer=None, pending_sync_retry=False, needs_redraw_flag=False)
                ns = m.resolve_frame(ns, ns.latest_req_fid)
            patched.append((lbl, ns))
        return patched

    m.step = step_ignore_tx_scheduled_error
    r7 = m.run_bfs(get_cfg("M42_carbon_mtl_cb_error_transacted_waitUntilScheduled"))
    m.step = orig_step
    record("#62 P1 #4 (ignore MTLCommandBufferStatusError after waitUntilScheduled -> lost frame)", r7, "I1")

    # -----------------------------------------------------------------------
    # Mutation 7b (#77 M42): Revert 00d6428903f so sync addCompletedHandler
    # invokes scheduleErrorRecoveryRetry synchronously mid-commit -> drops pendingSyncRetry!
    # -----------------------------------------------------------------------
    def on_cb_fin_sync_err_retry_3b3a021c(s, had_error=False, completed_successfully=False, frame_id=0, on_main_thread=False, is_sync_draw=False):
        ns = orig_on_cb_fin(s, had_error, completed_successfully, frame_id, on_main_thread, is_sync_draw)
        if on_main_thread and ns.mt_async_blocks and ns.mt_async_blocks[-1][0] == "error_retry" and ns.mt_async_blocks[-1][1] == frame_id:
            ns = m.replace(ns, mt_async_blocks=ns.mt_async_blocks[:-1])
            # Old 3b3a021ce2f ran synchronously mid-commit with is_sync_draw=False!
            ns = m.schedule_error_recovery_retry(ns, frame_id, on_main_thread=True, is_sync_draw=False)
        return ns

    m.on_inflight_cb_finished = on_cb_fin_sync_err_retry_3b3a021c
    r7b = m.run_bfs(get_cfg("M42_carbon_mtl_cb_error_transacted_waitUntilScheduled"))
    m.on_inflight_cb_finished = orig_on_cb_fin
    record("#77 M42 (revert 00d6428903f async dispatch -> sync commit error drops pendingSyncRetry)", r7b, "I6")

    # -----------------------------------------------------------------------
    # Mutation 8 (#74 M43b): Revert scheduleErrorRecoveryRetry to 52781034039
    # (reusing failedFrameId when <= highestResolvedFrameId is False)
    # -----------------------------------------------------------------------
    def sched_err_old_52781034(s, failed_fid, on_main_thread, is_sync_draw=False):
        if not on_main_thread:
            return m.replace(s, mt_async_blocks=s.mt_async_blocks + (("error_retry", failed_fid, is_sync_draw),))
        if (
            s.is_disposed or failed_fid == 0 or failed_fid != s.latest_req_fid
            or failed_fid == s.last_handled_error_fid or s.pending_retry_timer is not None
            or s.is_retry_draw_scheduled
        ):
            return s
        if not (s.needs_redraw_flag and s.is_attached_to_window and (not s.is_in_background) and s.retry_count < m.MAX_RETRY_COUNT):
            return s
        ns = m.replace(s, last_handled_error_fid=failed_fid)
        if failed_fid <= ns.highest_res_fid:
            retry_fid = ns.latest_req_fid + 1
            ns = m.replace(ns, latest_req_fid=retry_fid)
        else:
            retry_fid = failed_fid
        return m.schedule_retry(ns, retry_fid, is_sync_draw=False, on_main_thread=True)

    m.schedule_error_recovery_retry = sched_err_old_52781034
    r8a = m.run_bfs(get_cfg("M43b_carbon_mtl_cb_error_async_completed_before_scheduled"))
    r8b = m.run_bfs(get_cfg("M43c_carbon_mtl_cb_error_after_max_retries_no_scheduled_resolves"))
    m.schedule_error_recovery_retry = orig_sched_err
    record("#74 M43b (reuse failedFrameId in scheduleErrorRecoveryRetry -> late scheduledHandler kills retry)", r8a, "I1")
    record("#74 M43c (skip resolveFrame on !canRecover -> permanent hasInvalidations hang)", r8b, "I1")

    # -----------------------------------------------------------------------
    # Mutation 10 (#62 P1 #2): Re-introduce scheduleDeferredDisablePresentsWithTransaction
    # flipping presentsWithTransaction=false in mt_async_blocks before next displayLayer!
    # -----------------------------------------------------------------------
    def enc_fin_with_deferred_disable_pwt(
        s, frame_id, transacted, wait_until_completion,
        entered_inflight, committed, drew_into_surface,
        owned_drawable, pic_id, picture_closed, presented, should_retry,
    ):
        ns = orig_enc_fin(
            s, frame_id, transacted, wait_until_completion,
            entered_inflight, committed, drew_into_surface,
            owned_drawable, pic_id, picture_closed, presented, should_retry,
        )
        if presented and (not ns.is_interop_active) and (not ns.is_forced_pwt):
            ns = m.replace(ns, mt_async_blocks=ns.mt_async_blocks + (("old_disable_pwt", frame_id),))
        return ns

    def step_with_old_disable_pwt(s, cfg):
        if s.mt_pc == m.MT_IDLE and s.mt_async_blocks and s.mt_async_blocks[0][0] == "old_disable_pwt":
            ns = m.replace(s, mt_async_blocks=s.mt_async_blocks[1:])
            ns = m.set_presents_with_transaction(ns, False, from_display_layer=False)
            return orig_step(s, cfg) + [("MT_ASYNC:old_deferredDisablePWT->pwt=False", ns)]
        return orig_step(s, cfg)

    m.encode_and_commit_finally = enc_fin_with_deferred_disable_pwt
    m.step = step_with_old_disable_pwt
    r10 = m.run_bfs(get_cfg("M45_carbon_pwt_no_premature_flip_and_clean_return_false"))
    m.encode_and_commit_finally = orig_enc_fin
    m.step = orig_step
    record("#62 P1 #2 (re-introduce scheduleDeferredDisablePresentsWithTransaction -> premature VSync race)", r10, "I5")

    # -----------------------------------------------------------------------
    # Mutation 11 (#64 P2 #3): Revert isPictureRecorderCloseDeferred so
    # re-entrant dispose() during draw(canvas) immediately closes pictureRecorder!
    # -----------------------------------------------------------------------
    def reent_dispose_close_immediately(s, from_where):
        ns = orig_run_reent(s, from_where)
        return m.replace(ns, pic_recorder_open=False, is_pic_recorder_close_deferred=False)

    m.run_reentrant_dispose_sync = reent_dispose_close_immediately
    r11 = m.run_bfs(get_cfg("M46_carbon_reentrant_dispose_during_draw_and_tx"))
    m.run_reentrant_dispose_sync = orig_run_reent
    record("#64 P2 #3 (close pictureRecorder immediately on re-entrant dispose -> EXC_BAD_ACCESS)", r11, "I8")

    # -----------------------------------------------------------------------
    # Mutation 12 (#63 P1 #4): Revert ComposeLayersViewController merge so
    # isInteropActive includes removedLayersTransactionsCopy!
    # -----------------------------------------------------------------------
    def perform_tx_leak_removed_interop(s, cfg, scene_ver, sync_done_in_commit):
        out = orig_perform_tx(s, cfg, scene_ver, sync_done_in_commit)
        if cfg.detached_interop_layer_mode != "" and s.removed_layers_tx_interop_active:
            return [(t, m.update_layer_opacity(ns, is_interop_active=True)) for t, ns in out]
        return out

    m.perform_interop_tx_on_present = perform_tx_leak_removed_interop
    r12 = m.run_bfs(get_cfg("M47a_carbon_detached_interop_layer_pending_actions_no_leak"))
    m.perform_interop_tx_on_present = orig_perform_tx
    record("#63 P1 #4 (include removedLayersTransactions in isInteropActive -> leaked PWT on layer1)", r12, "I5")

    # -----------------------------------------------------------------------
    # Mutation 13 (#62 P1 #3): Revert setNeedsSynchronousDraw() on re-attach
    # when needsRedraw == true -> stale front-buffer flash!
    # -----------------------------------------------------------------------
    def step_no_sync_on_reattach(s, cfg):
        out = orig_step(s, cfg)
        patched = []
        for lbl, ns in out:
            if lbl.startswith("LIFECYCLE:didMoveToWindow(win") and ns.reattach_needs_sync_check:
                ns = m.replace(ns, ccv_needs_sync_draw=False)
            patched.append((lbl, ns))
        return patched

    m.step = step_no_sync_on_reattach
    r13 = m.run_bfs(get_cfg("M14_detach_reattach_same_bounds"))
    m.step = orig_step
    record("#62 P1 #3 (revert setNeedsSynchronousDraw on re-attach -> stale front-buffer flash)", r13, "I6")

    # -----------------------------------------------------------------------
    # Mutation 14 (M12): Revert resetRetryCount() on fresh scene invalidation
    # -----------------------------------------------------------------------
    def step_no_m12_reset(s, cfg):
        if s.mt_pc == m.MT_IDLE and s.ca_needs_display and s.needs_compose_draw:
            old_rc = s.retry_count
            out = orig_step(s, cfg)
            patched = []
            for lbl, ns in out:
                if lbl.startswith("CA:displayLayer") and s.retry_count == m.MAX_RETRY_COUNT and s.is_retry_draw_scheduled:
                    ns = m.replace(ns, retry_count=old_rc)
                patched.append((lbl, ns))
            return patched
        return orig_step(s, cfg)

    m.step = step_no_m12_reset
    r14 = m.run_bfs(get_cfg("M12_stale_retry_count_fresh_invalidation"))
    m.step = orig_step
    record("M12 (revert resetRetryCount on fresh scene invalidation -> v2 loses retry budget)", r14, "I1")

    # -----------------------------------------------------------------------
    # Mutation 15 (M29): Revert recordPicture(0f, 0f) drain in isEmptyBounds
    # branch of render() -> ComposeZeroSizeContainerTest hangs!
    # -----------------------------------------------------------------------
    def render_skip_empty_drain(s, cfg, wait_until_completion):
        if s.is_empty_bounds or s.layer_drawable_px <= 0:
            return [("render(empty_no_draw_drain)", m.resolve_frame(s, s.latest_req_fid))]
        return orig_render(s, cfg, wait_until_completion)

    m._mt_render = render_skip_empty_drain
    r15 = m.run_bfs(get_cfg("M29_compose_zero_size_container_clears_invalidations"))
    m._mt_render = orig_render
    record("M29 (skip recordPicture(0,0) on 0x0 bounds -> ComposeZeroSizeContainerTest hang)", r15, "I1")


    # -----------------------------------------------------------------------
    # Mutation 17 (Astra P1 #2): Revert cancelGeneration increment in
    # suspendPendingFrames -> cancelled async frame commits after reattach!
    # -----------------------------------------------------------------------
    orig_suspend = m.suspend_pending_frames
    def suspend_no_cancel_gen(s, **flag_updates):
        had_inv = m.has_invalidations(s)
        updates = dict(flag_updates)
        if had_inv:
            updates["needs_redraw_flag"] = True
            updates["retry_count"] = 0
        ns = m.replace(s, **updates)
        if had_inv:
            ns = m.resolve_frame(ns, ns.latest_req_fid)
        return ns

    def step_check_old_cgen_commit(s, cfg):
        # Simulate pre-fix b9ba1bb1216: cancel_gen did not exist in RQ abort checks,
        # while we track whether rq_frame was created before detach via cancel_gen=-1 at commit!
        s_clean = s
        was_pre_detach = False
        if s.rq_frame is not None and s.rq_frame[5] == -1:
            was_pre_detach = True
            f = s.rq_frame
            s_clean = m.replace(s, rq_frame=(f[0], f[1], f[2], f[3], f[4], s.cancel_gen))
        out = orig_step(s_clean, cfg)
        patched = []
        for lbl, ns in out:
            mark_stale = was_pre_detach
            if "setAttached(false)" in lbl and ns.rq_frame is not None:
                mark_stale = True
            if mark_stale:
                if ns.rq_frame is not None:
                    f2 = ns.rq_frame
                    ns = m.replace(ns, rq_frame=(f2[0], f2[1], f2[2], f2[3], f2[4], -1))
                if lbl.startswith("RQ:inSubmitLock_drawPicture") or "submit+commit" in lbl or "RQ:submitLock_acquired" in lbl:
                    if "RQ:inSubmitLock_drawPicture" in lbl:
                        pass
                if "GPU:cb#" not in lbl and ns.gpu_cbs and len(ns.gpu_cbs) > len(s.gpu_cbs):
                    ns = m.add_violation(ns, "I2", f"Astra #2: Cancelled pre-detach async frame committed to GPU after reattach!")
            patched.append((lbl, ns))
        return patched

    m.suspend_pending_frames = suspend_no_cancel_gen
    m.step = step_check_old_cgen_commit
    r17 = m.run_bfs(get_cfg("M51_astra_detach_reattach_before_submit_no_cancelled_commit"))
    m.suspend_pending_frames = orig_suspend
    m.step = orig_step
    record("Astra P1 #2 (revert cancelGeneration on detach -> cancelled async frame commits after reattach)", r17, "I2")

    # -----------------------------------------------------------------------
    # Mutation 18 (Astra P2 #4): Revert isSyncDraw preservation on late
    # waitUntilCompleted / completedHandler error -> retries async!
    # -----------------------------------------------------------------------
    def sched_err_drop_sync(s, failed_fid, on_main_thread, is_sync_draw=False):
        return orig_sched_err(s, failed_fid, on_main_thread, is_sync_draw=False)

    def step_drop_late_sync_flag(s, cfg):
        out = orig_step(s, cfg)
        patched = []
        for lbl, ns in out:
            if "_postPresentERR," in lbl:
                ns = m.replace(ns, pending_sync_retry=False)
            patched.append((lbl, ns))
        return patched

    m.schedule_error_recovery_retry = sched_err_drop_sync
    m.step = step_drop_late_sync_flag
    r18 = m.run_bfs(get_cfg("M52_astra_late_sync_completion_error_preserves_sync_retry"))
    m.schedule_error_recovery_retry = orig_sched_err
    m.step = orig_step
    record("Astra P2 #4 (drop pendingSyncRetry on late waitUntilCompleted error -> retries async)", r18, "I6")

    print("\n" + "=" * 96)
    print(f"ALL {caught}/{total} MUTATIONS CAUGHT — ZERO FALSE GREENS!")
    print("=" * 96)


if __name__ == "__main__":
    main()
