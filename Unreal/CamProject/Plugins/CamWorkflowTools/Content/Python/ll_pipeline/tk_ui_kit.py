# -*- coding: utf-8 -*-
"""
统一 Tkinter 运行时与 Dark Slate UI 组件库 (ll_pipeline.tk_ui_kit)
- 全局唯一共享 tk.Tk 根与 Tcl/Tk 防崩溃生命周期钩子（严格遵守 CPython 3.11 + UE5 约束）
- 单一合并 Slate Tick 调度泵：接管多面板 update()、定时回调 (替代 win.after)、平滑最小化恢复与配置防抖落盘
- 统一 Dark Slate 控件：自定义滚动下拉菜单、触发胶囊、社交图标胶囊、提示弹窗、带网络超时保护的 filedialog
"""

import os
import sys
import time
import ctypes
import threading

try:
    import unreal  # type: ignore[import-not-found]
except ImportError:
    unreal = None  # type: ignore[assignment]

from .runtime_state import get_runtime_state, log_warn
from .ue_helpers import is_dir_accessible_fast
from . import config_store

UNIFIED_TICK_VER = "5.13_unified"
TK_GC_HOOK_VER = "5.12"


def is_main_thread():
    """判断当前是否处于 Python 主线程（即 UE GameThread）"""
    return threading.current_thread() is threading.main_thread()


# =========================================================================
# Win32 原生暗黑标题栏 / 置顶 / 离屏 Cloak / 平滑显形辅助
# =========================================================================
def get_top_win32_hwnd(tk_win):
    if os.name != "nt" or not hasattr(ctypes, "windll"):
        return 0
    try:
        wid = tk_win.winfo_id()
        parent_hwnd = ctypes.windll.user32.GetParent(wid)
        return parent_hwnd if parent_hwnd else wid
    except Exception:
        return 0


def set_win32_topmost(tk_win, is_topmost=True):
    """通过 Win32 SetWindowPos 切换置顶，避免 tkWinWm UpdateWrapper 重建 HWND 引起白闪"""
    try:
        hwnd = get_top_win32_hwnd(tk_win)
        if hwnd:
            from ctypes import wintypes
            hwnd_after = wintypes.HWND(-1 if is_topmost else -2)
            ok = ctypes.windll.user32.SetWindowPos(
                wintypes.HWND(hwnd),
                hwnd_after,
                0, 0, 0, 0,
                0x0001 | 0x0002 | 0x0010,
            )
            if ok:
                return True
    except Exception:
        pass
    try:
        tk_win.attributes("-topmost", bool(is_topmost))
    except Exception:
        pass
    return False


def disable_dwm_window_transitions(tk_win):
    """关闭 DWM 最小化/恢复黑底缩放过渡动画 (属性 3)"""
    try:
        hwnd = get_top_win32_hwnd(tk_win)
        if hwnd:
            disable_anim = ctypes.c_int(1)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, 3, ctypes.byref(disable_anim), ctypes.sizeof(disable_anim)
            )
    except Exception:
        pass


def set_win32_alpha_fast(tk_win, alpha_byte=255):
    try:
        hwnd = get_top_win32_hwnd(tk_win)
        if hwnd:
            ctypes.windll.user32.SetLayeredWindowAttributes(hwnd, 0, int(alpha_byte), 2)
    except Exception:
        pass


def set_win32_window_cloaked(tk_win, cloaked=True):
    try:
        hwnd = get_top_win32_hwnd(tk_win)
        if hwnd:
            val = ctypes.c_int(1 if cloaked else 0)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, 13, ctypes.byref(val), ctypes.sizeof(val)
            )
    except Exception:
        pass


def restore_tk_window_smoothly(tk_win):
    """从任务栏最小化/隐藏恢复时在低透明状态下完成 GDI 重绘后再瞬间显形"""
    try:
        if tk_win is None or not tk_win.winfo_exists():
            return
        set_win32_alpha_fast(tk_win, 1)
        hwnd = get_top_win32_hwnd(tk_win)
        if hwnd and hasattr(ctypes, "windll"):
            ctypes.windll.user32.RedrawWindow(hwnd, None, None, 0x0585)
        tk_win.update()
        tk_win.update_idletasks()
        if hasattr(ctypes, "windll"):
            try:
                ctypes.windll.gdi32.GdiFlush()
            except Exception:
                pass
        set_win32_alpha_fast(tk_win, 255)
        tk_win._ll_was_minimized = False
    except Exception:
        set_win32_alpha_fast(tk_win, 255)


def keep_tk_image_alive(img_obj):
    if img_obj is None:
        return
    pool = getattr(sys, "_LL_ICON_KEEPALIVE_LIST", None)
    if pool is None:
        pool = []
        sys._LL_ICON_KEEPALIVE_LIST = pool
    if img_obj not in pool:
        pool.append(img_obj)


def keep_tk_vars_alive(*vars_or_dicts):
    pool = getattr(sys, "_LL_TK_VAR_KEEPALIVE_POOL", None)
    if pool is None:
        pool = []
        sys._LL_TK_VAR_KEEPALIVE_POOL = pool
    for item in vars_or_dicts:
        if item is not None and item not in pool:
            pool.append(item)


def retire_tk_window_safely(win_obj):
    """用 withdraw + 常驻池替代 .destroy()，阻断 tk86t PythonCmdDelete NULL tstate 闪退"""
    if win_obj is None:
        return
    pool = getattr(sys, "_LL_RETIRED_TK_WINDOWS", None)
    if pool is None:
        pool = []
        sys._LL_RETIRED_TK_WINDOWS = pool
    try:
        if win_obj.winfo_exists():
            try:
                win_obj.grab_release()
            except Exception:
                pass
            win_obj.withdraw()
            if win_obj not in pool:
                pool.append(win_obj)
    except Exception:
        pass


def install_global_tk_hooks():
    """安装全局唯一单 Tk 根防崩保护钩子（支持热重载升级）"""
    import tkinter as tk
    if getattr(sys, "_LL_TK_GC_HOOK_VER", "") == TK_GC_HOOK_VER:
        return
    try:
        tk.Variable.__del__ = lambda self: None
        tk.Image.__del__ = lambda self: None
        tk.Misc.deletecommand = lambda self, name: None
        tk.Misc.destroy = lambda self: None

        def _safe_widget_destroy(self):
            try:
                if isinstance(self, (tk.Toplevel, tk.Tk)):
                    retire_tk_window_safely(self)
                else:
                    # 非顶层子组件在保活防崩前先彻底从几何布局器摘除，防止重绘叠行
                    for forget_fn in ("pack_forget", "grid_forget", "place_forget"):
                        try:
                            getattr(self, forget_fn)()
                        except Exception:
                            pass
                    pool = getattr(sys, "_LL_RETIRED_TK_WINDOWS", None)
                    if pool is None:
                        pool = []
                        sys._LL_RETIRED_TK_WINDOWS = pool
                    if self not in pool:
                        pool.append(self)
            except Exception:
                pass

        tk.BaseWidget.destroy = _safe_widget_destroy
        tk.Tk.destroy = _safe_widget_destroy
        sys._LL_TK_GC_HOOK_INSTALLED = True
        sys._LL_TK_GC_HOOK_VER = TK_GC_HOOK_VER
    except Exception as exc:
        log_warn("TkUIKit", f"安装 Tkinter 防崩钩子提示: {exc}")


def bind_dialog_dismiss_dropdown(dlg_win):
    """为独立子弹窗绑定点击空白区域自动关闭自定义下拉菜单"""
    if dlg_win is None:
        return

    def _on_btn1(e):
        try:
            w = e.widget
            if w is not None:
                active_pop = getattr(sys, "_LL_ACTIVE_DROPDOWN_POPUP", None)
                if active_pop is not None:
                    is_in_pop = str(w).startswith(str(active_pop))
                    is_trig = bool(getattr(w, "_is_dropdown_trigger", False))
                    if not is_in_pop and not is_trig:
                        close_active_dropdown_popup()
        except Exception:
            pass

    try:
        dlg_win.bind("<Button-1>", _on_btn1, add="+")
    except Exception:
        pass


def acquire_shared_tk_root():
    import tkinter as tk
    install_global_tk_hooks()

    root = getattr(sys, "_LL_SHARED_TK_ROOT", None)
    if root is not None:
        try:
            if root.winfo_exists():
                tk._default_root = root
                return root
        except Exception:
            pass

    root = tk.Tk()
    try:
        root.withdraw()
        root.geometry("1x1+0+0")
    except Exception:
        pass

    tk._default_root = root
    sys._LL_SHARED_TK_ROOT = root
    sys._LL_IMMORTAL_TK_ROOT = root
    return root


def enable_windows_dark_titlebar_and_pure_icon(tk_win, set_icon=True, icon_cache_attr="_LL_SHARED_ICON_REF"):
    import tkinter as tk

    try:
        tk_win.update_idletasks()
        hwnd = get_top_win32_hwnd(tk_win)
        if hwnd:
            dark_val = ctypes.c_int(1)
            for attr_id in (20, 19):
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, attr_id, ctypes.byref(dark_val), ctypes.sizeof(dark_val)
                )
            disable_dwm_window_transitions(tk_win)
    except Exception:
        pass

    if not set_icon:
        return getattr(sys, icon_cache_attr, None)

    cached_icon = getattr(sys, icon_cache_attr, None)
    if cached_icon is not None:
        try:
            tk_win.iconphoto(False, cached_icon)
            return cached_icon
        except Exception:
            pass

    curr_dir = os.path.dirname(os.path.abspath(__file__)).replace('\\', '/')
    py_dir = os.path.dirname(curr_dir).replace('\\', '/')
    plugin_root = os.path.abspath(os.path.join(py_dir, "../..")).replace('\\', '/')

    cand_icons = [
        os.path.normpath(os.path.join(plugin_root, "Resources/icon.png")).replace('\\', '/'),
        os.path.normpath(os.path.join(py_dir, "icon.png")).replace('\\', '/'),
        os.path.normpath(os.path.join(py_dir, "icons/icon.png")).replace('\\', '/'),
        os.path.normpath(os.path.join(plugin_root, "Resources/icon.ico")).replace('\\', '/'),
    ]
    if unreal is not None:
        try:
            proj_dir = os.path.normpath(unreal.Paths.project_dir()).replace('\\', '/')
            cand_icons.insert(
                1,
                os.path.normpath(os.path.join(proj_dir, "Plugins/CamWorkflowTools/Resources/icon.png")).replace('\\', '/'),
            )
        except Exception:
            pass

    for icon_p in cand_icons:
        if icon_p and os.path.exists(icon_p):
            try:
                if icon_p.lower().endswith(".ico"):
                    tk_win.iconbitmap(icon_p)
                    return None
                master_r = getattr(sys, "_LL_SHARED_TK_ROOT", None) or tk_win
                pure_img = tk.PhotoImage(master=master_r, file=icon_p)
                keep_tk_image_alive(pure_img)
                setattr(sys, icon_cache_attr, pure_img)
                tk_win.iconphoto(False, pure_img)
                return pure_img
            except Exception:
                pass
    return None


# =========================================================================
# 延迟动作队列、安全定时器与唯一合并 Slate Tick 调度泵
# =========================================================================
def defer_tk_action(fn):
    """将 UI 动作延后至下一帧 Slate Tick 顶层执行（线程安全入队；绝不从后台线程调用 Unreal API）"""
    if not callable(fn):
        return
    state = get_runtime_state()
    with state.ui_lock:
        q = getattr(sys, "_LL_DEFERRED_TK_ACTIONS", None)
        if q is None:
            q = []
            sys._LL_DEFERRED_TK_ACTIONS = q
        q.append(fn)
    if is_main_thread():
        ensure_unified_tick_pump_active()


def flush_deferred_tk_actions():
    state = get_runtime_state()
    with state.ui_lock:
        q = getattr(sys, "_LL_DEFERRED_TK_ACTIONS", None)
        if not q:
            return
        batch = list(q)
        q.clear()
    for fn in batch:
        try:
            fn()
        except Exception as exc:
            log_warn("TkUIKit", f"延迟 UI 动作异常: {exc}")


def schedule_ui_timer(timer_key, delay_sec, fn):
    """注册由统一 Slate Tick 驱动的安全定时器（替代危险的 win.after）"""
    if not callable(fn):
        return
    state = get_runtime_state()
    with state.ui_lock:
        state.ui_timers[str(timer_key)] = (time.monotonic() + max(0.0, float(delay_sec)), fn)
    if is_main_thread():
        ensure_unified_tick_pump_active()


def cancel_ui_timer(timer_key):
    state = get_runtime_state()
    with state.ui_lock:
        state.ui_timers.pop(str(timer_key), None)


def flush_due_ui_timers():
    state = get_runtime_state()
    now_m = time.monotonic()
    due_fns = []
    with state.ui_lock:
        for k in list(state.ui_timers.keys()):
            deadline, fn = state.ui_timers[k]
            if now_m >= deadline:
                state.ui_timers.pop(k, None)
                due_fns.append(fn)
    for fn in due_fns:
        try:
            fn()
        except Exception as exc:
            log_warn("TkUIKit", f"UI 定时回调异常: {exc}")


def _unregister_legacy_tick_handles():
    """清理旧版双 Tick 句柄，确保升级/热重载后仅保留唯一合并调度器"""
    if unreal is None or not is_main_thread():
        return
    for legacy_attr in ("_LL_RENDER_TICK_HANDLE", "_LL_DIST_SLATE_TICK_HANDLE"):
        old_h = getattr(sys, legacy_attr, None)
        if old_h is not None:
            try:
                unreal.unregister_slate_post_tick_callback(old_h)
            except Exception:
                pass
            setattr(sys, legacy_attr, None)


def _unified_slate_tick_pump(delta_time):
    import gc

    if (
        getattr(sys, "_LL_TK_PUMPING_LOCK", False)
        or getattr(sys, "_LL_IS_EXECUTING_ACTION", False)
        or getattr(sys, "_LL_IS_EXECUTING_WORKFLOW", False)
        or getattr(sys, "_LL_OPENING_RENDER_PANEL", False)
    ):
        return

    state = get_runtime_state()

    # 关键约束：必须在设置 _LL_TK_PUMPING_LOCK = True 之前执行定时器和延迟队列动作！
    flush_due_ui_timers()
    flush_deferred_tk_actions()
    config_store.flush_if_due(force=False, tag="ConfigStore")

    if (
        getattr(sys, "_LL_IS_EXECUTING_ACTION", False)
        or getattr(sys, "_LL_IS_EXECUTING_WORKFLOW", False)
        or getattr(sys, "_LL_OPENING_RENDER_PANEL", False)
    ):
        return

    with state.ui_lock:
        panels_items = list(state.ui_panels.items())
        has_timers = bool(state.ui_timers)
        has_deferred = bool(getattr(sys, "_LL_DEFERRED_TK_ACTIONS", None))
        bg_inflight = int(getattr(state, "bg_ui_jobs_inflight", 0) or 0)

    # 检查是否存在活跃的子弹窗（保证主面板最小化时，审核/批量等子窗及延迟队列仍能被正常驱动）
    active_subdialog = None
    for sub_attr in (
        "_LL_RENDER_AUDIT_WIN", "_LL_RENDER_BATCH_WIN",
        "_LL_RENDER_STRATEGY_WIN", "_LL_RENDER_GUIDE_WIN",
        "_LL_ACTIVE_DROPDOWN_POPUP", "_LL_PLATE_ACTIVE_DROPDOWN_POPUP",
    ):
        sw = getattr(sys, sub_attr, None)
        if sw is not None:
            try:
                if sw.winfo_exists() and sw.state() != "withdrawn":
                    active_subdialog = sw
                    break
            except Exception:
                pass

    if not panels_items and not has_timers and not has_deferred and bg_inflight <= 0 and active_subdialog is None:
        # 所有面板及子窗都已关闭、且无在途后台 UI 任务与待处理动作时自动注销空闲 Tick
        cur_h = getattr(sys, "_LL_UNIFIED_TK_TICK_HANDLE", None)
        if cur_h is not None and unreal is not None:
            try:
                unreal.unregister_slate_post_tick_callback(cur_h)
            except Exception:
                pass
            sys._LL_UNIFIED_TK_TICK_HANDLE = None
        return

    sys._LL_TK_PUMPING_LOCK = True
    gc_was_enabled = gc.isenabled()
    if gc_was_enabled:
        gc.disable()
    try:
        any_normal_win = None
        now_m = time.monotonic()

        for panel_key, entry in panels_items:
            win = entry.get("win")
            if win is None:
                with state.ui_lock:
                    state.ui_panels.pop(panel_key, None)
                continue
            try:
                if not win.winfo_exists():
                    with state.ui_lock:
                        state.ui_panels.pop(panel_key, None)
                    continue
                w_state = win.state()
            except Exception:
                with state.ui_lock:
                    state.ui_panels.pop(panel_key, None)
                continue

            if w_state == "withdrawn":
                # 面板已关闭隐藏，移出活跃轮询列表
                with state.ui_lock:
                    state.ui_panels.pop(panel_key, None)
                continue

            if w_state != "normal":
                if not getattr(win, "_ll_was_minimized", False):
                    win._ll_was_minimized = True
                    set_win32_alpha_fast(win, 0)
                    win.update_idletasks()
                continue

            if getattr(win, "_ll_was_minimized", False):
                restore_tk_window_smoothly(win)

            on_poll = entry.get("on_poll")
            if callable(on_poll):
                interval_fn = entry.get("poll_interval_fn")
                interval_sec = float(interval_fn()) if callable(interval_fn) else 0.35
                if now_m - entry.get("last_poll", 0.0) >= interval_sec:
                    entry["last_poll"] = now_m
                    try:
                        on_poll()
                    except Exception as exc:
                        log_warn("TkUIKit", f"面板轮询异常 ({panel_key}): {exc}")

            if any_normal_win is None:
                any_normal_win = win

        if any_normal_win is None and active_subdialog is not None:
            any_normal_win = active_subdialog

        if any_normal_win is not None:
            any_normal_win.update_idletasks()
            any_normal_win.update()
    except Exception as exc:
        log_warn("TkUIKit", f"统一 UI Tick 泵异常: {exc}")
    finally:
        if gc_was_enabled:
            gc.enable()
        sys._LL_TK_PUMPING_LOCK = False


def ensure_unified_tick_pump_active():
    """确保统一 Slate Tick 调度器已在主线程激活（严禁在后台线程调用 unreal.register_slate_post_tick_callback）"""
    if unreal is None or not is_main_thread():
        return False
    _unregister_legacy_tick_handles()
    cur_h = getattr(sys, "_LL_UNIFIED_TK_TICK_HANDLE", None)
    cur_ver = getattr(sys, "_LL_UNIFIED_TK_VER", "")
    if cur_h is not None and cur_ver == UNIFIED_TICK_VER:
        return True
    if cur_h is not None:
        try:
            unreal.unregister_slate_post_tick_callback(cur_h)
        except Exception:
            pass
        sys._LL_UNIFIED_TK_TICK_HANDLE = None
    try:
        sys._LL_UNIFIED_TK_TICK_HANDLE = unreal.register_slate_post_tick_callback(_unified_slate_tick_pump)
        sys._LL_UNIFIED_TK_VER = UNIFIED_TICK_VER
        return True
    except Exception as exc:
        log_warn("TkUIKit", f"注册统一 Slate Tick 失败: {exc}")
        return False


def spawn_bg_ui_worker(worker_fn, name=None):
    """
    安全启动会回传 UI 刷新的后台守护线程：
    1. 启动前于主线程确保统一 Slate Tick 泵已激活；
    2. 全程追踪 bg_ui_jobs_inflight，防止窗口关闭时 Tick 句柄被提前注销导致竞态崩溃。
    """
    if not callable(worker_fn):
        return None
    if is_main_thread():
        ensure_unified_tick_pump_active()

    state = get_runtime_state()
    with state.ui_lock:
        state.bg_ui_jobs_inflight = int(getattr(state, "bg_ui_jobs_inflight", 0) or 0) + 1

    def _runner():
        try:
            worker_fn()
        finally:
            with state.ui_lock:
                cur = int(getattr(state, "bg_ui_jobs_inflight", 0) or 0)
                state.bg_ui_jobs_inflight = max(0, cur - 1)

    t = threading.Thread(target=_runner, name=name, daemon=True)
    try:
        t.start()
        return t
    except Exception:
        with state.ui_lock:
            cur = int(getattr(state, "bg_ui_jobs_inflight", 0) or 0)
            state.bg_ui_jobs_inflight = max(0, cur - 1)
        raise


def register_panel(panel_key, win, on_poll=None, poll_interval_fn=None):
    state = get_runtime_state()
    with state.ui_lock:
        state.ui_panels[str(panel_key)] = {
            "win": win,
            "on_poll": on_poll,
            "poll_interval_fn": poll_interval_fn,
            "last_poll": time.monotonic(),
        }
    ensure_unified_tick_pump_active()


def deactivate_panel(panel_key):
    state = get_runtime_state()
    with state.ui_lock:
        state.ui_panels.pop(str(panel_key), None)
    config_store.flush_if_due(force=True, tag="ConfigStore")


# =========================================================================
# 安全文件/目录选择弹窗封装（带离线网盘探测保护与最后有效目录记忆）
# =========================================================================
def _resolve_safe_initial_dir(candidate_dir=""):
    state = get_runtime_state()
    for d in (candidate_dir, state.last_dialog_dir):
        if d and is_dir_accessible_fast(d, timeout_sec=0.8):
            return os.path.normpath(d)
    return ""


def _pick_visible_dialog_parent(*sys_attrs):
    for attr in sys_attrs:
        cand = getattr(sys, attr, None)
        if cand is not None:
            try:
                if cand.winfo_exists() and cand.state() == "normal":
                    return cand
            except Exception:
                pass
    return None


def ask_directory_safe(parent=None, title="选择文件夹", initialdir=""):
    from tkinter import filedialog
    target_parent = parent or _pick_visible_dialog_parent("_LL_RENDER_TK_WIN", "_LL_PLATE_DIST_WIN") or acquire_shared_tk_root()
    init_d = _resolve_safe_initial_dir(initialdir)
    prev_exec = getattr(sys, "_LL_IS_EXECUTING_ACTION", False)
    sys._LL_IS_EXECUTING_ACTION = True
    try:
        kwargs = {"parent": target_parent, "title": title}
        if init_d:
            kwargs["initialdir"] = init_d
        chosen = filedialog.askdirectory(**kwargs)
    finally:
        sys._LL_IS_EXECUTING_ACTION = prev_exec

    if chosen:
        norm_c = str(chosen).replace("\\", "/").strip()
        get_runtime_state().last_dialog_dir = norm_c
        return norm_c
    return ""


def ask_openfilename_safe(parent=None, title="选择文件", filetypes=None, initialdir=""):
    from tkinter import filedialog
    target_parent = parent or _pick_visible_dialog_parent("_LL_PLATE_DIST_WIN", "_LL_RENDER_TK_WIN") or acquire_shared_tk_root()
    init_d = _resolve_safe_initial_dir(initialdir)
    prev_exec = getattr(sys, "_LL_IS_EXECUTING_ACTION", False)
    sys._LL_IS_EXECUTING_ACTION = True
    try:
        kwargs = {"parent": target_parent, "title": title}
        if filetypes:
            kwargs["filetypes"] = filetypes
        if init_d:
            kwargs["initialdir"] = init_d
        chosen = filedialog.askopenfilename(**kwargs)
    finally:
        sys._LL_IS_EXECUTING_ACTION = prev_exec

    if chosen:
        norm_c = str(chosen).replace("\\", "/").strip()
        parent_d = os.path.dirname(norm_c)
        if parent_d:
            get_runtime_state().last_dialog_dir = parent_d
        return norm_c
    return ""


# =========================================================================
# 共享 Dark Slate UI 控件库
# =========================================================================
def close_active_dropdown_popup():
    for attr in ("_LL_ACTIVE_DROPDOWN_POPUP", "_LL_PLATE_ACTIVE_DROPDOWN_POPUP"):
        old_pop = getattr(sys, attr, None)
        setattr(sys, attr, None)
        if old_pop is not None:
            retire_tk_window_safely(old_pop)


def bind_hover(btn_widget, normal_bg, hover_bg, normal_fg=None, hover_fg=None):
    def _on_enter(e):
        btn_widget.config(bg=hover_bg)
        if hover_fg:
            btn_widget.config(fg=hover_fg)

    def _on_leave(e):
        btn_widget.config(bg=normal_bg)
        if normal_fg:
            btn_widget.config(fg=normal_fg)

    btn_widget.bind("<Enter>", _on_enter)
    btn_widget.bind("<Leave>", _on_leave)


def create_section_header(parent_card, step_num_str, title_cn, subtitle_en="", bar_color="#0A84FF"):
    import tkinter as tk
    C_CARD_HEADER = "#1C212C"
    C_DIVIDER = "#202632"
    C_TEXT_MAIN = "#F1F5F9"
    C_TEXT_MUTED = "#5A6578"

    hdr = tk.Frame(parent_card, bg=C_CARD_HEADER, padx=12, pady=6)
    hdr.pack(fill="x")
    tk.Frame(hdr, bg=bar_color, width=3, height=15).pack(side="left", padx=(0, 8))
    tk.Label(
        hdr, text=f" {step_num_str} ", fg="#FFFFFF", bg=bar_color,
        font=("Consolas", 8, "bold"), padx=4, pady=0,
    ).pack(side="left", padx=(0, 9))
    tk.Label(
        hdr, text=title_cn, fg=C_TEXT_MAIN, bg=C_CARD_HEADER,
        font=("Microsoft YaHei UI", 9, "bold"),
    ).pack(side="left")
    if subtitle_en:
        tk.Label(
            hdr, text=subtitle_en, fg=C_TEXT_MUTED, bg=C_CARD_HEADER,
            font=("Consolas", 8),
        ).pack(side="right")
    tk.Frame(parent_card, bg=C_DIVIDER, height=1).pack(fill="x")
    return hdr


class SlateDropdownMenu(object):
    """工业级无白框暗黑自定义下拉菜单，内置 6px Canvas 滑轨"""

    def __init__(self, root_win, anchor_widget, before_open_cb=None, viewport_h=296):
        self.root_win = root_win
        self.anchor_widget = anchor_widget
        self.before_open_cb = before_open_cb
        self.viewport_h = viewport_h
        self._items = []

    def delete(self, start_idx, end_idx=None):
        self._items.clear()

    def add_command(self, label="", command=None, state="normal"):
        self._items.append({
            "type": "command",
            "label": str(label),
            "command": command,
            "state": state,
        })

    def add_separator(self):
        self._items.append({"type": "separator"})

    def show_popup(self):
        import tkinter as tk

        existing_pop = getattr(sys, "_LL_ACTIVE_DROPDOWN_POPUP", None)
        same_anchor = (existing_pop is not None and getattr(existing_pop, "_anchor_ref", None) is self.anchor_widget)
        close_active_dropdown_popup()
        if same_anchor:
            return

        if callable(self.before_open_cb):
            try:
                self.before_open_cb()
            except Exception as exc:
                log_warn("TkUIKit", f"下拉菜单前置回调提示: {exc}")

        if not self._items:
            return

        C_POP_BG       = "#13161D"
        C_POP_BORDER   = "#2E3646"
        C_ITEM_BG      = "#171B24"
        C_ITEM_HOVER   = "#0A84FF"
        C_TEXT_NORM    = "#F1F5F9"
        C_TEXT_DIS     = "#526077"
        C_SEP_LINE     = "#232A38"
        C_SB_TROUGH    = "#0D0F14"
        C_SB_THUMB     = "#323C50"
        C_SB_THUMB_HOV = "#0A84FF"

        pop = tk.Toplevel(self.root_win, bg=C_POP_BG)
        pop._anchor_ref = self.anchor_widget
        sys._LL_ACTIVE_DROPDOWN_POPUP = pop
        pop.withdraw()
        try:
            pop.attributes("-alpha", 0.0)
        except Exception:
            pass
        set_win32_window_cloaked(pop, True)
        pop.overrideredirect(True)
        pop.attributes("-topmost", True)
        pop.configure(bg=C_POP_BG)

        outer = tk.Frame(
            pop, bg=C_POP_BG,
            highlightbackground=C_POP_BORDER, highlightcolor=C_POP_BORDER, highlightthickness=1,
        )
        outer.pack(fill="both", expand=True)
        tk.Frame(outer, bg="#0A84FF", height=2).pack(fill="x")

        max_visible_rows = 11
        cmd_count = sum(1 for x in self._items if x["type"] == "command")
        use_scroll = cmd_count > max_visible_rows
        scroll_fn_ref = [None]

        if use_scroll:
            list_wrap = tk.Frame(outer, bg=C_POP_BG)
            list_wrap.pack(fill="both", expand=True, padx=2, pady=2)

            viewport_h = self.viewport_h
            cv = tk.Canvas(list_wrap, bg=C_POP_BG, highlightthickness=0, bd=0, height=viewport_h)
            tk.Frame(list_wrap, bg="#1E2430", width=1).pack(side="right", fill="y", padx=(2, 0))
            sb_cv = tk.Canvas(
                list_wrap, width=8, height=viewport_h,
                bg=C_SB_TROUGH, highlightthickness=0, bd=0, cursor="hand2",
            )
            sb_cv.pack(side="right", fill="y")
            cv.pack(side="left", fill="both", expand=True)

            inner = tk.Frame(cv, bg=C_POP_BG)
            inner_id = cv.create_window((0, 0), window=inner, anchor="nw")
            sb_state = {"top": 0.0, "bottom": 1.0, "hover": False, "dragging": False, "drag_start_y": 0, "drag_start_top": 0.0}

            def _redraw_custom_scrollbar():
                if not sb_cv.winfo_exists():
                    return
                sb_cv.delete("all")
                h = max(20, sb_cv.winfo_height())
                w = max(6, sb_cv.winfo_width())
                t_top = max(0.0, min(1.0, sb_state["top"]))
                t_bot = max(t_top + 0.05, min(1.0, sb_state["bottom"]))
                y0 = int(t_top * (h - 4)) + 2
                y1 = max(y0 + 22, int(t_bot * (h - 4)) + 2)
                if y1 > h - 2:
                    y1 = h - 2
                    y0 = max(2, y1 - 22)
                col = C_SB_THUMB_HOV if (sb_state["hover"] or sb_state["dragging"]) else C_SB_THUMB
                sb_cv.create_rectangle(2, y0 + 1, w - 1, y1 - 1, fill=col, outline="")
                sb_cv.create_rectangle(3, y0, w - 2, y1, fill=col, outline="")

            def _on_yscroll_set(first, last):
                sb_state["top"] = float(first)
                sb_state["bottom"] = float(last)
                _redraw_custom_scrollbar()

            cv.configure(yscrollcommand=_on_yscroll_set)

            def _on_sb_press(e):
                h = max(1, sb_cv.winfo_height())
                click_ratio = float(e.y) / float(h)
                if sb_state["top"] <= click_ratio <= sb_state["bottom"]:
                    sb_state["dragging"] = True
                    sb_state["drag_start_y"] = e.y
                    sb_state["drag_start_top"] = sb_state["top"]
                else:
                    span = sb_state["bottom"] - sb_state["top"]
                    target_top = max(0.0, min(1.0 - span, click_ratio - span * 0.5))
                    cv.yview_moveto(target_top)
                    sb_state["dragging"] = True
                    sb_state["drag_start_y"] = e.y
                    sb_state["drag_start_top"] = target_top
                _redraw_custom_scrollbar()

            def _on_sb_drag(e):
                if not sb_state["dragging"]:
                    return
                h = max(1, sb_cv.winfo_height())
                delta_ratio = float(e.y - sb_state["drag_start_y"]) / float(h)
                span = sb_state["bottom"] - sb_state["top"]
                new_top = max(0.0, min(1.0 - span, sb_state["drag_start_top"] + delta_ratio))
                cv.yview_moveto(new_top)

            def _on_sb_release(e):
                sb_state["dragging"] = False
                _redraw_custom_scrollbar()

            sb_cv.bind("<Enter>", lambda e: (sb_state.update({"hover": True}), _redraw_custom_scrollbar()))
            sb_cv.bind("<Leave>", lambda e: (sb_state.update({"hover": False}), _redraw_custom_scrollbar()))
            sb_cv.bind("<ButtonPress-1>", _on_sb_press)
            sb_cv.bind("<B1-Motion>", _on_sb_drag)
            sb_cv.bind("<ButtonRelease-1>", _on_sb_release)
            sb_cv.bind("<Configure>", lambda e: _redraw_custom_scrollbar())

            def _on_inner_cfg(e):
                cv.configure(scrollregion=cv.bbox("all"))
                req_w = max(inner.winfo_reqwidth(), self.anchor_widget.winfo_width() - 14)
                cv.configure(width=req_w)
                cv.itemconfig(inner_id, width=req_w)
                _redraw_custom_scrollbar()

            inner.bind("<Configure>", _on_inner_cfg)

            def _do_wheel_scroll(e):
                try:
                    step = -1 if e.delta > 0 else 1
                    cv.yview_scroll(step * 2, "units")
                except Exception:
                    pass
                return "break"

            scroll_fn_ref[0] = _do_wheel_scroll
            for w_bind in (pop, outer, list_wrap, cv, sb_cv, inner):
                w_bind.bind("<MouseWheel>", _do_wheel_scroll)
            container = inner
        else:
            container = tk.Frame(outer, bg=C_POP_BG, padx=2, pady=2)
            container.pack(fill="both", expand=True)

        for item in self._items:
            if item["type"] == "separator":
                sep = tk.Frame(container, bg=C_SEP_LINE, height=1)
                sep.pack(fill="x", padx=6, pady=3)
                if scroll_fn_ref[0]:
                    sep.bind("<MouseWheel>", scroll_fn_ref[0])
                continue

            lbl_txt = item["label"]
            cmd_cb = item["command"]
            is_disabled = (item.get("state") == "disabled")

            row_f = tk.Frame(
                container, bg=C_ITEM_BG, padx=10, pady=4,
                cursor="arrow" if is_disabled else "hand2",
            )
            row_f.pack(fill="x", pady=1)

            dot_lbl = tk.Label(
                row_f, text="›" if not is_disabled else "·",
                fg="#38BDF8" if not is_disabled else C_TEXT_DIS,
                bg=C_ITEM_BG, font=("Consolas", 9, "bold"),
                cursor="arrow" if is_disabled else "hand2",
            )
            dot_lbl.pack(side="left", padx=(0, 6))

            txt_lbl = tk.Label(
                row_f, text=lbl_txt.strip(), anchor="w",
                fg=C_TEXT_DIS if is_disabled else C_TEXT_NORM,
                bg=C_ITEM_BG, font=("Microsoft YaHei UI", 9),
                cursor="arrow" if is_disabled else "hand2",
            )
            txt_lbl.pack(side="left", fill="x", expand=True)

            if scroll_fn_ref[0]:
                for sw in (row_f, dot_lbl, txt_lbl):
                    sw.bind("<MouseWheel>", scroll_fn_ref[0])

            if not is_disabled:
                def _make_item_handlers(rf, dl, tl, cb):
                    def _en(e):
                        rf.config(bg=C_ITEM_HOVER)
                        dl.config(bg=C_ITEM_HOVER, fg="#FFFFFF")
                        tl.config(bg=C_ITEM_HOVER, fg="#FFFFFF")

                    def _lv(e):
                        rf.config(bg=C_ITEM_BG)
                        dl.config(bg=C_ITEM_BG, fg="#38BDF8")
                        tl.config(bg=C_ITEM_BG, fg=C_TEXT_NORM)

                    def _clk(e):
                        close_active_dropdown_popup()
                        if callable(cb):
                            defer_tk_action(cb)
                        return "break"

                    for w in (rf, dl, tl):
                        w.bind("<Enter>", _en)
                        w.bind("<Leave>", _lv)
                        w.bind("<Button-1>", _clk)

                _make_item_handlers(row_f, dot_lbl, txt_lbl, cmd_cb)

        pop.update_idletasks()
        btn_x = self.anchor_widget.winfo_rootx()
        btn_y = self.anchor_widget.winfo_rooty()
        btn_w = self.anchor_widget.winfo_width()
        btn_h = self.anchor_widget.winfo_height()

        pop_w = max(pop.winfo_reqwidth(), btn_w, 160)
        pop_h = pop.winfo_reqheight()
        scr_w = pop.winfo_screenwidth()
        scr_h = pop.winfo_screenheight()

        pos_x = btn_x
        if pos_x + pop_w > scr_w - 12:
            pos_x = max(10, (btn_x + btn_w) - pop_w)
        pos_y = btn_y + btn_h + 2
        if pos_y + pop_h > scr_h - 40:
            pos_y = max(10, btn_y - pop_h - 2)

        pop.geometry(f"{pop_w}x{pop_h}+{int(pos_x)}+{int(pos_y)}")
        pop.deiconify()
        disable_dwm_window_transitions(pop)
        pop.update_idletasks()
        pop.update()
        set_win32_window_cloaked(pop, False)
        try:
            pop.attributes("-alpha", 1.0)
        except Exception:
            pass
        pop.lift()


def create_slate_dropdown_button(
    parent, text_str, root_win,
    style="secondary", padx=10, pady=3, before_open_cb=None,
    viewport_h=296, return_label=False
):
    import tkinter as tk

    if style == "primary":
        bg_norm      = "#0A84FF"
        bg_hover     = "#2592FF"
        fg_norm      = "#FFFFFF"
        fg_hover     = "#FFFFFF"
        border_norm  = "#2E9AFE"
        border_hover = "#7DD3FC"
        arrow_col    = "#E0F2FE"
    else:
        bg_norm      = "#212631"
        bg_hover     = "#2B3240"
        fg_norm      = "#E2E8F0"
        fg_hover     = "#FFFFFF"
        border_norm  = "#303846"
        border_hover = "#38BDF8"
        arrow_col    = "#38BDF8"

    wrap = tk.Frame(
        parent, bg=bg_norm,
        highlightbackground=border_norm, highlightcolor=border_hover, highlightthickness=1,
        padx=padx, pady=pady, cursor="hand2",
    )
    wrap._is_dropdown_trigger = True

    clean_txt = text_str.replace("▾", "").strip()
    lbl_main = None
    if clean_txt:
        lbl_main = tk.Label(
            wrap, text=clean_txt, fg=fg_norm, bg=bg_norm,
            font=("Microsoft YaHei UI", 8, "bold" if style == "primary" else "normal"),
            cursor="hand2",
        )
        lbl_main.pack(side="left", padx=(0, 5))
        lbl_main._is_dropdown_trigger = True

    lbl_arr = tk.Label(
        wrap, text="▾", fg=arrow_col, bg=bg_norm,
        font=("Consolas", 8, "bold"), cursor="hand2",
    )
    lbl_arr.pack(side="right")
    lbl_arr._is_dropdown_trigger = True

    menu_obj = SlateDropdownMenu(root_win, wrap, before_open_cb=before_open_cb, viewport_h=viewport_h)

    def _on_enter(e):
        wrap.config(bg=bg_hover, highlightbackground=border_hover)
        if lbl_main:
            lbl_main.config(bg=bg_hover, fg=fg_hover)
        lbl_arr.config(bg=bg_hover, fg="#FFFFFF")

    def _on_leave(e):
        wrap.config(bg=bg_norm, highlightbackground=border_norm)
        if lbl_main:
            lbl_main.config(bg=bg_norm, fg=fg_norm)
        lbl_arr.config(bg=bg_norm, fg=arrow_col)

    def _on_click(e):
        defer_tk_action(menu_obj.show_popup)
        return "break"

    widgets = [wrap, lbl_arr] + ([lbl_main] if lbl_main else [])
    for w in widgets:
        w.bind("<Enter>", _on_enter)
        w.bind("<Leave>", _on_leave)
        w.bind("<Button-1>", _on_click)

    if return_label:
        return wrap, menu_obj, lbl_main
    return wrap, menu_obj


def create_social_icon_pill(parent, platform_type, label_text, on_click_cmd, bg_norm="#171B22", bg_hover="#232936"):
    import tkinter as tk

    border_norm = "#262D3B"
    hover_accent = "#19A3D6" if platform_type == "bilibili" else "#0A84FF"

    pill = tk.Frame(
        parent, bg=bg_norm,
        highlightbackground=border_norm, highlightcolor=border_norm, highlightthickness=1,
        padx=9, pady=3, cursor="hand2",
    )
    cv = tk.Canvas(pill, width=18, height=16, bg=bg_norm, highlightthickness=0, bd=0, cursor="hand2")
    cv.pack(side="left", padx=(0, 5))

    if platform_type == "github":
        cv.create_oval(1, 1, 15, 15, fill="#E2E8F0", outline="")
        cv.create_polygon(3, 5, 5, 2, 7, 5, fill="#111317", outline="")
        cv.create_polygon(9, 5, 11, 2, 13, 5, fill="#111317", outline="")
        cv.create_oval(4, 4, 12, 11, fill="#111317", outline="")
        cv.create_rectangle(6, 10, 10, 15, fill="#111317", outline="")
        fg_col = "#CBD5E1"
    elif platform_type == "youtube":
        cv.create_rectangle(1, 2, 17, 14, fill="#EF4444", outline="#EF4444")
        cv.create_polygon(7, 5, 7, 11, 13, 8, fill="#FFFFFF", outline="")
        fg_col = "#CBD5E1"
    elif platform_type == "bilibili":
        cv.create_line(5, 1, 8, 4, fill="#19a3d6", width=2)
        cv.create_line(13, 1, 10, 4, fill="#19a3d6", width=2)
        cv.create_rectangle(2, 4, 16, 14, fill="#19a3d6", outline="#19a3d6")
        cv.create_rectangle(4, 6, 14, 12, fill="#111317", outline="")
        cv.create_line(6, 8, 8, 10, fill="#19a3d6", width=2)
        cv.create_line(12, 8, 10, 10, fill="#19a3d6", width=2)
        fg_col = "#CBD5E1"
    else:
        cv.create_rectangle(1, 3, 16, 13, fill="#111317", outline="#38BDF8", width=1)
        cv.create_line(1, 3, 8, 9, 16, 3, fill="#38BDF8", width=1)
        fg_col = "#38BDF8"

    lbl = tk.Label(pill, text=label_text, fg=fg_col, bg=bg_norm, font=("Consolas", 8, "bold"), cursor="hand2")
    lbl.pack(side="left")

    def _on_enter(e):
        pill.config(bg=bg_hover, highlightbackground=hover_accent, highlightcolor=hover_accent)
        cv.config(bg=bg_hover)
        lbl.config(bg=bg_hover, fg="#FFFFFF")

    def _on_leave(e):
        pill.config(bg=bg_norm, highlightbackground=border_norm, highlightcolor=border_norm)
        cv.config(bg=bg_norm)
        lbl.config(bg=bg_norm, fg=fg_col)

    for w in (pill, cv, lbl):
        w.bind("<Enter>", _on_enter)
        w.bind("<Leave>", _on_leave)
        w.bind("<Button-1>", lambda e: defer_tk_action(on_click_cmd))

    return pill, lbl


def popup_toplevel_message(parent_win, title_str, body_str, on_close_cb=None):
    import tkinter as tk

    old_guide = getattr(sys, "_LL_RENDER_GUIDE_WIN", None)
    sys._LL_RENDER_GUIDE_WIN = None
    if old_guide is not None:
        retire_tk_window_safely(old_guide)

    C_BG_MAIN     = "#0E1015"
    C_CARD_BG     = "#161A22"
    C_CARD_HEADER = "#1C212B"
    C_CARD_BORDER = "#2B3240"
    C_TEXT_MAIN   = "#F1F5F9"
    C_TEXT_MUTED  = "#64748B"
    C_ACCENT_BLUE = "#0A84FF"

    top = tk.Toplevel(parent_win, bg=C_BG_MAIN)
    top.withdraw()
    try:
        top.attributes("-alpha", 0.0)
    except Exception:
        pass
    set_win32_window_cloaked(top, True)
    sys._LL_RENDER_GUIDE_WIN = top
    top.title(title_str)
    top.configure(bg=C_BG_MAIN)
    top.attributes("-topmost", True)
    top.transient(parent_win)

    card = tk.Frame(
        top, bg=C_CARD_BG,
        highlightbackground=C_CARD_BORDER, highlightcolor=C_CARD_BORDER, highlightthickness=1,
    )
    card.pack(fill="both", expand=True, padx=14, pady=(14, 10))
    tk.Frame(card, bg=C_ACCENT_BLUE, height=2).pack(fill="x")

    hdr = tk.Frame(card, bg=C_CARD_HEADER, padx=14, pady=8)
    hdr.pack(fill="x")
    tk.Frame(hdr, bg=C_ACCENT_BLUE, width=3, height=14).pack(side="left", padx=(0, 8))
    tk.Label(
        hdr, text=title_str, fg=C_TEXT_MAIN, bg=C_CARD_HEADER,
        font=("Microsoft YaHei UI", 9, "bold"),
    ).pack(side="left")
    tk.Label(
        hdr, text="PIPELINE NOTIFICATION", fg=C_TEXT_MUTED, bg=C_CARD_HEADER,
        font=("Consolas", 8),
    ).pack(side="right")
    tk.Frame(card, bg=C_CARD_BORDER, height=1).pack(fill="x")

    body_frame = tk.Frame(card, bg=C_CARD_BG, padx=20, pady=16)
    body_frame.pack(fill="both", expand=True)
    tk.Label(
        body_frame, text=body_str, justify="left", anchor="w",
        fg="#E2E8F0", bg=C_CARD_BG, font=("Microsoft YaHei UI", 9),
    ).pack(fill="both", expand=True)

    ftr = tk.Frame(top, bg=C_BG_MAIN, padx=14, pady=4)
    ftr.pack(fill="x", pady=(0, 10))

    closed_flag = [False]

    def _close_popup():
        if closed_flag[0]:
            return
        closed_flag[0] = True
        if getattr(sys, "_LL_RENDER_GUIDE_WIN", None) is top:
            sys._LL_RENDER_GUIDE_WIN = None
        retire_tk_window_safely(top)
        if callable(on_close_cb):
            try:
                on_close_cb()
            except Exception:
                pass

    top.protocol("WM_DELETE_WINDOW", _close_popup)
    btn_ok = tk.Button(
        ftr, text="确认并关闭 (OK)", command=_close_popup,
        bg=C_ACCENT_BLUE, fg="#FFFFFF", activebackground="#2592FF", activeforeground="#FFFFFF",
        font=("Microsoft YaHei UI", 9, "bold"), relief="flat", bd=0, highlightthickness=0, padx=28, pady=6, cursor="hand2",
    )
    btn_ok.pack(side="right")
    bind_hover(btn_ok, C_ACCENT_BLUE, "#2592FF")

    top.update_idletasks()
    w = max(620, top.winfo_reqwidth() + 24)
    h = top.winfo_reqheight() + 14
    sw = top.winfo_screenwidth()
    sh = top.winfo_screenheight()
    top.geometry(f"{w}x{h}+{int((sw - w) / 2)}+{int((sh - h) / 2)}")

    top.deiconify()
    enable_windows_dark_titlebar_and_pure_icon(top, set_icon=True)
    top.update_idletasks()
    top.update()
    set_win32_window_cloaked(top, False)
    try:
        top.attributes("-alpha", 1.0)
    except Exception:
        pass
    top.lift()
    top.focus_force()
