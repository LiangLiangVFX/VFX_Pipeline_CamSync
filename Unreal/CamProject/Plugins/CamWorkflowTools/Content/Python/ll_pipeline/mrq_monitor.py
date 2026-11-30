# -*- coding: utf-8 -*-
"""
MRQ 渲染完成监听器 (ll_pipeline.mrq_monitor)
- 时间节流 (1.5s) + 后台线程扫描目录，彻底消除每帧 Slate Tick 阻塞网络盘 I/O
- 按输出目录分组追踪每个镜头的所有分层 Job 完成状态，彻底修复多层渲染完第一层就提前弹框的 Bug
- 线程安全原子去重 (mrq_lock)，保证每个镜头渲染输出目录在单次会话中严格只弹出一次
"""

import os
import sys
import time
import threading

try:
    import unreal  # type: ignore[import-not-found]
except ImportError:
    unreal = None  # type: ignore[assignment]

from .runtime_state import get_runtime_state, log_warn
from .ue_helpers import open_folder_in_explorer

MONITOR_VER_TAG = "5.9_unified"
RENDER_IMG_EXTENSIONS = ('.exr', '.png', '.jpg', '.jpeg', '.bmp', '.tif', '.tiff')
SCAN_THROTTLE_SEC = 1.5


def extract_job_output_dir(job):
    """提取单个 MRQ Job 绑定的真实输出路径"""
    if not job or unreal is None:
        return ""
    try:
        cfg = job.get_configuration()
        if cfg:
            c_out = cfg.find_or_add_setting_by_class(unreal.MoviePipelineOutputSetting)
            if c_out and c_out.output_directory.path:
                return os.path.normpath(str(c_out.output_directory.path)).replace('\\', '/')
    except Exception:
        pass
    try:
        preset = job.get_preset_origin() if hasattr(job, "get_preset_origin") else None
        if preset:
            p_out = preset.find_or_add_setting_by_class(unreal.MoviePipelineOutputSetting)
            if p_out and p_out.output_directory.path:
                return os.path.normpath(str(p_out.output_directory.path)).replace('\\', '/')
    except Exception:
        pass
    return ""


def extract_all_output_dirs_from_active_queue(only_enabled=True, mrq_sub=None):
    """按队列顺序提取所有待渲染镜头的输出路径列表（去重且保持顺序）"""
    state = get_runtime_state()
    dirs = []
    if unreal is not None:
        try:
            if mrq_sub is None:
                mrq_sub = unreal.get_editor_subsystem(unreal.MoviePipelineQueueSubsystem)
            queue = mrq_sub.get_queue() if mrq_sub else None
            if queue:
                for job in queue.get_jobs():
                    if only_enabled and hasattr(job, "is_enabled") and not job.is_enabled():
                        continue
                    job_dir = extract_job_output_dir(job)
                    if job_dir and job_dir not in dirs:
                        dirs.append(job_dir)
        except Exception as exc:
            log_warn("MRQMonitor", f"读取队列输出目录失败: {exc}")

    if not dirs:
        if state.mrq_last_render_out_dirs:
            return list(state.mrq_last_render_out_dirs)
        if state.mrq_last_render_out_dir:
            dirs.append(state.mrq_last_render_out_dir)
    return dirs


def extract_active_shot_groups_from_queue(mrq_sub=None):
    """
    将当前队列中启用的 Job 按输出目录分组：
    返回 [(out_dir, [job_name_1, job_name_2, ...]), ...]
    """
    groups = []
    group_map = {}
    if unreal is None:
        return groups
    try:
        if mrq_sub is None:
            mrq_sub = unreal.get_editor_subsystem(unreal.MoviePipelineQueueSubsystem)
        queue = mrq_sub.get_queue() if mrq_sub else None
        if queue:
            for job in queue.get_jobs():
                if hasattr(job, "is_enabled") and not job.is_enabled():
                    continue
                j_dir = extract_job_output_dir(job)
                j_name = str(job.job_name).strip() or "__unnamed_job__"
                if not j_dir:
                    continue
                if j_dir not in group_map:
                    g_list = []
                    group_map[j_dir] = g_list
                    groups.append((j_dir, g_list))
                group_map[j_dir].append(j_name)
    except Exception as exc:
        log_warn("MRQMonitor", f"提取镜头 Job 分组失败: {exc}")
    return groups


def extract_output_dir_from_active_queue():
    dirs = extract_all_output_dirs_from_active_queue(only_enabled=False)
    state = get_runtime_state()
    return dirs[-1] if dirs else state.mrq_last_render_out_dir


def pop_dir_once(dir_path, tag="RenderLayer"):
    """线程安全地弹出一次渲染输出文件夹，保证同一渲染会话不重复弹窗"""
    if not dir_path:
        return False
    norm_d = os.path.normpath(dir_path).replace('\\', '/')
    state = get_runtime_state()
    with state.mrq_lock:
        if norm_d in state.mrq_popped_dirs:
            return False
        if not os.path.exists(norm_d):
            return False
        state.mrq_popped_dirs.add(norm_d)
        state.sync_to_sys()
    return open_folder_in_explorer(norm_d, tag=tag)


def _compute_baseline_mtimes_bg(dirs_snapshot):
    """在后台线程计算各输出目录基准修改时间，防止网络盘阻塞主线程"""
    state = get_runtime_state()
    baseline = {}
    for d_path in dirs_snapshot:
        newest_t = 0.0
        if d_path and os.path.exists(d_path):
            try:
                with os.scandir(d_path) as it:
                    for entry in it:
                        if entry.name.lower().endswith(RENDER_IMG_EXTENSIONS) and entry.is_file():
                            mt = entry.stat().st_mtime
                            if mt > newest_t:
                                newest_t = mt
            except Exception:
                pass
        baseline[d_path] = newest_t

    with state.mrq_lock:
        state.mrq_render_start_mtime = baseline
        state.mrq_baseline_ready = True
        state.sync_to_sys()


def _scan_completed_dirs_bg(groups_snapshot, popped_snapshot, base_mt_snapshot):
    """后台扫描下一镜头是否已产出新帧，判定前一镜头全部完成"""
    state = get_runtime_state()
    newly_completed = []
    try:
        if len(groups_snapshot) >= 2:
            for idx in range(len(groups_snapshot) - 1):
                prev_dir, _ = groups_snapshot[idx]
                if prev_dir in popped_snapshot:
                    continue
                next_has_new_frame = False
                for next_idx in range(idx + 1, len(groups_snapshot)):
                    nxt_dir, _ = groups_snapshot[next_idx]
                    if nxt_dir and os.path.exists(nxt_dir):
                        b_time = base_mt_snapshot.get(nxt_dir, 0.0)
                        try:
                            with os.scandir(nxt_dir) as it:
                                for entry in it:
                                    if entry.name.lower().endswith(RENDER_IMG_EXTENSIONS) and entry.is_file():
                                        if entry.stat().st_mtime > b_time + 0.5:
                                            next_has_new_frame = True
                                            break
                        except Exception:
                            pass
                    if next_has_new_frame:
                        break
                if next_has_new_frame:
                    newly_completed.append(prev_dir)
    finally:
        with state.mrq_lock:
            if newly_completed:
                for p_dir in newly_completed:
                    if p_dir not in state.mrq_pending_pop_dirs and p_dir not in state.mrq_popped_dirs:
                        state.mrq_pending_pop_dirs.append(p_dir)
            state.mrq_scan_in_flight = False


def begin_render_session(groups=None, detected_dirs=None):
    """初始化一次 MRQ 渲染会话快照（主线程调用，零磁盘 I/O）"""
    state = get_runtime_state()
    if groups is None:
        groups = extract_active_shot_groups_from_queue()
    if detected_dirs is None:
        detected_dirs = [d for d, _ in groups] or extract_all_output_dirs_from_active_queue()

    with state.mrq_lock:
        state.mrq_was_rendering = True
        state.mrq_popped_dirs = set()
        state.mrq_pending_pop_dirs = []
        state.mrq_failed_dirs = set()
        state.mrq_succeeded_dirs = set()
        state.mrq_executor_success = None
        state.mrq_shot_groups_snapshot = list(groups)
        state.mrq_remaining_jobs_by_dir = {d: list(j_list) for d, j_list in groups}
        state.mrq_render_start_mtime = {}
        state.mrq_baseline_ready = False
        state.mrq_last_scan_ts = time.monotonic()
        state.mrq_scan_in_flight = False
        if detected_dirs:
            state.mrq_last_render_out_dirs = list(detected_dirs)
            state.mrq_last_render_out_dir = detected_dirs[-1]
        state.sync_to_sys()

    if detected_dirs:
        t = threading.Thread(
            target=_compute_baseline_mtimes_bg,
            args=(list(detected_dirs),),
            daemon=True,
        )
        t.start()


def record_individual_job_finished(job_obj, success=True, tag="RenderLayer"):
    """
    单个 Job 完成回调：
    只有当共享同一输出目录的该镜头【全部启用分层 Job】都完成时，才弹出该目录！
    """
    j_dir = extract_job_output_dir(job_obj)
    if not j_dir:
        return
    j_name = ""
    try:
        j_name = str(job_obj.job_name).strip()
    except Exception:
        pass

    state = get_runtime_state()
    should_pop = False
    with state.mrq_lock:
        if not state.mrq_remaining_jobs_by_dir:
            groups = extract_active_shot_groups_from_queue()
            if groups:
                state.mrq_shot_groups_snapshot = list(groups)
                state.mrq_remaining_jobs_by_dir = {d: list(jl) for d, jl in groups}

        rem_list = state.mrq_remaining_jobs_by_dir.get(j_dir)
        if rem_list is not None:
            if j_name and j_name in rem_list:
                rem_list.remove(j_name)
            elif rem_list:
                rem_list.pop(0)

        if not success:
            state.mrq_failed_dirs.add(j_dir)
            log_warn(tag, f"任务未完成或已取消，跳过自动弹出目录: {j_name or j_dir} ({j_dir})")
            return

        state.mrq_succeeded_dirs.add(j_dir)
        if rem_list is not None:
            should_pop = (len(rem_list) == 0) and (j_dir not in state.mrq_failed_dirs)
        else:
            should_pop = j_dir not in state.mrq_failed_dirs

    if should_pop:
        pop_dir_once(j_dir, tag=tag)


def _dir_has_newer_rendered_images(dir_path, baseline_mtime=0.0):
    """在后台线程检查目录在本次渲染期间是否确实生成过新图像"""
    if not dir_path or not os.path.isdir(dir_path):
        return False
    base_t = float(baseline_mtime or 0.0)
    try:
        with os.scandir(dir_path) as it:
            for entry in it:
                if entry.name.lower().endswith(RENDER_IMG_EXTENSIONS) and entry.is_file():
                    if entry.stat().st_mtime > base_t + 0.15:
                        return True
    except Exception:
        return False
    return False


def _verify_and_enqueue_completed_dirs_bg(target_dirs, baseline_snapshot, failed_snapshot):
    """无 Executor 回调时在后台过滤出本次确实产出新图的目录，防止 Cancel 误弹未渲镜头"""
    completed = []
    for td in target_dirs:
        if not td or td in failed_snapshot:
            continue
        if _dir_has_newer_rendered_images(td, baseline_snapshot.get(td, 0.0)):
            completed.append(td)
    if completed:
        state = get_runtime_state()
        with state.mrq_lock:
            for d in completed:
                if d not in state.mrq_pending_pop_dirs and d not in state.mrq_popped_dirs:
                    state.mrq_pending_pop_dirs.append(d)


def record_executor_finished(success=True, tag="RenderLayer"):
    """记录执行器最终状态（区分完整完成与用户中止/错误失败）并结束会话"""
    finish_render_session(tag=tag, executor_success=bool(success))


def register_session_finished_callback(cb_key, fn):
    """注册整批渲染结束后的主线程回调（如自动刷新 UI 当前版本号）"""
    state = get_runtime_state()
    if callable(fn):
        state.mrq_session_finished_callbacks[cb_key] = fn


def finish_render_session(tag="RenderLayer", executor_success=None):
    """全部渲染结束兜底处理：避免用户中止或失败时误弹后续未渲染目录"""
    state = get_runtime_state()
    target_dirs = extract_all_output_dirs_from_active_queue()
    with state.mrq_lock:
        if executor_success is not None:
            if state.mrq_executor_success is not False:
                state.mrq_executor_success = bool(executor_success)
        exec_ok = state.mrq_executor_success
        failed_dirs = set(state.mrq_failed_dirs)
        succeeded_dirs = set(state.mrq_succeeded_dirs)
        baseline_snap = dict(state.mrq_render_start_mtime)
        baseline_ready = bool(state.mrq_baseline_ready)

        state.mrq_was_rendering = False
        state.mrq_scan_in_flight = False
        if not target_dirs:
            target_dirs = list(state.mrq_last_render_out_dirs)
        state.sync_to_sys()

    if exec_ok is False:
        # 渲染被取消或出错中止：仅对确认完整成功的镜头弹出一次，跳过未渲染及失败目录
        for sd in sorted(succeeded_dirs):
            if sd and sd not in failed_dirs:
                pop_dir_once(sd, tag=tag)
        log_warn(tag, "MRQ 渲染已中止或存在失败任务，已跳过自动弹出未完成目录。")
    elif exec_ok is True or unreal is None:
        for td in target_dirs:
            if td and td not in failed_dirs:
                pop_dir_once(td, tag=tag)
    else:
        # UE 原生 UI 触发且无 Executor 回调时：先弹出已确认成功目录，其余交给后台校验新图产出
        pending_check = []
        for td in target_dirs:
            if not td or td in failed_dirs:
                continue
            if td in succeeded_dirs or not baseline_ready:
                pop_dir_once(td, tag=tag)
            else:
                pending_check.append(td)
        if pending_check:
            threading.Thread(
                target=_verify_and_enqueue_completed_dirs_bg,
                args=(pending_check, baseline_snap, failed_dirs),
                daemon=True,
            ).start()

    callbacks = list(state.mrq_session_finished_callbacks.values())
    for fn in callbacks:
        try:
            fn()
        except Exception as exc:
            log_warn(tag, f"渲染结束刷新回调提示: {exc}")


def ensure_mrq_render_finish_monitor_active(target_out_dir="", tag="RenderLayer"):
    """确保全局唯一的 MRQ 渲染进度/完成监听 Tick 已激活"""
    state = get_runtime_state()
    if target_out_dir:
        norm_t = os.path.normpath(target_out_dir).replace('\\', '/')
        with state.mrq_lock:
            state.mrq_last_render_out_dir = norm_t
            if norm_t not in state.mrq_last_render_out_dirs:
                state.mrq_last_render_out_dirs.append(norm_t)
            state.sync_to_sys()

    if unreal is None:
        return

    old_handle = getattr(sys, "_LL_MRQ_MONITOR_HANDLE", None) or state.mrq_monitor_handle
    old_ver = getattr(sys, "_LL_MRQ_MONITOR_VER", "") or state.mrq_monitor_ver
    if old_handle is not None and old_ver == MONITOR_VER_TAG:
        return

    if old_handle is not None:
        try:
            unreal.unregister_slate_post_tick_callback(old_handle)
        except Exception:
            pass
        state.mrq_monitor_handle = None
        sys._LL_MRQ_MONITOR_HANDLE = None

    try:
        mrq_sub = unreal.get_editor_subsystem(unreal.MoviePipelineQueueSubsystem)
        state.mrq_was_rendering = bool(mrq_sub.is_rendering())
    except Exception:
        state.mrq_was_rendering = False
    state.sync_to_sys()

    def _mrq_watch_tick(delta_time):
        try:
            # 先在主线程排出后台扫描发现的已完成目录
            pending_to_pop = []
            with state.mrq_lock:
                failed_snap = set(state.mrq_failed_dirs)
                if state.mrq_pending_pop_dirs:
                    pending_to_pop = [d for d in state.mrq_pending_pop_dirs if d not in failed_snap]
                    state.mrq_pending_pop_dirs.clear()
            for p_dir in pending_to_pop:
                pop_dir_once(p_dir, tag=tag)

            mrq_s = unreal.get_editor_subsystem(unreal.MoviePipelineQueueSubsystem)
            cur_rendering = bool(mrq_s.is_rendering())
            was_rendering = state.mrq_was_rendering

            if cur_rendering and not was_rendering:
                begin_render_session()
            elif cur_rendering and was_rendering:
                now_m = time.monotonic()
                groups_snap = None
                popped_snap = None
                base_snap = None
                should_launch = False
                with state.mrq_lock:
                    if (
                        state.mrq_baseline_ready
                        and not state.mrq_scan_in_flight
                        and len(state.mrq_shot_groups_snapshot) >= 2
                        and (now_m - state.mrq_last_scan_ts >= SCAN_THROTTLE_SEC)
                    ):
                        state.mrq_last_scan_ts = now_m
                        state.mrq_scan_in_flight = True
                        groups_snap = list(state.mrq_shot_groups_snapshot)
                        popped_snap = set(state.mrq_popped_dirs)
                        base_snap = dict(state.mrq_render_start_mtime)
                        should_launch = True
                if should_launch:
                    threading.Thread(
                        target=_scan_completed_dirs_bg,
                        args=(groups_snap, popped_snap, base_snap),
                        daemon=True,
                    ).start()
            elif not cur_rendering and was_rendering:
                finish_render_session(tag=tag)
        except Exception as exc:
            log_warn(tag, f"MRQ 监听 Tick 异常: {exc}")

    try:
        handle = unreal.register_slate_post_tick_callback(_mrq_watch_tick)
        state.mrq_monitor_handle = handle
        state.mrq_monitor_ver = MONITOR_VER_TAG
        sys._LL_MRQ_MONITOR_HANDLE = handle
        sys._LL_MRQ_MONITOR_VER = MONITOR_VER_TAG
    except Exception as exc:
        log_warn(tag, f"注册 MRQ 监听 Tick 失败: {exc}")
