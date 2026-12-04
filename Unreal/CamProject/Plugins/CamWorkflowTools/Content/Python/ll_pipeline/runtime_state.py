# -*- coding: utf-8 -*-
"""
全局运行时状态管理与结构化日志模块
- 将原散落在 sys._LL_* 的状态统一收拢至 PipelineRuntimeState 单例
- 保留对旧版 sys._LL_* 属性的双向兼容读取，确保热重载与跨模块调用安全
"""

import sys
import threading


def log_info(tag, msg):
    print(f"[{tag}] [INFO] {msg}")


def log_warn(tag, msg):
    print(f"[{tag}] [WARN] {msg}")


def log_error(tag, msg, exc=None):
    if exc is not None:
        print(f"[{tag}] [ERROR] {msg}: {exc}")
    else:
        print(f"[{tag}] [ERROR] {msg}")


class PipelineRuntimeState(object):
    """全局单例运行时状态容器"""

    def __init__(self):
        self.config_lock = threading.RLock()
        self.mrq_lock = threading.RLock()
        self.ui_lock = threading.RLock()
        self.raw_scan_lock = threading.RLock()

        # MRQ 监听与输出目录去重状态
        self.mrq_monitor_handle = None
        self.mrq_monitor_ver = ""
        self.mrq_was_rendering = False
        self.mrq_popped_dirs = set()
        self.mrq_shot_groups_snapshot = []
        self.mrq_remaining_jobs_by_dir = {}
        self.mrq_render_start_mtime = {}
        self.mrq_baseline_ready = False
        self.mrq_last_scan_ts = 0.0
        self.mrq_scan_in_flight = False
        self.mrq_pending_pop_dirs = []
        self.mrq_failed_dirs = set()
        self.mrq_succeeded_dirs = set()
        self.mrq_executor_success = None
        self.mrq_launch_pending_until = 0.0
        self.mrq_session_start_wall_ts = 0.0
        self.mrq_active_executor = None
        self.mrq_bound_executor_id = 0
        self.mrq_active_delegate_callables = []
        self.mrq_last_render_out_dir = ""
        self.mrq_last_render_out_dirs = []
        self.mrq_session_finished_callbacks = {}

        # UI 定时器、后台异步任务计数与最后一次有效目录记忆
        self.ui_timers = {}
        self.ui_panels = {}
        self.bg_ui_jobs_inflight = 0
        self.last_dialog_dir = ""

    def sync_to_sys(self):
        """保持关键状态与旧版 sys._LL_* 全局属性同步，兼容热重载与外部脚本"""
        sys._LL_POPPED_DIRS_IN_SESSION = self.mrq_popped_dirs
        sys._LL_SHOT_GROUPS_SNAPSHOT = self.mrq_shot_groups_snapshot
        sys._LL_RENDER_START_MTIME = self.mrq_render_start_mtime
        sys._LL_WAS_MRQ_RENDERING = self.mrq_was_rendering
        sys._LL_LAST_RENDER_OUT_DIR = self.mrq_last_render_out_dir
        sys._LL_LAST_RENDER_OUT_DIRS = self.mrq_last_render_out_dirs


def get_runtime_state():
    """获取或初始化全局唯一的 PipelineRuntimeState 单例"""
    state = getattr(sys, "_LL_PIPELINE_RUNTIME_STATE", None)
    if state is None or not isinstance(state, PipelineRuntimeState):
        state = PipelineRuntimeState()
        # 从已有 sys._LL_* 迁移初始状态（热重载时保留运行中信息）
        old_popped = getattr(sys, "_LL_POPPED_DIRS_IN_SESSION", None)
        if isinstance(old_popped, set):
            state.mrq_popped_dirs = old_popped
        old_last_dir = getattr(sys, "_LL_LAST_RENDER_OUT_DIR", "")
        if old_last_dir:
            state.mrq_last_render_out_dir = old_last_dir
        old_last_dirs = getattr(sys, "_LL_LAST_RENDER_OUT_DIRS", None)
        if isinstance(old_last_dirs, list):
            state.mrq_last_render_out_dirs = list(old_last_dirs)
        sys._LL_PIPELINE_RUNTIME_STATE = state
    else:
        for attr_name, default_val in (
            ("bg_ui_jobs_inflight", 0),
            ("mrq_launch_pending_until", 0.0),
            ("mrq_session_start_wall_ts", 0.0),
            ("mrq_active_executor", None),
            ("mrq_bound_executor_id", 0),
        ):
            if not hasattr(state, attr_name):
                setattr(state, attr_name, default_val)
        if not hasattr(state, "mrq_active_delegate_callables"):
            state.mrq_active_delegate_callables = []
    return state
