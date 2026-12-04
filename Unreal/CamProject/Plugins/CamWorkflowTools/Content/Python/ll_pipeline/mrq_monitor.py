# -*- coding: utf-8 -*-
"""
MRQ 渲染完成监听器 (ll_pipeline.mrq_monitor)
- 时间节流 (1.5s) + 后台线程扫描目录，彻底消除每帧 Slate Tick 阻塞网络盘 I/O
- 按输出目录分组追踪每个镜头的所有分层 Job 完成状态，彻底修复多层渲染完第一层就提前弹框的 Bug
- 线程安全原子去重 (mrq_lock)，保证每个镜头渲染输出目录在单次会话中严格只弹出一次
- 自动接管 UE 原生及插件拉起的 Executor 并保活回调引用，避免第 0 帧误结束、GC 丢回调与子目录/视频漏判
"""

import os
import re
import sys
import time
import threading

try:
    import unreal  # type: ignore[import-not-found]
except ImportError:
    unreal = None  # type: ignore[assignment]

from .runtime_state import get_runtime_state, log_warn
from .ue_helpers import open_folder_in_explorer

MONITOR_VER_TAG = "5.10_unified"
RENDER_IMG_EXTENSIONS = ('.exr', '.png', '.jpg', '.jpeg', '.bmp', '.tif', '.tiff')
RENDER_VIDEO_EXTENSIONS = ('.mov', '.mp4', '.avi', '.mkv', '.webm', '.wmv', '.wav')
RENDER_OUTPUT_EXTENSIONS = RENDER_IMG_EXTENSIONS + RENDER_VIDEO_EXTENSIONS
SCAN_THROTTLE_SEC = 1.5
SCAN_MAX_DEPTH = 3
LAUNCH_GRACE_SEC = 10.0


def _normalize_dir_path(dir_path):
    if not dir_path:
        return ""
    norm = os.path.normpath(str(dir_path).strip()).replace('\\', '/')
    if len(norm) > 1 and not norm.endswith(':/'):
        norm = norm.rstrip('/')
    return norm


def _get_ue_project_dir():
    if unreal is None:
        return ""
    try:
        paths_cls = getattr(unreal, "Paths", None)
        if paths_cls and hasattr(paths_cls, "project_dir"):
            raw_p = paths_cls.project_dir()
            if hasattr(paths_cls, "convert_relative_path_to_full"):
                raw_p = paths_cls.convert_relative_path_to_full(raw_p)
            if raw_p:
                return _normalize_dir_path(raw_p)
    except Exception:
        pass
    try:
        sys_lib = getattr(unreal, "SystemLibrary", None)
        if sys_lib and hasattr(sys_lib, "get_project_directory"):
            raw_p = sys_lib.get_project_directory()
            if raw_p:
                return _normalize_dir_path(raw_p)
    except Exception:
        pass
    return ""


def _resolve_mrq_output_dir(raw_path):
    """展开 UE 路径占位符 ({project_dir} 等) 并剥离动态命名 token，返回可探测的静态根目录"""
    if not raw_path:
        return ""
    text = str(raw_path).strip().replace('\\', '/')
    if not text:
        return ""

    proj_dir = _get_ue_project_dir()
    if "{project_dir}" in text.lower() and proj_dir:
        text = re.sub(
            r'\{project_dir\}[\\/]*',
            lambda _: proj_dir.rstrip('/') + '/',
            text,
            flags=re.IGNORECASE,
        )

    if "{" in text:
        prefix = text[:text.index("{")]
        if prefix.endswith('/'):
            text = prefix
        else:
            text = os.path.dirname(prefix)

    text = text.strip()
    if not text or "{" in text:
        return ""

    is_unc = text.startswith("//")
    if not is_unc and not os.path.isabs(text) and proj_dir:
        text = os.path.join(proj_dir, text)
    return _normalize_dir_path(text)


def _find_output_setting_readonly(cfg):
    """只读查询 MoviePipelineOutputSetting，禁止使用 find_or_add_setting_by_class 篡改配置"""
    if not cfg:
        return None
    if hasattr(cfg, "find_setting_by_class"):
        return cfg.find_setting_by_class(unreal.MoviePipelineOutputSetting)
    if hasattr(cfg, "get_user_settings"):
        for s in (cfg.get_user_settings() or []):
            if isinstance(s, unreal.MoviePipelineOutputSetting):
                return s
    return None


def extract_job_output_dir(job):
    """提取单个 MRQ Job 绑定的真实输出路径（只读不改写 Job，支持 Preset 回退与 UE Token 展开）"""
    if not job or unreal is None:
        return ""
    try:
        cfg = job.get_configuration()
        c_out = _find_output_setting_readonly(cfg)
        if c_out and getattr(getattr(c_out, "output_directory", None), "path", ""):
            resolved = _resolve_mrq_output_dir(c_out.output_directory.path)
            if resolved:
                return resolved
    except Exception:
        pass
    try:
        preset = job.get_preset_origin() if hasattr(job, "get_preset_origin") else None
        p_out = _find_output_setting_readonly(preset)
        if p_out and getattr(getattr(p_out, "output_directory", None), "path", ""):
            resolved = _resolve_mrq_output_dir(p_out.output_directory.path)
            if resolved:
                return resolved
    except Exception:
        pass
    default_dir = _resolve_mrq_output_dir("{project_dir}/Saved/MovieRenders")
    if default_dir and os.path.isdir(default_dir):
        return default_dir
    return ""


def extract_all_output_dirs_from_active_queue(only_enabled=True, mrq_sub=None):
    """按队列顺序提取所有待渲染镜头的输出路径列表（去重且保持顺序）"""
    state = get_runtime_state()
    dirs = []
    if unreal is not None:
        try:
            if mrq_sub is None:
                sub_cls = getattr(unreal, "MoviePipelineQueueSubsystem", None)
                mrq_sub = unreal.get_editor_subsystem(sub_cls) if sub_cls else None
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
            sub_cls = getattr(unreal, "MoviePipelineQueueSubsystem", None)
            mrq_sub = unreal.get_editor_subsystem(sub_cls) if sub_cls else None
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
    norm_d = _normalize_dir_path(dir_path)
    if not norm_d or not os.path.exists(norm_d):
        return False
    state = get_runtime_state()
    with state.mrq_lock:
        if norm_d in state.mrq_popped_dirs:
            return False
        state.mrq_popped_dirs.add(norm_d)
        state.sync_to_sys()
    return open_folder_in_explorer(norm_d, tag=tag)


def _iter_output_file_mtimes(dir_path, max_depth=SCAN_MAX_DEPTH):
    """迭代扫描输出目录及其有限层子目录内的渲染输出文件 (st_mtime)"""
    if not dir_path or not os.path.isdir(dir_path):
        return
    stack = [(dir_path, 0)]
    while stack:
        cur_dir, depth = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            if entry.name.lower().endswith(RENDER_OUTPUT_EXTENSIONS):
                                yield entry.stat(follow_symlinks=False).st_mtime
                        elif depth < max_depth and entry.is_dir(follow_symlinks=False):
                            stack.append((entry.path, depth + 1))
                    except Exception:
                        continue
        except Exception:
            continue


def _compute_baseline_mtimes_bg(dirs_snapshot, session_start_wall_ts=0.0):
    """在后台线程计算各输出目录基准修改时间，防止网络盘阻塞主线程及新帧污染基线"""
    state = get_runtime_state()
    cutoff_ts = (float(session_start_wall_ts) - 0.02) if session_start_wall_ts > 0.0 else 0.0
    baseline = {}
    for d_path in dirs_snapshot:
        newest_t = 0.0
        if d_path and os.path.isdir(d_path):
            for mt in _iter_output_file_mtimes(d_path, max_depth=SCAN_MAX_DEPTH):
                if cutoff_ts > 0.0 and mt >= cutoff_ts:
                    continue
                if mt > newest_t:
                    newest_t = mt
        baseline[d_path] = newest_t

    with state.mrq_lock:
        # 仅回填仍属于当前会话时间戳的基线结果，避免旧会话线程覆盖新会话
        if session_start_wall_ts <= 0.0 or abs(state.mrq_session_start_wall_ts - session_start_wall_ts) < 1e-6:
            state.mrq_render_start_mtime = baseline
            state.mrq_baseline_ready = True
            state.sync_to_sys()


def _dir_has_newer_rendered_images(
    dir_path,
    baseline_mtime=0.0,
    min_delta=0.05,
    max_depth=SCAN_MAX_DEPTH,
    session_start_wall_ts=0.0,
):
    """检查目录（含子目录与视频格式）在本次渲染期间是否确实生成过新输出文件"""
    if not dir_path or not os.path.isdir(dir_path):
        return False
    base_t = float(baseline_mtime or 0.0)
    wall_t = float(session_start_wall_ts or 0.0)
    for mt in _iter_output_file_mtimes(dir_path, max_depth=max_depth):
        if base_t <= 0.0:
            return True
        if mt > base_t + float(min_delta):
            return True
        if wall_t > 0.0 and mt >= wall_t:
            return True
    return False


def _scan_completed_dirs_bg(groups_snapshot, popped_snapshot, base_mt_snapshot, session_start_wall_ts=0.0):
    """后台扫描下一镜头是否已产出新输出，判定前一镜头全部完成"""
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
                    b_time = base_mt_snapshot.get(nxt_dir, 0.0)
                    if _dir_has_newer_rendered_images(
                        nxt_dir,
                        baseline_mtime=b_time,
                        min_delta=0.5,
                        session_start_wall_ts=session_start_wall_ts,
                    ):
                        next_has_new_frame = True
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


def begin_render_session(groups=None, detected_dirs=None, pending_launch=False):
    """初始化一次 MRQ 渲染会话快照（主线程调用，零磁盘 I/O）"""
    state = get_runtime_state()
    if groups is None:
        groups = extract_active_shot_groups_from_queue()
    if detected_dirs is None:
        detected_dirs = [d for d, _ in groups] or extract_all_output_dirs_from_active_queue()

    wall_now = time.time()
    with state.mrq_lock:
        state.mrq_was_rendering = True
        state.mrq_launch_pending_until = (time.monotonic() + LAUNCH_GRACE_SEC) if pending_launch else 0.0
        state.mrq_session_start_wall_ts = wall_now
        state.mrq_popped_dirs = set()
        state.mrq_pending_pop_dirs = []
        state.mrq_failed_dirs = set()
        state.mrq_succeeded_dirs = set()
        state.mrq_executor_success = None
        state.mrq_active_executor = None
        state.mrq_bound_executor_id = 0
        state.mrq_active_delegate_callables = []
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
            args=(list(detected_dirs), wall_now),
            daemon=True,
        )
        t.start()


def abort_pending_launch(tag="RenderLayer"):
    """当 render_queue_with_executor 未能真正启动执行器时复位会话，避免误弹空目录"""
    state = get_runtime_state()
    with state.mrq_lock:
        state.mrq_was_rendering = False
        state.mrq_launch_pending_until = 0.0
        state.mrq_scan_in_flight = False
        state.mrq_active_executor = None
        state.mrq_bound_executor_id = 0
        state.mrq_active_delegate_callables = []
        state.sync_to_sys()


def _extract_output_dirs_from_work_data(output_data):
    """从 FMoviePipelineOutputData.shot_data 提取实际写出的目录列表"""
    dirs = []
    if output_data is None:
        return dirs
    try:
        shot_data = getattr(output_data, "shot_data", None) or []
        for sd in shot_data:
            pass_map = getattr(sd, "render_pass_data", None) or {}
            values = pass_map.values() if hasattr(pass_map, "values") else []
            for p_data in values:
                for f_path in (getattr(p_data, "file_paths", None) or []):
                    d = _normalize_dir_path(os.path.dirname(str(f_path)))
                    if d and d not in dirs:
                        dirs.append(d)
                    break
    except Exception:
        pass
    return dirs


def record_individual_job_finished(job_obj, success=True, tag="RenderLayer", fallback_dirs=None):
    """
    单个 Job 完成回调：
    只有当共享同一输出目录的该镜头【全部启用分层 Job】都完成时，才弹出该目录！
    """
    j_dir = extract_job_output_dir(job_obj)
    extra_dirs = [_normalize_dir_path(d) for d in (fallback_dirs or []) if _normalize_dir_path(d)]
    if not j_dir and extra_dirs:
        j_dir = extra_dirs[0]
    if not j_dir:
        return

    j_name = ""
    try:
        if job_obj is not None:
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
        for ed in extra_dirs:
            state.mrq_succeeded_dirs.add(ed)

        if rem_list is not None:
            should_pop = (len(rem_list) == 0) and (j_dir not in state.mrq_failed_dirs)
        else:
            should_pop = j_dir not in state.mrq_failed_dirs

    if should_pop:
        pop_dir_once(j_dir, tag=tag)
        for ed in extra_dirs:
            if ed != j_dir:
                pop_dir_once(ed, tag=tag)


def bind_executor_callbacks(executor, tag="RenderLayer"):
    """
    绑定单个与队列级完成委托，并在 runtime_state 中保活 executor 与回调引用，
    避免局部函数退出后被 UE GC 回收导致渲染结束回调静默失效。
    """
    if not executor:
        return False

    state = get_runtime_state()
    exec_id = id(executor)
    with state.mrq_lock:
        if state.mrq_active_executor is not None:
            try:
                if executor == state.mrq_active_executor or state.mrq_bound_executor_id == exec_id:
                    return True
            except Exception:
                if state.mrq_bound_executor_id == exec_id:
                    return True

    kept_callables = []

    if hasattr(executor, "on_individual_job_work_finished_delegate"):
        def _on_job_work_done(output_data):
            try:
                job_obj = getattr(output_data, "job", None)
                out_dirs = _extract_output_dirs_from_work_data(output_data)
                if job_obj is None and not out_dirs:
                    return
                ok_val = getattr(output_data, "success", getattr(output_data, "b_success", True))
                record_individual_job_finished(
                    job_obj,
                    success=bool(ok_val),
                    tag=tag,
                    fallback_dirs=out_dirs,
                )
            except Exception as exc:
                log_warn(tag, f"单 Job Work 完成回调提示: {exc}")

        try:
            executor.on_individual_job_work_finished_delegate.add_callable(_on_job_work_done)
            kept_callables.append(_on_job_work_done)
        except Exception as exc:
            log_warn(tag, f"绑定单 Job Work 完成委托提示: {exc}")
    elif hasattr(executor, "on_individual_job_finished_delegate"):
        def _on_single_job_done(job_obj, success):
            try:
                if job_obj is None:
                    return
                record_individual_job_finished(job_obj, success=bool(success), tag=tag)
            except Exception as exc:
                log_warn(tag, f"单 Job 完成回调提示: {exc}")

        try:
            executor.on_individual_job_finished_delegate.add_callable(_on_single_job_done)
            kept_callables.append(_on_single_job_done)
        except Exception as exc:
            log_warn(tag, f"绑定单 Job 完成委托提示: {exc}")

    if hasattr(executor, "on_executor_finished_delegate"):
        def _on_exec_done(exec_obj, success):
            try:
                record_executor_finished(success=bool(success), tag=tag)
            except Exception as exc:
                log_warn(tag, f"队列渲染完成回调提示: {exc}")

        try:
            executor.on_executor_finished_delegate.add_callable(_on_exec_done)
            kept_callables.append(_on_exec_done)
        except Exception as exc:
            log_warn(tag, f"绑定队列完成委托提示: {exc}")

    with state.mrq_lock:
        state.mrq_active_executor = executor
        state.mrq_bound_executor_id = exec_id
        state.mrq_active_delegate_callables = kept_callables
    return bool(kept_callables)


def _verify_and_enqueue_completed_dirs_bg(
    target_dirs,
    baseline_snapshot,
    failed_snapshot,
    session_start_wall_ts=0.0,
):
    """无 Executor 回调时在后台过滤出本次确实产出新输出的目录，防止 Cancel 误弹未渲镜头"""
    completed = []
    for td in target_dirs:
        if not td or td in failed_snapshot:
            continue
        if _dir_has_newer_rendered_images(
            td,
            baseline_mtime=baseline_snapshot.get(td, 0.0),
            session_start_wall_ts=session_start_wall_ts,
        ):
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
        session_wall_ts = float(state.mrq_session_start_wall_ts or 0.0)
        snap_dirs = [d for d, _ in state.mrq_shot_groups_snapshot if d]

        state.mrq_was_rendering = False
        state.mrq_launch_pending_until = 0.0
        state.mrq_scan_in_flight = False
        state.mrq_active_executor = None
        state.mrq_bound_executor_id = 0
        state.mrq_active_delegate_callables = []
        if not target_dirs:
            target_dirs = snap_dirs or list(state.mrq_last_render_out_dirs)
        state.sync_to_sys()

    if exec_ok is False:
        # 渲染被取消或出错中止：仅对确认完整成功的镜头弹出一次，跳过未渲染及失败目录
        for sd in sorted(succeeded_dirs):
            if sd and sd not in failed_dirs:
                pop_dir_once(sd, tag=tag)
        log_warn(tag, "MRQ 渲染已中止或存在失败任务，已跳过自动弹出未完成目录。")
    elif exec_ok is True or unreal is None:
        all_ok_dirs = []
        for d in list(target_dirs) + sorted(succeeded_dirs):
            if d and d not in all_ok_dirs and d not in failed_dirs:
                all_ok_dirs.append(d)
        for td in all_ok_dirs:
            pop_dir_once(td, tag=tag)
    else:
        # 无 Executor 回调时：先弹出已确认成功目录，其余交给后台校验新输出产出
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
                args=(pending_check, baseline_snap, failed_dirs, session_wall_ts),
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
        norm_t = _normalize_dir_path(target_out_dir)
        with state.mrq_lock:
            state.mrq_last_render_out_dir = norm_t
            if norm_t and norm_t not in state.mrq_last_render_out_dirs:
                state.mrq_last_render_out_dirs.append(norm_t)
            state.sync_to_sys()

    if unreal is None or threading.current_thread() is not threading.main_thread():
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
        sub_cls = getattr(unreal, "MoviePipelineQueueSubsystem", None)
        mrq_sub = unreal.get_editor_subsystem(sub_cls) if sub_cls else None
        active_exec = mrq_sub.get_active_executor() if (mrq_sub and hasattr(mrq_sub, "get_active_executor")) else None
        state.mrq_was_rendering = bool(mrq_sub and (mrq_sub.is_rendering() or active_exec is not None))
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

            sub_cls = getattr(unreal, "MoviePipelineQueueSubsystem", None)
            if sub_cls is None:
                return
            mrq_s = unreal.get_editor_subsystem(sub_cls)
            if mrq_s is None:
                return

            active_exec = None
            if hasattr(mrq_s, "get_active_executor"):
                try:
                    active_exec = mrq_s.get_active_executor()
                except Exception:
                    active_exec = None

            is_rendering_flag = bool(mrq_s.is_rendering())
            cur_active = is_rendering_flag or (active_exec is not None)
            was_rendering = state.mrq_was_rendering

            if cur_active and not was_rendering:
                begin_render_session()
                if active_exec is not None:
                    bind_executor_callbacks(active_exec, tag=tag)
            elif cur_active and was_rendering:
                if is_rendering_flag and state.mrq_launch_pending_until > 0.0:
                    with state.mrq_lock:
                        state.mrq_launch_pending_until = 0.0
                if active_exec is not None:
                    bind_executor_callbacks(active_exec, tag=tag)

                now_m = time.monotonic()
                groups_snap = None
                popped_snap = None
                base_snap = None
                wall_snap = 0.0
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
                        wall_snap = float(state.mrq_session_start_wall_ts or 0.0)
                        should_launch = True
                if should_launch:
                    threading.Thread(
                        target=_scan_completed_dirs_bg,
                        args=(groups_snap, popped_snap, base_snap, wall_snap),
                        daemon=True,
                    ).start()
            elif not cur_active and was_rendering:
                if time.monotonic() < float(getattr(state, "mrq_launch_pending_until", 0.0) or 0.0):
                    return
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
