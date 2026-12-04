# -*- coding: utf-8 -*-
"""
统一配置存储层 (UECamWorkflowConfig.json)
- 基于文件 mtime_ns + size 的内存单例缓存，避免重复读写磁盘与解析 JSON
- 支持防抖延迟写盘 (debounce_sec > 0) 与临时文件原子替换 (os.replace)
"""

import os
import json
import copy
import time
import atexit
import threading

try:
    import unreal  # type: ignore[import-not-found]
except ImportError:
    unreal = None  # type: ignore[assignment]

from .runtime_state import get_runtime_state, log_warn

_CONFIG_PATH_OVERRIDE = None
_RESOLVED_UE_CONFIG_PATH = ""


def set_config_file_path_override(path_str):
    """允许测试或外部调用指定自定义配置文件路径，并重置缓存"""
    global _CONFIG_PATH_OVERRIDE, _RESOLVED_UE_CONFIG_PATH
    state = get_runtime_state()
    with state.config_lock:
        _CONFIG_PATH_OVERRIDE = os.path.normpath(path_str) if path_str else None
        _RESOLVED_UE_CONFIG_PATH = ""
        _reset_cache_unlocked()


def get_config_file_path():
    """解析配置文件路径（仅允许主线程查询 unreal.Paths 并缓存，避免后台线程跨线程调用 Unreal API）"""
    global _RESOLVED_UE_CONFIG_PATH
    if _CONFIG_PATH_OVERRIDE:
        return _CONFIG_PATH_OVERRIDE
    if _RESOLVED_UE_CONFIG_PATH:
        return _RESOLVED_UE_CONFIG_PATH
    if unreal is not None and threading.current_thread() is threading.main_thread():
        try:
            resolved = os.path.normpath(os.path.join(unreal.Paths.project_saved_dir(), "UECamWorkflowConfig.json"))
            _RESOLVED_UE_CONFIG_PATH = resolved
            return resolved
        except Exception:
            pass
    return os.path.normpath(os.path.join(os.getcwd(), "Saved", "UECamWorkflowConfig.json"))


_CACHE_STATE = {
    "path": "",
    "mtime_ns": -1,
    "size": -1,
    "data": None,
    "dirty": False,
    "flush_deadline": 0.0,
}


def _reset_cache_unlocked():
    _CACHE_STATE["path"] = ""
    _CACHE_STATE["mtime_ns"] = -1
    _CACHE_STATE["size"] = -1
    _CACHE_STATE["data"] = None
    _CACHE_STATE["dirty"] = False
    _CACHE_STATE["flush_deadline"] = 0.0


def _write_json_atomic(cfg_path, data, tag="Pipeline"):
    parent_dir = os.path.dirname(os.path.abspath(cfg_path))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    tmp_path = f"{cfg_path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
        os.replace(tmp_path, cfg_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        raise
    try:
        st = os.stat(cfg_path)
        _CACHE_STATE["mtime_ns"] = st.st_mtime_ns
        _CACHE_STATE["size"] = st.st_size
    except Exception:
        _CACHE_STATE["mtime_ns"] = -1
        _CACHE_STATE["size"] = -1


def load_config(force_reload=False, tag="Pipeline"):
    """读取配置（带内存缓存与 mtime 变更感知）"""
    state = get_runtime_state()
    cfg_path = get_config_file_path()
    with state.config_lock:
        if _CACHE_STATE["dirty"] and _CACHE_STATE["path"] == cfg_path and _CACHE_STATE["data"] is not None and not force_reload:
            return copy.deepcopy(_CACHE_STATE["data"])

        if not os.path.exists(cfg_path):
            if _CACHE_STATE["path"] != cfg_path or _CACHE_STATE["data"] is None:
                _CACHE_STATE["path"] = cfg_path
                _CACHE_STATE["mtime_ns"] = -1
                _CACHE_STATE["size"] = -1
                _CACHE_STATE["data"] = {}
            return copy.deepcopy(_CACHE_STATE["data"])

        try:
            st = os.stat(cfg_path)
            if (
                not force_reload
                and _CACHE_STATE["path"] == cfg_path
                and _CACHE_STATE["data"] is not None
                and _CACHE_STATE["mtime_ns"] == st.st_mtime_ns
                and _CACHE_STATE["size"] == st.st_size
            ):
                return copy.deepcopy(_CACHE_STATE["data"])

            with open(cfg_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if not isinstance(loaded, dict):
                loaded = {}
            _CACHE_STATE["path"] = cfg_path
            _CACHE_STATE["mtime_ns"] = st.st_mtime_ns
            _CACHE_STATE["size"] = st.st_size
            _CACHE_STATE["data"] = loaded
            _CACHE_STATE["dirty"] = False
            return copy.deepcopy(loaded)
        except Exception as exc:
            log_warn(tag, f"读取配置文件失败 ({cfg_path}): {exc}")
            if _CACHE_STATE["data"] is not None and _CACHE_STATE["path"] == cfg_path:
                return copy.deepcopy(_CACHE_STATE["data"])
            return {}


def save_config(cfg_data, debounce_sec=0.0, tag="Pipeline"):
    """
    保存配置到内存缓存并落盘。
    - debounce_sec <= 0: 立即原子写盘
    - debounce_sec > 0 : 标记脏数据并由 Tick 调度器防抖落盘（窗口关闭/退出时兜底立即落盘）
    """
    state = get_runtime_state()
    cfg_path = get_config_file_path()
    payload = copy.deepcopy(cfg_data) if isinstance(cfg_data, dict) else {}
    with state.config_lock:
        _CACHE_STATE["path"] = cfg_path
        _CACHE_STATE["data"] = payload
        if debounce_sec and debounce_sec > 0.0:
            _CACHE_STATE["dirty"] = True
            _CACHE_STATE["flush_deadline"] = time.monotonic() + float(debounce_sec)
            return True
        try:
            _write_json_atomic(cfg_path, payload, tag=tag)
            _CACHE_STATE["dirty"] = False
            _CACHE_STATE["flush_deadline"] = 0.0
            return True
        except Exception as exc:
            log_warn(tag, f"保存配置失败: {exc}")
            return False


def flush_if_due(force=False, tag="Pipeline"):
    """将防抖缓冲中的脏配置写入磁盘"""
    state = get_runtime_state()
    with state.config_lock:
        if not _CACHE_STATE["dirty"] or _CACHE_STATE["data"] is None:
            return False
        if not force and time.monotonic() < _CACHE_STATE["flush_deadline"]:
            return False
        cfg_path = _CACHE_STATE["path"] or get_config_file_path()
        try:
            _write_json_atomic(cfg_path, _CACHE_STATE["data"], tag=tag)
            _CACHE_STATE["dirty"] = False
            _CACHE_STATE["flush_deadline"] = 0.0
            return True
        except Exception as exc:
            log_warn(tag, f"防抖落盘配置失败: {exc}")
            return False


atexit.register(lambda: flush_if_due(force=True, tag="ConfigStore"))
