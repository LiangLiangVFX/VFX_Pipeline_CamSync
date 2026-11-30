# -*- coding: utf-8 -*-
"""
公共 UE5 工具层 (ll_pipeline.ue_helpers)
包含：UObject 有效性校验、衍生序列过滤、主镜头序列检索、EP/Shot 解析、
边界安全的镜头号匹配、定向类 Actor 查询、跨平台资源管理器打开及网络目录可达性探测。
"""

import os
import re
import sys
import subprocess
import threading

try:
    import unreal  # type: ignore[import-not-found]
except ImportError:
    unreal = None  # type: ignore[assignment]

from .runtime_state import log_info, log_warn

DERIVED_SEQ_SUFFIXES = (
    "_env", "_key", "_sky", "_heightfog", "_expfog", "_fill", "_fog", "_easyfog",
    "_emiss", "_emi", "_id_actor", "_id_material", "_actor", "_material", "_aov", "_lgt"
)


def is_uobject_valid(obj):
    if obj is None or unreal is None:
        return False
    try:
        return bool(unreal.SystemLibrary.is_valid(obj))
    except Exception:
        return False


def get_open_level_sequence_in_editor():
    """
    获取 UE 编辑器当前真正处于打开编辑状态的 LevelSequence：
    优先读取 LevelSequenceEditorBlueprintLibrary.get_current_level_sequence()，
    同时当 AssetEditorSubsystem 可用时交叉核验当前确实仍有打开的 LevelSequence 编辑器页签，
    避免用户打开 Sequencer 后又关掉时 UE 仍返回滞后引用。
    """
    if unreal is None or not hasattr(unreal, "LevelSequenceEditorBlueprintLibrary"):
        return None
    try:
        cur_s = unreal.LevelSequenceEditorBlueprintLibrary.get_current_level_sequence()
    except Exception:
        return None
    if not is_uobject_valid(cur_s):
        return None

    try:
        if hasattr(unreal, "AssetEditorSubsystem"):
            ed_sub = unreal.get_editor_subsystem(unreal.AssetEditorSubsystem)
            if ed_sub is not None and hasattr(ed_sub, "get_all_edited_assets"):
                edited = ed_sub.get_all_edited_assets()
                if edited is not None:
                    has_open_seq = any(
                        is_uobject_valid(obj)
                        and (
                            (hasattr(unreal, "LevelSequence") and isinstance(obj, unreal.LevelSequence))
                            or (hasattr(obj, "get_playback_start") and hasattr(obj, "get_bindings"))
                        )
                        for obj in edited
                    )
                    if not has_open_seq:
                        return None
    except Exception:
        pass
    return cur_s


def is_derived_layer_sequence_name(seq_short_name):
    low = str(seq_short_name).strip().lower()
    if any(low.endswith(sfx) for sfx in DERIVED_SEQ_SUFFIXES):
        return True
    if re.search(r'cam\d+_[a-zA-Z]+', low):
        return True
    return False


def list_all_master_sequences_in_project(asset_reg=None):
    """基于 AssetRegistry 检索工程下所有母版主镜头 LevelSequence"""
    if unreal is None:
        return []
    result_map = {}
    try:
        if asset_reg is None:
            asset_reg = unreal.AssetRegistryHelpers.get_asset_registry()
        seq_assets = None
        if hasattr(unreal, "TopLevelAssetPath") and hasattr(asset_reg, "get_assets_by_class"):
            try:
                seq_assets = asset_reg.get_assets_by_class(
                    unreal.TopLevelAssetPath("/Script/LevelSequence", "LevelSequence")
                )
            except Exception:
                seq_assets = None
        if seq_assets is None:
            seq_assets = asset_reg.get_all_assets() or []

        for ad in seq_assets:
            a_name = str(ad.asset_name)
            pkg_path = str(ad.package_name)
            if pkg_path.startswith("/Game/") and not is_derived_layer_sequence_name(a_name):
                result_map[pkg_path] = a_name
    except Exception as exc:
        log_warn("UEHelpers", f"扫描工程主镜头序列异常: {exc}")

    items = [(name, pkg) for pkg, name in result_map.items()]
    items.sort(key=lambda x: x[0].lower())
    return items


def parse_ep_and_shot_from_seq(master_seq, default_ep="EP01", default_shot="1001"):
    """从 LevelSequence 资产名/路径提取 (EP, Shot)"""
    if not is_uobject_valid(master_seq):
        return default_ep, default_shot
    seq_name = master_seq.get_name()
    pkg_path = master_seq.get_path_name()

    ep = default_ep
    ep_m = re.search(r'(ep\d+)', pkg_path, re.IGNORECASE)
    if not ep_m:
        ep_m = re.search(r'(ep\d+)', seq_name, re.IGNORECASE)
    if ep_m:
        ep = ep_m.group(1).upper()

    shot = default_shot
    shot_m = re.search(r'cam(\d+)', seq_name, re.IGNORECASE)
    if shot_m:
        shot = shot_m.group(1)
    else:
        nums = re.findall(r'(\d{3,5})', pkg_path)
        if nums:
            shot = nums[-1]

    return ep, shot


def matches_shot_token(text, shot_num):
    """边界安全的镜头号匹配，防止 Shot '218' 误匹配 'cam2180' 或 'Shot_2180'"""
    s = str(shot_num or "").strip().lower()
    if not s or not text:
        return False
    return bool(re.search(rf'(?<!\d){re.escape(s)}(?!\d)', str(text).lower()))


def matches_cam_shot_token(text, shot_num):
    """边界安全的 cam{shot} 匹配，防止 'cam218' 误匹配 'cam2180'"""
    s = str(shot_num or "").strip().lower()
    if not s or not text:
        return False
    return bool(re.search(rf'(?:^|[^a-z0-9])cam{re.escape(s)}(?!\d)', str(text).lower()))


def find_actors_of_class(world, actor_class):
    """按类定向检索关卡 Actor，避免全场景遍历"""
    if unreal is None or not is_uobject_valid(world) or actor_class is None:
        return []
    try:
        acts = unreal.GameplayStatics.get_all_actors_of_class(world, actor_class) or []
        return [a for a in acts if is_uobject_valid(a)]
    except Exception:
        return []


def open_folder_in_explorer(folder_path, tag="Pipeline"):
    """跨平台打开本地或网络目录"""
    if not folder_path:
        return False
    norm_p = os.path.normpath(str(folder_path).strip())
    if not norm_p or not os.path.exists(norm_p):
        return False
    try:
        if os.name == "nt":
            subprocess.Popen(["explorer.exe", norm_p])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", norm_p])
        else:
            subprocess.Popen(["xdg-open", norm_p])
        log_info(tag, f"已自动打开文件夹: {norm_p}")
        return True
    except Exception as exc:
        if os.name == "nt" and hasattr(os, "startfile"):
            try:
                os.startfile(norm_p)
                return True
            except Exception as exc2:
                log_warn(tag, f"打开文件夹失败 ({norm_p}): {exc2}")
                return False
        log_warn(tag, f"打开文件夹失败 ({norm_p}): {exc}")
        return False


def extract_storage_anchor(path_str):
    """提取路径所属的磁盘驱动器根 (如 Z:/) 或 UNC 共享根 (如 //NAS/Share)"""
    norm_p = str(path_str or "").strip().replace("\\", "/")
    if not norm_p:
        return ""
    if norm_p.startswith("//"):
        parts = [p for p in norm_p.lstrip("/").split("/") if p]
        if len(parts) >= 2:
            return f"//{parts[0]}/{parts[1]}"
        return f"//{parts[0]}" if parts else ""
    drive, _ = os.path.splitdrive(norm_p)
    if drive:
        return f"{drive}/"
    return "/" if norm_p.startswith("/") else ""


def _probe_single_dir_with_timeout(dir_path, timeout_sec=1.2):
    """带超时隔离探测单个目录：返回 'exists' | 'missing' | 'timeout'"""
    clean_p = str(dir_path or "").strip()
    if not clean_p:
        return "missing"
    done_state = ["timeout"]

    def _probe():
        try:
            done_state[0] = "exists" if os.path.isdir(clean_p) else "missing"
        except Exception:
            done_state[0] = "missing"

    t = threading.Thread(target=_probe, daemon=True)
    t.start()
    t.join(max(0.1, float(timeout_sec or 1.2)))
    return "timeout" if t.is_alive() else done_state[0]


def probe_dir_reachability(path_str, timeout_sec=1.2, anchor_cache=None):
    """
    带网络超时隔离与根锚点区分的三态目录可达性探测：
    返回 'exists'（目录已存在）、'missing'（存储在线，仅末端目录尚未创建）、
         'offline'（驱动器/UNC 共享未挂载或不可达）、'timeout'（磁盘探测超时）。
    """
    clean_p = str(path_str or "").strip()
    if not clean_p:
        return "offline"

    anchor = extract_storage_anchor(clean_p)
    if anchor and isinstance(anchor_cache, dict) and anchor in anchor_cache:
        cached_anchor_st = anchor_cache[anchor]
        if cached_anchor_st in ("offline", "timeout"):
            return cached_anchor_st

    direct_st = _probe_single_dir_with_timeout(clean_p, timeout_sec=timeout_sec)
    if direct_st == "exists":
        if anchor and isinstance(anchor_cache, dict):
            anchor_cache[anchor] = "exists"
        return "exists"
    if direct_st == "timeout":
        if anchor and isinstance(anchor_cache, dict):
            anchor_cache[anchor] = "timeout"
        return "timeout"

    # 目标末端目录尚未新建时，核实底层盘符 / UNC 根是否真实在线
    if anchor:
        if isinstance(anchor_cache, dict) and anchor in anchor_cache:
            anc_st = anchor_cache[anchor]
        else:
            raw_anc = _probe_single_dir_with_timeout(anchor, timeout_sec=timeout_sec)
            anc_st = "exists" if raw_anc == "exists" else ("timeout" if raw_anc == "timeout" else "offline")
            if isinstance(anchor_cache, dict):
                anchor_cache[anchor] = anc_st
        return "missing" if anc_st == "exists" else anc_st

    return "missing"


def is_dir_accessible_fast(path_str, timeout_sec=0.4):
    """带超时保护的目录可达性探测，防止断网盘拖死 filedialog"""
    return probe_dir_reachability(path_str, timeout_sec=timeout_sec) == "exists"


MRQ_QUEUE_TAB_ID = "MoviePipelineQueue"


def open_movie_render_queue_window(tag="Pipeline"):
    """
    自动调出并前置激活 UE5 Movie Render Queue 面板 (NomadTab ID: 'MoviePipelineQueue')。
    说明：在 UE 5.3/5.4 EditorUtilitySubsystem::SpawnRegisteredTabByID 中，
    内置 NomadTab 会触发 LevelEditorTabManager->TryInvokeTab('MoviePipelineQueue') 弹出或前置激活窗口，
    但因非 Blutility 注册的 EUW 资产，该 C++ 方法返回值固定为 False；因此调用未抛异常即视为已调出。
    """
    if unreal is None:
        return False
    try:
        if hasattr(unreal, "EditorUtilitySubsystem"):
            ed_util_sub = unreal.get_editor_subsystem(unreal.EditorUtilitySubsystem)
            if ed_util_sub and hasattr(ed_util_sub, "spawn_registered_tab_by_id"):
                try:
                    tab_name = unreal.Name(MRQ_QUEUE_TAB_ID) if hasattr(unreal, "Name") else MRQ_QUEUE_TAB_ID
                except Exception:
                    tab_name = MRQ_QUEUE_TAB_ID
                res = ed_util_sub.spawn_registered_tab_by_id(tab_name)
                docked_live = False
                if hasattr(ed_util_sub, "does_tab_exist"):
                    try:
                        docked_live = bool(ed_util_sub.does_tab_exist(tab_name))
                    except Exception:
                        docked_live = False
                log_info(
                    tag,
                    f"已自动调出 Movie Render Queue 面板 (tab={MRQ_QUEUE_TAB_ID}, ret={res}, docked_live={docked_live})",
                )
                return True
    except Exception as exc:
        log_warn(tag, f"调出 Movie Render Queue 面板失败: {exc}")
        return False
    log_warn(tag, "当前 UE 环境不支持 EditorUtilitySubsystem.spawn_registered_tab_by_id，跳过自动调出 MRQ 面板")
    return False

