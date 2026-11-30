# -*- coding: utf-8 -*-
"""
UE5.3/5.4 影视级镜头分层裂变与 Movie Render Queue (MRQ) 自动化调度中心 v5.9 Studio Pro
-------------------------------------------------------------------------
核心升级：
1. [当前渲染版本实时遥测]：
   - 02 区实时探测并高亮显示当前镜头的最新已渲染版本号与帧数 (如 ● 当前: v003 · 120 图)，
     动态预测版本流向 (如 v003 ➔ v004 / 覆盖 v003)，并采用后台异步扫描 + 防抖刷新，网络盘 0 卡顿。
2. [彻底消除 Tkinter 阻塞与闪退隐患]：
   - 将重新入列版本策略弹窗改为纯异步回调模式 (彻底移除 while update() 阻塞循环)；
   - 将 win.after 替换为统一 Slate Tick 定时器；复用 ll_pipeline 唯一单根与合并 Tick 泵。
3. [MRQ 分层分组监听与防卡顿]：
   - 由 ll_pipeline.mrq_monitor 按输出目录分组追踪每个镜头的全部启用分层 Job，
     仅当该镜头全部分层渲染完才弹出输出目录；目录扫描节流 (1.5s) 并移至后台线程。
4. [配置缓存与精准 Actor 检索]：
   - 复用 ll_pipeline.config_store 内存缓存与防抖落盘；全场景遍历替换为按类定向检索；
     镜头匹配采用正则数字边界校验，防止 cam218 误伤 cam2180。
-------------------------------------------------------------------------
Author: LiangLiangArtist
Contact: liangliangvfx@gmail.com
"""

import os
import re
import sys
import time
import shutil
import threading
import webbrowser

_CURR_PY_DIR = os.path.dirname(os.path.abspath(__file__))
if _CURR_PY_DIR not in sys.path:
    sys.path.insert(0, _CURR_PY_DIR)

try:
    import unreal  # type: ignore[import-not-found]
except ImportError:
    unreal = None  # type: ignore[assignment]

from ll_pipeline import get_runtime_state, log_info, log_warn
from ll_pipeline import config_store
from ll_pipeline import ue_helpers
from ll_pipeline import mrq_monitor
from ll_pipeline import tk_ui_kit
from ll_pipeline import layer_audit

TOOL_VERSION_TAG = "5.15"

# =========================================================================
# 创作者与社交主页配置 (点击 UI 底部对应图标直接跳转)
# =========================================================================
AUTHOR_NAME         = "LiangLiangArtist"
AUTHOR_EMAIL        = "liangliangvfx@gmail.com"
AUTHOR_GITHUB_URL   = "https://github.com/LiangLiangVFX"
AUTHOR_YOUTUBE_URL  = "https://www.youtube.com/@zhaol2259"
AUTHOR_BILIBILI_URL = "https://space.bilibili.com/75504176"

CONFIG_FILE_PATH = config_store.get_config_file_path()

# 标准子关卡后缀与存放规范
SUBLEVEL_ROLE_SPECS = [
    ("scence",    "scence",      "Map/Scence", "场景模型层 (scence)",     "静态网格体(StaticMesh)、地形(Landscape)、建筑、植被 (不移动模型)"),
    ("env",       "env_lgt",     "Map/Light",  "环境天光层 (env)",        "仅存放天光 (SkyLight)"),
    ("key",       "key_lgt",     "Map/Light",  "主方向光层 (key)",        "仅存放主平行光 (DirectionalLight 太阳光/月光)"),
    ("sky",       "sky_lgt",     "Map/Light",  "纯天空层 (sky·不含场景)", "天空球 (SM_SkySphere/BP_Sky)、大气 (SkyAtmosphere)、体积云"),
    ("heightfog", "heightfog",   "Map/Light",  "指数高度雾 (heightfog)",  "指数高度雾 (ExponentialHeightFog)"),
    ("fill",      "fill01_lgt",  "Map/Light",  "场景补光层 (fill)",       "场景局部补光：点光源(PointLight)、聚光灯(SpotLight)、矩形光(RectLight)"),
    ("fog",       "fog",         "Map/Light",  "半透明雾片 (fog)",        "EasyFog 雾片蓝图、局部半透明雾气面片"),
]

# 1. 官方默认渲染状态还原字典 (写入 CVar_Default_Restore)
CVAR_DEFAULT_RESTORE = {
    "ShowFlag.Diffuse": 2,
    "ShowFlag.Specular": 2,
    "ShowFlag.Translucency": 2,
    "ShowFlag.Fog": 2,
}

# 2. 指数高度雾层专属控制台变量 (写入 CVar_HeightFog_Only)
CVAR_HEIGHTFOG_LAYER = {
    "ShowFlag.Diffuse": 0,
    "ShowFlag.Specular": 0,
    "ShowFlag.Translucency": 0,
    "ShowFlag.Fog": 2,
}

# 3. 半透明雾片层专属控制台变量 (写入 CVar_EasyFog_Only)
CVAR_EASYFOG_LAYER = {
    "ShowFlag.Diffuse": 0,
    "ShowFlag.Specular": 0,
    "ShowFlag.Translucency": 2,
    "ShowFlag.Fog": 0,
}

# MRQ GameOverrides 污染变量清理黑名单 (仅用于保持 CVarPresets 雾气资产纯净，不影响 MRQ 渲染预设中的 Game Overrides 生效)
POLLUTED_MRQ_CVARS = [
    "sg.ViewDistanceQuality", "sg.AntiAliasingQuality", "sg.ShadowQuality",
    "sg.GlobalIlluminationQuality", "sg.ReflectionQuality", "sg.PostProcessQuality",
    "sg.TextureQuality", "sg.EffectsQuality", "sg.FoliageQuality",
    "sg.ShadingQuality", "sg.LandscapeQuality", "sg.ResolutionQuality",
    "r.SkeletalMeshLODBias", "r.ViewDistanceScale", "r.Shadow.RadiusThreshold",
    "r.Shadow.DistanceScale", "r.HLOD", "r.ResetRenderTargetsExtent",
    "r.LocalHeightFog", "r.PostProcessing.PropagateAlpha",
    "ShowFlag.GlobalIllumination", "ShowFlag.ReflectionEnvironment", "ShowFlag.LumenReflections",
]

DERIVED_SEQ_SUFFIXES = ue_helpers.DERIVED_SEQ_SUFFIXES
RENDER_IMG_EXTENSIONS = mrq_monitor.RENDER_IMG_EXTENSIONS


# =========================================================================
# 向后兼容的公共导出函数 (转发至 ll_pipeline 公共实现)
# =========================================================================
def open_folder_in_explorer(folder_path):
    return ue_helpers.open_folder_in_explorer(folder_path, tag="RenderLayer")


def _extract_job_output_dir(job):
    return mrq_monitor.extract_job_output_dir(job)


def _extract_all_output_dirs_from_active_queue(only_enabled=True):
    return mrq_monitor.extract_all_output_dirs_from_active_queue(only_enabled=only_enabled)


def _extract_active_shot_groups_from_queue():
    return mrq_monitor.extract_active_shot_groups_from_queue()


def _extract_output_dir_from_active_queue():
    return mrq_monitor.extract_output_dir_from_active_queue()


def ensure_mrq_render_finish_monitor_active(target_out_dir=""):
    return mrq_monitor.ensure_mrq_render_finish_monitor_active(target_out_dir=target_out_dir, tag="RenderLayer")


class UERenderLayerPipeline(object):
    def __init__(self):
        if unreal is not None:
            self.asset_sub = unreal.get_editor_subsystem(unreal.EditorAssetSubsystem)
            self.actor_sub = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
            self.mrq_sub = unreal.get_editor_subsystem(unreal.MoviePipelineQueueSubsystem)
            self.asset_tools = unreal.AssetToolsHelpers.get_asset_tools()
            self.asset_reg = unreal.AssetRegistryHelpers.get_asset_registry()
        else:
            self.asset_sub = None
            self.actor_sub = None
            self.mrq_sub = None
            self.asset_tools = None
            self.asset_reg = None
        ensure_mrq_render_finish_monitor_active()

    def _is_uobject_valid(self, obj):
        return ue_helpers.is_uobject_valid(obj)

    def load_config(self):
        return config_store.load_config(tag="RenderLayer")

    def save_config(self, cfg_data, debounce_sec=0.0):
        return config_store.save_config(cfg_data, debounce_sec=debounce_sec, tag="RenderLayer")

    def detect_project_standard_folders(self):
        world = unreal.EditorLevelLibrary.get_editor_world()
        world_pkg = world.get_path_name().split('.')[0] if self._is_uobject_valid(world) else ""

        proj_root = "/Game"
        if world_pkg.startswith("/Game/"):
            parts = [p for p in world_pkg.split('/') if p]
            if "Map" in parts:
                map_idx = parts.index("Map")
                if map_idx >= 1:
                    proj_root = "/" + "/".join(parts[:map_idx])
            elif len(parts) >= 2:
                proj_root = f"/Game/{parts[1]}"

        if proj_root == "/Game":
            content_disk = os.path.normpath(unreal.Paths.project_content_dir()).replace('\\', '/')
            if os.path.exists(content_disk):
                for d in os.listdir(content_disk):
                    full_d = os.path.join(content_disk, d)
                    if os.path.isdir(full_d):
                        sub_dirs = [sd.lower() for sd in os.listdir(full_d) if os.path.isdir(os.path.join(full_d, sd))]
                        if "map" in sub_dirs or "shot" in sub_dirs:
                            proj_root = f"/Game/{d}"
                            break

        light_dir = f"{proj_root.rstrip('/')}/Map/Light"
        scence_dir = f"{proj_root.rstrip('/')}/Map/Scence"
        shot_root_dir = f"{proj_root.rstrip('/')}/Shot"
        cvar_dir = f"{shot_root_dir}/CVarPresets"
        collection_dir = f"{shot_root_dir}/Collection"

        if not self.asset_sub.does_directory_exist(scence_dir) and self.asset_sub.does_directory_exist(f"{proj_root.rstrip('/')}/Map/Scene"):
            scence_dir = f"{proj_root.rstrip('/')}/Map/Scene"

        old_cvar_dir = f"{light_dir}/CVarPresets"
        if self.asset_sub.does_directory_exist(old_cvar_dir):
            try:
                self.asset_sub.delete_directory(old_cvar_dir)
            except Exception as exc:
                log_warn("RenderLayer", f"清理旧版 CVarPresets 目录提示: {exc}")

        return {
            "proj_root": proj_root,
            "light_dir": light_dir,
            "scence_dir": scence_dir,
            "shot_root_dir": shot_root_dir,
            "cvar_dir": cvar_dir,
            "collection_dir": collection_dir,
        }

    def is_derived_layer_sequence_name(self, seq_short_name):
        return ue_helpers.is_derived_layer_sequence_name(seq_short_name)

    def list_all_master_sequences_in_project(self):
        return ue_helpers.list_all_master_sequences_in_project(asset_reg=self.asset_reg)

    def get_active_master_sequence(self, master_seq_path="", allow_content_browser_selection=True):
        if master_seq_path and self.asset_sub.does_asset_exist(master_seq_path):
            loaded = self.asset_sub.load_asset(master_seq_path)
            if self._is_uobject_valid(loaded):
                return loaded

        cand_seq = None
        try:
            cur_s = ue_helpers.get_open_level_sequence_in_editor()
            if self._is_uobject_valid(cur_s):
                cand_seq = cur_s
        except Exception as exc:
            log_warn("RenderLayer", f"读取当前 Sequencer 序列提示: {exc}")

        if not cand_seq and allow_content_browser_selection:
            try:
                selected_assets = unreal.EditorUtilityLibrary.get_selected_assets()
                for asset in selected_assets:
                    if self._is_uobject_valid(asset) and isinstance(asset, unreal.LevelSequence):
                        cand_seq = asset
                        break
            except Exception as exc:
                log_warn("RenderLayer", f"读取内容浏览器选中序列提示: {exc}")

        if not self._is_uobject_valid(cand_seq):
            return None

        seq_name = cand_seq.get_name()
        if self.is_derived_layer_sequence_name(seq_name):
            pkg_folder = os.path.dirname(cand_seq.get_path_name().split('.')[0])
            shot_m = re.search(r'cam(\d+)', seq_name, re.IGNORECASE)
            if shot_m:
                shot_num = shot_m.group(1)
                assets_in_dir = self.asset_sub.list_assets(pkg_folder, recursive=False)
                for ap in assets_in_dir:
                    short_n = os.path.basename(ap.split('.')[0])
                    if ue_helpers.matches_cam_shot_token(short_n, shot_num) and not self.is_derived_layer_sequence_name(short_n):
                        master_cand = self.asset_sub.load_asset(ap)
                        if self._is_uobject_valid(master_cand):
                            return master_cand

        return cand_seq

    def get_exact_timeline_range(self, level_seq):
        if not self._is_uobject_valid(level_seq):
            return None, None, None
        start_f = int(level_seq.get_playback_start())
        end_f_exclusive = int(level_seq.get_playback_end())
        end_f_inclusive = max(start_f, end_f_exclusive - 1)
        return start_f, end_f_inclusive, end_f_exclusive

    def parse_ep_and_shot_from_seq(self, master_seq):
        return ue_helpers.parse_ep_and_shot_from_seq(master_seq, default_ep="EP01", default_shot="1001")

    def sync_content_browser_to_sequences(self, seq_objects_list, shot_folder=""):
        """在 UE 内容浏览器中自动定位并高亮生成的分层 Sequence 资产"""
        try:
            asset_paths = []
            for seq_obj in (seq_objects_list or []):
                if self._is_uobject_valid(seq_obj):
                    pkg_p = seq_obj.get_path_name().split('.')[0]
                    if pkg_p and pkg_p not in asset_paths:
                        asset_paths.append(pkg_p)
            if asset_paths:
                unreal.EditorAssetLibrary.sync_browser_to_objects(asset_paths)
            elif shot_folder:
                unreal.EditorAssetLibrary.sync_browser_to_objects([shot_folder])
        except Exception as exc:
            log_warn("RenderLayer", f"同步定位内容浏览器提示: {exc}")

    def ensure_sequence_camera_cut_bound_to_shot(self, level_seq, shot_num, start_f, end_f_exc):
        """
        确保当前序列的 Camera Cut Track 严格绑定到当前镜头号对应的 CineCameraActor，
        采用正则数字边界匹配与按类定向检索，防止串用相机视角或全场景遍历卡顿。
        """
        if not self._is_uobject_valid(level_seq) or not shot_num:
            return
        try:
            target_cam_binding = None
            for b in level_seq.get_bindings():
                b_name = str(b.get_name()).lower()
                if ue_helpers.matches_shot_token(b_name, shot_num) and ("cam" in b_name or "cine" in b_name):
                    target_cam_binding = b
                    break

            if not target_cam_binding:
                world = unreal.EditorLevelLibrary.get_editor_world()
                cam_actors = ue_helpers.find_actors_of_class(world, unreal.CameraActor)
                # 优先 CineCameraActor
                cam_actors.sort(key=lambda a: 0 if isinstance(a, unreal.CineCameraActor) else 1)
                for act in cam_actors:
                    lbl = act.get_actor_label()
                    if ue_helpers.matches_shot_token(lbl, shot_num):
                        target_cam_binding = level_seq.add_possessable(act)
                        break

            if not target_cam_binding:
                return

            cam_cut_track = None
            for tr in level_seq.get_tracks():
                if isinstance(tr, unreal.MovieSceneCameraCutTrack):
                    cam_cut_track = tr
                    break

            if not cam_cut_track:
                cam_cut_track = level_seq.add_track(unreal.MovieSceneCameraCutTrack)

            sections = list(cam_cut_track.get_sections()) if cam_cut_track else []
            if not sections and cam_cut_track:
                sec = cam_cut_track.add_section()
                sec.set_range(int(start_f), int(end_f_exc))
                sections = [sec]
            elif len(sections) == 1 and start_f is not None and end_f_exc is not None:
                try:
                    sections[0].set_range(int(start_f), int(end_f_exc))
                except Exception:
                    pass

            binding_id = unreal.MovieSceneObjectBindingID()
            binding_id.set_editor_property("guid", target_cam_binding.get_id())

            for sec in sections:
                if hasattr(sec, "set_camera_binding_id"):
                    sec.set_camera_binding_id(binding_id)
                else:
                    sec.set_editor_property("camera_binding_id", binding_id)
        except Exception as exc:
            log_warn("RenderLayer", f"校验镜头相机绑定提示 ({level_seq.get_name()}): {exc}")

    def _sync_existing_layer_sequence_ranges(self, level_seq, start_f, end_f_exc):
        """确保重入列/补渲时，已有子序列的 CameraCut/显隐/MPC/CVar 轨道区间随母版最新范围同步更新"""
        if not self._is_uobject_valid(level_seq) or start_f is None or end_f_exc is None:
            return False
        s_int = int(start_f)
        e_int = int(end_f_exc)
        warmup_s = s_int - 100
        changed = False
        cvar_track_cls = getattr(unreal, "MovieSceneCVarTrack", None)

        try:
            fps_rate = level_seq.get_display_rate() if hasattr(level_seq, "get_display_rate") else None
            fps_float = float(fps_rate.numerator) / float(fps_rate.denominator) if (fps_rate and getattr(fps_rate, "denominator", 0)) else 25.0
            fps_float = max(1.0, fps_float)

            if int(level_seq.get_playback_start()) != s_int or int(level_seq.get_playback_end()) != e_int:
                level_seq.set_playback_start(s_int)
                level_seq.set_playback_end(e_int)
                if hasattr(level_seq, "set_view_range_start"):
                    level_seq.set_view_range_start(float(s_int) / fps_float)
                if hasattr(level_seq, "set_view_range_end"):
                    level_seq.set_view_range_end(float(e_int) / fps_float)
                if hasattr(level_seq, "set_work_range_start"):
                    level_seq.set_work_range_start(float(s_int) / fps_float)
                if hasattr(level_seq, "set_work_range_end"):
                    level_seq.set_work_range_end(float(e_int) / fps_float)
                changed = True

            for track in list(level_seq.get_tracks() or []):
                is_target_range_track = False
                if isinstance(track, unreal.MovieSceneLevelVisibilityTrack):
                    is_target_range_track = True
                elif cvar_track_cls and isinstance(track, cvar_track_cls):
                    is_target_range_track = True
                elif isinstance(track, unreal.MovieSceneMaterialParameterCollectionTrack):
                    mpc_ref = None
                    try:
                        mpc_ref = track.get_editor_property("mpc")
                    except Exception:
                        pass
                    if mpc_ref is None or "mpc_global_emiss" in mpc_ref.get_name().lower():
                        is_target_range_track = True

                if is_target_range_track:
                    for sec in (track.get_sections() or []):
                        try:
                            cur_s = int(sec.get_start_frame()) if hasattr(sec, "get_start_frame") else None
                            cur_e = int(sec.get_end_frame()) if hasattr(sec, "get_end_frame") else None
                            if cur_s != warmup_s or cur_e != e_int:
                                sec.set_range(warmup_s, e_int)
                                changed = True
                        except Exception:
                            pass
        except Exception as exc:
            log_warn("RenderLayer", f"同步已有序列帧范围提示 ({level_seq.get_name()}): {exc}")
        return changed

    def _is_valid_sublevel_name(self, name_str):
        if not name_str:
            return False
        low = str(name_str).strip().lower()
        bad_prefixes = ("cvar_", "mpc_", "renderset", "aov_", "global_", "mrq_")
        return not any(low.startswith(bp) for bp in bad_prefixes)

    def _is_true_world_map_asset(self, asset_path_str):
        pkg_p = str(asset_path_str).split('.')[0]
        short_n = os.path.basename(pkg_p)
        if not self._is_valid_sublevel_name(short_n):
            return False

        if pkg_p.startswith("/Game/"):
            rel_p = pkg_p[len("/Game/"):]
            content_disk = os.path.normpath(unreal.Paths.project_content_dir()).replace('\\', '/')
            if os.path.exists(os.path.join(content_disk, f"{rel_p}.umap")):
                return True
            if os.path.exists(os.path.join(content_disk, f"{rel_p}.uasset")):
                return False

        try:
            ad = self.asset_sub.find_asset_data(pkg_p)
            if ad:
                cls_asset_name = str(ad.asset_class_path.asset_name) if hasattr(ad, "asset_class_path") else str(getattr(ad, "asset_class", ""))
                return cls_asset_name == "World"
        except Exception:
            pass
        return False

    def organize_sublevels_in_levels_panel(self, light_level_names=None):
        world = unreal.EditorLevelLibrary.get_editor_world()
        if not self._is_uobject_valid(world):
            return

        cand_names = list(light_level_names or [])
        try:
            for lvl in (unreal.EditorLevelUtils.get_levels(world) or []):
                if self._is_uobject_valid(lvl) and self._is_uobject_valid(lvl.get_outer()):
                    sn = lvl.get_outer().get_name()
                    low = sn.lower()
                    if any(k in low for k in ("_lgt", "env", "key", "sky", "fog", "fill")) and "scence" not in low and "scene" not in low:
                        if sn not in cand_names:
                            cand_names.append(sn)
        except Exception as exc:
            log_warn("RenderLayer", f"收集灯光子关卡归类列表提示: {exc}")

        for sub_name in cand_names:
            if not sub_name:
                continue
            try:
                stream_lvl = unreal.GameplayStatics.get_streaming_level(world, unreal.Name(sub_name))
                if self._is_uobject_valid(stream_lvl) and hasattr(stream_lvl, "set_folder_path"):
                    stream_lvl.set_folder_path(unreal.Name("Light"))
            except Exception as exc:
                log_warn("RenderLayer", f"归类子关卡 {sub_name} 至 Light 文件夹提示: {exc}")

    def _collect_targeted_light_and_fog_actors(self, world):
        """按具体类定向检索灯光、高度雾、天空大气、体积云及局部雾片Actor，避免盲扫全部静态网格体"""
        collected = []
        seen_ids = set()

        def _add_actors(act_list):
            for a in act_list:
                if self._is_uobject_valid(a):
                    aid = id(a)
                    if aid not in seen_ids:
                        seen_ids.add(aid)
                        collected.append(a)

        target_classes = []
        for cls_name in ("Light", "ExponentialHeightFog", "SkyAtmosphere", "VolumetricCloud"):
            cls_obj = getattr(unreal, cls_name, None)
            if cls_obj is not None:
                target_classes.append(cls_obj)

        for t_cls in target_classes:
            _add_actors(ue_helpers.find_actors_of_class(world, t_cls))

        # EasyFog / BP_SkySphere 等常继承自 Actor，若关卡不大则从其级联定位
        # 仅检查可能为雾片/天空球的蓝图或标签（StaticMeshActor 仍可能挂载 SkySphere，但跳过纯建筑/地形静态网格体后很快）
        try:
            for act in (self.actor_sub.get_all_level_actors() or []):
                if not self._is_uobject_valid(act) or id(act) in seen_ids:
                    continue
                lbl = act.get_actor_label().lower()
                cls_n = act.get_class().get_name().lower()
                if any(k in lbl or k in cls_n for k in ("easyfog", "fogcard", "fog_card", "fogsheet", "skysphere", "bp_sky", "sky_sphere", "skydome")):
                    seen_ids.add(id(act))
                    collected.append(act)
        except Exception as exc:
            log_warn("RenderLayer", f"补充检索雾片/天空球 Actor 提示: {exc}")

        return collected

    def scan_mounted_and_folder_sublevels(self, custom_light_dir="", custom_scence_dir=""):
        world = unreal.EditorLevelLibrary.get_editor_world()
        world_name = world.get_name() if self._is_uobject_valid(world) else "DefaultWorld"

        std_dirs = self.detect_project_standard_folders()
        light_dir = custom_light_dir.strip() if custom_light_dir.strip() else std_dirs["light_dir"]
        scence_dir = custom_scence_dir.strip() if custom_scence_dir.strip() else std_dirs["scence_dir"]

        mounted_sublevels = []
        try:
            persistent_name = world_name.lower()
            if self._is_uobject_valid(world):
                for lvl in (unreal.EditorLevelUtils.get_levels(world) or []):
                    if not self._is_uobject_valid(lvl):
                        continue
                    outer = lvl.get_outer()
                    if self._is_uobject_valid(outer):
                        short_name = outer.get_name()
                        if short_name.lower() != persistent_name and self._is_valid_sublevel_name(short_name) and short_name not in mounted_sublevels:
                            mounted_sublevels.append(short_name)
                if hasattr(world, "get_streaming_levels"):
                    for sl in (world.get_streaming_levels() or []):
                        if not self._is_uobject_valid(sl):
                            continue
                        try:
                            pkg_n = str(sl.get_world_asset_package_name()).split('/')[-1].split('.')[0]
                            if pkg_n and pkg_n.lower() != persistent_name and self._is_valid_sublevel_name(pkg_n) and pkg_n not in mounted_sublevels:
                                mounted_sublevels.append(pkg_n)
                        except Exception:
                            pass
        except Exception as exc:
            log_warn("RenderLayer", f"读取已挂载子关卡列表提示: {exc}")

        cfg = self.load_config()
        saved_map = cfg.get("world_sublevel_map", {}).get(world_name, {})
        already_mapped_names = set()
        if isinstance(saved_map, dict):
            for v_list in saved_map.values():
                if isinstance(v_list, list):
                    already_mapped_names.update(v_list)

        level_actor_features = {ln: set() for ln in mounted_sublevels}
        ambiguous_sublevels = [
            ln for ln in mounted_sublevels
            if ln not in already_mapped_names
            and not any(k in ln.lower() for k in ("scence", "scene", "_geo", "_bg", "heightfog", "expfog", "sky", "env", "key", "fill", "fog"))
        ]
        if ambiguous_sublevels and self._is_uobject_valid(world):
            try:
                ambiguous_set = set(ambiguous_sublevels)
                # 先使用定向灯光/雾检索推断角色，剩余未命名的才回退检查是否包含静态场景模型
                for act in self._collect_targeted_light_and_fog_actors(world):
                    outer_lvl = act.get_outer()
                    if not self._is_uobject_valid(outer_lvl) or not self._is_uobject_valid(outer_lvl.get_outer()):
                        continue
                    lvl_short = outer_lvl.get_outer().get_name()
                    if lvl_short not in ambiguous_set:
                        continue
                    role_key = self._classify_single_actor_role(act)
                    if role_key:
                        level_actor_features[lvl_short].add(role_key)

                still_empty = {ln for ln in ambiguous_set if not level_actor_features.get(ln)}
                if still_empty:
                    for act in ue_helpers.find_actors_of_class(world, unreal.StaticMeshActor):
                        outer_lvl = act.get_outer()
                        if not self._is_uobject_valid(outer_lvl) or not self._is_uobject_valid(outer_lvl.get_outer()):
                            continue
                        lvl_short = outer_lvl.get_outer().get_name()
                        if lvl_short in still_empty and self._classify_single_actor_role(act) == "scence":
                            level_actor_features[lvl_short].add("scence")
            except Exception as exc:
                log_warn("RenderLayer", f"分析未知子关卡内容提示: {exc}")

        classified = {
            "scence": [], "env": [], "key": [], "sky": [],
            "heightfog": [], "fill": [], "fog": [], "others": []
        }

        all_candidate_names = list(mounted_sublevels)
        for lname in all_candidate_names:
            if not self._is_valid_sublevel_name(lname):
                continue
            low = lname.lower()
            feats = level_actor_features.get(lname, set())

            if "scence" in low or "scene" in low or low.endswith("_geo") or low.endswith("_bg"):
                classified["scence"].append(lname)
            elif "heightfog" in low or "expfog" in low:
                classified["heightfog"].append(lname)
            elif "sky" in low and ("lgt" in low or "sphere" in low or low.endswith("sky")):
                classified["sky"].append(lname)
            elif "env" in low and ("lgt" in low or "light" in low or low.endswith("env")):
                classified["env"].append(lname)
            elif "key" in low and ("lgt" in low or "light" in low or low.endswith("key")):
                classified["key"].append(lname)
            elif "fill" in low:
                classified["fill"].append(lname)
            elif "fog" in low and "height" not in low:
                classified["fog"].append(lname)
            elif "heightfog" in feats:
                classified["heightfog"].append(lname)
            elif "fog" in feats:
                classified["fog"].append(lname)
            elif "key" in feats:
                classified["key"].append(lname)
            elif "env" in feats and "key" not in feats:
                classified["env"].append(lname)
            elif "sky" in feats and "scence" not in feats:
                classified["sky"].append(lname)
            elif "fill" in feats and "scence" not in feats:
                classified["fill"].append(lname)
            elif "scence" in feats:
                classified["scence"].append(lname)
            else:
                classified["others"].append(lname)

        if saved_map and all_candidate_names:
            cleaned_saved_map = {}
            for k in ["scence", "env", "key", "sky", "heightfog", "fill", "fog"]:
                if k in saved_map and saved_map[k]:
                    valid_saved = [
                        dn for dn in saved_map[k]
                        if dn in all_candidate_names and self._is_valid_sublevel_name(dn)
                    ]
                    if valid_saved:
                        classified[k] = valid_saved
                        cleaned_saved_map[k] = valid_saved
            if cleaned_saved_map != saved_map:
                cfg.setdefault("world_sublevel_map", {})[world_name] = cleaned_saved_map
                self.save_config(cfg, debounce_sec=0.3)

        return all_candidate_names, classified, light_dir, scence_dir

    def _classify_single_actor_role(self, act):
        if not self._is_uobject_valid(act):
            return None

        try:
            cls_name = act.get_class().get_name().lower()
            act_label = act.get_actor_label().lower()
            folder_path = str(act.get_folder_path()).lower() if hasattr(act, "get_folder_path") else ""
        except Exception:
            return None

        if "!cam" in folder_path or "cam" in folder_path:
            return None
        if isinstance(act, (unreal.CameraActor, unreal.CineCameraActor, unreal.PostProcessVolume)) or "postprocess" in cls_name:
            return None
        if any(k in act_label for k in ["shot_root", "imageplate", "sm_ref_"]):
            return None
        if any(sys_k in cls_name for sys_k in [
            "worldsettings", "defaultphysicsvolume", "brush", "levelbounds",
            "worlddatalayers", "worldpartition", "navigationdata", "abstractnavdata",
            "gameplaydebugger", "chaos",
        ]):
            return None

        if isinstance(act, unreal.ExponentialHeightFog) or "exponentialheightfog" in cls_name:
            return "heightfog"
        if "easyfog" in act_label or "easyfog" in cls_name or "fogcard" in act_label or "fog_card" in act_label or "fogsheet" in act_label:
            return "fog"
        if isinstance(act, unreal.DirectionalLight) or "directionallight" in cls_name:
            return "key"
        if isinstance(act, unreal.SkyLight) or "skylight" in cls_name:
            return "env"
        if any(k in cls_name for k in ["skyatmosphere", "volumetriccloud"]) or any(k in act_label for k in ["skysphere", "bp_sky", "sky_sphere", "skydome"]):
            return "sky"
        if any(k in cls_name for k in ["pointlight", "spotlight", "rectlight", "light"]):
            return "fill"

        return "scence"

    def create_or_mount_light_sublevels(self, prefix_str="night_", light_dir="", scence_dir="", auto_move_lights_and_fog=False):
        world = unreal.EditorLevelLibrary.get_editor_world()
        if not self._is_uobject_valid(world):
            return False, "无法获取当前打开的关卡世界！"

        world_pkg_path = world.get_path_name().split('.')[0]
        if world_pkg_path.startswith("/Temp/") or "Untitled" in world_pkg_path:
            return False, "当前主关卡尚未保存（处于 Untitled 状态），请先按 Ctrl+S 保存主关卡后再执行！"

        std_dirs = self.detect_project_standard_folders()
        target_light_dir = light_dir.strip().rstrip('/') if light_dir.strip() else std_dirs["light_dir"]
        target_scence_dir = scence_dir.strip().rstrip('/') if scence_dir.strip() else std_dirs["scence_dir"]

        if not self.asset_sub.does_directory_exist(target_light_dir):
            self.asset_sub.make_directory(target_light_dir)

        clean_prefix = prefix_str.strip()
        if clean_prefix and not clean_prefix.endswith("_"):
            clean_prefix += "_"

        existing_level_objs = {}
        try:
            for lvl in (unreal.EditorLevelUtils.get_levels(world) or []):
                if self._is_uobject_valid(lvl) and self._is_uobject_valid(lvl.get_outer()):
                    existing_level_objs[lvl.get_outer().get_name().lower()] = lvl
        except Exception as exc:
            log_warn("RenderLayer", f"读取当前关卡子关卡对象提示: {exc}")

        streaming_cls = getattr(unreal, "LevelStreamingAlwaysLoaded", unreal.LevelStreamingDynamic)
        created_or_loaded_map = {}
        final_mapping = {k: [] for k, _, _, _, _ in SUBLEVEL_ROLE_SPECS}

        for mounted_low, lvl_obj in existing_level_objs.items():
            real_n = lvl_obj.get_outer().get_name()
            if ("scence" in mounted_low or "scene" in mounted_low) and self._is_valid_sublevel_name(real_n) and real_n not in final_mapping["scence"]:
                final_mapping["scence"].append(real_n)

        if not final_mapping["scence"] and self.asset_sub.does_directory_exist(target_scence_dir):
            for ap in self.asset_sub.list_assets(target_scence_dir, recursive=True):
                if self._is_true_world_map_asset(ap):
                    pkg_p = ap.split('.')[0]
                    short_n = os.path.basename(pkg_p)
                    if short_n not in final_mapping["scence"]:
                        final_mapping["scence"].append(short_n)

        light_roles = [spec for spec in SUBLEVEL_ROLE_SPECS if spec[0] != "scence"]
        light_sublevel_names = []

        for role_key, base_suffix, _, _, _ in light_roles:
            sub_name = f"{clean_prefix}{base_suffix}"
            sub_pkg_path = f"{target_light_dir}/{sub_name}"
            light_sublevel_names.append(sub_name)

            if sub_name.lower() in existing_level_objs or self.asset_sub.does_asset_exist(sub_pkg_path):
                created_or_loaded_map[role_key] = (sub_name, existing_level_objs.get(sub_name.lower()))
                final_mapping[role_key].append(sub_name)
                continue

            try:
                lvl_stream = unreal.EditorLevelUtils.create_new_streaming_level(streaming_cls, sub_pkg_path, False)
                if self._is_uobject_valid(lvl_stream) and hasattr(lvl_stream, "set_folder_path"):
                    try:
                        lvl_stream.set_folder_path(unreal.Name("Light"))
                    except Exception:
                        pass
                created_or_loaded_map[role_key] = (sub_name, lvl_stream)
            except Exception as exc:
                log_warn("RenderLayer", f"创建子关卡 {sub_name} 提示: {exc}")

            final_mapping[role_key].append(sub_name)

        self.organize_sublevels_in_levels_panel(light_sublevel_names)

        moved_counts = {spec[0]: 0 for spec in light_roles}
        if auto_move_lights_and_fog:
            level_obj_by_role = {}
            try:
                for lvl in (unreal.EditorLevelUtils.get_levels(world) or []):
                    if self._is_uobject_valid(lvl) and self._is_uobject_valid(lvl.get_outer()):
                        short_n = lvl.get_outer().get_name().lower()
                        for role_key, base_suffix, _, _, _ in light_roles:
                            if short_n == f"{clean_prefix}{base_suffix}".lower():
                                level_obj_by_role[role_key] = lvl
            except Exception as exc:
                log_warn("RenderLayer", f"定位目标灯光子关卡提示: {exc}")

            persistent_name = world.get_name().lower()
            actors_by_role = {spec[0]: [] for spec in light_roles}

            for act in self._collect_targeted_light_and_fog_actors(world):
                outer_lvl = act.get_outer()
                if not self._is_uobject_valid(outer_lvl) or not self._is_uobject_valid(outer_lvl.get_outer()):
                    continue
                if outer_lvl.get_outer().get_name().lower() != persistent_name:
                    continue

                role = self._classify_single_actor_role(act)
                if role in actors_by_role:
                    actors_by_role[role].append(act)

            for role_key, act_list in actors_by_role.items():
                if not act_list:
                    continue
                target_info = created_or_loaded_map.get(role_key)
                target_stream_or_lvl = (target_info[1] if target_info else None) or level_obj_by_role.get(role_key)
                if target_stream_or_lvl:
                    try:
                        moved_num = unreal.EditorLevelUtils.move_actors_to_level(act_list, target_stream_or_lvl)
                        moved_counts[role_key] = int(moved_num) if moved_num is not None else len(act_list)
                    except Exception as exc:
                        log_warn("RenderLayer", f"自动移动 {role_key} Actor 提示: {exc}")

        self.save_sublevel_mapping_for_current_world(final_mapping)

        if auto_move_lights_and_fog:
            lines = [f"• {clean_prefix}{sfx:<14} : 已归入 Levels 面板 [Light] 文件夹，移入 {moved_counts[rk]} 个 Actor" for rk, sfx, _, _, _ in light_roles]
            lines.append("• scence (场景模型) : 已按规范跳过移动，0 卡顿！")
            lines.append("• PostProcessVolume / 相机 : 已按规范保留在主渲染关卡！")
            msg = "灯光/雾子关卡创建与自动归类完成（已全部收纳至 Levels 面板 [Light] 文件夹）：\n\n" + "\n".join(lines)
        else:
            lines = [f"• {clean_prefix}{sfx:<14} (已归入 Levels 面板 [Light] 文件夹)  ➔  {desc}" for _, sfx, _, _, desc in light_roles]
            msg = "灯光/雾子关卡就绪（已全部收纳至 Levels 面板 [Light] 文件夹）：\n\n" + "\n".join(lines)

        return True, msg

    def save_sublevel_mapping_for_current_world(self, custom_mapping_dict):
        world = unreal.EditorLevelLibrary.get_editor_world()
        world_name = world.get_name() if self._is_uobject_valid(world) else "DefaultWorld"
        cfg = self.load_config()
        if "world_sublevel_map" not in cfg or not isinstance(cfg.get("world_sublevel_map"), dict):
            cfg["world_sublevel_map"] = {}
        if cfg["world_sublevel_map"].get(world_name) != custom_mapping_dict:
            cfg["world_sublevel_map"][world_name] = custom_mapping_dict
            self.save_config(cfg)

    # =========================================================================
    # 3. CVarPresets 4 参数校验与写入逻辑 + MPC + 轨道注入
    # =========================================================================
    def _get_existing_command_names_in_asset(self, asset_obj, cvar_lib=None):
        cmd_names = []
        if not self._is_uobject_valid(asset_obj):
            return cmd_names

        if hasattr(asset_obj, "get_saved_commands_as_string_array"):
            try:
                arr = asset_obj.get_saved_commands_as_string_array(False) or []
                for s in arr:
                    parts = str(s).strip().split()
                    if parts:
                        k = parts[0]
                        if k and k not in cmd_names:
                            cmd_names.append(k)
            except Exception as exc:
                log_warn("RenderLayer", f"读取 CVar 命令列表提示: {exc}")

        return cmd_names

    def _is_cvar_asset_exact_match(self, asset_obj, expected_dict, cvar_lib=None):
        if not self._is_uobject_valid(asset_obj) or not hasattr(asset_obj, "get_saved_commands_as_string_array"):
            return False

        try:
            arr = asset_obj.get_saved_commands_as_string_array(False) or []
            if len(arr) != len(expected_dict):
                return False

            parsed_map = {}
            for s in arr:
                parts = str(s).strip().split()
                if len(parts) >= 2:
                    parsed_map[parts[0]] = parts[1]

            if set(parsed_map.keys()) != set(expected_dict.keys()):
                return False

            for k, v in expected_dict.items():
                raw_val = parsed_map.get(k)
                if raw_val is None:
                    return False
                try:
                    if int(float(raw_val)) != int(v):
                        return False
                except Exception:
                    if str(raw_val).strip() != str(v).strip():
                        return False
            return True
        except Exception:
            return False

    def get_or_create_cvar_presets(self):
        cvar_cls = getattr(unreal, "ConsoleVariablesAsset", None)
        cvar_factory_cls = getattr(unreal, "ConsoleVariablesEditorFactory", None)
        cvar_lib = getattr(unreal, "ConsoleVariablesEditorFunctionLibrary", None)
        if not cvar_cls:
            return {}

        std_dirs = self.detect_project_standard_folders()
        target_folder = std_dirs["cvar_dir"]
        if not self.asset_sub.does_directory_exist(target_folder):
            self.asset_sub.make_directory(target_folder)

        specs = [
            ("heightfog", "CVar_HeightFog_Only",  CVAR_HEIGHTFOG_LAYER),
            ("fog",       "CVar_EasyFog_Only",    CVAR_EASYFOG_LAYER),
            ("restore",   "CVar_Default_Restore", CVAR_DEFAULT_RESTORE),
        ]

        expected_keys_set = {"ShowFlag.Diffuse", "ShowFlag.Specular", "ShowFlag.Translucency", "ShowFlag.Fog"}
        created_assets = {}
        any_written = False

        for key, asset_name, cvar_dict in specs:
            pkg_path = f"{target_folder}/{asset_name}"
            plugin_cvar_path = f"/CamWorkflowTools/CVarPresets/{asset_name}"
            asset_obj = None

            if self.asset_sub.does_asset_exist(pkg_path):
                asset_obj = self.asset_sub.load_asset(pkg_path)

            if not asset_obj and self.asset_sub.does_asset_exist(plugin_cvar_path):
                try:
                    asset_obj = self.asset_sub.duplicate_asset(plugin_cvar_path, pkg_path)
                    if asset_obj:
                        self.asset_sub.save_asset(pkg_path, only_if_is_dirty=False)
                except Exception as exc:
                    log_warn("RenderLayer", f"复制内置 CVar 预设提示 ({asset_name}): {exc}")
                if not asset_obj:
                    asset_obj = self.asset_sub.load_asset(plugin_cvar_path)
                if asset_obj:
                    created_assets[key] = asset_obj
                    continue

            if not asset_obj and cvar_factory_cls:
                try:
                    asset_obj = self.asset_tools.create_asset(asset_name, target_folder, cvar_cls, cvar_factory_cls())
                except Exception as exc:
                    log_warn("RenderLayer", f"创建 CVar 预设提示 ({asset_name}): {exc}")
                    asset_obj = None

            if not asset_obj:
                continue

            is_clean_and_exact = self._is_cvar_asset_exact_match(asset_obj, cvar_dict, cvar_lib)

            if not is_clean_and_exact and cvar_lib:
                try:
                    existing_cmd_names = self._get_existing_command_names_in_asset(asset_obj)

                    if hasattr(asset_obj, "replace_saved_commands"):
                        try:
                            asset_obj.replace_saved_commands([])
                        except Exception:
                            pass

                    if hasattr(cvar_lib, "load_preset_into_console_variables_editor"):
                        cvar_lib.load_preset_into_console_variables_editor(asset_obj)

                    cmds_to_purge = set(existing_cmd_names) | set(POLLUTED_MRQ_CVARS) | expected_keys_set
                    if hasattr(cvar_lib, "remove_command_from_current_preset"):
                        for bad_cmd in cmds_to_purge:
                            if bad_cmd:
                                try:
                                    cvar_lib.remove_command_from_current_preset(str(bad_cmd).strip())
                                except Exception:
                                    pass

                    for cv_k, cv_v in cvar_dict.items():
                        cmd_key = str(cv_k).strip()
                        val_int = int(cv_v)
                        if hasattr(cvar_lib, "add_validated_command_to_current_preset"):
                            cvar_lib.add_validated_command_to_current_preset(f"{cmd_key} {val_int}")

                    if hasattr(cvar_lib, "copy_current_list_to_asset"):
                        cvar_lib.copy_current_list_to_asset(asset_obj)

                    final_cmds = self._get_existing_command_names_in_asset(asset_obj)
                    for cmd_n in final_cmds:
                        if cmd_n not in expected_keys_set and hasattr(asset_obj, "remove_console_variable"):
                            try:
                                asset_obj.remove_console_variable(str(cmd_n).strip())
                            except Exception:
                                pass

                    if hasattr(asset_obj, "set_variable_collection_description"):
                        desc_str = ", ".join([f"{k}={v}" for k, v in cvar_dict.items()])
                        asset_obj.set_variable_collection_description(f"[{asset_name}] {desc_str}")

                    self.asset_sub.save_asset(pkg_path, only_if_is_dirty=False)
                    any_written = True
                except Exception as exc:
                    log_warn("RenderLayer", f"清洗并写入 CVar 预设参数提示 ({asset_name}): {exc}")

            created_assets[key] = asset_obj

        if any_written:
            try:
                world = unreal.EditorLevelLibrary.get_editor_world()
                for def_k, def_v in CVAR_DEFAULT_RESTORE.items():
                    if cvar_lib and hasattr(cvar_lib, "set_console_variable_by_name_int"):
                        cvar_lib.set_console_variable_by_name_int(str(def_k), int(def_v))
                    unreal.SystemLibrary.execute_console_command(world, f"{def_k} {def_v}")
            except Exception as exc:
                log_warn("RenderLayer", f"还原默认视口 ShowFlag 提示: {exc}")

        return created_assets

    def get_or_create_global_emiss_mpc(self):
        std_dirs = self.detect_project_standard_folders()
        mpc_folder = std_dirs["collection_dir"]
        if not self.asset_sub.does_directory_exist(mpc_folder):
            self.asset_sub.make_directory(mpc_folder)

        mpc_name = "MPC_Global_Emiss"
        mpc_path = f"{mpc_folder}/{mpc_name}"

        is_new = False
        if self.asset_sub.does_asset_exist(mpc_path):
            mpc_asset = self.asset_sub.load_asset(mpc_path)
        else:
            mpc_factory = unreal.MaterialParameterCollectionFactoryNew()
            mpc_asset = self.asset_tools.create_asset(
                mpc_name, mpc_folder, unreal.MaterialParameterCollection, mpc_factory
            )
            is_new = True

        if not mpc_asset:
            return None

        try:
            scalar_params = list(mpc_asset.get_editor_property("scalar_parameters") or [])
            existing_names = {str(p.get_editor_property("parameter_name")).lower() for p in scalar_params}
            if "emiss" not in existing_names:
                p_emiss = unreal.CollectionScalarParameter()
                p_emiss.set_editor_property("parameter_name", unreal.Name("Emiss"))
                p_emiss.set_editor_property("default_value", 1.0)
                scalar_params.append(p_emiss)
                mpc_asset.set_editor_property("scalar_parameters", scalar_params)
                self.asset_sub.save_asset(mpc_path, only_if_is_dirty=True)
            elif is_new:
                self.asset_sub.save_asset(mpc_path, only_if_is_dirty=True)
        except Exception as exc:
            log_warn("RenderLayer", f"配置 MPC_Global_Emiss 提示: {exc}")

        return mpc_asset

    def hide_alignment_actors_in_game(self):
        """按类定向隐藏 ImagePlate 与 SM_Ref 对位简模，避免全场景遍历卡顿"""
        try:
            world = unreal.EditorLevelLibrary.get_editor_world()
            if not self._is_uobject_valid(world):
                return
            plate_cls = unreal.load_class(None, "/Script/ImagePlate.ImagePlate") or getattr(unreal, "ImagePlate", None)
            target_acts = []
            if plate_cls is not None:
                target_acts.extend(ue_helpers.find_actors_of_class(world, plate_cls))
            target_acts.extend(ue_helpers.find_actors_of_class(world, unreal.StaticMeshActor))

            for act in target_acts:
                label = act.get_actor_label()
                if "ImagePlate" in label or "SM_Ref" in label:
                    act.set_actor_hidden_in_game(True)
        except Exception as exc:
            log_warn("RenderLayer", f"隐藏对位底板/简模提示: {exc}")

    def strip_media_and_cvar_tracks(self, level_seq):
        cvar_track_cls = getattr(unreal, "MovieSceneCVarTrack", None)
        try:
            for track in list(level_seq.get_tracks()):
                if isinstance(track, unreal.MovieSceneMediaTrack):
                    level_seq.remove_track(track)
                elif cvar_track_cls and isinstance(track, cvar_track_cls):
                    level_seq.remove_track(track)
        except Exception as exc:
            log_warn("RenderLayer", f"剥离媒体/CVar 轨道提示: {exc}")

    def strip_global_emiss_mpc_track(self, level_seq):
        """清理序列中挂载的 MPC_Global_Emiss 控制轨道（用于取消勾选自发光层时还原主序列）"""
        if not self._is_uobject_valid(level_seq):
            return
        try:
            for track in list(level_seq.get_tracks()):
                if isinstance(track, unreal.MovieSceneMaterialParameterCollectionTrack):
                    mpc_ref = None
                    try:
                        mpc_ref = track.get_editor_property("mpc")
                    except Exception:
                        pass
                    if mpc_ref is None or "mpc_global_emiss" in mpc_ref.get_name().lower():
                        level_seq.remove_track(track)
        except Exception as exc:
            log_warn("RenderLayer", f"清理 MPC_Global_Emiss 轨道提示: {exc}")

    def inject_level_visibility_track(self, level_seq, visible_levels, all_levels, start_frame, end_frame_exclusive):
        try:
            for track in list(level_seq.get_tracks()):
                if isinstance(track, unreal.MovieSceneLevelVisibilityTrack):
                    level_seq.remove_track(track)

            vis_clean = [v for v in visible_levels if v and self._is_valid_sublevel_name(v)]
            vis_clean = list(dict.fromkeys(vis_clean))

            hidden_levels = [lvl for lvl in all_levels if lvl and self._is_valid_sublevel_name(lvl) and lvl not in vis_clean]
            if not vis_clean and not hidden_levels:
                return False

            vis_track = level_seq.add_track(unreal.MovieSceneLevelVisibilityTrack)
            if not vis_track:
                return False

            warmup_start_f = int(start_frame) - 100

            if vis_clean:
                sec_vis = vis_track.add_section()
                sec_vis.set_row_index(0)
                sec_vis.set_range(warmup_start_f, int(end_frame_exclusive))
                sec_vis.set_visibility(unreal.LevelVisibility.VISIBLE)
                sec_vis.set_level_names([unreal.Name(n) for n in vis_clean])

            if hidden_levels:
                sec_hid = vis_track.add_section()
                sec_hid.set_row_index(1)
                sec_hid.set_range(warmup_start_f, int(end_frame_exclusive))
                sec_hid.set_visibility(unreal.LevelVisibility.HIDDEN)
                sec_hid.set_level_names([unreal.Name(n) for n in hidden_levels])

            return True
        except Exception as exc:
            log_warn("RenderLayer", f"注入关卡显隐轨道提示 ({level_seq.get_name()}): {exc}")
            return False

    def inject_mpc_control_track(self, level_seq, mpc_asset, emiss_val, start_frame, end_frame_exclusive):
        if not mpc_asset:
            return False
        try:
            target_name_low = str(mpc_asset.get_name()).lower() if self._is_uobject_valid(mpc_asset) else "mpc_global_emiss"
            for track in list(level_seq.get_tracks()):
                if isinstance(track, unreal.MovieSceneMaterialParameterCollectionTrack):
                    mpc_ref = None
                    try:
                        mpc_ref = track.get_editor_property("mpc")
                    except Exception:
                        pass
                    if mpc_ref is None or mpc_ref.get_name().lower() == target_name_low or "mpc_global_emiss" in mpc_ref.get_name().lower():
                        level_seq.remove_track(track)

            mpc_track = level_seq.add_track(unreal.MovieSceneMaterialParameterCollectionTrack)
            mpc_track.set_editor_property("mpc", mpc_asset)
            sec = mpc_track.add_section()
            warmup_start_f = int(start_frame) - 100
            sec.set_range(warmup_start_f, int(end_frame_exclusive))

            sec.add_scalar_parameter_key(unreal.Name("Emiss"), unreal.FrameNumber(int(start_frame)), float(emiss_val))
            return True
        except Exception as exc:
            log_warn("RenderLayer", f"注入 MPC 轨道提示 ({level_seq.get_name()}): {exc}")
            return False

    def inject_sequencer_cvar_track(self, level_seq, cvar_asset_obj, start_frame, end_frame_exclusive):
        if not cvar_asset_obj:
            return False

        cvar_track_cls = getattr(unreal, "MovieSceneCVarTrack", None)
        if not cvar_track_cls:
            return False

        try:
            for track in list(level_seq.get_tracks()):
                if isinstance(track, cvar_track_cls):
                    level_seq.remove_track(track)

            cvar_track = level_seq.add_track(cvar_track_cls)
            sec = cvar_track.add_section()
            warmup_start_f = int(start_frame) - 100
            sec.set_range(warmup_start_f, int(end_frame_exclusive))

            col_item = unreal.MovieSceneConsoleVariableCollection()
            col_item.set_editor_property("interface", cvar_asset_obj)
            try:
                col_item.set_editor_property("only_include_checked", False)
            except Exception:
                pass
            sec.set_editor_property("console_variable_collections", [col_item])
            return True
        except Exception as exc:
            log_warn("RenderLayer", f"挂载 ConsoleVariableCollections 提示 ({level_seq.get_name()}): {exc}")
            return False

    # =========================================================================
    # 4. MRQ 预设匹配、多镜头队列严格隔离与直接本地渲染调度
    # =========================================================================
    def list_all_mrq_config_assets(self):
        found_paths = []
        try:
            if hasattr(unreal, "TopLevelAssetPath") and hasattr(self.asset_reg, "get_assets_by_class"):
                for cls_name in ("MoviePipelinePrimaryConfig", "MoviePipelineMasterConfig", "MoviePipelineShotConfig"):
                    try:
                        cfg_assets = self.asset_reg.get_assets_by_class(
                            unreal.TopLevelAssetPath("/Script/MovieRenderPipelineCore", cls_name)
                        ) or []
                        for ad in cfg_assets:
                            pkg_p = str(ad.package_name)
                            if pkg_p and not pkg_p.startswith("/Engine/") and pkg_p not in found_paths:
                                found_paths.append(pkg_p)
                    except Exception:
                        pass
        except Exception as exc:
            log_warn("RenderLayer", f"检索 MRQ 预设资产提示: {exc}")

        for plug_p in (
            "/CamWorkflowTools/RenderConfig/AOV_RenderSet",
            "/CamWorkflowTools/RenderConfig/AOV_RenderSet_ID_ACTOR",
            "/CamWorkflowTools/RenderConfig/AOV_RenderSet_ID_Material",
        ):
            if self.asset_sub.does_asset_exist(plug_p) and plug_p not in found_paths:
                found_paths.append(plug_p)

        found_paths.sort()
        return found_paths

    def _classify_preset_key_by_name(self, asset_name_str):
        low = os.path.basename(str(asset_name_str).strip()).lower()
        if "actor" in low:
            return "id_actor"
        if "material" in low or "_mat" in low:
            return "id_material"
        if "renderset" in low:
            return "beauty"
        return None

    def find_mrq_presets(self, force_rescan=False, explicit_paths_override=None):
        cfg = self.load_config()
        all_cand_paths = self.list_all_mrq_config_assets()

        plugin_default_presets = {
            "beauty":      "/CamWorkflowTools/RenderConfig/AOV_RenderSet",
            "id_actor":    "/CamWorkflowTools/RenderConfig/AOV_RenderSet_ID_ACTOR",
            "id_material": "/CamWorkflowTools/RenderConfig/AOV_RenderSet_ID_Material",
        }
        for def_p in plugin_default_presets.values():
            if self.asset_sub.does_asset_exist(def_p) and def_p not in all_cand_paths:
                all_cand_paths.insert(0, def_p)

        presets = {
            "beauty": None,
            "id_actor": None,
            "id_material": None,
        }

        if explicit_paths_override is not None:
            saved_presets = {}
            for k in ["beauty", "id_actor", "id_material"]:
                sp = str(explicit_paths_override.get(k, "")).strip()
                if sp and sp.startswith("/") and self.asset_sub.does_asset_exist(sp):
                    loaded = self.asset_sub.load_asset(sp)
                    if loaded:
                        presets[k] = loaded
                        saved_presets[k] = sp
                else:
                    saved_presets[k] = ""
            if cfg.get("mrq_preset_paths") != saved_presets:
                cfg["mrq_preset_paths"] = saved_presets
                self.save_config(cfg)
            return presets, all_cand_paths

        has_saved_dict = "mrq_preset_paths" in cfg and isinstance(cfg.get("mrq_preset_paths"), dict)
        old_saved_presets = dict(cfg.get("mrq_preset_paths", {})) if has_saved_dict else {}
        saved_presets = {} if force_rescan else dict(old_saved_presets)

        for k in ["beauty", "id_actor", "id_material"]:
            if not force_rescan and has_saved_dict and k in saved_presets:
                sp = str(saved_presets.get(k, "")).strip()
                if sp and sp.startswith("/") and self.asset_sub.does_asset_exist(sp):
                    presets[k] = self.asset_sub.load_asset(sp)

            if presets[k] is None:
                plug_p = plugin_default_presets.get(k, "")
                if plug_p and self.asset_sub.does_asset_exist(plug_p):
                    loaded = self.asset_sub.load_asset(plug_p)
                    if loaded:
                        presets[k] = loaded
                        saved_presets[k] = plug_p

            if presets[k] is None:
                for pkg_p in all_cand_paths:
                    role_k = self._classify_preset_key_by_name(pkg_p)
                    if role_k == k:
                        loaded = self.asset_sub.load_asset(pkg_p)
                        if loaded:
                            presets[k] = loaded
                            saved_presets[k] = pkg_p
                            break

        if saved_presets != old_saved_presets or not has_saved_dict:
            cfg["mrq_preset_paths"] = saved_presets
            self.save_config(cfg)
        return presets, all_cand_paths

    def resolve_preset_key_for_sequence(self, seq_name_str, default_key="beauty"):
        low = str(seq_name_str).strip().lower()
        if "id_actor" in low or "actor_id" in low or low.endswith("_actor"):
            return "id_actor"
        if "id_material" in low or "material_id" in low or low.endswith("_material"):
            return "id_material"
        return default_key

    def apply_pipeline_overrides_to_config(self, config, output_dir, playback_range_inc=None):
        """
        将渲染管线标准设置仅写入独立 config 实例（如单个 Job 的 Config 副本），
        不污染、不写回项目或插件目录中的共享预设 .uasset 资产。
        playback_range_inc: 可选 (start_inc, end_inc) 闭区间，写入 UE [Inclusive, Exclusive) 规范。
        """
        if not config:
            return
        norm_out = os.path.normpath(output_dir).replace('\\', '/') if output_dir else ""
        try:
            out_setting = config.find_or_add_setting_by_class(unreal.MoviePipelineOutputSetting)
            if out_setting:
                if norm_out:
                    out_setting.output_directory = unreal.DirectoryPath(norm_out)
                out_setting.file_name_format = "{sequence_name}.{frame_number}"
                out_setting.zero_pad_frame_numbers = 4
                if hasattr(out_setting, "override_existing_output"):
                    out_setting.override_existing_output = True
                if playback_range_inc is not None and len(playback_range_inc) == 2:
                    s_inc, e_inc = int(playback_range_inc[0]), int(playback_range_inc[1])
                    if hasattr(out_setting, "use_custom_playback_range"):
                        out_setting.use_custom_playback_range = True
                    if hasattr(out_setting, "custom_start_frame"):
                        out_setting.custom_start_frame = s_inc
                    if hasattr(out_setting, "custom_end_frame"):
                        # UE5 MoviePipeline OutputSetting: CustomEndFrame 为独占上限 [start, end + 1)
                        out_setting.custom_end_frame = max(s_inc, e_inc) + 1
                else:
                    if hasattr(out_setting, "use_custom_playback_range"):
                        out_setting.use_custom_playback_range = False
        except Exception as exc:
            log_warn("RenderLayer", f"配置独立 OutputSetting 提示: {exc}")

        try:
            game_ovr = config.find_or_add_setting_by_class(unreal.MoviePipelineGameOverrideSetting)
            if game_ovr:
                if hasattr(game_ovr, "set_is_enabled"):
                    game_ovr.set_is_enabled(True)
                if hasattr(game_ovr, "flush_level_streaming"):
                    game_ovr.flush_level_streaming = True
                if hasattr(game_ovr, "flush_grass_streaming"):
                    game_ovr.flush_grass_streaming = True
        except Exception as exc:
            log_warn("RenderLayer", f"配置独立 GameOverride 提示: {exc}")

        try:
            aa_setting = config.find_or_add_setting_by_class(unreal.MoviePipelineAntiAliasingSetting)
            if aa_setting:
                if hasattr(aa_setting, "set_is_enabled"):
                    aa_setting.set_is_enabled(True)
                cur_warmup = int(getattr(aa_setting, "engine_warm_up_count", 0) or 0)
                if cur_warmup <= 0:
                    aa_setting.engine_warm_up_count = 32
                if hasattr(aa_setting, "render_warm_up_frames"):
                    aa_setting.render_warm_up_frames = True
        except Exception as exc:
            log_warn("RenderLayer", f"配置独立 AntiAliasing 提示: {exc}")

        polluted_cvar_names = {c.lower() for c in POLLUTED_MRQ_CVARS}
        managed_showflags = {k.lower() for k in CVAR_DEFAULT_RESTORE.keys()}
        managed_asset_names = {"cvar_heightfog_only", "cvar_easyfog_only", "cvar_default_restore"}
        try:
            if hasattr(config, "get_user_settings"):
                for s_item in config.get_user_settings():
                    if isinstance(s_item, unreal.MoviePipelineConsoleVariableSetting):
                        if hasattr(s_item, "console_variable_presets"):
                            cur_presets = list(s_item.console_variable_presets or [])
                            kept_presets = []
                            for p_item in cur_presets:
                                if not self._is_uobject_valid(p_item):
                                    continue
                                p_name_low = str(p_item.get_name()).strip().lower()
                                if p_name_low in managed_asset_names:
                                    continue
                                resolved_asset = p_item.resolve_object() if hasattr(p_item, "resolve_object") else p_item
                                cmd_names = [c.strip().lower() for c in self._get_existing_command_names_in_asset(resolved_asset)]
                                if any(c in managed_showflags or c in polluted_cvar_names for c in cmd_names):
                                    continue
                                kept_presets.append(p_item)
                            if len(kept_presets) != len(cur_presets):
                                s_item.console_variable_presets = kept_presets
        except Exception:
            pass

    def prepare_and_save_preset_assets(self, presets_dict, output_dir, persist_shared_presets=False):
        """
        默认仅作为向后兼容空操作（不再修改或保存公共 Preset .uasset，避免多人协作写锁和路径污染）。
        仅当显式传入 persist_shared_presets=True 时，才执行旧版共享资产写入逻辑。
        """
        if not persist_shared_presets:
            return
        for _, preset_asset in (presets_dict or {}).items():
            if not preset_asset:
                continue
            self.apply_pipeline_overrides_to_config(preset_asset, output_dir)
            try:
                pkg_p = preset_asset.get_path_name().split('.')[0]
                self.asset_sub.save_asset(pkg_p, only_if_is_dirty=True)
            except Exception as exc:
                log_warn("RenderLayer", f"保存预设资产提示: {exc}")

    def apply_preset_to_job_strictly(self, job, preset_asset, output_dir, playback_range_inc=None):
        """
        严格在 Job 独立 Configuration 副本中拷贝预设并覆写路径/流送/预热与帧范围，
        源 preset_asset 保持只读，不产生 Dirty 或磁盘改写。
        """
        try:
            config = job.get_configuration()
            if preset_asset and config and hasattr(config, "copy_from"):
                config.copy_from(preset_asset)
            if config:
                self.apply_pipeline_overrides_to_config(
                    config,
                    output_dir,
                    playback_range_inc=playback_range_inc,
                )
        except Exception as exc:
            log_warn("RenderLayer", f"绑定独立预设配置提示: {exc}")

    def _remove_only_shot_jobs_from_queue(
        self,
        queue,
        ep,
        shot,
        master_seq_name="",
        shot_folder="",
        only_seq_paths=None,
        only_seq_names=None,
    ):
        """
        精准清理 MRQ 队列中当前镜头的旧 Job（采用数字边界匹配防止误删如 cam2180）。
        若传入 only_seq_paths / only_seq_names（补渲模式），则仅替换选中的对应层 Job，保留同镜头其它层。
        """
        if not queue:
            return 0
        removed_count = 0
        master_low = str(master_seq_name).strip().lower()
        folder_low = str(shot_folder).strip().lower().rstrip('/')
        folder_prefix = f"{folder_low}/" if folder_low else ""
        filter_paths = {str(p).strip().lower().split('.')[0] for p in (only_seq_paths or []) if p}
        filter_names = {str(n).strip().lower() for n in (only_seq_names or []) if n}
        selective_mode = bool(filter_paths or filter_names)

        try:
            for j in list(queue.get_jobs()):
                j_name = str(j.job_name).strip().lower()
                seq_str = str(j.sequence.asset_path_name if hasattr(j.sequence, "asset_path_name") else j.sequence).lower()
                seq_pkg = seq_str.split('.')[0]
                seq_short = os.path.basename(seq_pkg)

                if selective_mode:
                    matched_sel = False
                    if seq_pkg and seq_pkg in filter_paths:
                        matched_sel = True
                    elif seq_short and seq_short in filter_names:
                        matched_sel = True
                    else:
                        for fn in filter_names:
                            if j_name == fn or j_name.startswith(fn + " [") or j_name.startswith(fn + "_patch_"):
                                matched_sel = True
                                break
                    if not matched_sel:
                        continue

                is_same_shot = False
                if ue_helpers.matches_cam_shot_token(j_name, shot) or (master_low and j_name == master_low):
                    is_same_shot = True
                elif folder_prefix and folder_prefix in seq_str:
                    is_same_shot = True
                elif f"/shot_{str(shot).lower()}/" in seq_str or ue_helpers.matches_cam_shot_token(seq_str, shot):
                    is_same_shot = True

                if is_same_shot:
                    queue.delete_job(j)
                    removed_count += 1
        except Exception as exc:
            log_warn("RenderLayer", f"清理当前镜头旧队列项提示: {exc}")
        return removed_count

    def open_movie_render_queue_window(self):
        """自动调出并前置激活 UE5 Movie Render Queue 面板"""
        return ue_helpers.open_movie_render_queue_window(tag="RenderLayer")

    def start_mrq_local_render_directly(self):
        queue = self.mrq_sub.get_queue()
        if not queue or len(queue.get_jobs()) == 0:
            return False, "当前 MRQ 渲染队列为空！请先点击底部绿色按钮生成并加入队列。"
        if self.mrq_sub.is_rendering():
            return False, "当前 Movie Render Queue 正在渲染中，请等待完成！"

        groups = mrq_monitor.extract_active_shot_groups_from_queue(mrq_sub=self.mrq_sub)
        all_dirs = [d for d, _ in groups] or mrq_monitor.extract_all_output_dirs_from_active_queue(only_enabled=True, mrq_sub=self.mrq_sub)
        out_dir = all_dirs[-1] if all_dirs else ""
        ensure_mrq_render_finish_monitor_active(out_dir)
        mrq_monitor.begin_render_session(groups=groups, detected_dirs=all_dirs)

        try:
            executor = self.mrq_sub.render_queue_with_executor(unreal.MoviePipelinePIEExecutor)
            if executor:
                if hasattr(executor, "on_individual_job_finished_delegate"):
                    def _on_single_job_done(job_obj, success):
                        try:
                            mrq_monitor.record_individual_job_finished(job_obj, success=success, tag="RenderLayer")
                        except Exception as exc:
                            log_warn("RenderLayer", f"单 Job 完成回调提示: {exc}")

                    try:
                        executor.on_individual_job_finished_delegate.add_callable(_on_single_job_done)
                    except Exception as exc:
                        log_warn("RenderLayer", f"绑定单 Job 完成委托提示: {exc}")

                if hasattr(executor, "on_executor_finished_delegate"):
                    def _on_exec_done(exec_obj, success):
                        try:
                            mrq_monitor.record_executor_finished(success=bool(success), tag="RenderLayer")
                        except Exception as exc:
                            log_warn("RenderLayer", f"队列渲染完成回调提示: {exc}")

                    try:
                        executor.on_executor_finished_delegate.add_callable(_on_exec_done)
                    except Exception as exc:
                        log_warn("RenderLayer", f"绑定队列完成委托提示: {exc}")
            return True, "已成功启动 Movie Render Queue 本地渲染！每个镜头的全部分层渲染完成后将自动弹出对应的输出文件夹。"
        except Exception as exc:
            mrq_monitor.finish_render_session(tag="RenderLayer", executor_success=False)
            return False, f"启动渲染异常: {exc}"

    # =========================================================================
    # 5. 服务器路径检测、版本状态探测与精准版本控制
    # =========================================================================
    def _strip_publish_or_version_suffix(self, path_str):
        if not path_str:
            return ""
        norm_p = os.path.normpath(str(path_str).strip()).replace('\\', '/').rstrip('/')
        low_p = norm_p.lower()
        if "/publish/" in low_p:
            idx = low_p.rfind("/publish/")
            return norm_p[:idx]
        if low_p.endswith("/publish"):
            return os.path.dirname(norm_p).replace('\\', '/')
        return norm_p

    def _resolve_publish_dir_from_ue_root(self, ue_root_dir):
        clean_u = str(ue_root_dir or "").strip().replace('\\', '/').rstrip('/')
        if not clean_u:
            return ""
        if clean_u.lower().endswith("/publish"):
            return clean_u
        if os.path.basename(clean_u).lower() in ("workarea", "export"):
            return os.path.join(os.path.dirname(clean_u), "publish").replace('\\', '/')
        return os.path.join(clean_u, "publish").replace('\\', '/')

    def _is_path_exists_fast(self, path_str, timeout_sec=0.45, anchor_cache=None):
        """带离线存储根锚点 TTL 缓存与超时隔离的路径可达性判断，杜绝主线程卡死"""
        clean_p = str(path_str or "").strip()
        if not clean_p:
            return False
        anchor = ue_helpers.extract_storage_anchor(clean_p)
        offline_ttl_cache = getattr(self, "_offline_anchor_ttl_cache", None)
        if offline_ttl_cache is None:
            offline_ttl_cache = {}
            self._offline_anchor_ttl_cache = offline_ttl_cache

        now_m = time.monotonic()
        if anchor:
            bad_ts = offline_ttl_cache.get(anchor)
            if bad_ts is not None and (now_m - bad_ts) < 6.0:
                if isinstance(anchor_cache, dict):
                    anchor_cache[anchor] = "offline"
                return False

        reach = ue_helpers.probe_dir_reachability(clean_p, timeout_sec=timeout_sec, anchor_cache=anchor_cache)
        if reach in ("offline", "timeout") and anchor:
            offline_ttl_cache[anchor] = now_m
            return False
        return reach == "exists"

    def _derive_ue_dir_from_any_disk_path(self, raw_disk_path, ep, shot, anchor_cache=None):
        if not raw_disk_path:
            return ""
        clean_p = os.path.normpath(str(raw_disk_path).strip()).replace('\\', '/')
        if clean_p.lower().endswith(".fbx") or (self._is_path_exists_fast(clean_p, anchor_cache=anchor_cache) and os.path.isfile(clean_p)):
            chk = os.path.dirname(clean_p)
        else:
            chk = clean_p.rstrip('/')

        chk = self._strip_publish_or_version_suffix(chk)
        if not self._is_path_exists_fast(chk, anchor_cache=anchor_cache):
            return ""

        if os.path.basename(chk).lower() == "ue":
            return chk

        cur = chk
        shot_dir_cand = ""
        for _ in range(6):
            base_low = os.path.basename(cur).lower()
            if base_low == "ue":
                return cur
            if self._is_path_exists_fast(os.path.join(cur, "ue"), anchor_cache=anchor_cache):
                return os.path.join(cur, "ue").replace('\\', '/')
            if base_low in (str(shot).lower(), f"shot_{shot}".lower(), f"{ep.lower()}_{shot}".lower()):
                shot_dir_cand = cur
            if base_low in ("cam", "camera", "maya", "fbx", "export", "workarea", "plate", "plates", "bg"):
                parent_d = os.path.dirname(cur).replace('\\', '/')
                if parent_d and parent_d != cur:
                    if os.path.basename(parent_d).lower() == "ue":
                        return parent_d
                    shot_dir_cand = parent_d
            parent = os.path.dirname(cur).replace('\\', '/')
            if not parent or parent == cur:
                break
            cur = parent

        if shot_dir_cand and self._is_path_exists_fast(shot_dir_cand, anchor_cache=anchor_cache):
            return os.path.join(shot_dir_cand, "ue").replace('\\', '/')

        if re.search(r'/ep\d+/\d{3,5}', chk, re.IGNORECASE):
            m = re.search(r'^(.*?/ep\d+/\d{3,5})', chk, re.IGNORECASE)
            if m:
                return f"{m.group(1)}/ue"

        return ""

    def detect_linked_ue_output_root(self, ep, shot, master_seq=None):
        """四级联动检测当前镜头的 UE 渲染输出根目录 (不弹窗，且带离线网盘防卡死隔离)"""
        cfg = self.load_config()
        shot_key = f"{ep.upper()}_{shot}"
        anchor_cache = {}

        ue_root_map = cfg.get("shot_ue_root_map", {})
        saved_ue_dir = str(ue_root_map.get(shot_key, "")).strip()
        if saved_ue_dir:
            norm_s = self._strip_publish_or_version_suffix(saved_ue_dir)
            reach_s = ue_helpers.probe_dir_reachability(norm_s, timeout_sec=0.45, anchor_cache=anchor_cache)
            if reach_s in ("exists", "missing"):
                return norm_s
            parent_check = os.path.dirname(norm_s)
            if parent_check and self._is_path_exists_fast(parent_check, anchor_cache=anchor_cache):
                return norm_s

        shot_map = cfg.get("shot_disk_map", {})
        fbx_path = str(shot_map.get(shot_key, "")).strip()
        if not fbx_path:
            for k, v in shot_map.items():
                if str(k).upper().endswith(f"_{shot}") and v:
                    fbx_path = str(v).strip()
                    break

        if fbx_path:
            derived = self._derive_ue_dir_from_any_disk_path(fbx_path, ep, shot, anchor_cache=anchor_cache)
            if derived:
                self.save_linked_ue_output_root(ep, shot, derived)
                return derived

        if self._is_uobject_valid(master_seq):
            try:
                seq_pkg = master_seq.get_path_name().split('.')[0]
                shot_folder = os.path.dirname(seq_pkg)
                bg_asset_path = f"{shot_folder}/bg/{ep.lower()}_cam{shot}_bg"
                if self.asset_sub.does_asset_exist(bg_asset_path):
                    img_src = self.asset_sub.load_asset(bg_asset_path)
                    if img_src:
                        seq_p_struct = img_src.get_editor_property("sequence_path")
                        raw_bg_p = str(seq_p_struct.path).strip() if seq_p_struct else ""
                        if raw_bg_p:
                            derived = self._derive_ue_dir_from_any_disk_path(raw_bg_p, ep, shot, anchor_cache=anchor_cache)
                            if derived:
                                self.save_linked_ue_output_root(ep, shot, derived)
                                return derived
            except Exception as exc:
                log_warn("RenderLayer", f"从 BG 媒体资产反推输出路径提示: {exc}")

        for fallback_raw in (cfg.get("last_ue_root_dir", ""), cfg.get("last_fbx_path", "")):
            if not fallback_raw:
                continue
            cand_dir = (
                self._derive_ue_dir_from_any_disk_path(fallback_raw, ep, shot, anchor_cache=anchor_cache)
                or self._strip_publish_or_version_suffix(fallback_raw)
            )
            if cand_dir:
                has_shot_tpl = bool(re.search(r'/ep\d+/\d{3,5}/ue$', cand_dir, re.IGNORECASE))
                if not has_shot_tpl and not ue_helpers.matches_shot_token(cand_dir, shot):
                    continue
                replaced = re.sub(r'/ep\d+/\d{3,5}/ue$', f"/{ep.lower()}/{shot}/ue", cand_dir, flags=re.IGNORECASE)
                proj_parent = os.path.dirname(os.path.dirname(os.path.dirname(replaced)))
                if self._is_path_exists_fast(proj_parent, anchor_cache=anchor_cache):
                    self.save_linked_ue_output_root(ep, shot, replaced)
                    return replaced

        return ""

    def save_linked_ue_output_root(self, ep, shot, ue_root_dir):
        if not ue_root_dir:
            return
        norm_u = self._strip_publish_or_version_suffix(ue_root_dir)
        cfg = self.load_config()
        if "shot_ue_root_map" not in cfg or not isinstance(cfg.get("shot_ue_root_map"), dict):
            cfg["shot_ue_root_map"] = {}
        shot_key = f"{ep.upper()}_{shot}"
        if cfg["shot_ue_root_map"].get(shot_key) == norm_u and cfg.get("last_ue_root_dir") == norm_u:
            return
        cfg["shot_ue_root_map"][shot_key] = norm_u
        cfg["last_ue_root_dir"] = norm_u
        self.save_config(cfg)

    def _count_rendered_images_in_version_dir(self, version_dir):
        """
        高效统计版本目录内已渲染图片数量：
        优先直接用 os.scandir 扫描 version_dir/render 顶层（0 递归耗时极低），
        仅当 render 子目录不存在或顶层无图时才递归检查其他子目录。
        """
        if not version_dir or not os.path.isdir(version_dir):
            return 0
        render_sub = os.path.join(version_dir, "render")
        cnt = 0
        if os.path.isdir(render_sub):
            try:
                with os.scandir(render_sub) as it:
                    for entry in it:
                        if entry.name.lower().endswith(RENDER_IMG_EXTENSIONS) and entry.is_file():
                            cnt += 1
            except Exception:
                pass
            if cnt > 0:
                return cnt
        try:
            for _, _, files in os.walk(version_dir):
                for f in files:
                    if f.lower().endswith(RENDER_IMG_EXTENSIONS):
                        cnt += 1
        except Exception:
            pass
        return cnt

    def _dir_contains_rendered_images(self, check_dir):
        return self._count_rendered_images_in_version_dir(check_dir) > 0

    def _normalize_custom_ue_dir_for_shot(self, custom_ue_dir, ep, shot):
        raw_c = self._strip_publish_or_version_suffix(custom_ue_dir)
        if raw_c and re.search(r'/ep\d+/\d{3,5}/ue$', raw_c, re.IGNORECASE):
            raw_c = re.sub(r'/ep\d+/\d{3,5}/ue$', f"/{ep.lower()}/{shot}/ue", raw_c, flags=re.IGNORECASE)
        return raw_c

    def inspect_publish_version_state_from_ue_root(self, ue_root_dir):
        """
        纯磁盘只读版本扫描（不依赖任何 UE UObject，可安全在后台线程执行）：
        返回当前已渲染最高版本、下一递增版本、覆盖目标版本、图片总数等完整状态字典。
        """
        clean_u = self._strip_publish_or_version_suffix(ue_root_dir) if ue_root_dir else ""
        if not clean_u:
            return {
                "status": "unbound",
                "ue_root_dir": "",
                "publish_dir": "",
                "current_ver": "",
                "current_num": 0,
                "next_inc_ver": "v001",
                "replace_ver": "v001",
                "target_render_dir": "",
                "image_count": 0,
                "pending_empty_ver": "",
                "all_versions": [],
            }

        publish_dir = self._resolve_publish_dir_from_ue_root(clean_u)
        if not publish_dir or not os.path.isdir(publish_dir):
            return {
                "status": "no_publish",
                "ue_root_dir": clean_u,
                "publish_dir": publish_dir,
                "current_ver": "",
                "current_num": 0,
                "next_inc_ver": "v001",
                "replace_ver": "v001",
                "target_render_dir": clean_u,
                "image_count": 0,
                "pending_empty_ver": "",
                "all_versions": [],
            }

        existing_versions = []
        try:
            with os.scandir(publish_dir) as it:
                for entry in it:
                    if not entry.is_dir():
                        continue
                    m = re.match(r'^v(\d+)$', entry.name, re.IGNORECASE)
                    if m:
                        ver_num = int(m.group(1))
                        full_d = entry.path.replace('\\', '/')
                        img_cnt = self._count_rendered_images_in_version_dir(full_d)
                        existing_versions.append((ver_num, entry.name, img_cnt > 0, full_d, img_cnt))
        except Exception as exc:
            log_warn("RenderLayer", f"扫描版本目录失败 ({publish_dir}): {exc}")

        if not existing_versions:
            return {
                "status": "empty",
                "ue_root_dir": clean_u,
                "publish_dir": publish_dir,
                "current_ver": "",
                "current_num": 0,
                "next_inc_ver": "v001",
                "replace_ver": "v001",
                "target_render_dir": publish_dir,
                "image_count": 0,
                "pending_empty_ver": "",
                "all_versions": [],
            }

        existing_versions.sort(key=lambda x: x[0])
        populated = [item for item in existing_versions if item[2]]
        all_ver_names = [item[1] for item in existing_versions]

        if populated:
            cur_num, cur_ver, _, cur_full, cur_img_cnt = populated[-1]
            next_inc_ver = f"v{cur_num + 1:03d}"
            empty_higher = [item[1] for item in existing_versions if item[0] > cur_num and not item[2]]
            cur_render_dir = os.path.join(cur_full, "render").replace('\\', '/')
            return {
                "status": "ready",
                "ue_root_dir": clean_u,
                "publish_dir": publish_dir,
                "current_ver": cur_ver,
                "current_num": cur_num,
                "next_inc_ver": next_inc_ver,
                "replace_ver": cur_ver,
                "target_render_dir": cur_render_dir if os.path.isdir(cur_render_dir) else cur_full,
                "image_count": cur_img_cnt,
                "pending_empty_ver": empty_higher[-1] if empty_higher else "",
                "all_versions": all_ver_names,
            }

        first_ver = existing_versions[0][1]
        first_full = existing_versions[0][3]
        first_render_dir = os.path.join(first_full, "render").replace('\\', '/')
        return {
            "status": "empty",
            "ue_root_dir": clean_u,
            "publish_dir": publish_dir,
            "current_ver": "",
            "current_num": 0,
            "next_inc_ver": first_ver,
            "replace_ver": first_ver,
            "target_render_dir": first_render_dir if os.path.isdir(first_render_dir) else first_full,
            "image_count": 0,
            "pending_empty_ver": first_ver,
            "all_versions": all_ver_names,
        }

    def inspect_publish_version_state(self, ep, shot, custom_ue_dir="", master_seq=None):
        """解析当前镜头的发布根目录并返回只读版本探测结果"""
        ue_root_dir = ""
        if custom_ue_dir and str(custom_ue_dir).strip():
            ue_root_dir = self._normalize_custom_ue_dir_for_shot(custom_ue_dir, ep, shot)
        if not ue_root_dir:
            ue_root_dir = self.detect_linked_ue_output_root(ep, shot, master_seq=master_seq)
        return self.inspect_publish_version_state_from_ue_root(ue_root_dir)

    def resolve_and_create_publish_render_dir(
        self,
        ep,
        shot,
        custom_ue_dir="",
        force_new_version=True,
        seq_names_to_clean=None,
        master_seq=None,
        target_version_tag="",
        allow_prompt=True,
    ):
        ue_root_dir = ""

        if custom_ue_dir and str(custom_ue_dir).strip():
            ue_root_dir = self._normalize_custom_ue_dir_for_shot(custom_ue_dir, ep, shot)

        if not ue_root_dir:
            ue_root_dir = self.detect_linked_ue_output_root(ep, shot, master_seq=master_seq)

        if not ue_root_dir:
            if not allow_prompt:
                return ""
            chosen = tk_ui_kit.ask_directory_safe(
                title=f"未检测到相机联动路径，请指定一次 Shot {shot} 的 ue 输出目录 (指定后将自动永久记住)"
            )
            if not chosen:
                return ""
            ue_root_dir = self._strip_publish_or_version_suffix(chosen)

        self.save_linked_ue_output_root(ep, shot, ue_root_dir)
        publish_dir = self._resolve_publish_dir_from_ue_root(ue_root_dir)
        os.makedirs(publish_dir, exist_ok=True)

        explicit_v = str(target_version_tag or "").strip().lower()
        if explicit_v and re.match(r'^v\d+$', explicit_v):
            final_render_dir = os.path.join(publish_dir, explicit_v, "render").replace('\\', '/')
            os.makedirs(final_render_dir, exist_ok=True)
            return final_render_dir

        existing_versions = []
        for d in os.listdir(publish_dir):
            full_d = os.path.join(publish_dir, d)
            if os.path.isdir(full_d):
                m = re.match(r'^v(\d+)$', d, re.IGNORECASE)
                if m:
                    ver_num = int(m.group(1))
                    has_imgs = self._dir_contains_rendered_images(full_d)
                    existing_versions.append((ver_num, d, has_imgs, full_d))

        if not existing_versions:
            target_v_str = "v001"
        else:
            existing_versions.sort(key=lambda x: x[0])
            populated_versions = [item for item in existing_versions if item[2]]

            if force_new_version:
                if populated_versions:
                    highest_pop_num = populated_versions[-1][0]
                    target_v_str = f"v{highest_pop_num + 1:03d}"
                else:
                    target_v_str = existing_versions[0][1]
            else:
                if populated_versions:
                    target_num, target_v_str, _, _ = populated_versions[-1]
                    for v_num, _, has_imgs, full_p in existing_versions:
                        if v_num > target_num and not has_imgs:
                            try:
                                shutil.rmtree(full_p, ignore_errors=True)
                            except Exception:
                                pass
                else:
                    target_num, target_v_str, _, _ = existing_versions[0]
                    for _, _, has_imgs, full_p in existing_versions[1:]:
                        if not has_imgs:
                            try:
                                shutil.rmtree(full_p, ignore_errors=True)
                            except Exception:
                                pass

        final_render_dir = os.path.join(publish_dir, target_v_str, "render").replace('\\', '/')
        os.makedirs(final_render_dir, exist_ok=True)
        return final_render_dir

    # =========================================================================
    # 6. 分层序列清单、缺帧体检、单层补渲、已有分层重入列 & 批量多镜头调度
    # =========================================================================
    def list_shot_existing_layer_sequences(
        self,
        master_seq,
        include_missing_expected=False,
        expected_mode="multi",
        include_emiss=False,
    ):
        """
        检索母版序列关联的分层序列清单。
        返回: [{"layer_key", "seq_name", "seq_path", "preset_key", "seq_obj", "exists_in_ue"}, ...]
        """
        if not self._is_uobject_valid(master_seq):
            return []

        _, shot = self.parse_ep_and_shot_from_seq(master_seq)
        master_pkg_path = master_seq.get_path_name().split('.')[0]
        shot_folder = os.path.dirname(master_pkg_path)

        multi_order = [
            ("env", "beauty"), ("key", "beauty"), ("sky", "beauty"),
            ("fill", "beauty"), ("heightfog", "beauty"), ("fog", "beauty"),
        ]
        found_multi = []
        missing_multi = []
        for sfx, p_key in multi_order:
            p = f"{shot_folder}/cam{shot}_{sfx}"
            if self.asset_sub.does_asset_exist(p):
                seq_obj = self.asset_sub.load_asset(p)
                if seq_obj:
                    found_multi.append({
                        "layer_key": sfx,
                        "seq_name": seq_obj.get_name(),
                        "seq_path": p,
                        "preset_key": p_key,
                        "seq_obj": seq_obj,
                        "exists_in_ue": True,
                    })
                    continue
            missing_multi.append({
                "layer_key": sfx,
                "seq_name": f"cam{shot}_{sfx}",
                "seq_path": p,
                "preset_key": p_key,
                "seq_obj": None,
                "exists_in_ue": False,
            })

        is_multi_expect = str(expected_mode or "").strip().lower().startswith("multi")
        items = []
        if found_multi:
            items.extend(found_multi)
            if include_missing_expected and is_multi_expect:
                items.extend(missing_multi)
        else:
            # 若尚未裂变灯光多层序列，必须保留母版序列本身作为 Beauty 主渲染层，不可因模式默认 multi 而吞掉它
            items.append({
                "layer_key": "master",
                "seq_name": master_seq.get_name(),
                "seq_path": master_pkg_path,
                "preset_key": "beauty",
                "seq_obj": master_seq,
                "exists_in_ue": True,
            })
            if include_missing_expected and is_multi_expect:
                items.extend(missing_multi)

        emiss_p = f"{shot_folder}/cam{shot}_emiss"
        if self.asset_sub.does_asset_exist(emiss_p):
            emiss_obj = self.asset_sub.load_asset(emiss_p)
            if emiss_obj:
                items.append({
                    "layer_key": "emiss",
                    "seq_name": emiss_obj.get_name(),
                    "seq_path": emiss_p,
                    "preset_key": "beauty",
                    "seq_obj": emiss_obj,
                    "exists_in_ue": True,
                })
        elif include_missing_expected and include_emiss:
            items.append({
                "layer_key": "emiss",
                "seq_name": f"cam{shot}_emiss",
                "seq_path": emiss_p,
                "preset_key": "beauty",
                "seq_obj": None,
                "exists_in_ue": False,
            })

        for id_sfx, p_key in [("ID_actor", "id_actor"), ("ID_material", "id_material")]:
            p = f"{shot_folder}/cam{shot}_{id_sfx}"
            if self.asset_sub.does_asset_exist(p):
                seq_obj = self.asset_sub.load_asset(p)
                if seq_obj:
                    items.append({
                        "layer_key": id_sfx,
                        "seq_name": seq_obj.get_name(),
                        "seq_path": p,
                        "preset_key": p_key,
                        "seq_obj": seq_obj,
                        "exists_in_ue": True,
                    })
                    continue
            if include_missing_expected:
                items.append({
                    "layer_key": id_sfx,
                    "seq_name": f"cam{shot}_{id_sfx}",
                    "seq_path": p,
                    "preset_key": p_key,
                    "seq_obj": None,
                    "exists_in_ue": False,
                })

        # 已有实体序列统一置顶，未裂变预期序列置后，避免单层模式下有效主渲染层被灰字淹没
        return [r for r in items if r.get("exists_in_ue")] + [r for r in items if not r.get("exists_in_ue")]

    def detect_shot_render_mode_from_sequence(self, master_seq, fallback_mode="single"):
        """
        根据当前打开母版 sequence 下已有的分层序列个数与类型，自动推断分层模式：
        - 含任意灯光细分序列 (env/key/sky/fill/heightfog/fog) 或同镜头衍生序列总数 >= 5：判定为 'multi'；
        - 仅含 ID_actor / ID_material / emiss 等单层相关序列 (总数 2~4 且无灯光细分)：判定为 'single'；
        - 尚未裂变出任何分层序列 (仅母版自身 <= 1)：保留 fallback_mode。
        """
        fb_mode = "multi" if str(fallback_mode or "").strip().lower().startswith("multi") else "single"
        if not self._is_uobject_valid(master_seq):
            return {
                "mode": fb_mode,
                "has_split_layers": False,
                "has_emiss": False,
                "existing_count": 0,
                "light_layer_count": 0,
                "reason": "未打开有效主序列，沿用默认模式",
            }

        _, shot = self.parse_ep_and_shot_from_seq(master_seq)
        master_pkg_path = master_seq.get_path_name().split('.')[0]
        shot_folder = os.path.dirname(master_pkg_path)

        existing_items = self.list_shot_existing_layer_sequences(master_seq, include_missing_expected=False)
        known_pkg_paths = {master_pkg_path}
        keys = set()
        for it in existing_items:
            p = str(it.get("seq_path", "")).split('.')[0]
            if p:
                known_pkg_paths.add(p)
            lk = str(it.get("layer_key", "")).strip()
            if lk:
                keys.add(lk)

        # 补充同目录内已存在且属于当前 shot 的衍生序列命名（防止非标准灯光层漏计）
        extra_derived = set()
        try:
            for ap in (self.asset_sub.list_assets(shot_folder, recursive=False) or []):
                pkg_p = str(ap).split('.')[0]
                if not pkg_p or pkg_p in known_pkg_paths:
                    continue
                short_n = os.path.basename(pkg_p)
                if (
                    shot
                    and ue_helpers.matches_cam_shot_token(short_n, shot)
                    and ue_helpers.is_derived_layer_sequence_name(short_n)
                ):
                    extra_derived.add(pkg_p)
                    known_pkg_paths.add(pkg_p)
        except Exception:
            pass

        light_keys = {"env", "key", "sky", "fill", "heightfog", "fog"}
        light_cnt = sum(1 for k in keys if k in light_keys)
        has_emiss = ("emiss" in keys)
        has_id = ("ID_actor" in keys or "ID_material" in keys)
        total_cnt = len(known_pkg_paths)
        derived_cnt = max(0, total_cnt - 1)

        if light_cnt > 0 or total_cnt >= 5:
            return {
                "mode": "multi",
                "has_split_layers": True,
                "has_emiss": has_emiss,
                "existing_count": total_cnt,
                "light_layer_count": light_cnt,
                "reason": f"检测到 {total_cnt} 个序列 (含 {light_cnt} 个灯光层) ➔ 多层全拆分",
            }
        if has_id or has_emiss or derived_cnt > 0:
            return {
                "mode": "single",
                "has_split_layers": True,
                "has_emiss": has_emiss,
                "existing_count": total_cnt,
                "light_layer_count": 0,
                "reason": f"检测到 {total_cnt} 个序列 (无灯光分层) ➔ 单层快速",
            }
        return {
            "mode": fb_mode,
            "has_split_layers": False,
            "has_emiss": False,
            "existing_count": total_cnt,
            "light_layer_count": 0,
            "reason": f"仅有母版序列 (尚未裂变) ➔ 沿用 {'多层' if fb_mode == 'multi' else '单层'}推荐",
        }

    def audit_shot_render_layers(
        self,
        master_seq_path="",
        custom_publish_dir="",
        version_tag="",
        expected_mode="multi",
        include_emiss=False,
    ):
        """对指定镜头及版本的分层渲染结果进行逐层缺帧、坏帧与未生成序列审计"""
        master_seq = self.get_active_master_sequence(master_seq_path, allow_content_browser_selection=True)
        if not master_seq:
            return {
                "ok": False,
                "error": "当前未找到有效母版镜头序列",
                "layers": [],
                "abnormal_layers": [],
            }

        ep, shot = self.parse_ep_and_shot_from_seq(master_seq)
        master_pkg_path = master_seq.get_path_name().split('.')[0]
        start_f, end_f_inc, _ = self.get_exact_timeline_range(master_seq)

        ue_root_dir = ""
        if custom_publish_dir and str(custom_publish_dir).strip():
            ue_root_dir = self._normalize_custom_ue_dir_for_shot(custom_publish_dir, ep, shot)
        if not ue_root_dir:
            ue_root_dir = self.detect_linked_ue_output_root(ep, shot, master_seq=master_seq)

        ver_info = self.inspect_publish_version_state_from_ue_root(ue_root_dir)
        all_versions = list(ver_info.get("all_versions") or [])

        chosen_ver = str(version_tag or "").strip().lower()
        if chosen_ver and chosen_ver in [v.lower() for v in all_versions]:
            target_ver = next(v for v in all_versions if v.lower() == chosen_ver)
        else:
            target_ver = ver_info.get("current_ver") or (all_versions[-1] if all_versions else "v001")

        publish_dir = ver_info.get("publish_dir", "")
        if not publish_dir and ue_root_dir:
            publish_dir = self._resolve_publish_dir_from_ue_root(ue_root_dir)

        render_dir = ""
        if publish_dir and target_ver:
            cand_r = os.path.join(publish_dir, target_ver, "render").replace('\\', '/')
            cand_v = os.path.join(publish_dir, target_ver).replace('\\', '/')
            render_dir = cand_r if os.path.isdir(cand_r) or not os.path.isdir(cand_v) else cand_v

        expected_layers = self.list_shot_existing_layer_sequences(
            master_seq,
            include_missing_expected=True,
            expected_mode=expected_mode,
            include_emiss=include_emiss,
        )
        audit_res = layer_audit.audit_shot_version_layers(
            render_dir=render_dir,
            expected_layers=expected_layers,
            start_frame=start_f,
            end_frame_inc=end_f_inc,
        )
        audit_res.update({
            "ok": True,
            "error": "",
            "ep": ep,
            "shot": shot,
            "master_seq_name": master_seq.get_name(),
            "master_pkg_path": master_pkg_path,
            "ue_root_dir": ue_root_dir,
            "publish_dir": publish_dir,
            "target_version": target_ver,
            "all_versions": all_versions,
            "version_info": ver_info,
        })
        return audit_res

    def _enqueue_sequence_job(
        self,
        queue,
        world_soft_path,
        seq_obj,
        target_preset,
        render_out_dir,
        playback_range_inc=None,
        job_name_override="",
    ):
        """向 MRQ 队列添加单个序列（或指定补渲区间）的任务，采用 Job 级独立覆写"""
        job = queue.allocate_new_job(unreal.MoviePipelineExecutorJob)
        seq_name = seq_obj.get_name()
        job.job_name = job_name_override or seq_name
        job.map = world_soft_path
        job.sequence = unreal.SoftObjectPath(seq_obj.get_path_name())
        self.apply_preset_to_job_strictly(
            job,
            target_preset,
            render_out_dir,
            playback_range_inc=playback_range_inc,
        )
        return job

    def requeue_existing_sequences(
        self,
        master_seq_path="",
        custom_publish_dir="",
        auto_increment_version=False,
        explicit_preset_paths=None,
        selected_layer_keys=None,
        target_version_tag="",
        patch_segments_by_layer=None,
        preserve_other_shot_layers=False,
        allow_prompt=True,
        open_seq_after=True,
        allow_content_browser_fallback=True,
    ):
        master_seq = self.get_active_master_sequence(
            master_seq_path,
            allow_content_browser_selection=bool(allow_content_browser_fallback),
        )
        if not master_seq:
            return False, "请先在顶部下拉框选择或在 Sequencer 中打开当前镜头的母版序列！"

        ep, shot = self.parse_ep_and_shot_from_seq(master_seq)
        master_pkg_path = master_seq.get_path_name().split('.')[0]
        shot_folder = os.path.dirname(master_pkg_path)
        start_f, _, end_f_exc = self.get_exact_timeline_range(master_seq)

        all_existing = self.list_shot_existing_layer_sequences(master_seq, include_missing_expected=False)
        selected_set = {str(k).strip().lower() for k in (selected_layer_keys or []) if str(k).strip()}

        queued_items = []
        for item in all_existing:
            if not item.get("exists_in_ue") or not item.get("seq_obj"):
                continue
            if selected_set:
                lk_low = str(item.get("layer_key", "")).lower()
                sn_low = str(item.get("seq_name", "")).lower()
                if lk_low not in selected_set and sn_low not in selected_set:
                    continue
            queued_items.append((item["seq_obj"], item["preset_key"], item["layer_key"]))

        if not queued_items:
            return False, f"Shot {shot} 中未找到符合选中条件的已有分层序列，请先生成分层后再重新入列。"

        seq_names = [s.get_name() for s, _, _ in queued_items]
        render_out_dir = self.resolve_and_create_publish_render_dir(
            ep,
            shot,
            custom_ue_dir=custom_publish_dir,
            force_new_version=auto_increment_version,
            seq_names_to_clean=seq_names,
            master_seq=master_seq,
            target_version_tag="" if auto_increment_version else target_version_tag,
            allow_prompt=allow_prompt,
        )
        if not render_out_dir:
            return False, f"Shot {shot} 未绑定或未能解析到有效的 publish 输出目录。"

        ensure_mrq_render_finish_monitor_active(render_out_dir)

        presets, _ = self.find_mrq_presets(force_rescan=False, explicit_paths_override=explicit_preset_paths)

        queue = self.mrq_sub.get_queue()
        if preserve_other_shot_layers and selected_set:
            self._remove_only_shot_jobs_from_queue(
                queue,
                ep,
                shot,
                master_seq.get_name(),
                shot_folder,
                only_seq_paths=[s.get_path_name().split('.')[0] for s, _, _ in queued_items],
                only_seq_names=seq_names,
            )
        else:
            self._remove_only_shot_jobs_from_queue(queue, ep, shot, master_seq.get_name(), shot_folder)

        world = unreal.EditorLevelLibrary.get_editor_world()
        world_soft_path = unreal.SoftObjectPath(world.get_path_name())

        # 规范化补渲区间字典的 key（兼容按 layer_key 或 seq_name 查询）
        norm_patch_map = {}
        for pk, segs in (patch_segments_by_layer or {}).items():
            if pk and segs:
                norm_patch_map[str(pk).strip().lower()] = list(segs)

        bound_summary = []
        created_jobs_count = 0
        for seq_obj, default_pk, layer_k in queued_items:
            self.ensure_sequence_camera_cut_bound_to_shot(seq_obj, shot, start_f, end_f_exc)
            if self._sync_existing_layer_sequence_ranges(seq_obj, start_f, end_f_exc):
                try:
                    self.asset_sub.save_asset(seq_obj.get_path_name().split('.')[0], only_if_is_dirty=True)
                except Exception:
                    pass

            final_pk = self.resolve_preset_key_for_sequence(seq_obj.get_name(), default_pk)
            target_preset = presets.get(final_pk)
            p_name = target_preset.get_name() if target_preset else f"未绑定({final_pk})"

            seg_list = norm_patch_map.get(seq_obj.get_name().lower()) or norm_patch_map.get(str(layer_k).lower())
            if seg_list:
                for seg_s, seg_e in seg_list:
                    rng_lbl = f"[{seg_s}]" if int(seg_s) == int(seg_e) else f"[{seg_s}-{seg_e}]"
                    self._enqueue_sequence_job(
                        queue,
                        world_soft_path,
                        seq_obj,
                        target_preset,
                        render_out_dir,
                        playback_range_inc=(int(seg_s), int(seg_e)),
                        job_name_override=f"{seq_obj.get_name()} {rng_lbl}",
                    )
                    created_jobs_count += 1
                    bound_summary.append(f"• {seq_obj.get_name()} {rng_lbl}  ➔  预设: [{p_name}] (Job 级补渲区间)")
            else:
                self._enqueue_sequence_job(
                    queue,
                    world_soft_path,
                    seq_obj,
                    target_preset,
                    render_out_dir,
                    playback_range_inc=None,
                )
                created_jobs_count += 1
                bound_summary.append(f"• {seq_obj.get_name():<22}  ➔  预设: [{p_name}] (Job 级独立覆写)")

        if hasattr(queue, "set_is_dirty"):
            queue.set_is_dirty(False)

        if open_seq_after:
            try:
                reopened_master = self.asset_sub.load_asset(master_pkg_path)
                if self._is_uobject_valid(reopened_master):
                    unreal.LevelSequenceEditorBlueprintLibrary.open_level_sequence(reopened_master)
            except Exception as exc:
                log_warn("RenderLayer", f"重开母版序列提示: {exc}")

            self.sync_content_browser_to_sequences([s for s, _, _ in queued_items], shot_folder=shot_folder)

        total_jobs_in_q = len(queue.get_jobs())
        if target_version_tag and not auto_increment_version:
            ver_mode_str = f"精准回写补渲至指定版本 ({os.path.basename(os.path.dirname(render_out_dir))})"
        elif auto_increment_version:
            ver_mode_str = "自动递增新版本 (若已有图则新建下一版)"
        else:
            ver_mode_str = "直接替换当前版本 (保留现有图片，渲染时直接覆盖)"
        target_v_tag = os.path.basename(os.path.dirname(render_out_dir))
        msg = (
            f"【Shot {shot} 共 {len(queued_items)} 个分层 / {created_jobs_count} 条 MRQ 任务已入列 (队列总计 {total_jobs_in_q} 个任务)】\n\n"
            f"• 目标版本: {target_v_tag}\n"
            f"• 版本策略: {ver_mode_str}\n"
            f"• 输出路径: {render_out_dir}\n"
            f"• 预设模式: 只读模板 + Job 级独立覆写（不修改公共 Preset 资产）\n"
            f"• 自动弹窗: 每个镜头全部分层渲染完成后将自动弹出对应的输出文件夹\n\n" + "\n".join(bound_summary)
        )
        return True, msg

    def execute_layer_split_and_queue(self, render_mode="multi", master_seq_path="",
                                      create_emiss_layer=False, custom_publish_dir="",
                                      auto_increment_version=True, clear_existing_queue=False,
                                      custom_sublevel_map=None, explicit_preset_paths=None,
                                      allow_prompt=True, open_seq_after=True,
                                      allow_content_browser_fallback=True):
        master_seq = self.get_active_master_sequence(
            master_seq_path,
            allow_content_browser_selection=bool(allow_content_browser_fallback),
        )
        if not master_seq:
            return False, "当前未打开任何母版镜头序列！\n请先在窗口顶部的【选择母版镜头 ▾】中选择一个主镜头序列。"

        is_single_mode = str(render_mode).strip().lower().startswith("single") or str(render_mode).strip() == "1"

        ep, shot = self.parse_ep_and_shot_from_seq(master_seq)
        master_pkg_path = master_seq.get_path_name().split('.')[0]
        master_seq_name = master_seq.get_name()
        shot_folder = os.path.dirname(master_pkg_path)

        start_f, end_f_inc, end_f_exc = self.get_exact_timeline_range(master_seq)
        self.hide_alignment_actors_in_game()

        all_levels, cls_lvls, _, _ = self.scan_mounted_and_folder_sublevels()
        if custom_sublevel_map is not None:
            for k, v_list in custom_sublevel_map.items():
                clean_v = [x for x in v_list if self._is_valid_sublevel_name(x) and x in all_levels]
                cls_lvls[k] = clean_v
            self.save_sublevel_mapping_for_current_world(cls_lvls)

        world = unreal.EditorLevelLibrary.get_editor_world()
        persistent_name = world.get_name().lower() if self._is_uobject_valid(world) else ""
        mounted_only = []
        try:
            for lvl in (unreal.EditorLevelUtils.get_levels(world) or []):
                if self._is_uobject_valid(lvl) and self._is_uobject_valid(lvl.get_outer()):
                    sn = lvl.get_outer().get_name()
                    if sn.lower() != persistent_name and self._is_valid_sublevel_name(sn) and sn not in mounted_only:
                        mounted_only.append(sn)
        except Exception as exc:
            log_warn("RenderLayer", f"收集挂载子关卡提示: {exc}")

        user_specified = []
        for v_list in cls_lvls.values():
            for ln in v_list:
                if ln and self._is_valid_sublevel_name(ln) and ln not in user_specified:
                    user_specified.append(ln)

        all_levels = list(dict.fromkeys(mounted_only + user_specified))

        light_lvls_flat = []
        for rk in ["env", "key", "sky", "heightfog", "fill", "fog"]:
            light_lvls_flat.extend(cls_lvls.get(rk, []))
        self.organize_sublevels_in_levels_panel(light_lvls_flat)

        has_any_mapped = any(len(cls_lvls.get(k, [])) > 0 for k in ["scence", "env", "key", "sky", "heightfog", "fill", "fog"])
        if not is_single_mode and not has_any_mapped:
            return False, (
                "检测到当前地图尚未配置任何子关卡映射！\n\n"
                "• 方式 1：在面板第 03 区点击【自动创建并归类灯光/雾】，0.1秒即可完成拆分；\n"
                "• 方式 2：若该场景无需拆分灯光层，请切换为【模式一：单层快速模式】。"
            )

        render_out_dir = self.resolve_and_create_publish_render_dir(
            ep,
            shot,
            custom_ue_dir=custom_publish_dir,
            force_new_version=auto_increment_version,
            seq_names_to_clean=None,
            master_seq=master_seq,
            allow_prompt=allow_prompt,
        )
        if not render_out_dir:
            return False, f"Shot {shot} 未绑定或未能解析到有效的 publish 输出目录。"

        try:
            unreal.LevelSequenceEditorBlueprintLibrary.close_level_sequence()
        except Exception:
            pass

        queue = self.mrq_sub.get_queue()
        if queue:
            if clear_existing_queue:
                queue.delete_all_jobs()
            else:
                self._remove_only_shot_jobs_from_queue(queue, ep, shot, master_seq_name, shot_folder)

        master_seq = self.asset_sub.load_asset(master_pkg_path)
        self.ensure_sequence_camera_cut_bound_to_shot(master_seq, shot, start_f, end_f_exc)

        scence_lvls = cls_lvls["scence"]
        global_mpc = self.get_or_create_global_emiss_mpc()
        cvar_assets_map = self.get_or_create_cvar_presets()
        queued_jobs_info = []

        if is_single_mode:
            for old_sfx in ("env", "key", "sky", "heightfog", "fill", "fog"):
                old_p = f"{shot_folder}/cam{shot}_{old_sfx}"
                if self.asset_sub.does_asset_exist(old_p):
                    self.asset_sub.delete_asset(old_p)

            if create_emiss_layer and global_mpc:
                self.inject_mpc_control_track(master_seq, global_mpc, 0.0, start_f, end_f_exc)
            else:
                self.strip_global_emiss_mpc_track(master_seq)
            self.asset_sub.save_asset(master_pkg_path, only_if_is_dirty=True)

            queued_jobs_info.append((master_seq, "beauty", ["母版全关卡直出"], "master"))

            single_sub_specs = []
            if create_emiss_layer:
                single_sub_specs.append(("emiss", scence_lvls, "beauty", 1.0))
            else:
                old_emiss = f"{shot_folder}/cam{shot}_emiss"
                if self.asset_sub.does_asset_exist(old_emiss):
                    self.asset_sub.delete_asset(old_emiss)

            single_sub_specs.extend([
                ("ID_actor",    scence_lvls, "id_actor",    0.0),
                ("ID_material", scence_lvls, "id_material", 0.0),
            ])

            for suffix, vis_lvls, preset_key, emiss_val in single_sub_specs:
                layer_seq_name = f"cam{shot}_{suffix}"
                layer_seq_path = f"{shot_folder}/{layer_seq_name}"
                if self.asset_sub.does_asset_exist(layer_seq_path):
                    self.asset_sub.delete_asset(layer_seq_path)

                dup_seq = self.asset_sub.duplicate_asset(master_pkg_path, layer_seq_path)
                if not dup_seq:
                    continue
                self.strip_media_and_cvar_tracks(dup_seq)
                self.ensure_sequence_camera_cut_bound_to_shot(dup_seq, shot, start_f, end_f_exc)
                if vis_lvls and all_levels:
                    self.inject_level_visibility_track(dup_seq, vis_lvls, all_levels, start_f, end_f_exc)
                if emiss_val is not None and global_mpc:
                    self.inject_mpc_control_track(dup_seq, global_mpc, emiss_val, start_f, end_f_exc)
                self.asset_sub.save_asset(layer_seq_path, only_if_is_dirty=False)
                queued_jobs_info.append((dup_seq, preset_key, vis_lvls if vis_lvls else ["主关卡默认场景"], suffix))
        else:
            # 切到多层模式时清理单层模式下可能残留在母版的 MPC_Global_Emiss 控制轨道
            self.strip_global_emiss_mpc_track(master_seq)
            self.asset_sub.save_asset(master_pkg_path, only_if_is_dirty=True)
            layer_specs = [
                ("env",  scence_lvls + cls_lvls["env"],  "beauty", 0.0, cvar_assets_map.get("restore")),
                ("key",  scence_lvls + cls_lvls["key"],  "beauty", 0.0, cvar_assets_map.get("restore")),
                ("sky",  cls_lvls["sky"],                "beauty", 0.0, cvar_assets_map.get("restore")),
                ("fill", scence_lvls + cls_lvls["fill"], "beauty", 0.0, cvar_assets_map.get("restore")),
            ]

            if create_emiss_layer:
                layer_specs.append(("emiss", scence_lvls, "beauty", 1.0, cvar_assets_map.get("restore")))
            else:
                old_emiss = f"{shot_folder}/cam{shot}_emiss"
                if self.asset_sub.does_asset_exist(old_emiss):
                    self.asset_sub.delete_asset(old_emiss)

            layer_specs.extend([
                ("heightfog",   scence_lvls + cls_lvls["heightfog"] + cls_lvls["key"] + cls_lvls["env"], "beauty",      0.0, cvar_assets_map.get("heightfog")),
                ("fog",         scence_lvls + cls_lvls["fog"] + cls_lvls["key"] + cls_lvls["env"],       "beauty",      0.0, cvar_assets_map.get("fog")),
                ("ID_actor",    scence_lvls,                                                             "id_actor",    0.0, cvar_assets_map.get("restore")),
                ("ID_material", scence_lvls,                                                             "id_material", 0.0, cvar_assets_map.get("restore")),
            ])

            for suffix, vis_lvls, preset_key, emiss_val, cvar_asset_obj in layer_specs:
                layer_seq_name = f"cam{shot}_{suffix}"
                layer_seq_path = f"{shot_folder}/{layer_seq_name}"

                if self.asset_sub.does_asset_exist(layer_seq_path):
                    self.asset_sub.delete_asset(layer_seq_path)

                dup_seq = self.asset_sub.duplicate_asset(master_pkg_path, layer_seq_path)
                if not dup_seq:
                    continue

                self.strip_media_and_cvar_tracks(dup_seq)
                self.ensure_sequence_camera_cut_bound_to_shot(dup_seq, shot, start_f, end_f_exc)
                self.inject_level_visibility_track(dup_seq, vis_lvls, all_levels, start_f, end_f_exc)

                if emiss_val is not None and global_mpc:
                    self.inject_mpc_control_track(dup_seq, global_mpc, emiss_val, start_f, end_f_exc)

                if cvar_asset_obj:
                    self.inject_sequencer_cvar_track(dup_seq, cvar_asset_obj, start_f, end_f_exc)

                self.asset_sub.save_asset(layer_seq_path, only_if_is_dirty=False)
                queued_jobs_info.append((dup_seq, preset_key, vis_lvls, suffix))

        ensure_mrq_render_finish_monitor_active(render_out_dir)

        presets, _ = self.find_mrq_presets(force_rescan=False, explicit_paths_override=explicit_preset_paths)

        queue = self.mrq_sub.get_queue()
        if clear_existing_queue:
            queue.delete_all_jobs()
        else:
            self._remove_only_shot_jobs_from_queue(queue, ep, shot, master_seq_name, shot_folder)

        world = unreal.EditorLevelLibrary.get_editor_world()
        world_soft_path = unreal.SoftObjectPath(world.get_path_name())

        summary_lines = []
        for seq_obj, default_pk, lvls, _ in queued_jobs_info:
            final_pk = self.resolve_preset_key_for_sequence(seq_obj.get_name(), default_pk)
            target_preset = presets.get(final_pk)
            self._enqueue_sequence_job(
                queue,
                world_soft_path,
                seq_obj,
                target_preset,
                render_out_dir,
                playback_range_inc=None,
            )

            p_name = target_preset.get_name() if target_preset else f"未绑定({final_pk})"
            summary_lines.append(f"• {seq_obj.get_name():<22}  ➔  预设: [{p_name:<26}]  |  显示关卡: {lvls}")

        if hasattr(queue, "set_is_dirty"):
            queue.set_is_dirty(False)

        if open_seq_after:
            try:
                reopened_master = self.asset_sub.load_asset(master_pkg_path)
                if self._is_uobject_valid(reopened_master):
                    unreal.LevelSequenceEditorBlueprintLibrary.open_level_sequence(reopened_master)
            except Exception as exc:
                log_warn("RenderLayer", f"重开母版序列提示: {exc}")

            self.sync_content_browser_to_sequences([s for s, _, _, _ in queued_jobs_info], shot_folder=shot_folder)

        total_jobs_in_q = len(queue.get_jobs())
        target_v_tag = os.path.basename(os.path.dirname(render_out_dir))
        ver_mode_str = f"自动递增新版本 (目标: {target_v_tag})" if auto_increment_version else f"直接替换当前版本 (目标: {target_v_tag})"
        msg = (
            f"【Shot {shot} 场景分层与 MRQ 渲染队列已就绪（队列当前总计 {total_jobs_in_q} 个任务）】\n\n"
            f"• 时间线帧区间: {start_f:04d} ~ {end_f_inc:04d} (共 {end_f_inc - start_f + 1} 帧)\n"
            f"• 内容浏览器定位: 已自动跳转并高亮 {shot_folder}\n"
            f"• 雾气与保底预设: CVar_HeightFog_Only / CVar_EasyFog_Only / CVar_Default_Restore (均严格只含 4 个 ShowFlag 参数)\n"
            f"• 输出版本策略: {ver_mode_str}\n"
            f"• 预设模式: 只读模板 + Job 级独立覆写（不修改公共 Preset 资产）\n"
            f"• 渲染输出目录: {render_out_dir}\n"
            f"• 自动弹窗状态: 已开启 (每个镜头全部分层渲染完成后将自动弹出对应文件夹)\n\n"
            f"【本次入列序列与绑定预设核对 (共 {len(queued_jobs_info)} 层)】\n" + "\n".join(summary_lines)
        )
        return True, msg

    def resolve_batch_shot_ue_root(self, seq_obj, template_ue_dir=""):
        """
        为批量流水线安全解析单个镜头的 ue 输出根目录：
        1. 优先读取该镜头自身的绑定或相机联动推导结果（不覆写已绑镜头）；
        2. 若未绑定且提供了包含 /epXX/shot/ue 模式的模板路径，按该镜头的 EP/Shot 替换推导。
        """
        if not self._is_uobject_valid(seq_obj):
            return ""
        ep, shot = self.parse_ep_and_shot_from_seq(seq_obj)
        own_root = self.detect_linked_ue_output_root(ep, shot, master_seq=seq_obj)
        if own_root:
            return own_root

        clean_tpl = self._strip_publish_or_version_suffix(template_ue_dir) if template_ue_dir else ""
        if clean_tpl and re.search(r'/ep\d+/\d{3,5}/ue$', clean_tpl, re.IGNORECASE):
            return self._normalize_custom_ue_dir_for_shot(clean_tpl, ep, shot)
        return ""

    def execute_batch_layer_split_and_queue(
        self,
        master_seq_paths,
        render_mode="multi",
        create_emiss_layer=False,
        template_publish_dir="",
        auto_increment_version=True,
        requeue_only=False,
        clear_existing_queue_first=False,
        custom_sublevel_map=None,
        explicit_preset_paths=None,
        progress_cb=None,
    ):
        """
        多镜头批量分层裂变与 MRQ 入列调度：
        - 逐镜头自动解析专属输出目录（缺失时不阻塞弹窗，安全跳过并列入汇总）；
        - 按镜头隔离清理与写入 Job（Job 级独立覆写，不污染公共 Preset）；
        - 完成后自动恢复批处理前的母版序列与同步 Content Browser。
        """
        clean_paths = [str(p).strip().split('.')[0] for p in (master_seq_paths or []) if str(p).strip()]
        # 去重保持顺序
        clean_paths = list(dict.fromkeys(clean_paths))
        if not clean_paths:
            return False, "请至少勾选一个需要批量处理的母版镜头序列！"

        orig_active_seq = None
        orig_seq_pkg = ""
        try:
            orig_active_seq = unreal.LevelSequenceEditorBlueprintLibrary.get_current_level_sequence()
            if self._is_uobject_valid(orig_active_seq):
                orig_seq_pkg = orig_active_seq.get_path_name().split('.')[0]
        except Exception:
            orig_active_seq = None

        if clear_existing_queue_first:
            try:
                q = self.mrq_sub.get_queue()
                if q:
                    q.delete_all_jobs()
            except Exception as exc:
                log_warn("RenderLayer", f"批量初始化清空队列提示: {exc}")

        total = len(clean_paths)
        ok_items = []
        fail_items = []
        created_seq_objs = []

        for idx, seq_pkg in enumerate(clean_paths, start=1):
            seq_name = os.path.basename(seq_pkg)
            seq_obj = None
            try:
                if self.asset_sub.does_asset_exist(seq_pkg):
                    seq_obj = self.asset_sub.load_asset(seq_pkg)
            except Exception as exc:
                log_warn("RenderLayer", f"加载批量序列异常 ({seq_pkg}): {exc}")

            if not self._is_uobject_valid(seq_obj):
                err_s = "序列资产不存在或无效"
                fail_items.append((seq_name, err_s))
                if callable(progress_cb):
                    try:
                        progress_cb(idx, total, seq_name, False, err_s)
                    except Exception:
                        pass
                continue

            shot_ue_root = self.resolve_batch_shot_ue_root(seq_obj, template_ue_dir=template_publish_dir)
            if not shot_ue_root:
                ep, shot = self.parse_ep_and_shot_from_seq(seq_obj)
                err_s = f"{ep} Shot {shot} 尚未绑定输出路径（且无法由模板推导），已跳过"
                fail_items.append((seq_name, err_s))
                if callable(progress_cb):
                    try:
                        progress_cb(idx, total, seq_name, False, err_s)
                    except Exception:
                        pass
                continue

            try:
                if requeue_only:
                    ok, detail = self.requeue_existing_sequences(
                        master_seq_path=seq_pkg,
                        custom_publish_dir=shot_ue_root,
                        auto_increment_version=bool(auto_increment_version),
                        explicit_preset_paths=explicit_preset_paths,
                        allow_prompt=False,
                        open_seq_after=False,
                    )
                else:
                    ok, detail = self.execute_layer_split_and_queue(
                        render_mode=render_mode,
                        master_seq_path=seq_pkg,
                        create_emiss_layer=bool(create_emiss_layer),
                        custom_publish_dir=shot_ue_root,
                        auto_increment_version=bool(auto_increment_version),
                        clear_existing_queue=False,
                        custom_sublevel_map=custom_sublevel_map,
                        explicit_preset_paths=explicit_preset_paths,
                        allow_prompt=False,
                        open_seq_after=False,
                    )
            except Exception as exc:
                ok, detail = False, f"执行异常: {exc}"

            if ok:
                # 提取输出路径与版本行作为精简摘要
                first_line = str(detail).splitlines()[0] if detail else "已入列"
                out_m = re.search(r'•\s*(?:渲染)?输出路径:\s*(.+)', str(detail))
                out_note = out_m.group(1).strip() if out_m else shot_ue_root
                ok_items.append((seq_name, f"{first_line} | {out_note}"))
                created_seq_objs.append(seq_obj)
            else:
                first_err = str(detail).splitlines()[0] if detail else "失败"
                fail_items.append((seq_name, first_err))

            if callable(progress_cb):
                try:
                    progress_cb(idx, total, seq_name, ok, ok_items[-1][1] if ok else fail_items[-1][1])
                except Exception:
                    pass

        # 恢复原先活跃母版序列
        restore_pkg = orig_seq_pkg or (clean_paths[-1] if ok_items else "")
        if restore_pkg:
            try:
                restore_obj = self.asset_sub.load_asset(restore_pkg)
                if self._is_uobject_valid(restore_obj):
                    unreal.LevelSequenceEditorBlueprintLibrary.open_level_sequence(restore_obj)
            except Exception as exc:
                log_warn("RenderLayer", f"批量后恢复活跃序列提示: {exc}")

        if created_seq_objs:
            self.sync_content_browser_to_sequences(created_seq_objs)

        total_jobs_in_q = 0
        try:
            q = self.mrq_sub.get_queue()
            total_jobs_in_q = len(q.get_jobs()) if q else 0
        except Exception:
            pass

        action_label = "已有分层批量重入列" if requeue_only else "批量分层并入列"
        lines = [
            f"【{action_label} 完成：成功 {len(ok_items)} / {total} 个镜头（MRQ 队列当前总计 {total_jobs_in_q} 个任务）】",
            f"• 预设模式: 只读模板 + Job 级独立覆写（不修改公共 Preset 资产）",
            f"• 版本策略: {'自动递增新版本' if auto_increment_version else '直接替换当前版本'}",
        ]
        if ok_items:
            lines.append("\n【已成功入列镜头】")
            for sn, note in ok_items:
                lines.append(f"✓ {sn}: {note}")
        if fail_items:
            lines.append("\n【跳过或失败镜头】")
            for sn, err in fail_items:
                lines.append(f"✖ {sn}: {err}")

        return (len(ok_items) > 0), "\n".join(lines)


# =========================================================================
# 面板辅助窗口：消息提示 & 非阻塞异步重新入列策略 / 审计补渲 / 批量入列弹窗
# =========================================================================
def _cleanup_existing_singleton_window():
    """仅隐藏休眠渲染分层面板并注销统一调度入口，绝不调用 .destroy()"""
    tk_ui_kit.close_active_dropdown_popup()
    tk_ui_kit.deactivate_panel("render_layer")

    for attr in ("_LL_RENDER_GUIDE_WIN", "_LL_RENDER_STRATEGY_WIN", "_LL_RENDER_AUDIT_WIN", "_LL_RENDER_BATCH_WIN"):
        old_sub = getattr(sys, attr, None)
        setattr(sys, attr, None)
        if old_sub is not None:
            tk_ui_kit.retire_tk_window_safely(old_sub)

    old_win = getattr(sys, "_LL_RENDER_TK_WIN", None)
    if old_win is not None:
        try:
            if old_win.winfo_exists():
                old_win.withdraw()
        except Exception:
            sys._LL_RENDER_TK_WIN = None


def _PopupToplevelMessage(parent_win, title_str, body_str, on_close_cb=None):
    tk_ui_kit.popup_toplevel_message(parent_win, title_str, body_str, on_close_cb=on_close_cb)


def _open_requeue_version_strategy_popup(parent_win, version_info, on_choose_cb):
    """
    纯异步非阻塞版本策略选择弹窗（彻底消除 while parent_win.update() 阻塞循环）：
    点击任意按钮立即隐藏窗口并通过 defer_tk_action 在下一帧顶层执行回调。
    """
    import tkinter as tk

    old_dlg = getattr(sys, "_LL_RENDER_STRATEGY_WIN", None)
    sys._LL_RENDER_STRATEGY_WIN = None
    if old_dlg is not None:
        tk_ui_kit.retire_tk_window_safely(old_dlg)

    C_BG_MAIN      = "#0E1015"
    C_CARD_BG      = "#161A22"
    C_CARD_HEADER  = "#1C212B"
    C_CARD_BORDER  = "#2B3240"
    C_TEXT_MAIN    = "#F1F5F9"
    C_TEXT_SUB     = "#94A3B8"
    C_TEXT_MUTED   = "#64748B"
    C_ACCENT_BLUE  = "#0A84FF"
    C_ACCENT_GREEN = "#10B981"
    C_ACCENT_AMBER = "#F59E0B"

    cur_v = (version_info or {}).get("current_ver", "")
    next_v = (version_info or {}).get("next_inc_ver", "v001")
    rep_v = (version_info or {}).get("replace_ver", "v001")
    img_cnt = int((version_info or {}).get("image_count", 0) or 0)

    if cur_v:
        cur_summary = f"• 当前已有版本：已检测到 {cur_v} (共 {img_cnt} 张渲染图)，递增将新建 {next_v}，替换将覆盖 {rep_v}\n"
        inc_btn_txt = f"● 自动递增新版本 (新建 {next_v})"
        rep_btn_txt = f"● 直接替换当前版本 (覆盖 {rep_v})"
    else:
        cur_summary = "• 当前已有版本：暂未检测到已渲染图片，本次将从 v001 开始输出\n"
        inc_btn_txt = "● 自动递增新版本 (写入 v001)"
        rep_btn_txt = "● 直接替换当前版本 (写入 v001)"

    dlg = tk.Toplevel(parent_win, bg=C_BG_MAIN)
    dlg.withdraw()
    try:
        dlg.attributes("-alpha", 0.0)
    except Exception:
        pass
    tk_ui_kit.set_win32_window_cloaked(dlg, True)
    sys._LL_RENDER_STRATEGY_WIN = dlg
    dlg.title("选择重新入列的输出版本策略")
    dlg.configure(bg=C_BG_MAIN)
    dlg.attributes("-topmost", True)
    dlg.transient(parent_win)
    dlg.resizable(False, False)

    card = tk.Frame(
        dlg, bg=C_CARD_BG,
        highlightbackground=C_CARD_BORDER, highlightcolor=C_CARD_BORDER, highlightthickness=1,
    )
    card.pack(fill="both", expand=True, padx=14, pady=14)
    tk.Frame(card, bg=C_ACCENT_AMBER, height=2).pack(fill="x")

    hdr = tk.Frame(card, bg=C_CARD_HEADER, padx=16, pady=9)
    hdr.pack(fill="x")
    tk.Frame(hdr, bg=C_ACCENT_AMBER, width=3, height=14).pack(side="left", padx=(0, 8))
    tk.Label(
        hdr, text="版本控制策略  |  请选择【仅将已有分层重新加入 MRQ】的输出方式",
        justify="left", anchor="w", fg=C_TEXT_MAIN, bg=C_CARD_HEADER,
        font=("Microsoft YaHei UI", 9, "bold"),
    ).pack(side="left")
    tk.Label(
        hdr, text="VERSION STRATEGY", fg=C_TEXT_MUTED, bg=C_CARD_HEADER,
        font=("Consolas", 8),
    ).pack(side="right")
    tk.Frame(card, bg=C_CARD_BORDER, height=1).pack(fill="x")

    body = tk.Frame(card, bg=C_CARD_BG, padx=20, pady=16)
    body.pack(fill="both", expand=True)

    info_box = tk.Frame(
        body, bg="#11141B",
        highlightbackground="#222834", highlightcolor="#222834", highlightthickness=1,
        padx=14, pady=12,
    )
    info_box.pack(fill="x", pady=(0, 16))
    tk.Label(
        info_box,
        text=(
            cur_summary
            + "• 自动递增版本：若当前版本目录已有渲染图，自动递增新建下一版（若无图则复用首个空版本）\n"
            + "• 替换当前版本：不删除已有渲染图素材，直接锁定当前最新版本目录，渲染时由 UE 直接覆盖\n"
            + "• 多镜头队列隔离：自动保留队列中已添加的其他镜头，各镜头输出路径独立互不覆盖"
        ),
        justify="left", anchor="w", fg=C_TEXT_SUB, bg="#11141B",
        font=("Microsoft YaHei UI", 9),
    ).pack(anchor="w")

    btn_row = tk.Frame(body, bg=C_CARD_BG)
    btn_row.pack(fill="x")

    def _choose(val):
        if getattr(sys, "_LL_RENDER_STRATEGY_WIN", None) is dlg:
            sys._LL_RENDER_STRATEGY_WIN = None
        tk_ui_kit.retire_tk_window_safely(dlg)
        if val is not None and callable(on_choose_cb):
            tk_ui_kit.defer_tk_action(lambda v=val: on_choose_cb(v))

    btn_inc = tk.Button(
        btn_row, text=inc_btn_txt, command=lambda: _choose(True),
        bg="#0D9468", fg="#FFFFFF", activebackground=C_ACCENT_GREEN, activeforeground="#FFFFFF",
        font=("Microsoft YaHei UI", 9, "bold"), relief="flat", bd=0, highlightthickness=0, padx=16, pady=8, cursor="hand2",
    )
    btn_inc.pack(side="left", padx=(0, 8))
    tk_ui_kit.bind_hover(btn_inc, "#0D9468", C_ACCENT_GREEN)

    btn_rep = tk.Button(
        btn_row, text=rep_btn_txt, command=lambda: _choose(False),
        bg=C_ACCENT_BLUE, fg="#FFFFFF", activebackground="#2592FF", activeforeground="#FFFFFF",
        font=("Microsoft YaHei UI", 9, "bold"), relief="flat", bd=0, highlightthickness=0, padx=16, pady=8, cursor="hand2",
    )
    btn_rep.pack(side="left", padx=(0, 8))
    tk_ui_kit.bind_hover(btn_rep, C_ACCENT_BLUE, "#2592FF")

    btn_cancel = tk.Button(
        btn_row, text="取消", command=lambda: _choose(None),
        bg="#222733", fg=C_TEXT_SUB, activebackground="#2E3545", activeforeground="#FFFFFF",
        font=("Microsoft YaHei UI", 9), relief="flat", bd=0, highlightthickness=0, padx=16, pady=8, cursor="hand2",
    )
    btn_cancel.pack(side="right")
    tk_ui_kit.bind_hover(btn_cancel, "#222733", "#2E3545", C_TEXT_SUB, "#FFFFFF")

    dlg.update_idletasks()
    w = max(620, dlg.winfo_reqwidth() + 24)
    h = dlg.winfo_reqheight() + 14
    sw = dlg.winfo_screenwidth()
    sh = dlg.winfo_screenheight()
    dlg.geometry(f"{w}x{h}+{int((sw - w) / 2)}+{int((sh - h) / 2)}")

    dlg.deiconify()
    tk_ui_kit.enable_windows_dark_titlebar_and_pure_icon(dlg, set_icon=True, icon_cache_attr="_LL_RENDER_ICON_REF")
    dlg.update_idletasks()
    dlg.update()
    tk_ui_kit.set_win32_window_cloaked(dlg, False)
    try:
        dlg.attributes("-alpha", 1.0)
    except Exception:
        pass
    dlg.lift()
    dlg.focus_force()
    dlg.protocol("WM_DELETE_WINDOW", lambda: _choose(None))
    dlg.bind("<Escape>", lambda e: _choose(None))


def _create_scrollable_dark_list(parent, bg_col="#11141B", border_col="#252C3A", height_px=270):
    """创建统一 Dark Slate 风格可滚动容器，安全管理鼠标滚轮焦点隔离"""
    import tkinter as tk

    outer = tk.Frame(
        parent, bg=bg_col,
        highlightbackground=border_col, highlightcolor=border_col, highlightthickness=1,
        height=height_px,
    )
    outer.pack(fill="both", expand=True)
    outer.pack_propagate(False)

    cv = tk.Canvas(outer, bg=bg_col, highlightthickness=0, bd=0)
    sb = tk.Scrollbar(outer, orient="vertical", command=cv.yview)
    cv.configure(yscrollcommand=sb.set)
    sb.pack(side="right", fill="y")
    cv.pack(side="left", fill="both", expand=True)

    inner = tk.Frame(cv, bg=bg_col, padx=6, pady=6)
    win_id = cv.create_window((0, 0), window=inner, anchor="nw")

    def _on_inner_cfg(e):
        try:
            cv.configure(scrollregion=cv.bbox("all"))
        except Exception:
            pass

    def _on_cv_cfg(e):
        try:
            cv.itemconfigure(win_id, width=max(100, e.width))
        except Exception:
            pass

    def _on_wheel(e):
        try:
            delta = int(-1 * (e.delta / 120)) if e.delta else 0
            if delta:
                cv.yview_scroll(delta, "units")
        except Exception:
            pass

    inner.bind("<Configure>", _on_inner_cfg)
    cv.bind("<Configure>", _on_cv_cfg)
    cv.bind("<Enter>", lambda e: cv.bind_all("<MouseWheel>", _on_wheel))
    cv.bind("<Leave>", lambda e: cv.unbind_all("<MouseWheel>"))
    return outer, inner, cv


def _create_slate_row_checkbox(rf, var):
    """创建高对比度纯色块 Slate 行复选框，避免 Windows 深黑框内默认黑对勾不可见。"""
    import tkinter as tk

    return tk.Checkbutton(
        rf,
        text=" ",
        variable=var,
        indicatoron=False,
        width=2,
        fg="#FFFFFF",
        disabledforeground="#4B5563",
        bg="#0B0D12",
        activebackground="#1E293B",
        activeforeground="#FFFFFF",
        selectcolor="#0D9468",
        highlightthickness=1,
        highlightbackground="#4B5970",
        highlightcolor="#34D399",
        relief="flat",
        bd=0,
        padx=0,
        pady=0,
        font=("Consolas", 9, "bold"),
        cursor="hand2",
    )


def _sync_slate_row_visual(rf, cb, var, label_widgets, zebra_bg, can_select=True):
    """统一同步复选框符号、边框、填充色以及整行选中态背景高亮。"""
    try:
        checked = bool(var.get()) and bool(can_select)
    except Exception:
        checked = False

    row_bg = "#16263A" if checked else zebra_bg
    try:
        rf.config(bg=row_bg)
    except Exception:
        pass
    for lbl in label_widgets:
        try:
            lbl.config(bg=row_bg)
        except Exception:
            pass

    if not can_select:
        cb_bg = "#0E1117"
        cb_sel = "#0E1117"
        cb_fg = "#4B5563"
        cb_bd = "#252D3D"
        cb_text = "-"
        cb_state = "disabled"
        cb_cursor = "arrow"
    elif checked:
        cb_bg = "#0D9468"
        cb_sel = "#0D9468"
        cb_fg = "#FFFFFF"
        cb_bd = "#34D399"
        cb_text = "✓"
        cb_state = "normal"
        cb_cursor = "hand2"
    else:
        cb_bg = "#0B0D12"
        cb_sel = "#0D9468"
        cb_fg = "#CBD5E1"
        cb_bd = "#4B5970"
        cb_text = " "
        cb_state = "normal"
        cb_cursor = "hand2"

    try:
        cb.config(
            text=cb_text,
            bg=cb_bg,
            selectcolor=cb_sel,
            fg=cb_fg,
            activebackground="#10B981" if checked else "#1E293B",
            activeforeground="#FFFFFF",
            highlightbackground=cb_bd,
            highlightcolor="#34D399" if can_select else cb_bd,
            state=cb_state,
            cursor=cb_cursor,
        )
    except Exception:
        pass


def _bind_row_click_toggle(rf, label_widgets, var, can_select_fn=None):
    """点击行空白区或列文字时同步切换勾选（严禁绑定 cb 自身以防与原生切换抵消）。"""
    def _on_row_click(_event=None):
        if can_select_fn is not None and not can_select_fn():
            return
        try:
            var.set(not bool(var.get()))
        except Exception:
            pass

    rf.bind("<Button-1>", _on_row_click, add="+")
    for lbl in label_widgets:
        lbl.bind("<Button-1>", _on_row_click, add="+")


def _compact_path_for_badge(path_str, max_len=92):
    """超长磁盘路径保持首尾关键层级完整，防止撑破弹窗导致按钮被挤压遮挡"""
    s = str(path_str or "")
    if len(s) <= max_len:
        return s
    head_len = 26
    tail_len = max(20, max_len - head_len - 3)
    return f"{s[:head_len]}...{s[-tail_len:]}"


def _show_cloaked_subdialog(dlg, min_w=780, min_h=460, parent_win=None):
    """统一离屏布局与零白闪显形（支持安全防遮挡边界与窗口缩放）"""
    try:
        dlg.resizable(True, True)
    except Exception:
        pass
    dlg.update_idletasks()
    sw = dlg.winfo_screenwidth()
    sh = dlg.winfo_screenheight()
    max_w = max(680, sw - 40)
    max_h = max(500, sh - 60)
    w = min(max(min_w, dlg.winfo_reqwidth() + 28), max_w)
    h = min(max(min_h, dlg.winfo_reqheight() + 26), max_h)
    try:
        dlg.minsize(min(min_w, max_w), min(min_h, max_h))
    except Exception:
        pass
    dlg.geometry(f"{w}x{h}+{max(10, int((sw - w) / 2))}+{max(10, int((sh - h) / 2))}")

    dlg.deiconify()
    tk_ui_kit.enable_windows_dark_titlebar_and_pure_icon(dlg, set_icon=True, icon_cache_attr="_LL_RENDER_ICON_REF")
    dlg.update_idletasks()
    dlg.update()
    tk_ui_kit.set_win32_window_cloaked(dlg, False)
    try:
        dlg.attributes("-alpha", 1.0)
    except Exception:
        pass
    dlg.lift()
    dlg.focus_force()


def _open_layer_audit_and_patch_dialog(
    parent_win,
    pipe,
    master_seq,
    custom_ue_dir="",
    expected_mode="multi",
    include_emiss=False,
    preset_paths_getter=None,
    on_done_cb=None,
):
    """
    分层缺帧体检与单层定向补渲中心（纯异步非阻塞 · 防遮挡 Studio Pro 排版）：
    - 采用底部先锚定 (Bottom-First) + 顶部双层控制条 + 7 列像素级 Grid 对齐，彻底杜绝遮挡与错位；
    - 采用行控件池复用 + pack_forget() 清理，彻底消灭重扫描/切版本时界面叠行与残留；
    - 使用三态磁盘可达性探测，区分“目录尚未新建”与真正“磁盘离线/超时”。
    """
    import tkinter as tk

    old_dlg = getattr(sys, "_LL_RENDER_AUDIT_WIN", None)
    sys._LL_RENDER_AUDIT_WIN = None
    if old_dlg is not None:
        tk_ui_kit.retire_tk_window_safely(old_dlg)

    if not pipe._is_uobject_valid(master_seq):
        _PopupToplevelMessage(parent_win, "缺帧体检提示", "请先在面板顶部选择或打开一个有效的母版镜头序列！")
        return

    C_BG_MAIN      = "#0E1015"
    C_CARD_BG      = "#161A22"
    C_CARD_HEADER  = "#1C212B"
    C_CARD_BORDER  = "#2B3240"
    C_SUBBAR_BG    = "#12151C"
    C_TEXT_MAIN    = "#F1F5F9"
    C_TEXT_SUB     = "#94A3B8"
    C_TEXT_MUTED   = "#64748B"
    C_ACCENT_BLUE  = "#0A84FF"
    C_ACCENT_CYAN  = "#38BDF8"
    C_ACCENT_GREEN = "#10B981"
    C_ACCENT_AMBER = "#F59E0B"
    C_ACCENT_RED   = "#EF4444"
    C_BTN_DARK     = "#212631"
    C_BTN_HOVER    = "#2C3342"

    ep, shot = pipe.parse_ep_and_shot_from_seq(master_seq)
    master_pkg_path = master_seq.get_path_name().split('.')[0]
    master_seq_name = master_seq.get_name()
    shot_folder_low = os.path.dirname(master_pkg_path).lower().rstrip('/')
    start_f, end_f_inc, _ = pipe.get_exact_timeline_range(master_seq)
    expected_layers = pipe.list_shot_existing_layer_sequences(
        master_seq,
        include_missing_expected=True,
        expected_mode=expected_mode,
        include_emiss=include_emiss,
    )
    ue_root_ref = [""]
    if custom_ue_dir and str(custom_ue_dir).strip():
        ue_root_ref[0] = pipe._normalize_custom_ue_dir_for_shot(custom_ue_dir, ep, shot)
    if not ue_root_ref[0]:
        ue_root_ref[0] = pipe.detect_linked_ue_output_root(ep, shot, master_seq=master_seq)

    def _collect_shot_queue_counts():
        """主线程读取当前 MRQ 队列，统计各序列已入列任务数"""
        counts = {}
        total_for_shot = 0
        try:
            q = pipe.mrq_sub.get_queue()
            if not q:
                return counts, total_for_shot
            for j in list(q.get_jobs()):
                try:
                    j_name = str(j.job_name).strip().lower()
                    seq_str = str(j.sequence.asset_path_name if hasattr(j.sequence, "asset_path_name") else j.sequence).lower()
                    seq_pkg = seq_str.split('.')[0]
                    seq_short = os.path.basename(seq_pkg)
                    is_shot_job = (
                        ue_helpers.matches_cam_shot_token(j_name, shot)
                        or ue_helpers.matches_cam_shot_token(seq_str, shot)
                        or (shot_folder_low and (shot_folder_low + "/") in seq_str)
                        or (master_seq_name.lower() == seq_short)
                    )
                    if is_shot_job:
                        total_for_shot += 1
                    key = seq_short or j_name.split(" ")[0]
                    if key:
                        counts[key] = counts.get(key, 0) + 1
                except Exception:
                    pass
        except Exception as exc:
            log_warn("RenderLayer", f"统计队列状态提示: {exc}")
        return counts, total_for_shot

    dlg = tk.Toplevel(parent_win, bg=C_BG_MAIN)
    dlg.withdraw()
    try:
        dlg.attributes("-alpha", 0.0)
    except Exception:
        pass
    tk_ui_kit.set_win32_window_cloaked(dlg, True)
    sys._LL_RENDER_AUDIT_WIN = dlg
    dlg.title(f"分层缺帧体检与单层补渲  —  {master_seq_name} ({ep} Shot {shot})")
    dlg.configure(bg=C_BG_MAIN)
    dlg.attributes("-topmost", True)
    dlg.transient(parent_win)
    tk_ui_kit.bind_dialog_dismiss_dropdown(dlg)

    card = tk.Frame(dlg, bg=C_CARD_BG, highlightbackground=C_CARD_BORDER, highlightcolor=C_CARD_BORDER, highlightthickness=1)
    card.pack(fill="both", expand=True, padx=14, pady=12)
    tk.Frame(card, bg=C_ACCENT_AMBER, height=2).pack(fill="x")

    hdr = tk.Frame(card, bg=C_CARD_HEADER, padx=16, pady=10)
    hdr.pack(fill="x")
    tk.Frame(hdr, bg=C_ACCENT_AMBER, width=3, height=16).pack(side="left", padx=(0, 8))
    tk.Label(
        hdr, text="AUDIT", fg="#0E1015", bg=C_ACCENT_AMBER,
        font=("Consolas", 8, "bold"), padx=6, pady=1,
    ).pack(side="left", padx=(0, 8))
    tk.Label(
        hdr, text=f"分层缺帧体检与单层补渲  |  {master_seq_name}  ({start_f or '?'}~{end_f_inc or '?'})",
        fg=C_TEXT_MAIN, bg=C_CARD_HEADER, font=("Microsoft YaHei UI", 10, "bold"),
    ).pack(side="left")
    lbl_summary = tk.Label(
        hdr, text="● 正在初始化...", fg=C_ACCENT_CYAN, bg="#131924",
        highlightbackground="#263144", highlightthickness=1,
        font=("Microsoft YaHei UI", 9, "bold"), padx=10, pady=2,
    )
    lbl_summary.pack(side="right")
    tk.Frame(card, bg=C_CARD_BORDER, height=1).pack(fill="x")

    body = tk.Frame(card, bg=C_CARD_BG, padx=16, pady=12)
    body.pack(fill="both", expand=True)

    # =====================================================================
    # 1. 顶部双行独立工具卡片（动作区与长路径隔离，永不挤压遮挡右侧按钮）
    # =====================================================================
    top_panel = tk.Frame(body, bg=C_SUBBAR_BG, highlightbackground="#232A38", highlightthickness=1, padx=12, pady=8)
    top_panel.pack(side="top", fill="x", pady=(0, 8))

    ctrl_bar = tk.Frame(top_panel, bg=C_SUBBAR_BG)
    ctrl_bar.pack(fill="x")

    # 右侧操作按钮先行 pack，确保最稳固
    btn_rescan = tk.Button(
        ctrl_bar, text="↻ 重新扫描", bg="#13314A", fg="#FFFFFF",
        activebackground="#1D4E75", activeforeground="#FFFFFF",
        relief="flat", bd=0, highlightbackground="#29608E", highlightthickness=1,
        font=("Microsoft YaHei UI", 8, "bold"), padx=12, pady=3, cursor="hand2",
    )
    btn_rescan.pack(side="right", padx=(6, 0))
    tk_ui_kit.bind_hover(btn_rescan, "#13314A", "#1D4E75", "#FFFFFF", "#FFFFFF")

    btn_pick_dir = tk.Button(
        ctrl_bar, text="切换目录...", bg=C_BTN_DARK, fg=C_TEXT_MAIN,
        activebackground=C_BTN_HOVER, activeforeground="#FFFFFF",
        relief="flat", bd=0, highlightbackground="#2F3748", highlightthickness=1,
        font=("Microsoft YaHei UI", 8), padx=10, pady=3, cursor="hand2",
    )
    btn_pick_dir.pack(side="right")
    tk_ui_kit.bind_hover(btn_pick_dir, C_BTN_DARK, C_BTN_HOVER, C_TEXT_MAIN, "#FFFFFF")

    tk.Label(ctrl_bar, text="检查版本:", fg=C_TEXT_SUB, bg=C_SUBBAR_BG, font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
    target_ver_var = tk.StringVar(master=dlg, value="")
    ver_menu_ref = [None]
    mb_ver, ver_menu, lbl_ver_btn = tk_ui_kit.create_slate_dropdown_button(
        ctrl_bar, "检测中 ▾", dlg, style="primary", padx=10, pady=2, return_label=True
    )
    ver_menu_ref[0] = ver_menu
    mb_ver.pack(side="left", padx=(6, 12))

    lbl_q_overview = tk.Label(
        ctrl_bar, text="MRQ队列本镜头: 0 条", fg=C_ACCENT_CYAN, bg="#0E1723",
        highlightbackground="#1F334D", highlightthickness=1,
        font=("Microsoft YaHei UI", 8, "bold"), padx=8, pady=2,
    )
    lbl_q_overview.pack(side="left")

    tk.Frame(top_panel, bg="#1F2533", height=1).pack(fill="x", pady=(7, 6))

    dir_bar = tk.Frame(top_panel, bg="#0B0D12", highlightbackground="#1E2432", highlightthickness=1, padx=8, pady=4)
    dir_bar.pack(fill="x")

    cur_render_dir_ref = [ue_root_ref[0]]

    def _on_open_audit_dir():
        cand = cur_render_dir_ref[0] or ue_root_ref[0]
        if not cand or not os.path.exists(cand):
            cand = ue_root_ref[0]
        if not open_folder_in_explorer(cand):
            _PopupToplevelMessage(dlg, "提示", "当前渲染版本目录尚未创建或路径不可访问！")

    btn_open_dir = tk.Button(
        dir_bar, text="打开目录 ↗", command=lambda: tk_ui_kit.defer_tk_action(_on_open_audit_dir),
        bg="#192130", fg=C_ACCENT_AMBER, activebackground="#253147", activeforeground="#FFFFFF",
        relief="flat", bd=0, font=("Microsoft YaHei UI", 8, "bold"), padx=8, pady=1, cursor="hand2",
    )
    btn_open_dir.pack(side="right", padx=(8, 0))
    tk_ui_kit.bind_hover(btn_open_dir, "#192130", "#253147", C_ACCENT_AMBER, "#FFFFFF")

    tk.Label(dir_bar, text="PATH", fg=C_ACCENT_CYAN, bg="#131E2E", font=("Consolas", 7, "bold"), padx=5, pady=1).pack(side="left", padx=(0, 8))
    lbl_dir_info = tk.Label(
        dir_bar,
        text=f"渲染目录: {_compact_path_for_badge(ue_root_ref[0]) if ue_root_ref[0] else '未绑定输出目录'}",
        fg=C_TEXT_SUB, bg="#0B0D12", font=("Consolas", 8), anchor="w",
    )
    lbl_dir_info.pack(side="left", fill="x", expand=True)

    # =====================================================================
    # 2. 底部先锚定（Bottom-First）：主 Footer -> 双栏卡片策略区 -> 快捷条
    #    无论列表多高、窗口如何缩放，下方操作区永不被挤出裁切或遮挡！
    # =====================================================================
    btn_bar = tk.Frame(body, bg=C_CARD_BG)
    btn_bar.pack(side="bottom", fill="x", pady=(10, 0))
    tk.Frame(btn_bar, bg="#252C3A", height=1).pack(fill="x", pady=(0, 9))

    btn_bar_inner = tk.Frame(btn_bar, bg=C_CARD_BG)
    btn_bar_inner.pack(fill="x")

    patch_range_mode_var = tk.StringVar(master=dlg, value="patch_only")
    ver_write_mode_var = tk.StringVar(master=dlg, value="overwrite")
    preserve_other_var = tk.BooleanVar(master=dlg, value=True)
    tk_ui_kit.keep_tk_vars_alive(target_ver_var, patch_range_mode_var, ver_write_mode_var, preserve_other_var)

    def _close_audit():
        tk_ui_kit.close_active_dropdown_popup()
        if getattr(sys, "_LL_RENDER_AUDIT_WIN", None) is dlg:
            sys._LL_RENDER_AUDIT_WIN = None
        tk_ui_kit.retire_tk_window_safely(dlg)

    row_pool = []
    active_rows = []
    scan_tok = [0]
    rendering_rows_guard = [False]
    last_rendered_ver_ref = [None]
    user_manual_sel = {}

    lbl_sel_stat = tk.Label(
        btn_bar_inner, text="已勾选 0 层", fg=C_TEXT_SUB, bg="#11151E",
        highlightbackground="#242B3A", highlightthickness=1,
        font=("Microsoft YaHei UI", 8, "bold"), padx=10, pady=4,
    )

    def _refresh_selected_stat(*_args):
        sel_n = sum(1 for r in active_rows if r["can_select"] and r["var"].get())
        if lbl_sel_stat.winfo_exists():
            lbl_sel_stat.config(
                text=f"已勾选 {sel_n} 层待补渲" if sel_n else "当前未勾选分层",
                fg="#34D399" if sel_n else C_TEXT_MUTED,
            )

    def _on_submit_patch():
        sel_rows = [r for r in active_rows if r["can_select"] and r["var"].get()]
        if not sel_rows:
            _PopupToplevelMessage(dlg, "提示", "请至少勾选 1 个需要重渲或补渲的已有分层序列！")
            return
        if getattr(sys, "_LL_IS_EXECUTING_ACTION", False) or getattr(sys, "_LL_IS_EXECUTING_WORKFLOW", False):
            return

        selected_keys = [r["report"]["layer_key"] for r in sel_rows]
        patch_map = {}
        if patch_range_mode_var.get() == "patch_only":
            for r in sel_rows:
                rep = r["report"]
                if rep.get("patch_segments"):
                    patch_map[rep["seq_name"]] = list(rep["patch_segments"])

        inc_ver = (ver_write_mode_var.get() == "increment")
        cur_ver_tag = target_ver_var.get().strip()
        preserve_flag = bool(preserve_other_var.get())
        cur_ue_dir = ue_root_ref[0]
        preset_ovr = preset_paths_getter() if callable(preset_paths_getter) else None

        _close_audit()

        def _run_patch():
            sys._LL_IS_EXECUTING_ACTION = True
            try:
                ok, msg = pipe.requeue_existing_sequences(
                    master_seq_path=master_pkg_path,
                    custom_publish_dir=cur_ue_dir,
                    auto_increment_version=inc_ver,
                    explicit_preset_paths=preset_ovr,
                    selected_layer_keys=selected_keys,
                    target_version_tag="" if inc_ver else cur_ver_tag,
                    patch_segments_by_layer=patch_map,
                    preserve_other_shot_layers=preserve_flag,
                    allow_prompt=True,
                    open_seq_after=True,
                )
                if callable(on_done_cb):
                    on_done_cb(ok, msg, "单层补渲入列完成", "补渲提示")
            finally:
                sys._LL_IS_EXECUTING_ACTION = False

        tk_ui_kit.defer_tk_action(_run_patch)

    btn_patch = tk.Button(
        btn_bar_inner, text="将勾选层 / 补渲区间加入 MRQ 队列", command=_on_submit_patch,
        bg="#0D9468", fg="#FFFFFF", activebackground=C_ACCENT_GREEN, activeforeground="#FFFFFF",
        font=("Microsoft YaHei UI", 9, "bold"), relief="flat", bd=0, padx=22, pady=7, cursor="hand2",
    )
    btn_patch.pack(side="left")
    tk_ui_kit.bind_hover(btn_patch, "#0D9468", C_ACCENT_GREEN)
    lbl_sel_stat.pack(side="left", padx=(12, 0))

    btn_close = tk.Button(
        btn_bar_inner, text="关闭", command=_close_audit,
        bg=C_BTN_DARK, fg=C_TEXT_SUB, activebackground=C_BTN_HOVER, activeforeground="#FFFFFF",
        font=("Microsoft YaHei UI", 9), relief="flat", bd=0, padx=18, pady=7, cursor="hand2",
    )
    btn_close.pack(side="right")
    tk_ui_kit.bind_hover(btn_close, C_BTN_DARK, C_BTN_HOVER, C_TEXT_SUB, "#FFFFFF")

    # 双栏对称策略配置卡片（空间舒展，彻底消除控件重叠拥挤）
    opts_box = tk.Frame(body, bg=C_CARD_BG)
    opts_box.pack(side="bottom", fill="x", pady=(8, 0))
    opts_box.columnconfigure(0, weight=1, uniform="audit_opt_col")
    opts_box.columnconfigure(1, weight=1, uniform="audit_opt_col")

    opt_left = tk.Frame(opts_box, bg=C_SUBBAR_BG, highlightbackground="#232A38", highlightthickness=1)
    opt_left.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
    hdr_opt_l = tk.Frame(opt_left, bg="#171C26", padx=10, pady=4)
    hdr_opt_l.pack(fill="x")
    tk.Frame(hdr_opt_l, bg=C_ACCENT_GREEN, width=3, height=11).pack(side="left", padx=(0, 6))
    tk.Label(hdr_opt_l, text="补渲帧范围:", fg=C_TEXT_MAIN, bg="#171C26", font=("Microsoft YaHei UI", 8, "bold")).pack(side="left")
    tk.Label(hdr_opt_l, text="PATCH SCOPE", fg=C_TEXT_MUTED, bg="#171C26", font=("Consolas", 7)).pack(side="right")
    body_opt_l = tk.Frame(opt_left, bg=C_SUBBAR_BG, padx=10, pady=7)
    body_opt_l.pack(fill="both", expand=True)
    tk.Radiobutton(
        body_opt_l, text="仅补渲缺/坏帧区间 (精准省时)", variable=patch_range_mode_var, value="patch_only",
        fg=C_ACCENT_GREEN, bg=C_SUBBAR_BG, selectcolor="#0B0D12", activebackground=C_SUBBAR_BG,
        font=("Microsoft YaHei UI", 8, "bold"), highlightthickness=0, bd=0, anchor="w", cursor="hand2",
    ).pack(fill="x", pady=(0, 4))
    tk.Radiobutton(
        body_opt_l, text="整层完整重渲 (全帧范围)", variable=patch_range_mode_var, value="full_layer",
        fg=C_TEXT_MAIN, bg=C_SUBBAR_BG, selectcolor="#0B0D12", activebackground=C_SUBBAR_BG,
        font=("Microsoft YaHei UI", 8), highlightthickness=0, bd=0, anchor="w", cursor="hand2",
    ).pack(fill="x")
    tk.Label(
        body_opt_l, text="ⓘ 自动拆分为不连续片段 Job，不重渲已正常帧",
        fg=C_TEXT_MUTED, bg=C_SUBBAR_BG, font=("Microsoft YaHei UI", 8), anchor="w",
    ).pack(fill="x", pady=(6, 0))

    opt_right = tk.Frame(opts_box, bg=C_SUBBAR_BG, highlightbackground="#232A38", highlightthickness=1)
    opt_right.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
    hdr_opt_r = tk.Frame(opt_right, bg="#171C26", padx=10, pady=4)
    hdr_opt_r.pack(fill="x")
    tk.Frame(hdr_opt_r, bg=C_ACCENT_CYAN, width=3, height=11).pack(side="left", padx=(0, 6))
    tk.Label(hdr_opt_r, text="写回版本:", fg=C_TEXT_MAIN, bg="#171C26", font=("Microsoft YaHei UI", 8, "bold")).pack(side="left")
    tk.Label(hdr_opt_r, text="VERSION & QUEUE", fg=C_TEXT_MUTED, bg="#171C26", font=("Consolas", 7)).pack(side="right")
    body_opt_r = tk.Frame(opt_right, bg=C_SUBBAR_BG, padx=10, pady=7)
    body_opt_r.pack(fill="both", expand=True)
    tk.Radiobutton(
        body_opt_r, text="直接写回当前检查版本 (补齐原目录)", variable=ver_write_mode_var, value="overwrite",
        fg=C_ACCENT_CYAN, bg=C_SUBBAR_BG, selectcolor="#0B0D12", activebackground=C_SUBBAR_BG,
        font=("Microsoft YaHei UI", 8, "bold"), highlightthickness=0, bd=0, anchor="w", cursor="hand2",
    ).pack(fill="x", pady=(0, 4))
    tk.Radiobutton(
        body_opt_r, text="自动递增新建下一版本", variable=ver_write_mode_var, value="increment",
        fg=C_TEXT_MAIN, bg=C_SUBBAR_BG, selectcolor="#0B0D12", activebackground=C_SUBBAR_BG,
        font=("Microsoft YaHei UI", 8), highlightthickness=0, bd=0, anchor="w", cursor="hand2",
    ).pack(fill="x")
    tk.Frame(body_opt_r, bg="#1F2533", height=1).pack(fill="x", pady=(5, 5))
    tk.Checkbutton(
        body_opt_r, text="保留队列中同镜头其它层", variable=preserve_other_var,
        fg=C_TEXT_SUB, bg=C_SUBBAR_BG, selectcolor="#0B0D12", activebackground=C_SUBBAR_BG,
        font=("Microsoft YaHei UI", 8), highlightthickness=0, bd=0, anchor="w", cursor="hand2",
    ).pack(fill="x")

    # 快捷勾选操作条 + 未归类前缀提示
    quick_bar = tk.Frame(body, bg=C_CARD_BG)
    quick_bar.pack(side="bottom", fill="x", pady=(8, 0))

    def _select_abnormal():
        for s_info in active_rows:
            if s_info["can_select"]:
                s_info["var"].set(bool(s_info["need_patch"]))

    def _select_all(flag):
        for s_info in active_rows:
            if s_info["can_select"]:
                s_info["var"].set(bool(flag))

    for txt, fn in (
        ("仅勾选异常层", _select_abnormal),
        ("全选已有层", lambda: _select_all(True)),
        ("清空勾选", lambda: _select_all(False)),
    ):
        b = tk.Button(
            quick_bar, text=txt, command=fn, bg=C_BTN_DARK, fg=C_TEXT_MAIN,
            activebackground=C_BTN_HOVER, activeforeground="#FFFFFF",
            relief="flat", bd=0, highlightbackground="#2B3242", highlightthickness=1,
            font=("Microsoft YaHei UI", 8), padx=11, pady=3, cursor="hand2",
        )
        b.pack(side="left", padx=(0, 6))
        tk_ui_kit.bind_hover(b, C_BTN_DARK, C_BTN_HOVER)

    lbl_extra_notice = tk.Label(quick_bar, text="", anchor="e", fg=C_ACCENT_AMBER, bg=C_CARD_BG, font=("Microsoft YaHei UI", 8))
    lbl_extra_notice.pack(side="right", fill="x", expand=True)

    # =====================================================================
    # 3. 中间表格区（像素级 Grid 严格列对齐 + 对象池滚动列表）
    # =====================================================================
    tbl_card = tk.Frame(body, bg="#11141B", highlightbackground="#252C3A", highlightthickness=1)
    tbl_card.pack(side="top", fill="both", expand=True)

    _AUDIT_COL_WIDTHS = (38, 92, 206, 80, 90, 104, 270)

    def _apply_audit_grid_cols(grid_frame, include_scrollbar_spacer=False):
        for col_i, min_w in enumerate(_AUDIT_COL_WIDTHS):
            grid_frame.columnconfigure(
                col_i,
                minsize=min_w,
                weight=(1 if col_i == 6 else 0),
            )
        if include_scrollbar_spacer:
            grid_frame.columnconfigure(7, minsize=18, weight=0)

    tbl_hdr = tk.Frame(tbl_card, bg="#191E28", padx=12, pady=6)
    tbl_hdr.pack(fill="x")
    _apply_audit_grid_cols(tbl_hdr, include_scrollbar_spacer=True)

    hdr_specs = (
        ("选", "center", "ew"),
        ("层名", "w", "w"),
        ("序列资产名", "w", "w"),
        ("帧数", "center", "ew"),
        ("MRQ队列", "center", "ew"),
        ("状态", "w", "w"),
        ("缺帧 / 坏帧区间明细", "w", "ew"),
    )
    for col_i, (h_txt, anc, stky) in enumerate(hdr_specs):
        tk.Label(
            tbl_hdr, text=h_txt, anchor=anc, fg=C_TEXT_SUB, bg="#191E28",
            font=("Microsoft YaHei UI", 8, "bold"),
        ).grid(row=0, column=col_i, sticky=stky, padx=2)
    tk.Frame(tbl_hdr, width=18, height=1, bg="#191E28").grid(row=0, column=7)
    tk.Frame(tbl_card, bg="#252C3A", height=1).pack(fill="x")

    _, list_inner, list_cv = _create_scrollable_dark_list(tbl_card, border_col="#11141B", height_px=268)
    try:
        list_cv.master.configure(highlightthickness=0)
    except Exception:
        pass

    lbl_empty_hint = tk.Label(
        list_inner, text="正在扫描磁盘分层产物，请稍候...",
        fg=C_ACCENT_CYAN, bg="#11141B", font=("Microsoft YaHei UI", 9), pady=28,
    )

    def _hide_all_audit_rows():
        lbl_empty_hint.pack_forget()
        for slot in row_pool:
            slot["frame"].pack_forget()
        active_rows.clear()

    def _get_or_create_row_slot(slot_idx):
        if slot_idx < len(row_pool):
            return row_pool[slot_idx]
        var = tk.BooleanVar(master=dlg, value=False)
        tk_ui_kit.keep_tk_vars_alive(var)
        rf = tk.Frame(list_inner, bg="#141821", padx=6, pady=4)
        _apply_audit_grid_cols(rf, include_scrollbar_spacer=False)

        cb = _create_slate_row_checkbox(rf, var)
        cb.grid(row=0, column=0, padx=2)
        l_key = tk.Label(rf, text="", anchor="w", bg="#141821", font=("Consolas", 9, "bold"))
        l_key.grid(row=0, column=1, sticky="w", padx=2)
        l_seq = tk.Label(rf, text="", anchor="w", bg="#141821", font=("Consolas", 9))
        l_seq.grid(row=0, column=2, sticky="w", padx=2)
        l_cnt = tk.Label(rf, text="", anchor="center", bg="#141821", font=("Consolas", 9))
        l_cnt.grid(row=0, column=3, sticky="ew", padx=2)
        l_q = tk.Label(rf, text="", anchor="center", bg="#141821", font=("Microsoft YaHei UI", 8, "bold"))
        l_q.grid(row=0, column=4, sticky="ew", padx=2)
        l_st = tk.Label(rf, text="", anchor="w", bg="#141821", font=("Microsoft YaHei UI", 8, "bold"))
        l_st.grid(row=0, column=5, sticky="w", padx=2)
        l_det = tk.Label(rf, text="", anchor="w", justify="left", wraplength=280, bg="#141821", font=("Consolas", 8))
        l_det.grid(row=0, column=6, sticky="ew", padx=(2, 4))

        row_labels = [l_key, l_seq, l_cnt, l_q, l_st, l_det]
        slot = {
            "frame": rf, "cb": cb, "var": var,
            "l_key": l_key, "l_seq": l_seq, "l_cnt": l_cnt, "l_q": l_q, "l_st": l_st, "l_det": l_det,
            "row_labels": row_labels,
            "base_bg": "#141821",
            "can_select": False, "need_patch": False, "report": None,
        }

        def _sync_slot(*_args, s=slot):
            if not rendering_rows_guard[0] and s.get("can_select") and s.get("report"):
                user_manual_sel[s["report"]["layer_key"]] = bool(s["var"].get())
            _sync_slate_row_visual(
                s["frame"], s["cb"], s["var"], s["row_labels"],
                s["base_bg"], can_select=s["can_select"],
            )
            _refresh_selected_stat()

        var.trace_add("write", _sync_slot)
        _bind_row_click_toggle(rf, row_labels, var, can_select_fn=lambda s=slot: s["can_select"])
        slot["sync_visual"] = _sync_slot
        _sync_slot()
        row_pool.append(slot)
        return slot

    def _render_audit_rows(audit_res):
        if not dlg.winfo_exists():
            return
        btn_rescan.config(text="↻ 重新扫描", state="normal")
        _hide_all_audit_rows()

        q_counts = audit_res.get("queue_counts") or {}
        q_total = int(audit_res.get("queue_total_shot", 0) or 0)
        lbl_q_overview.config(
            text=f"MRQ队列本镜头: {q_total} 条" if q_total else "MRQ队列: 无本镜头任务",
            fg="#34D399" if q_total else C_TEXT_MUTED,
        )

        chosen_v = audit_res.get("target_version") or "v001"
        is_same_ver_rescan = (last_rendered_ver_ref[0] == chosen_v)
        if not is_same_ver_rescan:
            user_manual_sel.clear()
            last_rendered_ver_ref[0] = chosen_v
        target_ver_var.set(chosen_v)
        if lbl_ver_btn and lbl_ver_btn.winfo_exists():
            lbl_ver_btn.config(text=chosen_v)

        vm = ver_menu_ref[0]
        if vm:
            vm.delete(0, "end")
            all_v = audit_res.get("all_versions") or []
            populated_set = set(audit_res.get("populated_versions") or [])
            if all_v:
                for v_item in reversed(all_v):
                    v_tag = f"  {v_item}   (有成图)" if v_item in populated_set else f"  {v_item}   (空目录)"
                    vm.add_command(
                        label=v_tag,
                        command=lambda v=v_item: _run_async_audit(v),
                    )
            else:
                vm.add_command(
                    label="  v001   (暂无版本目录)",
                    command=lambda: _run_async_audit("v001"),
                )

        err_msg = audit_res.get("scan_error", "")
        r_dir_val = audit_res.get("render_dir") or ue_root_ref[0] or ""
        cur_render_dir_ref[0] = r_dir_val
        lbl_dir_info.config(text=f"渲染目录: {_compact_path_for_badge(r_dir_val) if r_dir_val else '未绑定输出目录'}")

        if err_msg:
            lbl_summary.config(text=f"⚠ {err_msg}", fg=C_ACCENT_RED)
            lbl_empty_hint.config(text=err_msg, fg=C_ACCENT_AMBER)
            lbl_empty_hint.pack(fill="x")
            lbl_extra_notice.config(text="")
            _refresh_selected_stat()
            list_cv.configure(scrollregion=list_cv.bbox("all"))
            return

        if audit_res.get("overall_ok"):
            lbl_summary.config(
                text=f"✓ {chosen_v} 全部分层完整 ({audit_res['complete_layers']}/{audit_res['active_ue_layers']} 层 · {audit_res['total_valid_images']} 图)",
                fg="#34D399",
            )
        else:
            lbl_summary.config(
                text=f"⚠ {chosen_v} 异常 {audit_res['abnormal_count']} 层 · 缺 {audit_res['total_missing_frames']} 帧 / 坏 {audit_res['total_corrupt_frames']} 帧",
                fg=C_ACCENT_AMBER,
            )

        layers = audit_res.get("layers", [])
        if not layers:
            lbl_empty_hint.config(text="当前镜头下未找到任何分层或母版序列。", fg=C_TEXT_MUTED)
            lbl_empty_hint.pack(fill="x")
        else:
            rendering_rows_guard[0] = True
            try:
                for idx, rep in enumerate(layers):
                    slot = _get_or_create_row_slot(idx)
                    bg_r = "#141821" if idx % 2 == 0 else "#10141B"
                    can_sel = bool(rep.get("exists_in_ue", False))
                    lk = rep.get("layer_key", "")
                    if is_same_ver_rescan and can_sel and lk in user_manual_sel:
                        default_chk = bool(user_manual_sel[lk])
                    else:
                        default_chk = bool(can_sel and rep.get("need_patch", False))

                    slot["can_select"] = can_sel
                    slot["need_patch"] = bool(rep.get("need_patch", False))
                    slot["report"] = rep
                    slot["base_bg"] = bg_r
                    slot["var"].set(default_chk)
            finally:
                rendering_rows_guard[0] = False
            for idx, rep in enumerate(layers):
                slot = row_pool[idx]
                can_sel = slot["can_select"]
                bg_r = slot["base_bg"]
                slot["l_key"].config(text=rep["layer_key"], fg=C_ACCENT_CYAN if can_sel else C_TEXT_MUTED, bg=bg_r)

                seq_disp = str(rep["seq_name"])
                if len(seq_disp) > 25:
                    seq_disp = seq_disp[:12] + ".." + seq_disp[-11:]
                slot["l_seq"].config(text=seq_disp, fg=C_TEXT_MAIN if can_sel else C_TEXT_MUTED, bg=bg_r)

                cnt_txt = f"{rep['valid_count']}/{rep['expected_count']}" if rep["expected_count"] else f"{rep['valid_count']}/?"
                slot["l_cnt"].config(text=cnt_txt, fg=C_TEXT_MAIN, bg=bg_r)

                q_n = int(q_counts.get(rep["seq_name"].lower(), 0))
                slot["l_q"].config(
                    text=f"✓ 在列({q_n})" if q_n else "—",
                    fg="#34D399" if q_n else C_TEXT_MUTED,
                    bg=bg_r,
                )

                st = rep["status"]
                st_col = {
                    "complete": "#34D399",
                    "incomplete": C_ACCENT_AMBER,
                    "corrupt": "#F472B6",
                    "missing": C_ACCENT_RED,
                    "no_sequence": C_TEXT_MUTED,
                }.get(st, C_TEXT_SUB)
                st_icon = {"complete": "✓", "incomplete": "⚠", "corrupt": "☠", "missing": "✖", "no_sequence": "○"}.get(st, "•")
                slot["l_st"].config(text=f"{st_icon} {rep['status_label']}", fg=st_col, bg=bg_r)

                detail_txt = rep.get("patch_range_text", "")
                if st == "complete" and rep.get("rendered_range_text"):
                    detail_txt = f"已齐 ({rep['rendered_range_text']})"
                elif st == "no_sequence":
                    detail_txt = "UE 尚未裂变出该分层序列"
                elif not detail_txt and st == "missing":
                    detail_txt = "该版本下无渲染图片"
                slot["l_det"].config(text=detail_txt, fg=st_col if rep.get("need_patch") else C_TEXT_MUTED, bg=bg_r)

                slot["sync_visual"]()
                slot["frame"].pack(fill="x", pady=1)
                active_rows.append(slot)

        unmatched = audit_res.get("unmatched_prefixes") or {}
        if unmatched:
            u_preview = ", ".join(f"{k}({v}张)" for k, v in list(unmatched.items())[:4])
            lbl_extra_notice.config(text=f"ⓘ 目录内另检测到未归类图像前缀: {u_preview}")
        else:
            lbl_extra_notice.config(text="")

        _refresh_selected_stat()
        list_inner.update_idletasks()
        list_cv.configure(scrollregion=list_cv.bbox("all"))
        list_cv.yview_moveto(0.0)

    def _run_async_audit(ver_override=""):
        scan_tok[0] += 1
        my_tok = scan_tok[0]
        cur_ue = ue_root_ref[0]
        q_counts_snap, q_total_snap = _collect_shot_queue_counts()

        if ver_override and lbl_ver_btn and lbl_ver_btn.winfo_exists():
            lbl_ver_btn.config(text=str(ver_override))
            target_ver_var.set(str(ver_override))

        if not cur_ue:
            _render_audit_rows({
                "target_version": "v001",
                "all_versions": [],
                "populated_versions": [],
                "render_dir": "",
                "queue_counts": q_counts_snap,
                "queue_total_shot": q_total_snap,
                "scan_error": "当前镜头尚未绑定 ue 输出目录！请点击右上角【切换目录...】或在主面板 02 区指定路径。",
                "layers": [],
            })
            return

        btn_rescan.config(text="扫描中...", state="disabled")
        lbl_summary.config(text=f"● 正在扫描 {ver_override or '最新'} 分层产物...", fg=C_ACCENT_CYAN)

        def _bg():
            payload = None
            try:
                reach_st = ue_helpers.probe_dir_reachability(cur_ue, timeout_sec=1.5)
                if reach_st in ("offline", "timeout"):
                    payload = {
                        "target_version": ver_override or "v001",
                        "all_versions": [],
                        "populated_versions": [],
                        "render_dir": cur_ue,
                        "scan_error": f"输出根目录磁盘离线或访问超时（请检查网盘连接）：{cur_ue}",
                        "layers": [],
                    }
                else:
                    ver_info = pipe.inspect_publish_version_state_from_ue_root(cur_ue)
                    all_versions = list(ver_info.get("all_versions") or [])
                    pub_dir = ver_info.get("publish_dir", "") or pipe._resolve_publish_dir_from_ue_root(cur_ue)
                    populated_vers = []
                    for vn in all_versions:
                        if pipe._dir_contains_rendered_images(os.path.join(pub_dir, vn)):
                            populated_vers.append(vn)

                    req_v = str(ver_override or "").strip().lower()
                    if req_v and req_v in [v.lower() for v in all_versions]:
                        tgt_v = next(v for v in all_versions if v.lower() == req_v)
                    else:
                        tgt_v = ver_info.get("current_ver") or (all_versions[-1] if all_versions else "v001")

                    r_dir = ""
                    if pub_dir and tgt_v:
                        cand_r = os.path.join(pub_dir, tgt_v, "render").replace('\\', '/')
                        cand_v = os.path.join(pub_dir, tgt_v).replace('\\', '/')
                        r_dir = cand_r if os.path.isdir(cand_r) or not os.path.isdir(cand_v) else cand_v

                    payload = layer_audit.audit_shot_version_layers(r_dir, expected_layers, start_f, end_f_inc)
                    payload.update({
                        "target_version": tgt_v,
                        "all_versions": all_versions,
                        "populated_versions": populated_vers,
                        "render_dir": r_dir,
                    })
            except Exception as exc:
                payload = {
                    "target_version": ver_override or "v001",
                    "all_versions": [],
                    "populated_versions": [],
                    "render_dir": cur_ue,
                    "scan_error": f"扫描磁盘版本异常: {exc}",
                    "layers": [],
                }

            payload["queue_counts"] = q_counts_snap
            payload["queue_total_shot"] = q_total_snap

            def _apply():
                if my_tok != scan_tok[0] or not dlg.winfo_exists():
                    return
                fresh_qc, fresh_qt = _collect_shot_queue_counts()
                payload["queue_counts"] = fresh_qc
                payload["queue_total_shot"] = fresh_qt
                _render_audit_rows(payload)

            tk_ui_kit.defer_tk_action(_apply)

        threading.Thread(target=_bg, daemon=True).start()

    def _on_pick_audit_dir():
        chosen = tk_ui_kit.ask_directory_safe(
            parent=dlg,
            title=f"选择 Shot {shot} 的 ue 输出根目录",
            initialdir=ue_root_ref[0],
        )
        if chosen:
            norm_u = pipe._strip_publish_or_version_suffix(chosen)
            ue_root_ref[0] = norm_u
            pipe.save_linked_ue_output_root(ep, shot, norm_u)
            _run_async_audit("")

    btn_rescan.config(command=lambda: tk_ui_kit.defer_tk_action(lambda: _run_async_audit(target_ver_var.get())))
    btn_pick_dir.config(command=lambda: tk_ui_kit.defer_tk_action(_on_pick_audit_dir))
    dlg.protocol("WM_DELETE_WINDOW", _close_audit)
    dlg.bind(
        "<Escape>",
        lambda e: tk_ui_kit.close_active_dropdown_popup()
        if getattr(sys, "_LL_ACTIVE_DROPDOWN_POPUP", None) is not None
        else _close_audit(),
    )
    _show_cloaked_subdialog(dlg, min_w=980, min_h=650, parent_win=parent_win)
    _run_async_audit("")


def _open_batch_enqueue_dialog(
    parent_win,
    pipe,
    initial_filter="",
    initial_mode="multi",
    initial_emiss=False,
    initial_inc_ver=True,
    template_ue_dir="",
    sublevel_map_getter=None,
    preset_paths_getter=None,
    on_done_cb=None,
):
    """
    多镜头批量分层与渲染工作台（纯异步非阻塞 · 防遮挡 Studio Pro 排版）：
    - 轻量解析工程全部母版镜头（不预加载全部重资产，秒开不卡 UE）；
    - 使用三态目录可达性探测 + 根锚点缓存，不再把“目录尚未新建”误判为“目录离线/超时”；
    - 采用 Bottom-First 锚定 + 5 列像素级 Grid 对齐，表格与双栏策略区舒展零遮挡。
    """
    import tkinter as tk

    old_dlg = getattr(sys, "_LL_RENDER_BATCH_WIN", None)
    sys._LL_RENDER_BATCH_WIN = None
    if old_dlg is not None:
        tk_ui_kit.retire_tk_window_safely(old_dlg)

    C_BG_MAIN      = "#0E1015"
    C_CARD_BG      = "#161A22"
    C_CARD_HEADER  = "#1C212B"
    C_CARD_BORDER  = "#2B3240"
    C_SUBBAR_BG    = "#12151C"
    C_TEXT_MAIN    = "#F1F5F9"
    C_TEXT_SUB     = "#94A3B8"
    C_TEXT_MUTED   = "#64748B"
    C_ACCENT_BLUE  = "#0A84FF"
    C_ACCENT_CYAN  = "#38BDF8"
    C_ACCENT_GREEN = "#10B981"
    C_ACCENT_AMBER = "#F59E0B"
    C_ACCENT_RED   = "#EF4444"
    C_BTN_DARK     = "#212631"
    C_BTN_HOVER    = "#2C3342"

    # 主线程轻量解析所有母版镜头列表，避免大量 load_asset 卡住编辑器
    master_items = pipe.list_all_master_sequences_in_project()
    clean_tpl = pipe._strip_publish_or_version_suffix(template_ue_dir) if template_ue_dir else ""
    tpl_can_sub = bool(clean_tpl and re.search(r'/ep\d+/\d{3,5}/ue$', clean_tpl, re.IGNORECASE))

    shot_entries = []
    for short_name, pkg_p in master_items:
        stub_seq = type("_SeqStub", (), {"get_name": lambda s, n=short_name: n, "get_path_name": lambda s, p=pkg_p: p})()
        ep_s, shot_s = ue_helpers.parse_ep_and_shot_from_seq(stub_seq)
        resolved_root = pipe.detect_linked_ue_output_root(ep_s, shot_s, master_seq=None)
        if not resolved_root and tpl_can_sub:
            resolved_root = pipe._normalize_custom_ue_dir_for_shot(clean_tpl, ep_s, shot_s)
        shot_entries.append({
            "seq_name": short_name,
            "pkg_path": pkg_p,
            "ep": ep_s,
            "shot": shot_s,
            "ue_root": resolved_root,
            "ver_text": "扫描中..." if resolved_root else "✖ 未绑定输出路径",
            "ver_color": C_ACCENT_CYAN if resolved_root else C_ACCENT_RED,
            "row_widget": None,
            "ver_lbl": None,
        })

    dlg = tk.Toplevel(parent_win, bg=C_BG_MAIN)
    dlg.withdraw()
    try:
        dlg.attributes("-alpha", 0.0)
    except Exception:
        pass
    tk_ui_kit.set_win32_window_cloaked(dlg, True)
    sys._LL_RENDER_BATCH_WIN = dlg
    dlg.title("多镜头批量分层与渲染工作台")
    dlg.configure(bg=C_BG_MAIN)
    dlg.attributes("-topmost", True)
    dlg.transient(parent_win)
    tk_ui_kit.bind_dialog_dismiss_dropdown(dlg)

    card = tk.Frame(dlg, bg=C_CARD_BG, highlightbackground=C_CARD_BORDER, highlightcolor=C_CARD_BORDER, highlightthickness=1)
    card.pack(fill="both", expand=True, padx=14, pady=12)
    tk.Frame(card, bg=C_ACCENT_CYAN, height=2).pack(fill="x")

    hdr = tk.Frame(card, bg=C_CARD_HEADER, padx=16, pady=10)
    hdr.pack(fill="x")
    tk.Frame(hdr, bg=C_ACCENT_CYAN, width=3, height=16).pack(side="left", padx=(0, 8))
    tk.Label(
        hdr, text="多镜头批量分层与渲染工作台  |  BATCH RENDER",
        fg=C_TEXT_MAIN, bg=C_CARD_HEADER, font=("Microsoft YaHei UI", 10, "bold"),
    ).pack(side="left")
    lbl_sel_count = tk.Label(
        hdr, text="已勾选 0 个镜头", fg=C_ACCENT_GREEN, bg="#0F1C1A",
        highlightbackground="#1E463B", highlightthickness=1,
        font=("Microsoft YaHei UI", 9, "bold"), padx=10, pady=2,
    )
    lbl_sel_count.pack(side="right")
    tk.Frame(card, bg=C_CARD_BORDER, height=1).pack(fill="x")

    body = tk.Frame(card, bg=C_CARD_BG, padx=16, pady=12)
    body.pack(fill="both", expand=True)

    flt_var = tk.StringVar(master=dlg, value=initial_filter)
    action_var = tk.StringVar(master=dlg, value="split")
    mode_b_var = tk.StringVar(master=dlg, value=initial_mode)
    emiss_b_var = tk.BooleanVar(master=dlg, value=bool(initial_emiss))
    inc_b_var = tk.BooleanVar(master=dlg, value=bool(initial_inc_ver))
    clear_q_var = tk.BooleanVar(master=dlg, value=False)
    tpl_dir_var = tk.StringVar(master=dlg, value=template_ue_dir)
    tk_ui_kit.keep_tk_vars_alive(flt_var, action_var, mode_b_var, emiss_b_var, inc_b_var, clear_q_var, tpl_dir_var)

    # 1. 顶部筛选与快捷选择工具栏
    top_bar = tk.Frame(body, bg=C_SUBBAR_BG, highlightbackground="#232A38", highlightthickness=1, padx=12, pady=7)
    top_bar.pack(side="top", fill="x", pady=(0, 8))
    tk.Label(top_bar, text="镜头前缀筛选:", fg=C_TEXT_SUB, bg=C_SUBBAR_BG, font=("Microsoft YaHei UI", 8, "bold")).pack(side="left")
    ent_flt = tk.Entry(
        top_bar, textvariable=flt_var, width=18, bg="#0B0D12", fg=C_TEXT_MAIN, insertbackground="#FFFFFF",
        relief="flat", highlightbackground="#252C3A", highlightcolor=C_ACCENT_BLUE, highlightthickness=1, font=("Consolas", 9, "bold"),
    )
    ent_flt.pack(side="left", padx=(8, 14), ipady=2)

    shot_var_map = {item["pkg_path"]: tk.BooleanVar(master=dlg, value=False) for item in shot_entries}
    for v in shot_var_map.values():
        tk_ui_kit.keep_tk_vars_alive(v)
    visible_paths_ref = [[]]

    def _update_count_badge(*args):
        sel_cnt = sum(1 for v in shot_var_map.values() if v.get())
        lbl_sel_count.config(text=f"已勾选 {sel_cnt} / {len(shot_entries)} 个镜头")

    for v in shot_var_map.values():
        v.trace_add("write", _update_count_badge)
    _update_count_badge()

    def _batch_sel_visible(mode_s):
        for p in visible_paths_ref[0]:
            v = shot_var_map.get(p)
            if v is None:
                continue
            if mode_s == "all":
                v.set(True)
            elif mode_s == "none":
                v.set(False)
            elif mode_s == "invert":
                v.set(not v.get())

    for txt, ms in (("全选当前", "all"), ("反选", "invert"), ("清空", "none")):
        b = tk.Button(
            top_bar, text=txt, command=lambda m=ms: _batch_sel_visible(m),
            bg=C_BTN_DARK, fg=C_TEXT_MAIN, activebackground=C_BTN_HOVER, activeforeground="#FFFFFF",
            relief="flat", bd=0, highlightbackground="#2B3242", highlightthickness=1,
            font=("Microsoft YaHei UI", 8), padx=11, pady=3, cursor="hand2",
        )
        b.pack(side="left", padx=(0, 6))
        tk_ui_kit.bind_hover(b, C_BTN_DARK, C_BTN_HOVER)

    # 2. 底部先锚定（Bottom-First）：执行按钮 -> 提示条 -> 双栏策略卡片
    batch_alive = [True]

    def _close_batch():
        batch_alive[0] = False
        tk_ui_kit.close_active_dropdown_popup()
        if getattr(sys, "_LL_RENDER_BATCH_WIN", None) is dlg:
            sys._LL_RENDER_BATCH_WIN = None
        tk_ui_kit.retire_tk_window_safely(dlg)

    btn_row = tk.Frame(body, bg=C_CARD_BG)
    btn_row.pack(side="bottom", fill="x", pady=(8, 0))
    tk.Frame(btn_row, bg="#252C3A", height=1).pack(fill="x", pady=(0, 9))
    btn_row_inner = tk.Frame(btn_row, bg=C_CARD_BG)
    btn_row_inner.pack(fill="x")

    def _on_run_batch():
        chosen_paths = [item["pkg_path"] for item in shot_entries if shot_var_map[item["pkg_path"]].get()]
        if not chosen_paths:
            _PopupToplevelMessage(dlg, "提示", "请先勾选至少 1 个母版镜头序列！")
            return
        if getattr(sys, "_LL_IS_EXECUTING_ACTION", False) or getattr(sys, "_LL_IS_EXECUTING_WORKFLOW", False):
            return

        requeue_flag = (action_var.get() == "requeue")
        rmode = mode_b_var.get()
        emiss_f = bool(emiss_b_var.get())
        inc_f = bool(inc_b_var.get())
        clr_f = bool(clear_q_var.get())
        tpl_u = tpl_dir_var.get().strip()
        sub_map = sublevel_map_getter() if callable(sublevel_map_getter) else None
        pre_map = preset_paths_getter() if callable(preset_paths_getter) else None

        _close_batch()

        def _exec_batch():
            sys._LL_IS_EXECUTING_ACTION = True
            try:
                config_store.flush_if_due(force=True, tag="RenderLayer")
                ok, msg = pipe.execute_batch_layer_split_and_queue(
                    master_seq_paths=chosen_paths,
                    render_mode=rmode,
                    create_emiss_layer=emiss_f,
                    template_publish_dir=tpl_u,
                    auto_increment_version=inc_f,
                    requeue_only=requeue_flag,
                    clear_existing_queue_first=clr_f,
                    custom_sublevel_map=sub_map,
                    explicit_preset_paths=pre_map,
                )
                if callable(on_done_cb):
                    on_done_cb(ok, msg, "多镜头批量入列完成", "批量入列提示")
            finally:
                sys._LL_IS_EXECUTING_ACTION = False

        tk_ui_kit.defer_tk_action(_exec_batch)

    btn_exec = tk.Button(
        btn_row_inner, text="立即批量处理并调出 MRQ 队列", command=_on_run_batch,
        bg="#0066CC", fg="#FFFFFF", activebackground=C_ACCENT_BLUE, activeforeground="#FFFFFF",
        font=("Microsoft YaHei UI", 9, "bold"), relief="flat", bd=0, padx=22, pady=7, cursor="hand2",
    )
    btn_exec.pack(side="left")
    tk_ui_kit.bind_hover(btn_exec, "#0066CC", C_ACCENT_BLUE)

    btn_cancel = tk.Button(
        btn_row_inner, text="关闭", command=_close_batch,
        bg=C_BTN_DARK, fg=C_TEXT_SUB, activebackground=C_BTN_HOVER, activeforeground="#FFFFFF",
        font=("Microsoft YaHei UI", 9), relief="flat", bd=0, padx=18, pady=7, cursor="hand2",
    )
    btn_cancel.pack(side="right")
    tk_ui_kit.bind_hover(btn_cancel, C_BTN_DARK, C_BTN_HOVER, C_TEXT_SUB, "#FFFFFF")

    lbl_prog = tk.Label(
        body,
        text="ⓘ 提示：勾选需要批处理的镜头后点击执行（采用只读预设 + Job 级独立覆写，未渲染过的“待建目录”镜头将自动创建 v001）",
        anchor="w", fg=C_TEXT_MUTED, bg=C_CARD_BG, font=("Microsoft YaHei UI", 8),
    )
    lbl_prog.pack(side="bottom", fill="x", pady=(6, 0))

    opt_box = tk.Frame(body, bg=C_CARD_BG)
    opt_box.pack(side="bottom", fill="x", pady=(8, 0))
    opt_box.columnconfigure(0, weight=1, uniform="batch_opt_col")
    opt_box.columnconfigure(1, weight=1, uniform="batch_opt_col")

    b_left = tk.Frame(opt_box, bg=C_SUBBAR_BG, highlightbackground="#232A38", highlightthickness=1)
    b_left.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
    b_hdr_l = tk.Frame(b_left, bg="#171C26", padx=10, pady=4)
    b_hdr_l.pack(fill="x")
    tk.Frame(b_hdr_l, bg=C_ACCENT_GREEN, width=3, height=11).pack(side="left", padx=(0, 6))
    tk.Label(b_hdr_l, text="批处理动作:", fg=C_TEXT_MAIN, bg="#171C26", font=("Microsoft YaHei UI", 8, "bold")).pack(side="left")
    b_body_l = tk.Frame(b_left, bg=C_SUBBAR_BG, padx=10, pady=7)
    b_body_l.pack(fill="both", expand=True)
    tk.Radiobutton(
        b_body_l, text="1. 批量生成分层并入列", variable=action_var, value="split",
        fg="#34D399", bg=C_SUBBAR_BG, selectcolor="#0B0D12", activebackground=C_SUBBAR_BG,
        font=("Microsoft YaHei UI", 8, "bold"), highlightthickness=0, bd=0, anchor="w", cursor="hand2",
    ).pack(fill="x", pady=(0, 4))
    tk.Radiobutton(
        b_body_l, text="2. 批量将已有分层重入列", variable=action_var, value="requeue",
        fg=C_ACCENT_CYAN, bg=C_SUBBAR_BG, selectcolor="#0B0D12", activebackground=C_SUBBAR_BG,
        font=("Microsoft YaHei UI", 8, "bold"), highlightthickness=0, bd=0, anchor="w", cursor="hand2",
    ).pack(fill="x")
    tk.Frame(b_body_l, bg="#1F2533", height=1).pack(fill="x", pady=(5, 5))
    tk.Checkbutton(
        b_body_l, text="额外生成自发光层", variable=emiss_b_var,
        fg=C_ACCENT_AMBER, bg=C_SUBBAR_BG, selectcolor="#0B0D12", activebackground=C_SUBBAR_BG,
        font=("Microsoft YaHei UI", 8), highlightthickness=0, bd=0, anchor="w", cursor="hand2",
    ).pack(fill="x")

    b_right = tk.Frame(opt_box, bg=C_SUBBAR_BG, highlightbackground="#232A38", highlightthickness=1)
    b_right.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
    b_hdr_r = tk.Frame(b_right, bg="#171C26", padx=10, pady=4)
    b_hdr_r.pack(fill="x")
    tk.Frame(b_hdr_r, bg=C_ACCENT_CYAN, width=3, height=11).pack(side="left", padx=(0, 6))
    tk.Label(b_hdr_r, text="分层与版本:", fg=C_TEXT_MAIN, bg="#171C26", font=("Microsoft YaHei UI", 8, "bold")).pack(side="left")
    b_body_r = tk.Frame(b_right, bg=C_SUBBAR_BG, padx=10, pady=7)
    b_body_r.pack(fill="both", expand=True)
    br_row1 = tk.Frame(b_body_r, bg=C_SUBBAR_BG)
    br_row1.pack(fill="x", pady=(0, 4))
    tk.Radiobutton(
        br_row1, text="多层全拆", variable=mode_b_var, value="multi",
        fg=C_TEXT_MAIN, bg=C_SUBBAR_BG, selectcolor="#0B0D12", activebackground=C_SUBBAR_BG,
        font=("Microsoft YaHei UI", 8), highlightthickness=0, bd=0, cursor="hand2",
    ).pack(side="left", padx=(0, 16))
    tk.Radiobutton(
        br_row1, text="单层快速", variable=mode_b_var, value="single",
        fg=C_TEXT_MAIN, bg=C_SUBBAR_BG, selectcolor="#0B0D12", activebackground=C_SUBBAR_BG,
        font=("Microsoft YaHei UI", 8), highlightthickness=0, bd=0, cursor="hand2",
    ).pack(side="left")
    br_row2 = tk.Frame(b_body_r, bg=C_SUBBAR_BG)
    br_row2.pack(fill="x")
    tk.Radiobutton(
        br_row2, text="自动递增新版本", variable=inc_b_var, value=True,
        fg=C_TEXT_MAIN, bg=C_SUBBAR_BG, selectcolor="#0B0D12", activebackground=C_SUBBAR_BG,
        font=("Microsoft YaHei UI", 8), highlightthickness=0, bd=0, cursor="hand2",
    ).pack(side="left", padx=(0, 12))
    tk.Radiobutton(
        br_row2, text="直接替换当前版", variable=inc_b_var, value=False,
        fg=C_TEXT_MAIN, bg=C_SUBBAR_BG, selectcolor="#0B0D12", activebackground=C_SUBBAR_BG,
        font=("Microsoft YaHei UI", 8), highlightthickness=0, bd=0, cursor="hand2",
    ).pack(side="left")
    tk.Frame(b_body_r, bg="#1F2533", height=1).pack(fill="x", pady=(5, 5))
    tk.Checkbutton(
        b_body_r, text="运行前清空原有 MRQ 队列", variable=clear_q_var,
        fg=C_ACCENT_RED, bg=C_SUBBAR_BG, selectcolor="#0B0D12", activebackground=C_SUBBAR_BG,
        font=("Microsoft YaHei UI", 8), highlightthickness=0, bd=0, anchor="w", cursor="hand2",
    ).pack(fill="x")

    # 3. 中间表格区（5 列像素级 Grid 严格对称齐行）
    tbl_card = tk.Frame(body, bg="#11141B", highlightbackground="#252C3A", highlightthickness=1)
    tbl_card.pack(side="top", fill="both", expand=True)

    _BATCH_COL_WIDTHS = (38, 224, 118, 186, 300)

    def _apply_batch_grid_cols(grid_frame, include_scrollbar_spacer=False):
        for col_i, min_w in enumerate(_BATCH_COL_WIDTHS):
            grid_frame.columnconfigure(
                col_i,
                minsize=min_w,
                weight=(1 if col_i == 4 else 0),
            )
        if include_scrollbar_spacer:
            grid_frame.columnconfigure(5, minsize=18, weight=0)

    tbl_hdr = tk.Frame(tbl_card, bg="#191E28", padx=12, pady=6)
    tbl_hdr.pack(fill="x")
    _apply_batch_grid_cols(tbl_hdr, include_scrollbar_spacer=True)

    b_hdr_specs = (
        ("选", "center", "ew"),
        ("母版镜头序列", "w", "w"),
        ("EP / Shot", "w", "w"),
        ("当前版本状态", "w", "w"),
        ("解析后的 UE 输出根目录", "w", "ew"),
    )
    for col_i, (h_txt, anc, stky) in enumerate(b_hdr_specs):
        tk.Label(
            tbl_hdr, text=h_txt, anchor=anc, fg=C_TEXT_SUB, bg="#191E28",
            font=("Microsoft YaHei UI", 8, "bold"),
        ).grid(row=0, column=col_i, sticky=stky, padx=2)
    tk.Frame(tbl_hdr, width=18, height=1, bg="#191E28").grid(row=0, column=5)
    tk.Frame(tbl_card, bg="#252C3A", height=1).pack(fill="x")

    _, list_inner, list_cv = _create_scrollable_dark_list(tbl_card, border_col="#11141B", height_px=255)
    try:
        list_cv.master.configure(highlightthickness=0)
    except Exception:
        pass

    lbl_empty_batch = tk.Label(
        list_inner, text="（当前筛选条件下暂无匹配的母版镜头）",
        fg=C_TEXT_MUTED, bg="#11141B", font=("Microsoft YaHei UI", 9), pady=24,
    )

    # 预构建每行组件（保留精确 5 个直接子控件：1 Checkbutton + 4 Label）
    for idx, item in enumerate(shot_entries):
        bg_r = "#141821" if idx % 2 == 0 else "#10141B"
        rf = tk.Frame(list_inner, bg=bg_r, padx=6, pady=3)
        _apply_batch_grid_cols(rf, include_scrollbar_spacer=False)
        pkg_p = item["pkg_path"]
        var_i = shot_var_map[pkg_p]
        cb_i = _create_slate_row_checkbox(rf, var_i)
        cb_i.grid(row=0, column=0, padx=2)
        l_seq = tk.Label(rf, text=item["seq_name"], anchor="w", fg=C_TEXT_MAIN, bg=bg_r, font=("Consolas", 9, "bold"))
        l_seq.grid(row=0, column=1, sticky="w", padx=2)
        l_ep = tk.Label(rf, text=f"{item['ep']} / {item['shot']}", anchor="w", fg=C_ACCENT_CYAN, bg=bg_r, font=("Consolas", 9))
        l_ep.grid(row=0, column=2, sticky="w", padx=2)
        vl = tk.Label(rf, text=item["ver_text"], anchor="w", fg=item["ver_color"], bg=bg_r, font=("Microsoft YaHei UI", 8, "bold"))
        vl.grid(row=0, column=3, sticky="w", padx=2)
        root_disp = _compact_path_for_badge(item["ue_root"], max_len=56) if item["ue_root"] else "需先绑定或设模板路径"
        l_root = tk.Label(
            rf, text=root_disp, anchor="w",
            fg=C_TEXT_SUB if item["ue_root"] else C_ACCENT_RED, bg=bg_r, font=("Consolas", 8),
        )
        l_root.grid(row=0, column=4, sticky="ew", padx=2)

        row_labels = [l_seq, l_ep, vl, l_root]
        item["row_widget"] = rf
        item["cb_widget"] = cb_i
        item["row_labels"] = row_labels
        item["base_bg"] = bg_r
        item["ver_lbl"] = vl

        def _sync_batch_row(*_args, it=item):
            _sync_slate_row_visual(
                it["row_widget"], it["cb_widget"], shot_var_map[it["pkg_path"]],
                it["row_labels"], it["base_bg"], can_select=True,
            )

        var_i.trace_add("write", _sync_batch_row)
        _bind_row_click_toggle(rf, row_labels, var_i)
        item["sync_visual"] = _sync_batch_row
        _sync_batch_row()

    def _rebuild_visible_list(*args):
        lbl_empty_batch.pack_forget()
        for item in shot_entries:
            if item["row_widget"] is not None:
                item["row_widget"].pack_forget()

        flt = flt_var.get().strip().lower()
        vis = [item for item in shot_entries if not flt or flt in item["seq_name"].lower()]
        visible_paths_ref[0] = [x["pkg_path"] for x in vis]

        if not vis:
            lbl_empty_batch.pack(fill="x")
        else:
            for idx, item in enumerate(vis):
                bg_r = "#141821" if idx % 2 == 0 else "#10141B"
                rf = item["row_widget"]
                item["base_bg"] = bg_r
                item["sync_visual"]()
                rf.pack(fill="x", pady=1)

        list_inner.update_idletasks()
        list_cv.configure(scrollregion=list_cv.bbox("all"))
        list_cv.yview_moveto(0.0)

    flt_var.trace_add("write", _rebuild_visible_list)
    _rebuild_visible_list()

    # 后台异步探测各镜头版本状态（区分目录未创建与真正磁盘离线/超时 + 根锚点缓存 + 分批增量刷 UI）
    def _bg_probe_batch_versions():
        anchor_cache = {}
        pending_chunk = []

        def _flush_chunk(chunk):
            if not chunk or not batch_alive[0]:
                return
            snapshot = list(chunk)

            def _apply_vers():
                if not batch_alive[0] or not dlg.winfo_exists():
                    return
                for it_obj, vt, vc in snapshot:
                    it_obj["ver_text"] = vt
                    it_obj["ver_color"] = vc
                    lbl_w = it_obj.get("ver_lbl")
                    if lbl_w and lbl_w.winfo_exists():
                        lbl_w.config(text=vt, fg=vc)

            tk_ui_kit.defer_tk_action(_apply_vers)

        for item in shot_entries:
            if not batch_alive[0] or getattr(sys, "_LL_RENDER_BATCH_WIN", None) is not dlg:
                break
            u_r = item["ue_root"]
            if not u_r:
                continue
            try:
                reach_st = ue_helpers.probe_dir_reachability(u_r, timeout_sec=1.5, anchor_cache=anchor_cache)
                if reach_st in ("offline", "timeout"):
                    pending_chunk.append((item, "⚠ 磁盘离线/超时", C_ACCENT_AMBER))
                elif reach_st == "missing":
                    pending_chunk.append((item, "○ 待建目录 (v001)", C_ACCENT_CYAN))
                else:
                    vi = pipe.inspect_publish_version_state_from_ue_root(u_r)
                    cur_v = vi.get("current_ver", "")
                    cnt = int(vi.get("image_count", 0) or 0)
                    if cur_v:
                        vt, vc = f"● {cur_v} ({cnt}图)", "#34D399"
                    else:
                        vt, vc = f"● 暂无成图 ({vi.get('next_inc_ver') or 'v001'})", C_ACCENT_AMBER
                    pending_chunk.append((item, vt, vc))
            except Exception:
                pending_chunk.append((item, "⚠ 扫描异常", C_ACCENT_RED))

            if len(pending_chunk) >= 6:
                _flush_chunk(pending_chunk)
                pending_chunk.clear()

        if pending_chunk and batch_alive[0]:
            _flush_chunk(pending_chunk)

    dlg.bind("<Destroy>", lambda e: batch_alive.__setitem__(0, False) if e.widget is dlg else None, add="+")
    dlg.protocol("WM_DELETE_WINDOW", _close_batch)
    dlg.bind("<Escape>", lambda e: _close_batch())
    _show_cloaked_subdialog(dlg, min_w=980, min_h=640, parent_win=parent_win)
    threading.Thread(target=_bg_probe_batch_versions, daemon=True).start()


# =========================================================================
# 大厂工业级深色卡片 UI 主面板 (v5.11 Studio Pro — Batch & Audit Edition)
# =========================================================================
def show_render_layer_dialog():
    import ctypes
    import tkinter as tk

    if getattr(sys, "_LL_TK_PUMPING_LOCK", False):
        tk_ui_kit.defer_tk_action(show_render_layer_dialog)
        return

    sys._LL_OPENING_RENDER_PANEL = True
    try:
        if os.name == "nt" and hasattr(ctypes, "windll"):
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

    existing_win = getattr(sys, "_LL_RENDER_TK_WIN", None)
    existing_ver = getattr(sys, "_LL_RENDER_WIN_VER", "")
    if existing_win is not None and existing_ver == TOOL_VERSION_TAG:
        try:
            if existing_win.winfo_exists():
                if existing_win.state() != "normal":
                    tk_ui_kit.set_win32_alpha_fast(existing_win, 0)
                    existing_win.deiconify()
                    tk_ui_kit.restore_tk_window_smoothly(existing_win)
                reg_fn = getattr(existing_win, "_ll_register_panel_fn", None)
                if callable(reg_fn):
                    reg_fn()
                saved_poll_fn = getattr(existing_win, "_ll_poll_seq_fn", None)
                if callable(saved_poll_fn):
                    try:
                        saved_poll_fn(force_clear_if_none=True)
                    except TypeError:
                        saved_poll_fn()
                    except Exception:
                        pass
                ver_refresh_fn = getattr(existing_win, "_ll_refresh_ver_fn", None)
                if callable(ver_refresh_fn):
                    tk_ui_kit.defer_tk_action(ver_refresh_fn)
                existing_win.lift()
                existing_win.focus_force()
                sys._LL_OPENING_RENDER_PANEL = False
                return
        except Exception:
            sys._LL_RENDER_TK_WIN = None
    _cleanup_existing_singleton_window()

    pipe = UERenderLayerPipeline()
    std_folders = pipe.detect_project_standard_folders()
    master_seq = pipe.get_active_master_sequence(allow_content_browser_selection=False)
    start_f, end_f_inc, _ = pipe.get_exact_timeline_range(master_seq)
    real_sublevels, cls_lvls, def_light_dir, _ = pipe.scan_mounted_and_folder_sublevels()
    presets, all_preset_paths = pipe.find_mrq_presets(force_rescan=False)
    cfg = pipe.load_config()
    saved_preset_paths = cfg.get("mrq_preset_paths", {})

    # 色彩体系
    C_BG_MAIN       = "#0E1015"
    C_DOCK_BG       = "#11141B"
    C_CARD_BG       = "#161A22"
    C_CARD_HEADER   = "#1C212C"
    C_SUBBAR_BG     = "#12151C"
    C_ACTIVE_ROW_BG = "#162336"
    C_CARD_BORDER   = "#262D3B"
    C_DIVIDER       = "#202632"
    C_INPUT_BG      = "#0B0D12"
    C_INPUT_BORDER  = "#252C3A"
    C_TEXT_MAIN     = "#F1F5F9"
    C_TEXT_SUB      = "#94A3B8"
    C_TEXT_MUTED    = "#5A6578"
    C_ACCENT_BLUE   = "#0A84FF"
    C_ACCENT_CYAN   = "#38BDF8"
    C_ACCENT_GREEN  = "#10B981"
    C_ACCENT_AMBER  = "#F59E0B"
    C_ACCENT_RED    = "#EF4444"
    C_BTN_DARK      = "#212631"
    C_BTN_HOVER     = "#2C3342"
    FONT_UI         = "Microsoft YaHei UI"
    FONT_MONO       = "Consolas"

    master_root = tk_ui_kit.acquire_shared_tk_root()
    win = tk.Toplevel(master_root, bg=C_BG_MAIN)
    win.withdraw()
    try:
        win.attributes("-alpha", 0.0)
    except Exception:
        pass
    tk_ui_kit.set_win32_window_cloaked(win, True)

    sys._LL_RENDER_TK_WIN = win
    sys._LL_RENDER_WIN_VER = TOOL_VERSION_TAG
    win.title(f"UE5 Render Layer & MRQ Pipeline Center  —  v{TOOL_VERSION_TAG} Studio Pro  |  By {AUTHOR_NAME}")
    win.configure(bg=C_BG_MAIN, highlightthickness=0, bd=0)
    win.attributes("-topmost", True)
    win.resizable(True, True)

    for opt_key in (
        "*Frame.takeFocus", "*Label.takeFocus", "*Button.takeFocus",
        "*Button.highlightThickness", "*Checkbutton.takeFocus",
        "*Radiobutton.takeFocus", "*Menubutton.takeFocus", "*Menubutton.highlightThickness",
    ):
        win.option_add(opt_key, 0)

    _dummy_focus_sink = tk.Frame(win, width=0, height=0, bg=C_BG_MAIN, highlightthickness=0, bd=0, takefocus=1)
    _dummy_focus_sink.place(x=-10, y=-10)

    def _clear_entry_focus_on_click(event):
        try:
            w = event.widget
            if w is not None:
                active_pop = getattr(sys, "_LL_ACTIVE_DROPDOWN_POPUP", None)
                if active_pop is not None:
                    is_in_pop = str(w).startswith(str(active_pop))
                    is_trig = bool(getattr(w, "_is_dropdown_trigger", False))
                    if not is_in_pop and not is_trig:
                        tk_ui_kit.close_active_dropdown_popup()
                if not isinstance(w, tk.Entry):
                    _dummy_focus_sink.focus_set()
        except Exception:
            pass

    win.bind("<Button-1>", _clear_entry_focus_on_click, add="+")
    win.bind("<Escape>", lambda e: tk_ui_kit.close_active_dropdown_popup(), add="+")
    win.protocol("WM_DELETE_WINDOW", _cleanup_existing_singleton_window)

    scene_default_mode = "multi" if len(real_sublevels) > 0 else "single"
    init_mode_info = pipe.detect_shot_render_mode_from_sequence(master_seq, fallback_mode=scene_default_mode)
    mode_var = tk.StringVar(master=win, value=init_mode_info["mode"])
    emiss_var = tk.BooleanVar(
        master=win,
        value=bool(init_mode_info["has_emiss"]) if init_mode_info["has_split_layers"] else False,
    )
    inc_ver_var = tk.BooleanVar(master=win, value=True)
    prefix_var = tk.StringVar(master=win, value="night_")
    light_dir_var = tk.StringVar(master=win, value=def_light_dir)
    topmost_var = tk.BooleanVar(master=win, value=True)
    linked_ue_dir_var = tk.StringVar(master=win, value="")
    seq_filter_var = tk.StringVar(master=win, value="")

    _last_synced_seq_pkg = [master_seq.get_path_name().split('.')[0] if pipe._is_uobject_valid(master_seq) else ""]
    _last_synced_range = [(start_f, end_f_inc)]
    _seq_confirmed_open_in_ue = [bool(pipe._is_uobject_valid(master_seq))]

    # 当前镜头版本状态容器与异步扫描令牌
    cur_version_state = {
        "status": "unbound",
        "ue_root_dir": "",
        "publish_dir": "",
        "current_ver": "",
        "current_num": 0,
        "next_inc_ver": "v001",
        "replace_ver": "v001",
        "target_render_dir": "",
        "image_count": 0,
        "pending_empty_ver": "",
        "all_versions": [],
    }
    _ver_scan_token = [0]

    # 共享 UI 引用字典（供子构建函数间绑定交互）
    ui_refs = {
        "lbl_link_badge": None,
        "ent_link_dir": None,
        "lbl_ver_status_badge": None,
        "lbl_mode_auto_badge": None,
        "mode_auto_state": dict(init_mode_info),
        "lbl_tag_inc": None,
        "lbl_tag_rep": None,
        "sync_ver_visuals": None,
        "refresh_transport_ui": None,
        "pilot_camera": None,
        "lvl_StringVars": {},
        "lvl_Menus": {},
        "preset_vars": {},
    }

    def _apply_mode_auto_badge(m_info):
        ui_refs["mode_auto_state"] = dict(m_info)
        lbl_m = ui_refs.get("lbl_mode_auto_badge")
        if lbl_m and lbl_m.winfo_exists():
            cnt = int(m_info.get("existing_count", 0) or 0)
            if m_info.get("has_split_layers"):
                mode_zh = "多层" if m_info.get("mode") == "multi" else "单层"
                lbl_m.config(text=f"● 按序列切至{mode_zh} ({cnt}个)", fg="#34D399")
            else:
                lbl_m.config(text="● 默认推荐 (未拆分)", fg=C_TEXT_MUTED)

    def _sync_render_mode_for_sequence(seq_obj):
        m_info = pipe.detect_shot_render_mode_from_sequence(seq_obj, fallback_mode=scene_default_mode)
        mode_var.set(m_info["mode"])
        if m_info.get("has_split_layers"):
            emiss_var.set(bool(m_info.get("has_emiss")))
        _apply_mode_auto_badge(m_info)

    # =====================================================================
    # 版本状态异步刷新与视觉同步逻辑
    # =====================================================================
    def _apply_version_state_to_ui(v_info):
        cur_version_state.clear()
        cur_version_state.update(v_info)

        lbl_badge = ui_refs.get("lbl_ver_status_badge")
        if lbl_badge and lbl_badge.winfo_exists():
            st = v_info.get("status", "unbound")
            cur_v = v_info.get("current_ver", "")
            img_cnt = int(v_info.get("image_count", 0) or 0)
            pending_v = v_info.get("pending_empty_ver", "")

            if st == "ready" and cur_v:
                if pending_v:
                    lbl_badge.config(text=f"● 当前: {cur_v} ({img_cnt}图 · 待渲 {pending_v})", fg="#34D399")
                else:
                    lbl_badge.config(text=f"● 当前: {cur_v} ({img_cnt}图)", fg="#34D399")
            elif st in ("empty", "no_publish"):
                next_v = v_info.get("next_inc_ver", "v001")
                lbl_badge.config(text=f"● 暂无成图 (首版 {next_v})", fg=C_ACCENT_AMBER)
            else:
                lbl_badge.config(text="● 未绑定路径 (默认 v001)", fg=C_TEXT_MUTED)

        sync_fn = ui_refs.get("sync_ver_visuals")
        if callable(sync_fn):
            sync_fn()

    def _request_async_version_refresh(seq_obj=None, ue_dir_override=None):
        _ver_scan_token[0] += 1
        my_tok = _ver_scan_token[0]

        target_seq = seq_obj if seq_obj is not None else master_seq
        raw_dir = ue_dir_override if ue_dir_override is not None else linked_ue_dir_var.get().strip()

        if not pipe._is_uobject_valid(target_seq) and not raw_dir:
            _apply_version_state_to_ui(pipe.inspect_publish_version_state_from_ue_root(""))
            return

        ep_str, shot_str = pipe.parse_ep_and_shot_from_seq(target_seq)
        ue_root_snap = pipe._normalize_custom_ue_dir_for_shot(raw_dir, ep_str, shot_str) if raw_dir else ""
        if not ue_root_snap:
            _apply_version_state_to_ui(pipe.inspect_publish_version_state_from_ue_root(""))
            return

        lbl_badge = ui_refs.get("lbl_ver_status_badge")
        if lbl_badge and lbl_badge.winfo_exists():
            lbl_badge.config(text="● 检测版本中...", fg=C_ACCENT_CYAN)

        def _bg_scan():
            try:
                res = pipe.inspect_publish_version_state_from_ue_root(ue_root_snap)
            except Exception as exc:
                log_warn("RenderLayer", f"异步刷新版本状态异常: {exc}")
                res = pipe.inspect_publish_version_state_from_ue_root("")

            def _apply_if_latest():
                if my_tok != _ver_scan_token[0]:
                    return
                if not win.winfo_exists():
                    return
                _apply_version_state_to_ui(res)

            tk_ui_kit.defer_tk_action(_apply_if_latest)

        threading.Thread(target=_bg_scan, daemon=True).start()

    def _sync_shot_linked_output_path(seq_obj, prompt_if_missing=False):
        lbl_badge = ui_refs.get("lbl_link_badge")
        ent_dir = ui_refs.get("ent_link_dir")
        if not pipe._is_uobject_valid(seq_obj):
            linked_ue_dir_var.set("")
            if lbl_badge:
                lbl_badge.config(text="● 待选镜头", fg=C_TEXT_MUTED)
            _request_async_version_refresh(None, "")
            return

        ep, shot = pipe.parse_ep_and_shot_from_seq(seq_obj)
        detected_u = pipe.detect_linked_ue_output_root(ep, shot, master_seq=seq_obj)
        if detected_u:
            linked_ue_dir_var.set(detected_u)
            if lbl_badge:
                lbl_badge.config(text="● 已联动", fg=C_ACCENT_GREEN)
            if ent_dir:
                ent_dir.config(fg=C_TEXT_MAIN)
            _request_async_version_refresh(seq_obj, detected_u)
        else:
            linked_ue_dir_var.set("")
            if lbl_badge:
                lbl_badge.config(text="● 未绑定", fg=C_ACCENT_RED)
            if ent_dir:
                ent_dir.config(fg=C_TEXT_MUTED)
            if prompt_if_missing:
                chosen = tk_ui_kit.ask_directory_safe(
                    parent=win,
                    title=f"未检测到 Shot {shot} 的相机联动路径，请指定一次 ue 输出目录 (指定后将自动永久保存)",
                )
                if chosen:
                    norm_c = pipe._strip_publish_or_version_suffix(chosen)
                    pipe.save_linked_ue_output_root(ep, shot, norm_c)
                    linked_ue_dir_var.set(norm_c)
                    if lbl_badge:
                        lbl_badge.config(text="● 已绑定", fg=C_ACCENT_GREEN)
                    if ent_dir:
                        ent_dir.config(fg=C_TEXT_MAIN)
                    _request_async_version_refresh(seq_obj, norm_c)
                    return
            _request_async_version_refresh(seq_obj, "")

    # 注册渲染完成自动刷新当前版本回调
    mrq_monitor.register_session_finished_callback(
        "render_layer_ver_refresh",
        lambda: tk_ui_kit.defer_tk_action(
            lambda: _request_async_version_refresh(master_seq, linked_ue_dir_var.get().strip())
            if win.winfo_exists() else None
        ),
    )

    def _collect_sublevel_map():
        return {k: [x.strip() for x in sv.get().split(",") if x.strip()] for k, sv in ui_refs["lvl_StringVars"].items()}

    def _collect_ui_preset_paths():
        res = {}
        for k, pv in ui_refs["preset_vars"].items():
            val = pv.get().strip()
            res[k] = val if (val.startswith("/") and pipe.asset_sub.does_asset_exist(val)) else ""
        return res

    def _finalize_queue_action(ok, msg, success_title, fail_title):
        """入列后同步版本遥测，成功时释放面板置顶并自动调出 Movie Render Queue 面板"""
        _sync_shot_linked_output_path(master_seq, prompt_if_missing=False)
        if not ok:
            _PopupToplevelMessage(win, fail_title, msg)
            return

        tk_ui_kit.set_win32_topmost(win, False)
        topmost_var.set(False)
        mrq_opened = pipe.open_movie_render_queue_window()
        display_msg = f"{msg}\n\n• 面板联动: 已自动调出 Movie Render Queue 面板" if mrq_opened else msg
        _PopupToplevelMessage(
            win,
            success_title,
            display_msg,
            on_close_cb=pipe.open_movie_render_queue_window if mrq_opened else None,
        )

    def _open_batch_tool():
        _open_batch_enqueue_dialog(
            win,
            pipe,
            initial_filter=seq_filter_var.get().strip(),
            initial_mode=mode_var.get(),
            initial_emiss=bool(emiss_var.get()),
            initial_inc_ver=bool(inc_ver_var.get()),
            template_ue_dir=linked_ue_dir_var.get().strip(),
            sublevel_map_getter=_collect_sublevel_map,
            preset_paths_getter=_collect_ui_preset_paths,
            on_done_cb=_finalize_queue_action,
        )

    def _open_audit_tool():
        _open_layer_audit_and_patch_dialog(
            win,
            pipe,
            master_seq,
            custom_ue_dir=linked_ue_dir_var.get().strip(),
            expected_mode=mode_var.get(),
            include_emiss=bool(emiss_var.get()),
            preset_paths_getter=_collect_ui_preset_paths,
            on_done_cb=_finalize_queue_action,
        )

    # =====================================================================
    # 局部模块构建 1：顶部 Header 仪表盘 + Sequencer 播控台
    # =====================================================================
    def _build_header_and_transport():
        nonlocal master_seq, start_f, end_f_inc

        header_bar = tk.Frame(
            win, bg=C_DOCK_BG,
            highlightbackground=C_CARD_BORDER, highlightcolor=C_CARD_BORDER, highlightthickness=1,
        )
        header_bar.pack(fill="x", padx=14, pady=(10, 5))
        tk.Frame(header_bar, bg=C_ACCENT_BLUE, height=2).pack(fill="x")

        header_body = tk.Frame(header_bar, bg=C_DOCK_BG, padx=14, pady=8)
        header_body.pack(fill="x")

        title_row = tk.Frame(header_body, bg=C_DOCK_BG)
        title_row.pack(fill="x", pady=(0, 7))

        tk.Frame(title_row, bg=C_ACCENT_BLUE, width=4, height=18).pack(side="left", padx=(0, 8))
        tk.Label(
            title_row, text="UE5 PIPELINE", fg="#FFFFFF", bg=C_ACCENT_BLUE,
            font=(FONT_MONO, 8, "bold"), padx=6, pady=1,
        ).pack(side="left", padx=(0, 8))
        tk.Label(
            title_row, text="影视级分层裂变与 MRQ 自动化调度中心",
            fg=C_TEXT_MAIN, bg=C_DOCK_BG, font=(FONT_UI, 11, "bold"),
        ).pack(side="left")
        tk.Label(
            title_row, text="  //  RENDER LAYER & QUEUE AUTOMATION",
            fg=C_TEXT_MUTED, bg=C_DOCK_BG, font=(FONT_MONO, 8),
        ).pack(side="left", pady=(2, 0))

        def _toggle_topmost():
            tk_ui_kit.set_win32_topmost(win, bool(topmost_var.get()))

        tk.Checkbutton(
            title_row, text="窗口置顶", variable=topmost_var, command=_toggle_topmost,
            fg=C_TEXT_SUB, bg=C_DOCK_BG, selectcolor=C_INPUT_BG,
            activebackground=C_DOCK_BG, activeforeground=C_TEXT_MAIN,
            font=(FONT_UI, 8), highlightthickness=0, bd=0, cursor="hand2",
        ).pack(side="right", padx=(12, 0))

        tk.Label(
            title_row, text=f" STUDIO PRO v{TOOL_VERSION_TAG} ",
            fg="#0E1015", bg=C_ACCENT_CYAN, font=(FONT_MONO, 8, "bold"), padx=7, pady=1,
        ).pack(side="right")

        ctx_row = tk.Frame(
            header_body, bg=C_SUBBAR_BG,
            highlightbackground="#222938", highlightcolor="#222938", highlightthickness=1,
            padx=10, pady=5,
        )
        ctx_row.pack(fill="x")

        tk.Label(ctx_row, text="ACTIVE SHOT", fg=C_ACCENT_GREEN, bg="#091512", font=(FONT_MONO, 7, "bold"), padx=5, pady=1).pack(side="left", padx=(0, 6))
        tk.Label(ctx_row, text="母版序列:", fg=C_TEXT_SUB, bg=C_SUBBAR_BG, font=(FONT_UI, 9, "bold")).pack(side="left")

        seq_badge_wrap = tk.Frame(ctx_row, bg="#0B211B", highlightbackground="#10B981", highlightthickness=1)
        seq_badge_wrap.pack(side="left", padx=(6, 6))
        lbl_seq_badge = tk.Label(seq_badge_wrap, text="", fg="#34D399", bg="#0B211B", font=(FONT_MONO, 9, "bold"), padx=10, pady=2)
        lbl_seq_badge.pack()

        tk.Label(
            ctx_row, text="● AUTO-SYNC", fg=C_ACCENT_GREEN, bg="#0D1916",
            font=(FONT_MONO, 7, "bold"), padx=5, pady=1,
        ).pack(side="left", padx=(0, 10))

        tk.Frame(ctx_row, bg=C_CARD_BORDER, width=1, height=18).pack(side="left", padx=(0, 10))
        tk.Label(ctx_row, text="帧区间:", fg=C_TEXT_SUB, bg=C_SUBBAR_BG, font=(FONT_UI, 9, "bold")).pack(side="left")

        frame_badge_wrap = tk.Frame(ctx_row, bg="#0C1E31", highlightbackground="#0284C7", highlightthickness=1)
        frame_badge_wrap.pack(side="left", padx=(6, 8))
        lbl_frame_badge = tk.Label(frame_badge_wrap, text="", fg=C_ACCENT_CYAN, bg="#0C1E31", font=(FONT_MONO, 9, "bold"), padx=10, pady=2)
        lbl_frame_badge.pack()

        def _update_seq_badges(seq_obj, sf, ef_inc, prompt_missing_path=False, sync_mode=True):
            if pipe._is_uobject_valid(seq_obj) and sf is not None and ef_inc is not None:
                total_len = ef_inc - sf + 1
                seq_badge_wrap.config(bg="#0B211B", highlightbackground="#10B981")
                lbl_seq_badge.config(text=f"● {seq_obj.get_name()}", fg="#34D399", bg="#0B211B")
                lbl_frame_badge.config(text=f"{sf:04d} - {ef_inc:04d}  ({total_len}f)", fg=C_ACCENT_CYAN)
            else:
                seq_badge_wrap.config(bg="#241215", highlightbackground=C_ACCENT_RED)
                lbl_seq_badge.config(text="● 未打开母版序列 (请从右侧选择)", fg=C_ACCENT_RED, bg="#241215")
                lbl_frame_badge.config(text="---- ~ ----", fg=C_TEXT_MUTED)
            if sync_mode:
                _sync_render_mode_for_sequence(seq_obj)
            _sync_shot_linked_output_path(seq_obj, prompt_if_missing=prompt_missing_path)

        def _select_and_open_seq_by_path(seq_pkg_path):
            nonlocal master_seq, start_f, end_f_inc
            if seq_pkg_path and pipe.asset_sub.does_asset_exist(seq_pkg_path):
                master_seq = pipe.asset_sub.load_asset(seq_pkg_path)
                if pipe._is_uobject_valid(master_seq):
                    try:
                        unreal.LevelSequenceEditorBlueprintLibrary.open_level_sequence(master_seq)
                    except Exception:
                        pass
                    start_f, end_f_inc, _ = pipe.get_exact_timeline_range(master_seq)
                    _last_synced_seq_pkg[0] = master_seq.get_path_name().split('.')[0]
                    _last_synced_range[0] = (start_f, end_f_inc)
                    _seq_confirmed_open_in_ue[0] = pipe._is_uobject_valid(ue_helpers.get_open_level_sequence_in_editor())
                    _update_seq_badges(master_seq, start_f, end_f_inc, prompt_missing_path=True)
                    if getattr(sys, "_LL_CAM_ACTOR_PILOT_ACTIVE", False) and callable(ui_refs.get("pilot_camera")):
                        ui_refs["pilot_camera"](master_seq)
                    if callable(ui_refs.get("refresh_transport_ui")):
                        ui_refs["refresh_transport_ui"]()

        def _refresh_master_seq(allow_cb=True):
            nonlocal master_seq, start_f, end_f_inc
            master_seq = pipe.get_active_master_sequence(allow_content_browser_selection=allow_cb)
            if pipe._is_uobject_valid(master_seq):
                try:
                    unreal.LevelSequenceEditorBlueprintLibrary.open_level_sequence(master_seq)
                except Exception:
                    pass
            start_f, end_f_inc, _ = pipe.get_exact_timeline_range(master_seq)
            _last_synced_seq_pkg[0] = master_seq.get_path_name().split('.')[0] if pipe._is_uobject_valid(master_seq) else ""
            _last_synced_range[0] = (start_f, end_f_inc)
            _seq_confirmed_open_in_ue[0] = pipe._is_uobject_valid(ue_helpers.get_open_level_sequence_in_editor())
            _update_seq_badges(master_seq, start_f, end_f_inc, prompt_missing_path=True)
            if getattr(sys, "_LL_CAM_ACTOR_PILOT_ACTIVE", False) and pipe._is_uobject_valid(master_seq) and callable(ui_refs.get("pilot_camera")):
                ui_refs["pilot_camera"](master_seq)
            if callable(ui_refs.get("refresh_transport_ui")):
                ui_refs["refresh_transport_ui"]()

        def _open_current_output_dir():
            # 优先匹配当前镜头在 MRQ 队列中的目录，其次打开探测到的最新版本渲染目录，再回退 ue 根目录
            cand_dir = ""
            if pipe._is_uobject_valid(master_seq):
                _, cur_shot = pipe.parse_ep_and_shot_from_seq(master_seq)
                for q_dir, _ in mrq_monitor.extract_active_shot_groups_from_queue():
                    if ue_helpers.matches_shot_token(q_dir, cur_shot):
                        cand_dir = q_dir
                        break
            if not cand_dir:
                for p in (
                    cur_version_state.get("target_render_dir", ""),
                    cur_version_state.get("publish_dir", ""),
                    linked_ue_dir_var.get().strip(),
                    _extract_output_dir_from_active_queue(),
                ):
                    if p and os.path.exists(p):
                        cand_dir = p
                        break
            if not open_folder_in_explorer(cand_dir):
                _PopupToplevelMessage(win, "提示", "当前尚未生成输出目录或路径尚不存在！请先点击底部绿色按钮生成队列或指定输出路径。")

        btn_open_dir = tk.Button(
            ctx_row, text="打开输出文件夹 ↗", command=lambda: tk_ui_kit.defer_tk_action(_open_current_output_dir),
            bg=C_BTN_DARK, fg=C_ACCENT_AMBER, activebackground=C_BTN_HOVER, activeforeground="#FFFFFF",
            font=(FONT_UI, 8, "bold"), relief="flat", bd=0, padx=10, pady=3, cursor="hand2",
        )
        btn_open_dir.pack(side="right", padx=(3, 0))
        tk_ui_kit.bind_hover(btn_open_dir, C_BTN_DARK, C_BTN_HOVER)

        btn_pick_seq = tk.Button(
            ctx_row, text="拾取UE选中序列", command=lambda: tk_ui_kit.defer_tk_action(lambda: _refresh_master_seq(True)),
            bg=C_BTN_DARK, fg=C_TEXT_MAIN, activebackground=C_BTN_HOVER, activeforeground="#FFFFFF",
            font=(FONT_UI, 8), relief="flat", bd=0, padx=10, pady=3, cursor="hand2",
        )
        btn_pick_seq.pack(side="right", padx=3)
        tk_ui_kit.bind_hover(btn_pick_seq, C_BTN_DARK, C_BTN_HOVER)

        seq_menu_ref = [None]
        seq_flt_menu_ref = [None]

        def _populate_seq_menu():
            sm = seq_menu_ref[0]
            if not sm:
                return
            sm.delete(0, "end")
            master_items = pipe.list_all_master_sequences_in_project()
            raw_flt = seq_filter_var.get().strip()
            flt_low = raw_flt.lower()

            if flt_low:
                prefix_matched = [(n, p) for n, p in master_items if n.lower().startswith(flt_low)]
                contains_matched = [(n, p) for n, p in master_items if not n.lower().startswith(flt_low) and flt_low in n.lower()]
                filtered_items = prefix_matched + contains_matched
            else:
                filtered_items = master_items

            if filtered_items:
                if flt_low:
                    sm.add_command(
                        label=f"  [筛选前缀 '{raw_flt}' : 共匹配 {len(filtered_items)} / {len(master_items)} 个镜头]",
                        state="disabled",
                    )
                    sm.add_separator()
                for short_name, pkg_p in filtered_items:
                    sm.add_command(label=f"  {short_name}", command=lambda p=pkg_p: _select_and_open_seq_by_path(p))
            else:
                if flt_low:
                    sm.add_command(label=f"  (未找到匹配前缀 '{raw_flt}' 的母版序列)", state="disabled")
                    sm.add_separator()
                    sm.add_command(label="  ✖ 清空筛选前缀并显示全部镜头", command=lambda: seq_filter_var.set(""))
                else:
                    sm.add_command(label="(工程中暂未找到母版主镜头序列)", state="disabled")

        btn_batch_shots = tk.Button(
            ctx_row, text="批量渲染", command=lambda: tk_ui_kit.defer_tk_action(_open_batch_tool),
            bg="#0F2A38", fg=C_ACCENT_CYAN, activebackground="#163E52", activeforeground="#FFFFFF",
            font=(FONT_UI, 8, "bold"), relief="flat", bd=0, padx=10, pady=3, cursor="hand2",
        )
        btn_batch_shots.pack(side="right", padx=(3, 0))
        tk_ui_kit.bind_hover(btn_batch_shots, "#0F2A38", "#163E52", C_ACCENT_CYAN, "#FFFFFF")

        mb_seq, seq_menu = tk_ui_kit.create_slate_dropdown_button(
            ctx_row, "选择母版镜头 ▾", win, style="primary", padx=11, pady=3, before_open_cb=_populate_seq_menu
        )
        seq_menu_ref[0] = seq_menu
        _populate_seq_menu()
        mb_seq.pack(side="right", padx=(3, 3))

        flt_capsule = tk.Frame(
            ctx_row, bg="#0F131A",
            highlightbackground="#283142", highlightcolor=C_ACCENT_BLUE, highlightthickness=1,
            padx=6, pady=2,
        )
        flt_capsule.pack(side="right", padx=(4, 2))
        tk.Label(flt_capsule, text="镜头前缀:", fg=C_TEXT_SUB, bg="#0F131A", font=(FONT_UI, 8)).pack(side="left", padx=(2, 4))
        tk.Entry(
            flt_capsule, textvariable=seq_filter_var, width=9,
            bg=C_INPUT_BG, fg=C_TEXT_MAIN, insertbackground="#FFFFFF",
            relief="flat", highlightbackground=C_INPUT_BORDER, highlightcolor=C_ACCENT_BLUE, highlightthickness=1,
            font=(FONT_MONO, 8, "bold"),
        ).pack(side="left", ipady=2)

        def _populate_seq_prefix_candidates():
            fm = seq_flt_menu_ref[0]
            if not fm:
                return
            fm.delete(0, "end")
            master_items = pipe.list_all_master_sequences_in_project()
            fm.add_command(label=f"  全部镜头 (All - 共 {len(master_items)} 个)", command=lambda: seq_filter_var.set(""))

            prefix_counts = {}
            for s_name, _ in master_items:
                if "_" in s_name:
                    pfx = s_name.split("_")[0] + "_"
                    prefix_counts[pfx] = prefix_counts.get(pfx, 0) + 1
                else:
                    m_p = re.match(r'^([a-zA-Z]+)', s_name)
                    if m_p:
                        pfx = m_p.group(1)
                        prefix_counts[pfx] = prefix_counts.get(pfx, 0) + 1

            if prefix_counts:
                fm.add_separator()
                for pfx_str, cnt in sorted(prefix_counts.items(), key=lambda x: x[0].lower()):
                    fm.add_command(label=f"  设为前缀: '{pfx_str}'   ({cnt} 个镜头)", command=lambda v=pfx_str: seq_filter_var.set(v))

        mb_seq_flt, seq_flt_menu = tk_ui_kit.create_slate_dropdown_button(
            flt_capsule, "▾", win, style="secondary", padx=5, pady=1, before_open_cb=_populate_seq_prefix_candidates
        )
        seq_flt_menu_ref[0] = seq_flt_menu
        mb_seq_flt.pack(side="left", padx=(2, 0))

        btn_clr_seq_flt = tk.Label(flt_capsule, text="×", fg=C_TEXT_MUTED, bg="#0F131A", font=(FONT_MONO, 9, "bold"), padx=4, cursor="hand2")
        btn_clr_seq_flt.pack(side="left", padx=(1, 0))
        btn_clr_seq_flt.bind("<Button-1>", lambda e: seq_filter_var.set(""))
        btn_clr_seq_flt.bind("<Enter>", lambda e: btn_clr_seq_flt.config(fg="#FFFFFF"))
        btn_clr_seq_flt.bind("<Leave>", lambda e: btn_clr_seq_flt.config(fg=C_ACCENT_AMBER if seq_filter_var.get().strip() else C_TEXT_MUTED))

        def _on_seq_filter_var_changed(*args):
            has_flt = bool(seq_filter_var.get().strip())
            flt_capsule.config(highlightbackground=C_ACCENT_BLUE if has_flt else "#283142")
            btn_clr_seq_flt.config(fg=C_ACCENT_AMBER if has_flt else C_TEXT_MUTED)

        seq_filter_var.trace_add("write", _on_seq_filter_var_changed)

        # --- Sequencer 播控台 + 锁定摄影机本体 ---
        transport_row = tk.Frame(
            header_body, bg=C_SUBBAR_BG,
            highlightbackground="#222938", highlightcolor="#222938", highlightthickness=1,
            height=36,
        )
        transport_row.pack(fill="x", pady=(6, 0))
        transport_row.pack_propagate(False)

        transport_inner = tk.Frame(transport_row, bg=C_SUBBAR_BG, padx=10)
        transport_inner.pack(fill="both", expand=True)

        def _ensure_sequencer_ready():
            cur_s = None
            try:
                cand = ue_helpers.get_open_level_sequence_in_editor()
                if pipe._is_uobject_valid(cand):
                    cur_s = cand
            except Exception:
                pass
            if not cur_s and pipe._is_uobject_valid(master_seq):
                try:
                    unreal.LevelSequenceEditorBlueprintLibrary.open_level_sequence(master_seq)
                    cur_s = master_seq
                except Exception:
                    pass
            return cur_s

        def _get_current_playhead_frame():
            try:
                if hasattr(unreal.LevelSequenceEditorBlueprintLibrary, "get_current_local_time"):
                    return int(unreal.LevelSequenceEditorBlueprintLibrary.get_current_local_time())
                if hasattr(unreal.LevelSequenceEditorBlueprintLibrary, "get_current_time"):
                    return int(unreal.LevelSequenceEditorBlueprintLibrary.get_current_time())
            except Exception:
                pass
            return int(start_f) if start_f is not None else 0

        def _is_sequencer_playing():
            try:
                return bool(unreal.LevelSequenceEditorBlueprintLibrary.is_playing())
            except Exception:
                return False

        def _find_shot_camera_actor(seq_obj=None):
            target_seq = seq_obj or master_seq or _ensure_sequencer_ready()
            shot_str = ""
            seq_name_low = ""
            if pipe._is_uobject_valid(target_seq):
                _, shot_num = pipe.parse_ep_and_shot_from_seq(target_seq)
                shot_str = str(shot_num).lower()
                seq_name_low = target_seq.get_name().lower()

            world = unreal.EditorLevelLibrary.get_editor_world()
            all_cams = ue_helpers.find_actors_of_class(world, unreal.CameraActor)
            if not all_cams:
                return None

            if shot_str:
                for act in all_cams:
                    lbl = act.get_actor_label().lower()
                    if ue_helpers.matches_cam_shot_token(lbl, shot_str) and isinstance(act, unreal.CineCameraActor):
                        return act
                for act in all_cams:
                    lbl = act.get_actor_label().lower()
                    if ue_helpers.matches_shot_token(lbl, shot_str) and isinstance(act, unreal.CineCameraActor):
                        return act
                for act in all_cams:
                    lbl = act.get_actor_label().lower()
                    if ue_helpers.matches_shot_token(lbl, shot_str) or (seq_name_low and seq_name_low in lbl):
                        return act

            try:
                for sel_a in (pipe.actor_sub.get_selected_level_actors() or []):
                    if pipe._is_uobject_valid(sel_a) and isinstance(sel_a, (unreal.CineCameraActor, unreal.CameraActor)):
                        return sel_a
            except Exception:
                pass

            return all_cams[0]

        def _pilot_shot_camera_actor_directly(seq_obj=None):
            cam_act = _find_shot_camera_actor(seq_obj)
            if not pipe._is_uobject_valid(cam_act):
                return None

            try:
                if hasattr(unreal.LevelSequenceEditorBlueprintLibrary, "set_lock_camera_cut_to_viewport"):
                    unreal.LevelSequenceEditorBlueprintLibrary.set_lock_camera_cut_to_viewport(False)
            except Exception:
                pass

            lvl_ed_sub = None
            try:
                if hasattr(unreal, "LevelEditorSubsystem"):
                    lvl_ed_sub = unreal.get_editor_subsystem(unreal.LevelEditorSubsystem)
            except Exception:
                lvl_ed_sub = None

            try:
                if lvl_ed_sub and hasattr(lvl_ed_sub, "eject_pilot_level_actor"):
                    lvl_ed_sub.eject_pilot_level_actor()
                elif hasattr(unreal.EditorLevelLibrary, "eject_pilot_level_actor"):
                    unreal.EditorLevelLibrary.eject_pilot_level_actor()
            except Exception:
                pass

            try:
                if lvl_ed_sub and hasattr(lvl_ed_sub, "pilot_level_actor"):
                    lvl_ed_sub.pilot_level_actor(cam_act)
                else:
                    unreal.EditorLevelLibrary.pilot_level_actor(cam_act)
            except Exception as exc:
                log_warn("RenderLayer", f"Pilot 锁定摄影机本体提示: {exc}")

            try:
                pipe.actor_sub.set_selected_level_actors([cam_act])
            except Exception:
                pass

            sys._LL_CAM_ACTOR_PILOT_ACTIVE = True
            sys._LL_PILOTED_CAM_ACTOR_PATH = cam_act.get_path_name()
            return cam_act

        ui_refs["pilot_camera"] = _pilot_shot_camera_actor_directly

        def _eject_piloted_camera_actor():
            lvl_ed_sub = None
            try:
                if hasattr(unreal, "LevelEditorSubsystem"):
                    lvl_ed_sub = unreal.get_editor_subsystem(unreal.LevelEditorSubsystem)
            except Exception:
                lvl_ed_sub = None

            try:
                if lvl_ed_sub and hasattr(lvl_ed_sub, "eject_pilot_level_actor"):
                    lvl_ed_sub.eject_pilot_level_actor()
                elif hasattr(unreal.EditorLevelLibrary, "eject_pilot_level_actor"):
                    unreal.EditorLevelLibrary.eject_pilot_level_actor()
            except Exception as exc:
                log_warn("RenderLayer", f"退出摄影机视口锁定提示: {exc}")

            sys._LL_CAM_ACTOR_PILOT_ACTIVE = False
            sys._LL_PILOTED_CAM_ACTOR_PATH = ""

        def _is_camera_actor_piloted():
            return bool(getattr(sys, "_LL_CAM_ACTOR_PILOT_ACTIVE", False))

        def _set_playhead_frame(target_frame, pause_if_playing=True):
            if target_frame is None:
                return
            _ensure_sequencer_ready()
            try:
                if pause_if_playing and _is_sequencer_playing():
                    unreal.LevelSequenceEditorBlueprintLibrary.pause()
            except Exception:
                pass
            try:
                tf = int(target_frame)
                if hasattr(unreal.LevelSequenceEditorBlueprintLibrary, "set_current_local_time"):
                    unreal.LevelSequenceEditorBlueprintLibrary.set_current_local_time(tf)
                elif hasattr(unreal.LevelSequenceEditorBlueprintLibrary, "set_current_time"):
                    unreal.LevelSequenceEditorBlueprintLibrary.set_current_time(tf)
                if hasattr(unreal.LevelSequenceEditorBlueprintLibrary, "force_update"):
                    unreal.LevelSequenceEditorBlueprintLibrary.force_update()
            except Exception as exc:
                log_warn("RenderLayer", f"跳转时间线帧提示: {exc}")
            _refresh_transport_ui()

        left_deck = tk.Frame(transport_inner, bg=C_SUBBAR_BG)
        left_deck.pack(side="left", fill="y", pady=5)
        tk.Label(left_deck, text="TRANSPORT", fg=C_ACCENT_CYAN, bg="#0A121E", font=(FONT_MONO, 7, "bold"), padx=6).pack(side="left", fill="y", padx=(0, 6))

        def _draw_vector_transport_icon(cv, icon_type, color):
            cv.delete("all")
            if icon_type == "first":
                cv.create_rectangle(2, 3, 4, 11, fill=color, outline="")
                cv.create_polygon(11, 3, 5, 7, 11, 11, fill=color, outline="")
            elif icon_type == "prev":
                cv.create_polygon(9, 3, 3, 7, 9, 11, fill=color, outline="")
                cv.create_rectangle(10, 4, 12, 10, fill=color, outline="")
            elif icon_type == "play":
                cv.create_polygon(3, 2, 12, 7, 3, 12, fill=color, outline="")
            elif icon_type == "pause":
                cv.create_rectangle(3, 2, 6, 12, fill=color, outline="")
                cv.create_rectangle(8, 2, 11, 12, fill=color, outline="")
            elif icon_type == "next":
                cv.create_rectangle(2, 4, 4, 10, fill=color, outline="")
                cv.create_polygon(5, 3, 11, 7, 5, 11, fill=color, outline="")
            elif icon_type == "last":
                cv.create_polygon(3, 3, 9, 7, 3, 11, fill=color, outline="")
                cv.create_rectangle(10, 3, 12, 11, fill=color, outline="")
            elif icon_type == "cam_unlock":
                cv.create_rectangle(1, 4, 10, 11, outline=color, width=1)
                cv.create_polygon(10, 6, 14, 3, 14, 11, 10, 9, outline=color, fill="", width=1)
            elif icon_type == "cam_lock":
                cv.create_rectangle(1, 3, 10, 11, fill=color, outline="")
                cv.create_polygon(10, 6, 15, 3, 15, 11, 10, 8, fill=color, outline="")
                cv.create_oval(3, 5, 6, 8, fill="#0B192C", outline="")

        def _create_fixed_transport_pill(parent, width_px, icon_type, text_str, cmd_cb, icon_col=C_ACCENT_CYAN, fg_norm=C_TEXT_MAIN):
            bg_norm, bg_hov, bd_norm, bd_hov = "#1B202B", "#272F3F", "#2B3344", C_ACCENT_CYAN
            box = tk.Frame(parent, width=width_px, height=24, bg=bg_norm, highlightbackground=bd_norm, highlightcolor=bd_hov, highlightthickness=1, cursor="hand2")
            box.pack(side="left", padx=2)
            box.pack_propagate(False)
            inner_f = tk.Frame(box, bg=bg_norm, cursor="hand2")
            inner_f.place(relx=0.5, rely=0.5, anchor="center")
            ic_cv = tk.Canvas(inner_f, width=14, height=14, bg=bg_norm, highlightthickness=0, bd=0, cursor="hand2")
            ic_cv.pack(side="left", padx=(0, 3))
            _draw_vector_transport_icon(ic_cv, icon_type, icon_col)
            lbl = tk.Label(inner_f, text=text_str, fg=fg_norm, bg=bg_norm, font=(FONT_UI, 8, "bold"), cursor="hand2")
            lbl.pack(side="left")

            def _en(e):
                box.config(bg=bg_hov, highlightbackground=bd_hov)
                inner_f.config(bg=bg_hov)
                ic_cv.config(bg=bg_hov)
                lbl.config(bg=bg_hov, fg="#FFFFFF")
                _draw_vector_transport_icon(ic_cv, icon_type, "#FFFFFF")

            def _lv(e):
                box.config(bg=bg_norm, highlightbackground=bd_norm)
                inner_f.config(bg=bg_norm)
                ic_cv.config(bg=bg_norm)
                lbl.config(bg=bg_norm, fg=fg_norm)
                _draw_vector_transport_icon(ic_cv, icon_type, icon_col)

            for w in (box, inner_f, ic_cv, lbl):
                w.bind("<Enter>", _en)
                w.bind("<Leave>", _lv)
                w.bind("<Button-1>", lambda e: (cmd_cb(), "break")[1])
            return box

        _create_fixed_transport_pill(left_deck, 70, "first", "最前一帧", lambda: _set_playhead_frame(start_f, True) if start_f is not None else None)
        _create_fixed_transport_pill(
            left_deck, 54, "prev", "-1帧",
            lambda: _set_playhead_frame(max(int(start_f), _get_current_playhead_frame() - 1), True) if (start_f is not None and end_f_inc is not None) else None,
            icon_col=C_TEXT_SUB, fg_norm=C_TEXT_SUB,
        )

        play_box = tk.Frame(left_deck, width=98, height=24, bg="#0D9468", highlightbackground=C_ACCENT_GREEN, highlightcolor=C_ACCENT_GREEN, highlightthickness=1, cursor="hand2")
        play_box.pack(side="left", padx=3)
        play_box.pack_propagate(False)
        play_inner = tk.Frame(play_box, bg="#0D9468", cursor="hand2")
        play_inner.place(relx=0.5, rely=0.5, anchor="center")
        play_ic_cv = tk.Canvas(play_inner, width=14, height=14, bg="#0D9468", highlightthickness=0, bd=0, cursor="hand2")
        play_ic_cv.pack(side="left", padx=(0, 3))
        _draw_vector_transport_icon(play_ic_cv, "play", "#FFFFFF")
        play_lbl = tk.Label(play_inner, text="播放序列", fg="#FFFFFF", bg="#0D9468", font=(FONT_UI, 8, "bold"), cursor="hand2")
        play_lbl.pack(side="left")

        play_hover_state = [False]
        _last_play_vis_sig = [None]

        def _apply_play_box_colors():
            playing = _is_sequencer_playing()
            is_hov = play_hover_state[0]
            if _last_play_vis_sig[0] == (playing, is_hov):
                return
            _last_play_vis_sig[0] = (playing, is_hov)
            if playing:
                bg_c, bd_c, ic_t, txt_s = ("#F59E0B" if is_hov else "#D97706"), ("#FBBF24" if is_hov else C_ACCENT_AMBER), "pause", "暂停播放"
            else:
                bg_c, bd_c, ic_t, txt_s = ("#10B981" if is_hov else "#0D9468"), ("#34D399" if is_hov else C_ACCENT_GREEN), "play", "播放序列"
            play_box.config(bg=bg_c, highlightbackground=bd_c)
            play_inner.config(bg=bg_c)
            play_ic_cv.config(bg=bg_c)
            play_lbl.config(bg=bg_c, text=txt_s)
            _draw_vector_transport_icon(play_ic_cv, ic_t, "#FFFFFF")

        def _on_toggle_play_pause():
            _ensure_sequencer_ready()
            try:
                if _is_sequencer_playing():
                    unreal.LevelSequenceEditorBlueprintLibrary.pause()
                else:
                    cur_f = _get_current_playhead_frame()
                    if start_f is not None and end_f_inc is not None and cur_f >= int(end_f_inc):
                        if hasattr(unreal.LevelSequenceEditorBlueprintLibrary, "set_current_local_time"):
                            unreal.LevelSequenceEditorBlueprintLibrary.set_current_local_time(int(start_f))
                    unreal.LevelSequenceEditorBlueprintLibrary.play()
            except Exception as exc:
                log_warn("RenderLayer", f"播放/暂停控制提示: {exc}")
            _refresh_transport_ui()

        for pw in (play_box, play_inner, play_ic_cv, play_lbl):
            pw.bind("<Enter>", lambda e: (play_hover_state.__setitem__(0, True), _apply_play_box_colors()))
            pw.bind("<Leave>", lambda e: (play_hover_state.__setitem__(0, False), _apply_play_box_colors()))
            pw.bind("<Button-1>", lambda e: (_on_toggle_play_pause(), "break")[1])

        _create_fixed_transport_pill(
            left_deck, 54, "next", "+1帧",
            lambda: _set_playhead_frame(min(int(end_f_inc), _get_current_playhead_frame() + 1), True) if (start_f is not None and end_f_inc is not None) else None,
            icon_col=C_TEXT_SUB, fg_norm=C_TEXT_SUB,
        )
        _create_fixed_transport_pill(left_deck, 70, "last", "最后一帧", lambda: _set_playhead_frame(end_f_inc, True) if end_f_inc is not None else None)

        tk.Frame(left_deck, bg=C_CARD_BORDER, width=1).pack(side="left", fill="y", padx=6, pady=3)

        cam_lock_box = tk.Frame(left_deck, width=102, height=24, bg="#1B202B", highlightbackground="#2B3344", highlightcolor=C_ACCENT_BLUE, highlightthickness=1, cursor="hand2")
        cam_lock_box.pack(side="left", padx=(0, 2))
        cam_lock_box.pack_propagate(False)
        cam_lock_inner = tk.Frame(cam_lock_box, bg="#1B202B", cursor="hand2")
        cam_lock_inner.place(relx=0.5, rely=0.5, anchor="center")
        cam_lock_cv = tk.Canvas(cam_lock_inner, width=16, height=14, bg="#1B202B", highlightthickness=0, bd=0, cursor="hand2")
        cam_lock_cv.pack(side="left", padx=(0, 4))
        cam_lock_lbl = tk.Label(cam_lock_inner, text="锁定相机", fg=C_TEXT_MAIN, bg="#1B202B", font=(FONT_UI, 8, "bold"), cursor="hand2")
        cam_lock_lbl.pack(side="left")

        cam_hover_state = [False]
        _last_cam_vis_sig = [None]

        def _apply_cam_lock_visuals():
            locked = _is_camera_actor_piloted()
            is_hov = cam_hover_state[0]
            if _last_cam_vis_sig[0] == (locked, is_hov):
                return
            _last_cam_vis_sig[0] = (locked, is_hov)
            if locked:
                bg_c, bd_c, fg_c, ic_c, ic_mode, txt_s = ("#1D4ED8" if is_hov else "#0A84FF"), ("#7DD3FC" if is_hov else "#38BDF8"), "#FFFFFF", "#FFFFFF", "cam_lock", "已锁相机"
            else:
                bg_c, bd_c, fg_c, ic_c, ic_mode, txt_s = ("#272F3F" if is_hov else "#1B202B"), (C_ACCENT_CYAN if is_hov else "#2B3344"), ("#FFFFFF" if is_hov else C_TEXT_SUB), ("#FFFFFF" if is_hov else C_ACCENT_CYAN), "cam_unlock", "锁定相机"
            cam_lock_box.config(bg=bg_c, highlightbackground=bd_c)
            cam_lock_inner.config(bg=bg_c)
            cam_lock_cv.config(bg=bg_c)
            cam_lock_lbl.config(bg=bg_c, fg=fg_c, text=txt_s)
            _draw_vector_transport_icon(cam_lock_cv, ic_mode, ic_c)

        def _on_toggle_lock_camera_viewport():
            _ensure_sequencer_ready()
            if _is_camera_actor_piloted():
                _eject_piloted_camera_actor()
            else:
                cam_obj = _pilot_shot_camera_actor_directly(master_seq)
                if not cam_obj:
                    _PopupToplevelMessage(win, "未找到摄影机", "当前场景中未找到与该镜头对应的 CineCameraActor / CameraActor！")
            _refresh_transport_ui()

        for cw in (cam_lock_box, cam_lock_inner, cam_lock_cv, cam_lock_lbl):
            cw.bind("<Enter>", lambda e: (cam_hover_state.__setitem__(0, True), _apply_cam_lock_visuals()))
            cw.bind("<Leave>", lambda e: (cam_hover_state.__setitem__(0, False), _apply_cam_lock_visuals()))
            cw.bind("<Button-1>", lambda e: (_on_toggle_lock_camera_viewport(), "break")[1])
        _apply_cam_lock_visuals()

        tk.Frame(transport_inner, bg=C_CARD_BORDER, width=1).pack(side="left", fill="y", padx=8, pady=7)

        right_deck = tk.Frame(transport_inner, bg=C_SUBBAR_BG)
        right_deck.pack(side="right", fill="y", pady=5)

        readout_box = tk.Frame(right_deck, width=142, height=24, bg=C_INPUT_BG, highlightbackground="#252E3E", highlightcolor="#252E3E", highlightthickness=1)
        readout_box.pack(side="left", padx=(6, 4))
        readout_box.pack_propagate(False)
        lbl_cur_frame_readout = tk.Label(readout_box, text="F: ---- / ----", fg=C_ACCENT_CYAN, bg=C_INPUT_BG, font=(FONT_MONO, 8, "bold"))
        lbl_cur_frame_readout.place(relx=0.5, rely=0.5, anchor="center")

        state_box = tk.Frame(right_deck, width=82, height=24, bg="#0B0D12", highlightbackground="#1F2532", highlightcolor="#1F2532", highlightthickness=1)
        state_box.pack(side="left")
        state_box.pack_propagate(False)
        lbl_play_state_tag = tk.Label(state_box, text="● PAUSED", fg=C_TEXT_MUTED, bg="#0B0D12", font=(FONT_MONO, 8, "bold"))
        lbl_play_state_tag.place(relx=0.5, rely=0.5, anchor="center")

        scrub_wrap = tk.Frame(transport_inner, bg=C_SUBBAR_BG)
        scrub_wrap.pack(side="left", fill="both", expand=True, pady=6)
        scrub_cv = tk.Canvas(scrub_wrap, height=22, bg=C_INPUT_BG, highlightbackground="#242C3C", highlightcolor=C_ACCENT_BLUE, highlightthickness=1, bd=0, cursor="hand2")
        scrub_cv.pack(fill="both", expand=True)

        def _scrub_to_mouse_x(event_x):
            if start_f is None or end_f_inc is None:
                return
            w = max(1, scrub_cv.winfo_width() - 12)
            ratio = max(0.0, min(1.0, float(event_x - 6) / float(w)))
            target_f = int(round(start_f + ratio * (end_f_inc - start_f)))
            _set_playhead_frame(target_f, pause_if_playing=True)

        scrub_cv.bind("<Button-1>", lambda e: _scrub_to_mouse_x(e.x))
        scrub_cv.bind("<B1-Motion>", lambda e: _scrub_to_mouse_x(e.x))

        _last_scrub_sig = [None]
        _last_readout_sig = [None]

        def _refresh_transport_ui():
            playing = _is_sequencer_playing()
            cur_f = _get_current_playhead_frame()
            _apply_play_box_colors()
            _apply_cam_lock_visuals()

            if _last_readout_sig[0] != (playing, cur_f, start_f, end_f_inc):
                _last_readout_sig[0] = (playing, cur_f, start_f, end_f_inc)
                if playing:
                    lbl_play_state_tag.config(text="● PLAYING", fg=C_ACCENT_AMBER)
                    state_box.config(highlightbackground="#5C3D10")
                else:
                    lbl_play_state_tag.config(text="● PAUSED", fg=C_TEXT_MUTED)
                    state_box.config(highlightbackground="#1F2532")

                if start_f is not None and end_f_inc is not None:
                    lbl_cur_frame_readout.config(text=f"F: {cur_f:04d} / {end_f_inc:04d}", fg=C_ACCENT_AMBER if playing else C_ACCENT_CYAN)

            if start_f is not None and end_f_inc is not None:
                clamped_f = max(int(start_f), min(int(end_f_inc), int(cur_f)))
                raw_w, raw_h = scrub_cv.winfo_width(), scrub_cv.winfo_height()
                if raw_w < 30:
                    return
                w, h = max(30, raw_w), max(16, raw_h)
                cur_sig = (clamped_f, int(start_f), int(end_f_inc), playing, w, h)
                if cur_sig == _last_scrub_sig[0]:
                    return
                _last_scrub_sig[0] = cur_sig

                scrub_cv.delete("all")
                pad_x = 6
                track_w = max(10, w - pad_x * 2)
                span = max(1, int(end_f_inc) - int(start_f))
                ratio = float(clamped_f - int(start_f)) / float(span)
                playhead_x = pad_x + int(ratio * track_w)
                mid_y = h // 2
                scrub_cv.create_rectangle(pad_x, mid_y - 2, w - pad_x, mid_y + 2, fill="#161B24", outline="")
                for i in range(21):
                    tx = pad_x + int((track_w * i) / 20)
                    tick_h = 4 if i % 5 == 0 else 2
                    scrub_cv.create_line(tx, h - tick_h - 1, tx, h - 1, fill="#283142" if i % 5 == 0 else "#1B212D", width=1)
                bar_col = C_ACCENT_AMBER if playing else C_ACCENT_BLUE
                glow_bg = "#36250E" if playing else "#122642"
                if playhead_x > pad_x:
                    scrub_cv.create_rectangle(pad_x, 3, playhead_x, h - 3, fill=glow_bg, outline="")
                    scrub_cv.create_rectangle(pad_x, mid_y - 1, playhead_x, mid_y + 2, fill=bar_col, outline="")
                scrub_cv.create_line(playhead_x, 1, playhead_x, h - 1, fill="#FFFFFF", width=1)
                scrub_cv.create_polygon(playhead_x - 4, 1, playhead_x + 4, 1, playhead_x, 6, fill=bar_col, outline="#FFFFFF")
            elif _last_scrub_sig[0] != "empty":
                _last_scrub_sig[0] = "empty"
                lbl_cur_frame_readout.config(text="F: ---- / ----", fg=C_TEXT_MUTED)
                scrub_cv.delete("all")

        scrub_cv.bind("<Configure>", lambda e: _refresh_transport_ui())
        ui_refs["refresh_transport_ui"] = _refresh_transport_ui
        return _update_seq_badges, _refresh_master_seq

    # =====================================================================
    # 局部模块构建 2：01 分层模式 + 02 当前版本显示与路径联动
    # =====================================================================
    def _build_mode_and_version_cards():
        row1_container = tk.Frame(win, bg=C_BG_MAIN, height=148)
        row1_container.pack(fill="x", padx=14, pady=4)
        row1_container.pack_propagate(False)
        row1_container.grid_propagate(False)
        row1_container.columnconfigure(0, weight=54, uniform="row1_bento")
        row1_container.columnconfigure(1, weight=46, uniform="row1_bento")
        row1_container.rowconfigure(0, weight=1)

        # --- Card 01: 分层渲染模式 ---
        card_mode = tk.Frame(row1_container, bg=C_CARD_BG, highlightbackground=C_CARD_BORDER, highlightcolor=C_CARD_BORDER, highlightthickness=1)
        card_mode.grid(row=0, column=0, sticky="nsew", padx=(0, 5))
        card_mode.pack_propagate(False)

        hdr_mode = tk_ui_kit.create_section_header(card_mode, "01", "分层渲染模式 (RENDER LAYER MODE)", subtitle_en="AUTO SYNC", bar_color=C_ACCENT_BLUE)
        lbl_mode_auto_badge = tk.Label(
            hdr_mode, text="● 检测中...", fg=C_TEXT_MUTED, bg=C_CARD_HEADER,
            font=(FONT_UI, 8, "bold"),
        )
        lbl_mode_auto_badge.pack(side="right")
        ui_refs["lbl_mode_auto_badge"] = lbl_mode_auto_badge
        _apply_mode_auto_badge(ui_refs.get("mode_auto_state", init_mode_info))
        body_mode = tk.Frame(card_mode, bg=C_CARD_BG, padx=12, pady=7)
        body_mode.pack(fill="both", expand=True)
        body_mode.pack_propagate(False)

        opt_row_single = tk.Frame(body_mode, bg=C_SUBBAR_BG, height=27, highlightbackground="#222834", highlightcolor="#222834", highlightthickness=1, padx=10, cursor="hand2")
        opt_row_single.pack(fill="x", pady=(0, 4))
        opt_row_single.pack_propagate(False)
        rb_single = tk.Radiobutton(
            opt_row_single, text="模式一：单层快速模式   [ 主镜头 + ID_actor + ID_material ]",
            variable=mode_var, value="single", fg=C_TEXT_MAIN, bg=C_SUBBAR_BG, selectcolor=C_INPUT_BG,
            activebackground=C_SUBBAR_BG, activeforeground="#FFFFFF", font=(FONT_UI, 9, "bold"), highlightthickness=0, bd=0, cursor="hand2",
        )
        rb_single.pack(side="left", fill="y")
        slot_tag_single = tk.Frame(opt_row_single, width=116, height=21, bg=C_SUBBAR_BG, cursor="hand2")
        slot_tag_single.pack(side="right")
        slot_tag_single.pack_propagate(False)
        lbl_tag_single = tk.Label(slot_tag_single, text="3 Sequences", anchor="e", fg=C_TEXT_MUTED, bg=C_SUBBAR_BG, font=(FONT_MONO, 8, "bold"), cursor="hand2")
        lbl_tag_single.pack(side="right", fill="y")

        opt_row_multi = tk.Frame(body_mode, bg=C_SUBBAR_BG, height=27, highlightbackground="#222834", highlightcolor="#222834", highlightthickness=1, padx=10, cursor="hand2")
        opt_row_multi.pack(fill="x", pady=(0, 4))
        opt_row_multi.pack_propagate(False)
        rb_multi = tk.Radiobutton(
            opt_row_multi, text="模式二：多层全拆分模式 [ env / key / sky / fill / heightfog / fog + 双ID ]",
            variable=mode_var, value="multi", fg=C_TEXT_MAIN, bg=C_SUBBAR_BG, selectcolor=C_INPUT_BG,
            activebackground=C_SUBBAR_BG, activeforeground="#FFFFFF", font=(FONT_UI, 9, "bold"), highlightthickness=0, bd=0, cursor="hand2",
        )
        rb_multi.pack(side="left", fill="y")
        slot_tag_multi = tk.Frame(opt_row_multi, width=116, height=21, bg=C_SUBBAR_BG, cursor="hand2")
        slot_tag_multi.pack(side="right")
        slot_tag_multi.pack_propagate(False)
        lbl_tag_multi = tk.Label(slot_tag_multi, text="8~9 Sequences", anchor="e", fg=C_TEXT_MUTED, bg=C_SUBBAR_BG, font=(FONT_MONO, 8, "bold"), cursor="hand2")
        lbl_tag_multi.pack(side="right", fill="y")

        opt_row_emiss = tk.Frame(body_mode, bg=C_SUBBAR_BG, height=27, highlightbackground="#222834", highlightcolor="#222834", highlightthickness=1, padx=10, cursor="hand2")
        opt_row_emiss.pack(fill="x")
        opt_row_emiss.pack_propagate(False)
        cb_emiss = tk.Checkbutton(
            opt_row_emiss, text="额外生成自发光层 (cam_emiss — 自动挂载 MPC_Global_Emiss)",
            variable=emiss_var, fg=C_TEXT_SUB, bg=C_SUBBAR_BG, selectcolor=C_INPUT_BG,
            activebackground=C_SUBBAR_BG, activeforeground=C_TEXT_MAIN, font=(FONT_UI, 9), highlightthickness=0, bd=0, cursor="hand2",
        )
        cb_emiss.pack(side="left", fill="y")
        slot_tag_emiss = tk.Frame(opt_row_emiss, width=116, height=21, bg=C_SUBBAR_BG, cursor="hand2")
        slot_tag_emiss.pack(side="right")
        slot_tag_emiss.pack_propagate(False)
        lbl_tag_emiss = tk.Label(slot_tag_emiss, text="MPC.Emiss", anchor="e", fg=C_TEXT_MUTED, bg=C_SUBBAR_BG, font=(FONT_MONO, 8, "bold"), cursor="hand2")
        lbl_tag_emiss.pack(side="right", fill="y")

        for w in (opt_row_single, slot_tag_single, lbl_tag_single):
            w.bind("<Button-1>", lambda e: mode_var.set("single"))
        for w in (opt_row_multi, slot_tag_multi, lbl_tag_multi):
            w.bind("<Button-1>", lambda e: mode_var.set("multi"))
        for w in (opt_row_emiss, slot_tag_emiss, lbl_tag_emiss):
            w.bind("<Button-1>", lambda e: emiss_var.set(not emiss_var.get()))

        def _sync_mode_focus_visuals(*args):
            if mode_var.get() == "single":
                opt_row_single.config(bg=C_ACTIVE_ROW_BG, highlightbackground=C_ACCENT_BLUE, highlightcolor=C_ACCENT_BLUE)
                rb_single.config(bg=C_ACTIVE_ROW_BG, fg="#FFFFFF", activebackground=C_ACTIVE_ROW_BG)
                slot_tag_single.config(bg=C_ACTIVE_ROW_BG)
                lbl_tag_single.config(bg=C_ACTIVE_ROW_BG, fg=C_ACCENT_CYAN, text="● 当前启用 (3层)")
                opt_row_multi.config(bg=C_SUBBAR_BG, highlightbackground="#222834", highlightcolor="#222834")
                rb_multi.config(bg=C_SUBBAR_BG, fg=C_TEXT_SUB, activebackground=C_SUBBAR_BG)
                slot_tag_multi.config(bg=C_SUBBAR_BG)
                lbl_tag_multi.config(bg=C_SUBBAR_BG, fg=C_TEXT_MUTED, text="8~9 Sequences")
            else:
                opt_row_multi.config(bg="#112421", highlightbackground=C_ACCENT_GREEN, highlightcolor=C_ACCENT_GREEN)
                rb_multi.config(bg="#112421", fg="#FFFFFF", activebackground="#112421")
                slot_tag_multi.config(bg="#112421")
                lbl_tag_multi.config(bg="#112421", fg="#34D399", text="● 当前启用 (8~9层)")
                opt_row_single.config(bg=C_SUBBAR_BG, highlightbackground="#222834", highlightcolor="#222834")
                rb_single.config(bg=C_SUBBAR_BG, fg=C_TEXT_SUB, activebackground=C_SUBBAR_BG)
                slot_tag_single.config(bg=C_SUBBAR_BG)
                lbl_tag_single.config(bg=C_SUBBAR_BG, fg=C_TEXT_MUTED, text="3 Sequences")

        def _sync_emiss_focus_visuals(*args):
            if emiss_var.get():
                opt_row_emiss.config(bg="#241D11", highlightbackground=C_ACCENT_AMBER, highlightcolor=C_ACCENT_AMBER)
                cb_emiss.config(bg="#241D11", fg=C_ACCENT_AMBER, activebackground="#241D11")
                slot_tag_emiss.config(bg="#241D11")
                lbl_tag_emiss.config(bg="#241D11", fg=C_ACCENT_AMBER, text="● 已开启自发光")
            else:
                opt_row_emiss.config(bg=C_SUBBAR_BG, highlightbackground="#222834", highlightcolor="#222834")
                cb_emiss.config(bg=C_SUBBAR_BG, fg=C_TEXT_SUB, activebackground=C_SUBBAR_BG)
                slot_tag_emiss.config(bg=C_SUBBAR_BG)
                lbl_tag_emiss.config(bg=C_SUBBAR_BG, fg=C_TEXT_MUTED, text="MPC.Emiss")

        mode_var.trace_add("write", _sync_mode_focus_visuals)
        emiss_var.trace_add("write", _sync_emiss_focus_visuals)
        _sync_mode_focus_visuals()
        _sync_emiss_focus_visuals()

        # --- Card 02: 输出版本策略与相机路径联动 (含实时版本号展示) ---
        card_ver = tk.Frame(row1_container, bg=C_CARD_BG, highlightbackground=C_CARD_BORDER, highlightcolor=C_CARD_BORDER, highlightthickness=1)
        card_ver.grid(row=0, column=1, sticky="nsew", padx=(5, 0))
        card_ver.pack_propagate(False)

        hdr_ver = tk_ui_kit.create_section_header(card_ver, "02", "输出版本与路径联动", subtitle_en="", bar_color=C_ACCENT_GREEN)

        btn_refresh_ver = tk.Label(
            hdr_ver, text="↻", fg=C_ACCENT_CYAN, bg=C_BTN_DARK,
            font=(FONT_MONO, 9, "bold"), padx=6, pady=0, cursor="hand2",
        )
        btn_refresh_ver.pack(side="right", padx=(4, 0))
        tk_ui_kit.bind_hover(btn_refresh_ver, C_BTN_DARK, C_BTN_HOVER, C_ACCENT_CYAN, "#FFFFFF")
        btn_refresh_ver.bind(
            "<Button-1>",
            lambda e: tk_ui_kit.defer_tk_action(
                lambda: _request_async_version_refresh(master_seq, linked_ue_dir_var.get().strip())
            ),
        )

        btn_audit_patch = tk.Label(
            hdr_ver, text="缺帧/补渲", fg=C_ACCENT_AMBER, bg="#2A1F10",
            font=(FONT_UI, 8, "bold"), padx=7, pady=1, cursor="hand2",
        )
        btn_audit_patch.pack(side="right", padx=(6, 0))
        tk_ui_kit.bind_hover(btn_audit_patch, "#2A1F10", "#422F15", C_ACCENT_AMBER, "#FFFFFF")
        btn_audit_patch.bind("<Button-1>", lambda e: tk_ui_kit.defer_tk_action(_open_audit_tool))

        lbl_ver_status_badge = tk.Label(
            hdr_ver, text="● 检测版本中...", fg=C_ACCENT_CYAN, bg=C_CARD_HEADER, font=(FONT_UI, 8, "bold")
        )
        lbl_ver_status_badge.pack(side="right")
        ui_refs["lbl_ver_status_badge"] = lbl_ver_status_badge

        body_ver = tk.Frame(card_ver, bg=C_CARD_BG, padx=12, pady=7)
        body_ver.pack(fill="both", expand=True)
        body_ver.pack_propagate(False)

        ver_row_inc = tk.Frame(body_ver, bg=C_SUBBAR_BG, height=27, highlightbackground="#222834", highlightcolor="#222834", highlightthickness=1, padx=10, cursor="hand2")
        ver_row_inc.pack(fill="x", pady=(0, 4))
        ver_row_inc.pack_propagate(False)
        rb_ver_inc = tk.Radiobutton(
            ver_row_inc, text="自动递增版本", variable=inc_ver_var, value=True,
            fg=C_TEXT_MAIN, bg=C_SUBBAR_BG, selectcolor=C_INPUT_BG,
            activebackground=C_SUBBAR_BG, activeforeground="#FFFFFF", font=(FONT_UI, 9, "bold"), highlightthickness=0, bd=0, cursor="hand2",
        )
        rb_ver_inc.pack(side="left", fill="y")
        slot_tag_inc = tk.Frame(ver_row_inc, width=132, height=21, bg=C_SUBBAR_BG, cursor="hand2")
        slot_tag_inc.pack(side="right")
        slot_tag_inc.pack_propagate(False)
        lbl_tag_inc = tk.Label(slot_tag_inc, text="v001 ➔ v002", anchor="e", fg=C_TEXT_MUTED, bg=C_SUBBAR_BG, font=(FONT_MONO, 8, "bold"), cursor="hand2")
        lbl_tag_inc.pack(side="right", fill="y")
        ui_refs["lbl_tag_inc"] = lbl_tag_inc

        ver_row_rep = tk.Frame(body_ver, bg=C_SUBBAR_BG, height=27, highlightbackground="#222834", highlightcolor="#222834", highlightthickness=1, padx=10, cursor="hand2")
        ver_row_rep.pack(fill="x", pady=(0, 4))
        ver_row_rep.pack_propagate(False)
        rb_ver_rep = tk.Radiobutton(
            ver_row_rep, text="直接替换当前版本", variable=inc_ver_var, value=False,
            fg=C_TEXT_SUB, bg=C_SUBBAR_BG, selectcolor=C_INPUT_BG,
            activebackground=C_SUBBAR_BG, activeforeground="#FFFFFF", font=(FONT_UI, 9, "bold"), highlightthickness=0, bd=0, cursor="hand2",
        )
        rb_ver_rep.pack(side="left", fill="y")
        slot_tag_rep = tk.Frame(ver_row_rep, width=132, height=21, bg=C_SUBBAR_BG, cursor="hand2")
        slot_tag_rep.pack(side="right")
        slot_tag_rep.pack_propagate(False)
        lbl_tag_rep = tk.Label(slot_tag_rep, text="OVERWRITE", anchor="e", fg=C_TEXT_MUTED, bg=C_SUBBAR_BG, font=(FONT_MONO, 8, "bold"), cursor="hand2")
        lbl_tag_rep.pack(side="right", fill="y")
        ui_refs["lbl_tag_rep"] = lbl_tag_rep

        for w in (ver_row_inc, slot_tag_inc, lbl_tag_inc):
            w.bind("<Button-1>", lambda e: inc_ver_var.set(True))
        for w in (ver_row_rep, slot_tag_rep, lbl_tag_rep):
            w.bind("<Button-1>", lambda e: inc_ver_var.set(False))

        def _sync_ver_focus_visuals(*args):
            cur_v = cur_version_state.get("current_ver", "")
            next_v = cur_version_state.get("next_inc_ver", "v001")
            rep_v = cur_version_state.get("replace_ver", "v001")
            inc_txt = f"{cur_v} ➔ {next_v}" if cur_v else f"首版 {next_v}"
            rep_txt = f"覆盖 {rep_v}"

            if inc_ver_var.get():
                ver_row_inc.config(bg=C_ACTIVE_ROW_BG, highlightbackground=C_ACCENT_BLUE, highlightcolor=C_ACCENT_BLUE)
                rb_ver_inc.config(bg=C_ACTIVE_ROW_BG, fg="#FFFFFF", activebackground=C_ACTIVE_ROW_BG)
                slot_tag_inc.config(bg=C_ACTIVE_ROW_BG)
                lbl_tag_inc.config(bg=C_ACTIVE_ROW_BG, fg=C_ACCENT_CYAN, text=f"● {inc_txt}")

                ver_row_rep.config(bg=C_SUBBAR_BG, highlightbackground="#222834", highlightcolor="#222834")
                rb_ver_rep.config(bg=C_SUBBAR_BG, fg=C_TEXT_SUB, activebackground=C_SUBBAR_BG)
                slot_tag_rep.config(bg=C_SUBBAR_BG)
                lbl_tag_rep.config(bg=C_SUBBAR_BG, fg=C_TEXT_MUTED, text=rep_txt)
            else:
                ver_row_rep.config(bg=C_ACTIVE_ROW_BG, highlightbackground=C_ACCENT_BLUE, highlightcolor=C_ACCENT_BLUE)
                rb_ver_rep.config(bg=C_ACTIVE_ROW_BG, fg="#FFFFFF", activebackground=C_ACTIVE_ROW_BG)
                slot_tag_rep.config(bg=C_ACTIVE_ROW_BG)
                lbl_tag_rep.config(bg=C_ACTIVE_ROW_BG, fg=C_ACCENT_CYAN, text=f"● {rep_txt}")

                ver_row_inc.config(bg=C_SUBBAR_BG, highlightbackground="#222834", highlightcolor="#222834")
                rb_ver_inc.config(bg=C_SUBBAR_BG, fg=C_TEXT_SUB, activebackground=C_SUBBAR_BG)
                slot_tag_inc.config(bg=C_SUBBAR_BG)
                lbl_tag_inc.config(bg=C_SUBBAR_BG, fg=C_TEXT_MUTED, text=inc_txt)

        ui_refs["sync_ver_visuals"] = _sync_ver_focus_visuals
        inc_ver_var.trace_add("write", _sync_ver_focus_visuals)
        _sync_ver_focus_visuals()

        link_row = tk.Frame(body_ver, bg=C_CARD_BG, height=27)
        link_row.pack(fill="x")
        link_row.pack_propagate(False)

        lbl_link_badge = tk.Label(link_row, text="● 检测中", fg=C_ACCENT_GREEN, bg=C_INPUT_BG, font=(FONT_UI, 8, "bold"), padx=8, pady=2)
        lbl_link_badge.pack(side="left", padx=(0, 5), fill="y")
        ui_refs["lbl_link_badge"] = lbl_link_badge

        def _on_browse_ue_output_dir():
            ep, shot = pipe.parse_ep_and_shot_from_seq(master_seq) if pipe._is_uobject_valid(master_seq) else ("EP01", "1001")
            chosen = tk_ui_kit.ask_directory_safe(
                parent=win,
                title=f"请指定 Shot {shot} 的 ue 输出根目录 (如 X:/.../ep28/{shot}/ue)",
                initialdir=linked_ue_dir_var.get().strip(),
            )
            if chosen:
                norm_c = pipe._strip_publish_or_version_suffix(chosen)
                linked_ue_dir_var.set(norm_c)
                pipe.save_linked_ue_output_root(ep, shot, norm_c)
                lbl_link_badge.config(text="● 已绑定", fg=C_ACCENT_GREEN)
                ent_link_dir.config(fg=C_TEXT_MAIN)
                _request_async_version_refresh(master_seq, norm_c)

        btn_browse_out = tk.Button(
            link_row, text="指定目录", command=lambda: tk_ui_kit.defer_tk_action(_on_browse_ue_output_dir),
            bg=C_BTN_DARK, fg=C_TEXT_MAIN, activebackground=C_BTN_HOVER, activeforeground="#FFFFFF",
            relief="flat", bd=0, font=(FONT_UI, 8, "bold"), padx=10, pady=2, cursor="hand2",
        )
        btn_browse_out.pack(side="right", padx=(5, 0), fill="y")
        tk_ui_kit.bind_hover(btn_browse_out, C_BTN_DARK, C_BTN_HOVER)

        ent_link_dir = tk.Entry(
            link_row, textvariable=linked_ue_dir_var, bg=C_INPUT_BG, fg=C_TEXT_MAIN,
            insertbackground="#FFFFFF", relief="flat",
            highlightbackground=C_INPUT_BORDER, highlightcolor=C_ACCENT_BLUE, highlightthickness=1, font=(FONT_MONO, 8),
        )
        ent_link_dir.pack(side="left", fill="both", expand=True, padx=2)
        ui_refs["ent_link_dir"] = ent_link_dir

        def _on_commit_link_dir(e=None):
            raw_u = linked_ue_dir_var.get().strip()
            if not raw_u:
                lbl_link_badge.config(text="● 未绑定", fg=C_ACCENT_RED)
                ent_link_dir.config(fg=C_TEXT_MUTED)
            elif pipe._is_uobject_valid(master_seq):
                ep, shot = pipe.parse_ep_and_shot_from_seq(master_seq)
                norm_c = pipe._normalize_custom_ue_dir_for_shot(raw_u, ep, shot)
                if norm_c != raw_u:
                    linked_ue_dir_var.set(norm_c)
                pipe.save_linked_ue_output_root(ep, shot, norm_c)
                lbl_link_badge.config(text="● 已绑定", fg=C_ACCENT_GREEN)
                ent_link_dir.config(fg=C_TEXT_MAIN)
            _request_async_version_refresh(master_seq, linked_ue_dir_var.get().strip())

        ent_link_dir.bind("<Return>", _on_commit_link_dir)
        ent_link_dir.bind("<FocusOut>", _on_commit_link_dir)

    # =====================================================================
    # 局部模块构建 3：03 子关卡映射矩阵
    # =====================================================================
    def _build_sublevel_matrix_card():
        card_lvl = tk.Frame(win, bg=C_CARD_BG, highlightbackground=C_CARD_BORDER, highlightcolor=C_CARD_BORDER, highlightthickness=1)
        card_lvl.pack(fill="x", padx=14, pady=4)

        hdr_lvl = tk_ui_kit.create_section_header(card_lvl, "03", "子关卡映射与场景自动拆分 (SUBLEVEL MAPPING MATRIX)", subtitle_en="", bar_color=C_ACCENT_AMBER)
        lbl_sublevel_status = tk.Label(hdr_lvl, text="", fg=C_ACCENT_GREEN, bg=C_CARD_HEADER, font=(FONT_UI, 8, "bold"))
        lbl_sublevel_status.pack(side="right")

        lvl_bar = tk.Frame(card_lvl, bg=C_SUBBAR_BG, padx=14, pady=7)
        lvl_bar.pack(fill="x")
        tk.Frame(card_lvl, bg=C_DIVIDER, height=1).pack(fill="x")

        tk.Label(lvl_bar, text="PREFIX", fg=C_ACCENT_CYAN, bg="#0A121E", font=(FONT_MONO, 7, "bold"), padx=5, pady=1).pack(side="left", padx=(0, 5))
        tk.Label(lvl_bar, text="命名前缀:", fg=C_TEXT_SUB, bg=C_SUBBAR_BG, font=(FONT_UI, 8)).pack(side="left")
        tk.Entry(
            lvl_bar, textvariable=prefix_var, width=9, bg=C_INPUT_BG, fg=C_TEXT_MAIN,
            insertbackground="#FFFFFF", relief="flat", highlightbackground=C_INPUT_BORDER, highlightcolor=C_ACCENT_BLUE, highlightthickness=1,
            font=(FONT_MONO, 9, "bold"),
        ).pack(side="left", padx=(5, 2), ipady=2)

        mb_pfx, pfx_menu = tk_ui_kit.create_slate_dropdown_button(lvl_bar, "▾", win, style="secondary", padx=7, pady=2)
        for p_opt in ["night_", "day_", "dusk_", ""]:
            pfx_menu.add_command(label=f"设为: '{p_opt}'", command=lambda v=p_opt: prefix_var.set(v))
        mb_pfx.pack(side="left", padx=(0, 12))

        tk.Frame(lvl_bar, bg=C_CARD_BORDER, width=1, height=16).pack(side="left", padx=(0, 12))
        tk.Label(lvl_bar, text="Light 存放目录:", fg=C_TEXT_SUB, bg=C_SUBBAR_BG, font=(FONT_UI, 8)).pack(side="left")
        tk.Entry(
            lvl_bar, textvariable=light_dir_var, width=28, bg=C_INPUT_BG, fg=C_TEXT_SUB,
            insertbackground="#FFFFFF", relief="flat", highlightbackground=C_INPUT_BORDER, highlightcolor=C_ACCENT_BLUE, highlightthickness=1,
            font=(FONT_MONO, 9),
        ).pack(side="left", padx=5, ipady=2)

        def _pick_selected_folder_for_light():
            try:
                sel_paths = unreal.EditorUtilityLibrary.get_current_content_browser_path()
                if sel_paths:
                    p_str = str(sel_paths).strip()
                    if p_str.startswith("/All/"):
                        p_str = p_str[4:]
                    if p_str:
                        light_dir_var.set(p_str)
            except Exception as exc:
                log_warn("RenderLayer", f"获取内容浏览器目录提示: {exc}")

        btn_cur_dir = tk.Button(
            lvl_bar, text="取当前目录", command=_pick_selected_folder_for_light,
            bg=C_BTN_DARK, fg=C_TEXT_SUB, activebackground=C_BTN_HOVER, activeforeground="#FFFFFF",
            relief="flat", bd=0, font=(FONT_UI, 8), padx=9, pady=2, cursor="hand2",
        )
        btn_cur_dir.pack(side="left", padx=(0, 10))
        tk_ui_kit.bind_hover(btn_cur_dir, C_BTN_DARK, C_BTN_HOVER, C_TEXT_SUB, "#FFFFFF")

        lvl_StringVars = ui_refs["lvl_StringVars"]
        lvl_Menus = ui_refs["lvl_Menus"]

        def _refresh_sublevel_widgets():
            nonlocal real_sublevels, cls_lvls
            real_sublevels, cls_lvls, _, _ = pipe.scan_mounted_and_folder_sublevels(custom_light_dir=light_dir_var.get())
            if real_sublevels:
                lbl_sublevel_status.config(text=f"● 已识别 {len(real_sublevels)} 个子关卡: {', '.join(real_sublevels)}", fg=C_ACCENT_GREEN)
            else:
                lbl_sublevel_status.config(text="● 当前地图未检测到子关卡 (可使用单层模式或点击下方按钮一键创建)", fg=C_ACCENT_RED)
            for k, sv in lvl_StringVars.items():
                sv.set(", ".join(cls_lvls.get(k, [])))
                m_pop = lvl_Menus.get(k)
                if m_pop:
                    m_pop.delete(0, "end")
                    if real_sublevels:
                        for avail_l in real_sublevels:
                            m_pop.add_command(label=f"设为: {avail_l}", command=lambda s=sv, l=avail_l: s.set(l))
                        m_pop.add_separator()
                        for avail_l in real_sublevels:
                            m_pop.add_command(
                                label=f"追加: + {avail_l}",
                                command=lambda s=sv, l=avail_l: s.set(", ".join(list(dict.fromkeys([x.strip() for x in s.get().split(",") if x.strip()] + [l])))),
                            )
                        m_pop.add_separator()
                        m_pop.add_command(label="清空此项", command=lambda s=sv: s.set(""))
                    else:
                        m_pop.add_command(label="(当前主关卡下暂无挂载子关卡)", state="disabled")

        def _show_split_guide_popup():
            pfx = prefix_var.get().strip()
            if pfx and not pfx.endswith("_"):
                pfx += "_"
            lines = [
                "【标准项目文件夹与关卡拆分规范】\n",
                f"1. 主渲染关卡 (如 {std_folders['proj_root']}/Map/项目名_Render)：",
                "   └ 保留：PostProcessVolume (后期处理体积)、导入的镜头相机 (/!Cam)、Shot_Root、ImagePlate、SM_Ref 参考简模。\n",
                f"2. 场景模型子关卡 ({std_folders['scence_dir']}/scence)：",
                "   └ 存放：静态网格体(StaticMesh)、地形(Landscape)、建筑、植被 (脚本自动跳过移动场景模型，0卡顿)。\n",
                f"3. 灯光与雾气子关卡 ({light_dir_var.get()} 下创建，自动归入 Levels 面板 [Light] 文件夹)：",
            ]
            for role_k, base_sfx, _, lbl, desc in SUBLEVEL_ROLE_SPECS:
                if role_k != "scence":
                    lines.append(f"   • {pfx}{base_sfx:<14} ({lbl})  ➔  {desc}")
            lines.append(
                f"\n4. 专属资产存放目录：\n"
                f"   • 控制台变量预设 : {std_folders['cvar_dir']} (CVar_HeightFog_Only / CVar_EasyFog_Only / CVar_Default_Restore)\n"
                f"   • 材质参数集总控 : {std_folders['collection_dir']}/MPC_Global_Emiss"
            )
            _PopupToplevelMessage(win, "UE 影视项目关卡存放规范", "\n".join(lines))

        def _on_create_empty_sublevels():
            _, msg = pipe.create_or_mount_light_sublevels(prefix_str=prefix_var.get(), light_dir=light_dir_var.get(), auto_move_lights_and_fog=False)
            _refresh_sublevel_widgets()
            _PopupToplevelMessage(win, "子关卡创建结果", msg)

        def _on_auto_split_lights_and_fog():
            _, msg = pipe.create_or_mount_light_sublevels(prefix_str=prefix_var.get(), light_dir=light_dir_var.get(), auto_move_lights_and_fog=True)
            _refresh_sublevel_widgets()
            _PopupToplevelMessage(win, "灯光与雾自动归类完成", msg)

        btn_auto_split = tk.Button(
            lvl_bar, text="⚡ 创建并归类灯光/雾 (不移scence)", command=lambda: tk_ui_kit.defer_tk_action(_on_auto_split_lights_and_fog),
            bg="#0D9468", fg="#FFFFFF", activebackground=C_ACCENT_GREEN, activeforeground="#FFFFFF",
            relief="flat", bd=0, font=(FONT_UI, 8, "bold"), padx=11, pady=3, cursor="hand2",
        )
        btn_auto_split.pack(side="right", padx=(4, 0))
        tk_ui_kit.bind_hover(btn_auto_split, "#0D9468", C_ACCENT_GREEN)

        btn_empty_sub = tk.Button(
            lvl_bar, text="创建空白灯光/雾子关卡", command=lambda: tk_ui_kit.defer_tk_action(_on_create_empty_sublevels),
            bg=C_BTN_DARK, fg=C_TEXT_MAIN, activebackground=C_BTN_HOVER, activeforeground="#FFFFFF",
            relief="flat", bd=0, font=(FONT_UI, 8), padx=10, pady=3, cursor="hand2",
        )
        btn_empty_sub.pack(side="right", padx=3)
        tk_ui_kit.bind_hover(btn_empty_sub, C_BTN_DARK, C_BTN_HOVER)

        btn_rescan_lvl = tk.Button(
            lvl_bar, text="刷新识别 (.umap)", command=lambda: tk_ui_kit.defer_tk_action(_refresh_sublevel_widgets),
            bg=C_BTN_DARK, fg=C_TEXT_MAIN, activebackground=C_BTN_HOVER, activeforeground="#FFFFFF",
            relief="flat", bd=0, font=(FONT_UI, 8), padx=10, pady=3, cursor="hand2",
        )
        btn_rescan_lvl.pack(side="right", padx=3)
        tk_ui_kit.bind_hover(btn_rescan_lvl, C_BTN_DARK, C_BTN_HOVER)

        btn_guide = tk.Button(
            lvl_bar, text="存放规范说明", command=lambda: tk_ui_kit.defer_tk_action(_show_split_guide_popup),
            bg=C_BTN_DARK, fg=C_TEXT_SUB, activebackground=C_BTN_HOVER, activeforeground="#FFFFFF",
            relief="flat", bd=0, font=(FONT_UI, 8), padx=10, pady=3, cursor="hand2",
        )
        btn_guide.pack(side="right", padx=3)
        tk_ui_kit.bind_hover(btn_guide, C_BTN_DARK, C_BTN_HOVER, C_TEXT_SUB, "#FFFFFF")

        grid_lvl = tk.Frame(card_lvl, bg=C_CARD_BG, padx=14, pady=9)
        grid_lvl.pack(fill="x")
        grid_lvl.columnconfigure(1, weight=1)
        grid_lvl.columnconfigure(4, weight=1)

        role_short_tags = {
            "scence": ("GEO", C_ACCENT_CYAN), "env": ("ENV", C_ACCENT_AMBER),
            "key": ("KEY", C_ACCENT_AMBER), "sky": ("SKY", C_ACCENT_AMBER),
            "heightfog": ("HFOG", "#818CF8"), "fill": ("FILL", C_ACCENT_AMBER),
            "fog": ("EFOG", "#818CF8"),
        }

        for idx, (k, _, _, label_txt, _) in enumerate(SUBLEVEL_ROLE_SPECS):
            r_idx = idx // 2
            c_idx = (idx % 2) * 3
            lbl_cell = tk.Frame(grid_lvl, bg=C_CARD_BG)
            lbl_cell.grid(row=r_idx, column=c_idx, sticky="e", padx=(4, 6), pady=4)
            tag_txt, tag_col = role_short_tags.get(k, ("LVL", C_TEXT_MUTED))
            tk.Label(lbl_cell, text=f"{label_txt}:", anchor="e", fg=C_TEXT_MAIN if k == "scence" else C_TEXT_SUB, bg=C_CARD_BG, font=(FONT_UI, 9, "bold" if k == "scence" else "normal")).pack(side="right")
            tk.Label(lbl_cell, text=f"{tag_txt:^4}", fg=tag_col, bg="#0D1016", font=(FONT_MONO, 7, "bold"), padx=4, pady=1).pack(side="right", padx=(0, 6))

            sv = tk.StringVar(master=win, value=", ".join(cls_lvls.get(k, [])))
            lvl_StringVars[k] = sv
            tk.Entry(
                grid_lvl, textvariable=sv, bg=C_INPUT_BG, fg=C_TEXT_MAIN,
                insertbackground="#FFFFFF", relief="flat", highlightbackground=C_INPUT_BORDER, highlightcolor=C_ACCENT_BLUE, highlightthickness=1,
                font=(FONT_MONO, 9),
            ).grid(row=r_idx, column=c_idx + 1, sticky="ew", padx=2, pady=4, ipady=3)

            mb, menu_popup = tk_ui_kit.create_slate_dropdown_button(grid_lvl, "选择关卡 ▾", win, style="secondary", padx=9, pady=3)
            lvl_Menus[k] = menu_popup
            mb.grid(row=r_idx, column=c_idx + 2, sticky="w", padx=(4, 16), pady=4)

        hint_cell = tk.Frame(grid_lvl, bg=C_SUBBAR_BG, highlightbackground="#222834", highlightcolor="#222834", highlightthickness=1, padx=10, pady=4)
        hint_cell.grid(row=3, column=3, columnspan=3, sticky="ew", padx=(4, 16), pady=4)
        tk.Label(hint_cell, text="ISOLATION RULE  |  仅主关卡已挂载的子关卡参与显隐轨道注入", fg=C_TEXT_MUTED, bg=C_SUBBAR_BG, font=(FONT_UI, 8)).pack(side="left")

        _refresh_sublevel_widgets()

    # =====================================================================
    # 局部模块构建 4：04 MRQ 渲染配置文件绑定（含防抖落盘与红框提示）
    # =====================================================================
    def _build_mrq_presets_card():
        card_mrq = tk.Frame(win, bg=C_CARD_BG, highlightbackground=C_CARD_BORDER, highlightcolor=C_CARD_BORDER, highlightthickness=1)
        card_mrq.pack(fill="x", padx=14, pady=4)

        hdr_mrq = tk_ui_kit.create_section_header(card_mrq, "04", "MRQ 渲染配置文件绑定 (RENDER PRESET BINDINGS)", subtitle_en="", bar_color=C_ACCENT_CYAN)

        preset_vars = ui_refs["preset_vars"]
        preset_entries = {}
        preset_badges = {}
        preset_menus = {}

        def _evaluate_and_sync_preset_slot(slot_key, persist=True):
            pv = preset_vars.get(slot_key)
            lbl_b = preset_badges.get(slot_key)
            ent_w = preset_entries.get(slot_key)
            if not pv or not lbl_b:
                return

            val = pv.get().strip()
            is_valid = bool(val and val.startswith("/") and pipe.asset_sub.does_asset_exist(val))

            if is_valid:
                lbl_b.config(text="● 已绑定", fg=C_ACCENT_GREEN)
                if ent_w:
                    ent_w.config(fg=C_TEXT_MAIN, highlightbackground=C_INPUT_BORDER)
            elif not val or "未绑定" in val or "未找到" in val:
                lbl_b.config(text="● 未绑定", fg=C_ACCENT_RED)
                if ent_w:
                    ent_w.config(fg=C_TEXT_MUTED, highlightbackground=C_INPUT_BORDER)
            else:
                lbl_b.config(text="● 路径无效", fg=C_ACCENT_RED)
                if ent_w:
                    ent_w.config(fg=C_ACCENT_RED, highlightbackground=C_ACCENT_RED)

            if persist:
                c = pipe.load_config()
                if "mrq_preset_paths" not in c or not isinstance(c.get("mrq_preset_paths"), dict):
                    c["mrq_preset_paths"] = {}
                new_val = val if is_valid else ""
                if c["mrq_preset_paths"].get(slot_key) != new_val:
                    c["mrq_preset_paths"][slot_key] = new_val
                    pipe.save_config(c, debounce_sec=0.3)

        def _on_preset_var_written(slot_key):
            # 打字时防抖 250ms 后再执行资产注册表校验与写配置
            tk_ui_kit.schedule_ui_timer(f"rl_preset_eval_{slot_key}", 0.25, lambda k=slot_key: _evaluate_and_sync_preset_slot(k, persist=True))

        def _bind_preset_path_to_slot(slot_key, pkg_path):
            preset_vars[slot_key].set(pkg_path)
            _evaluate_and_sync_preset_slot(slot_key, persist=True)

        def _clear_preset_slot(slot_key):
            preset_vars[slot_key].set("")
            _evaluate_and_sync_preset_slot(slot_key, persist=True)

        def _populate_preset_dropdowns(cand_list):
            for slot_k, p_m in preset_menus.items():
                p_m.delete(0, "end")
                if cand_list:
                    for cp in cand_list:
                        short_n = os.path.basename(cp)
                        p_m.add_command(label=f"  {short_n}   ({cp})", command=lambda k=slot_k, p=cp: _bind_preset_path_to_slot(k, p))
                    p_m.add_separator()
                p_m.add_command(label="  ✖ 清空此预设绑定", command=lambda k=slot_k: _clear_preset_slot(k))

        def _auto_rescan_presets():
            new_p, new_cands = pipe.find_mrq_presets(force_rescan=True)
            _populate_preset_dropdowns(new_cands)
            for pk, p_obj in new_p.items():
                preset_vars[pk].set(p_obj.get_path_name().split('.')[0] if p_obj else "")
                _evaluate_and_sync_preset_slot(pk, persist=True)

        btn_rescan_mrq = tk.Button(
            hdr_mrq, text="重新自动匹配三大预设", command=lambda: tk_ui_kit.defer_tk_action(_auto_rescan_presets),
            bg=C_BTN_DARK, fg=C_ACCENT_CYAN, activebackground=C_BTN_HOVER, activeforeground="#FFFFFF",
            relief="flat", bd=0, font=(FONT_UI, 8, "bold"), padx=10, pady=2, cursor="hand2",
        )
        btn_rescan_mrq.pack(side="right")
        tk_ui_kit.bind_hover(btn_rescan_mrq, C_BTN_DARK, C_BTN_HOVER)

        tk.Label(
            hdr_mrq,
            text=f"CVar: {std_folders['cvar_dir']}   |   MPC: {std_folders['collection_dir']}/MPC_Global_Emiss",
            fg=C_TEXT_MUTED, bg=C_CARD_HEADER, font=(FONT_MONO, 8),
        ).pack(side="right", padx=12)

        grid_mrq = tk.Frame(card_mrq, bg=C_CARD_BG, padx=14, pady=8)
        grid_mrq.pack(fill="x")
        grid_mrq.columnconfigure(2, weight=1)

        preset_rows = [
            ("beauty",      "BEAUTY",   "主渲染预设 (AOV_RenderSet):",                presets.get("beauty")),
            ("id_actor",    "ACTOR ID", "Actor ID 预设 (RenderSet_ID_Actor):",         presets.get("id_actor")),
            ("id_material", "MAT AOV",  "材质 AOV 预设 (AOV_RenderSet_ID_Material):", presets.get("id_material")),
        ]

        for row_i, (p_key, slot_tag, p_label, p_obj) in enumerate(preset_rows):
            title_cell = tk.Frame(grid_mrq, bg=C_CARD_BG)
            title_cell.grid(row=row_i, column=0, sticky="w", padx=(2, 8), pady=4)
            tk.Label(title_cell, text=f"{slot_tag:^8}", fg=C_ACCENT_CYAN, bg="#0D1016", font=(FONT_MONO, 7, "bold"), padx=4, pady=1).pack(side="left", padx=(0, 6))
            tk.Label(title_cell, text=p_label, anchor="w", fg=C_TEXT_MAIN, bg=C_CARD_BG, font=(FONT_UI, 9, "bold")).pack(side="left")

            b_lbl = tk.Label(grid_mrq, text="", bg=C_INPUT_BG, font=(FONT_UI, 8, "bold"), padx=8, pady=3)
            b_lbl.grid(row=row_i, column=1, sticky="w", padx=(0, 6), pady=4)
            preset_badges[p_key] = b_lbl

            init_p = p_obj.get_path_name().split('.')[0] if p_obj else str(saved_preset_paths.get(p_key, "")).strip()
            pv = tk.StringVar(master=win, value=init_p)
            preset_vars[p_key] = pv

            p_ent = tk.Entry(
                grid_mrq, textvariable=pv, bg=C_INPUT_BG, fg=C_TEXT_MAIN, insertbackground="#FFFFFF",
                relief="flat", highlightbackground=C_INPUT_BORDER, highlightcolor=C_ACCENT_BLUE, highlightthickness=1,
                font=(FONT_MONO, 9),
            )
            p_ent.grid(row=row_i, column=2, sticky="ew", padx=4, pady=4, ipady=3)
            preset_entries[p_key] = p_ent

            _evaluate_and_sync_preset_slot(p_key, persist=False)
            pv.trace_add("write", lambda *args, k=p_key: _on_preset_var_written(k))

            mb_p, p_menu = tk_ui_kit.create_slate_dropdown_button(grid_mrq, "选择预设 ▾", win, style="primary", padx=10, pady=3)
            preset_menus[p_key] = p_menu
            mb_p.grid(row=row_i, column=3, sticky="w", padx=3, pady=4)

            def _make_pick_preset(target_key):
                def _pick():
                    sel_assets = unreal.EditorUtilityLibrary.get_selected_assets()
                    if not sel_assets:
                        _PopupToplevelMessage(win, "提示", "请先在 UE 内容浏览器中单击选中对应的 MRQ 预设资产（窗口无需关闭，可直接去 UE 点选）！")
                        return
                    picked_obj = sel_assets[0]
                    pkg_path = picked_obj.get_path_name().split('.')[0]
                    _bind_preset_path_to_slot(target_key, pkg_path)
                return _pick

            btn_pick_p = tk.Button(
                grid_mrq, text="拾取UE选中", command=lambda k=p_key: tk_ui_kit.defer_tk_action(_make_pick_preset(k)),
                bg=C_BTN_DARK, fg=C_TEXT_MAIN, activebackground=C_BTN_HOVER, activeforeground="#FFFFFF",
                relief="flat", bd=0, font=(FONT_UI, 8), padx=10, pady=3, cursor="hand2",
            )
            btn_pick_p.grid(row=row_i, column=4, sticky="w", padx=3, pady=4)
            tk_ui_kit.bind_hover(btn_pick_p, C_BTN_DARK, C_BTN_HOVER)

            btn_clr_p = tk.Button(
                grid_mrq, text="清空", command=lambda k=p_key: _clear_preset_slot(k),
                bg=C_BTN_DARK, fg=C_TEXT_SUB, activebackground=C_BTN_HOVER, activeforeground=C_ACCENT_RED,
                relief="flat", bd=0, font=(FONT_UI, 8), padx=9, pady=3, cursor="hand2",
            )
            btn_clr_p.grid(row=row_i, column=5, sticky="w", padx=(2, 2), pady=4)
            tk_ui_kit.bind_hover(btn_clr_p, C_BTN_DARK, C_BTN_HOVER, C_TEXT_SUB, C_ACCENT_RED)

        _populate_preset_dropdowns(all_preset_paths)

    # =====================================================================
    # 局部模块构建 5：底部三阶发射台 + 社交底栏
    # =====================================================================
    def _build_command_launchpad_and_footer():
        btn_bar = tk.Frame(win, bg=C_DOCK_BG, highlightbackground=C_CARD_BORDER, highlightcolor=C_CARD_BORDER, highlightthickness=1, padx=12, pady=8)
        btn_bar.pack(fill="x", padx=14, pady=(5, 4))

        def _on_split_and_queue():
            if getattr(sys, "_LL_IS_EXECUTING_ACTION", False) or getattr(sys, "_LL_IS_EXECUTING_WORKFLOW", False):
                return
            sys._LL_IS_EXECUTING_ACTION = True
            try:
                config_store.flush_if_due(force=True, tag="RenderLayer")
                cur_seq_path = master_seq.get_path_name().split('.')[0] if pipe._is_uobject_valid(master_seq) else ""
                ok, msg = pipe.execute_layer_split_and_queue(
                    render_mode=mode_var.get(),
                    master_seq_path=cur_seq_path,
                    create_emiss_layer=bool(emiss_var.get()),
                    custom_publish_dir=linked_ue_dir_var.get().strip(),
                    auto_increment_version=bool(inc_ver_var.get()),
                    clear_existing_queue=False,
                    custom_sublevel_map=_collect_sublevel_map(),
                    explicit_preset_paths=_collect_ui_preset_paths(),
                    allow_content_browser_fallback=False,
                )
                _finalize_queue_action(ok, msg, "分层入列完成", "执行提示")
            finally:
                sys._LL_IS_EXECUTING_ACTION = False

        def _execute_requeue_with_strategy(chosen_ver_inc):
            if chosen_ver_inc is None:
                return
            if getattr(sys, "_LL_IS_EXECUTING_ACTION", False) or getattr(sys, "_LL_IS_EXECUTING_WORKFLOW", False):
                return
            inc_ver_var.set(bool(chosen_ver_inc))
            sys._LL_IS_EXECUTING_ACTION = True
            try:
                config_store.flush_if_due(force=True, tag="RenderLayer")
                cur_seq_path = master_seq.get_path_name().split('.')[0] if pipe._is_uobject_valid(master_seq) else ""
                ok, msg = pipe.requeue_existing_sequences(
                    master_seq_path=cur_seq_path,
                    custom_publish_dir=linked_ue_dir_var.get().strip(),
                    auto_increment_version=bool(chosen_ver_inc),
                    explicit_preset_paths=_collect_ui_preset_paths(),
                    allow_content_browser_fallback=False,
                )
                _finalize_queue_action(ok, msg, "重新入列完成", "重新入列提示")
            finally:
                sys._LL_IS_EXECUTING_ACTION = False

        def _on_requeue_only():
            if getattr(sys, "_LL_IS_EXECUTING_ACTION", False) or getattr(sys, "_LL_IS_EXECUTING_WORKFLOW", False):
                return
            _open_requeue_version_strategy_popup(
                win,
                version_info=dict(cur_version_state),
                on_choose_cb=_execute_requeue_with_strategy,
            )

        def _on_render_now():
            tk_ui_kit.set_win32_topmost(win, False)
            topmost_var.set(False)
            ok, msg = pipe.start_mrq_local_render_directly()
            if not ok:
                _PopupToplevelMessage(win, "渲染提示", msg)

        def _build_command_pod(parent, step_tag, btn_label, cmd_cb, top_glow_col, btn_bg, btn_hover_bg, pad_x):
            pod = tk.Frame(parent, bg="#141821", highlightbackground="#283040", highlightcolor=top_glow_col, highlightthickness=1)
            pod.pack(side="left", fill="x", expand=True, padx=pad_x)
            tk.Frame(pod, bg=top_glow_col, height=2).pack(fill="x")
            sub_strip = tk.Frame(pod, bg="#141821", padx=10, pady=2)
            sub_strip.pack(fill="x")
            tk.Label(sub_strip, text=step_tag, fg=top_glow_col, bg="#141821", font=(FONT_MONO, 7, "bold")).pack(side="left")
            tk.Label(sub_strip, text="READY", fg=C_TEXT_MUTED, bg="#141821", font=(FONT_MONO, 7)).pack(side="right")
            btn = tk.Button(
                pod, text=btn_label, command=cmd_cb, bg=btn_bg, fg="#FFFFFF",
                activebackground=btn_hover_bg, activeforeground="#FFFFFF",
                font=(FONT_UI, 10, "bold"), relief="flat", bd=0, pady=7, cursor="hand2",
            )
            btn.pack(fill="both", expand=True)
            btn.bind("<Enter>", lambda e: (btn.config(bg=btn_hover_bg), pod.config(highlightbackground=top_glow_col)))
            btn.bind("<Leave>", lambda e: (btn.config(bg=btn_bg), pod.config(highlightbackground="#283040")))
            return btn

        _build_command_pod(
            btn_bar, "STEP 01  //  BUILD & ENQUEUE",
            "1. 生成分层序列并加入 MRQ 队列",
            lambda: tk_ui_kit.defer_tk_action(_on_split_and_queue), "#34D399", "#0D9468", "#10B981", (0, 5),
        )
        _build_command_pod(
            btn_bar, "STEP 02  //  RE-QUEUE EXISTING",
            "2. 仅将已有分层重新加入 MRQ",
            lambda: tk_ui_kit.defer_tk_action(_on_requeue_only), "#38BDF8", "#0066CC", "#0A84FF", 5,
        )
        _build_command_pod(
            btn_bar, "STEP 03  //  LOCAL PIE EXECUTOR",
            "3. 直接启动本地渲染 (Render Local)",
            lambda: tk_ui_kit.defer_tk_action(_on_render_now), "#FBBF24", "#D97706", "#F59E0B", (5, 0),
        )

        # --- Footer ---
        footer_bar = tk.Frame(win, bg=C_DOCK_BG, highlightbackground="#202530", highlightcolor="#202530", highlightthickness=1, padx=14, pady=6)
        footer_bar.pack(fill="x", padx=14, pady=(2, 10))
        tk.Label(footer_bar, text="AUTHOR", fg="#0E1015", bg=C_ACCENT_AMBER, font=(FONT_MONO, 8, "bold"), padx=6, pady=1).pack(side="left")
        tk.Label(footer_bar, text=f"  {AUTHOR_NAME}", fg=C_TEXT_MAIN, bg=C_DOCK_BG, font=(FONT_UI, 9, "bold")).pack(side="left")
        tk.Label(footer_bar, text="   |   VFX Pipeline & Unreal Engine Technical Artist", fg=C_TEXT_MUTED, bg=C_DOCK_BG, font=(FONT_UI, 8)).pack(side="left")

        email_lbl_ref = [None]

        def _copy_and_open_email():
            try:
                win.clipboard_clear()
                win.clipboard_append(AUTHOR_EMAIL)
                if email_lbl_ref[0]:
                    email_lbl_ref[0].config(text=f"✓ 已复制: {AUTHOR_EMAIL}")
                    tk_ui_kit.schedule_ui_timer(
                        "rl_email_reset",
                        2.0,
                        lambda: email_lbl_ref[0].config(text=AUTHOR_EMAIL) if (email_lbl_ref[0] and email_lbl_ref[0].winfo_exists()) else None,
                    )
            except Exception:
                pass
            try:
                webbrowser.open(f"mailto:{AUTHOR_EMAIL}")
            except Exception:
                pass

        bili_pill, _ = tk_ui_kit.create_social_icon_pill(footer_bar, "bilibili", "Bilibili", lambda: webbrowser.open(AUTHOR_BILIBILI_URL))
        bili_pill.pack(side="right", padx=(6, 0))
        yt_pill, _ = tk_ui_kit.create_social_icon_pill(footer_bar, "youtube", "YouTube", lambda: webbrowser.open(AUTHOR_YOUTUBE_URL))
        yt_pill.pack(side="right", padx=6)
        gh_pill, _ = tk_ui_kit.create_social_icon_pill(footer_bar, "github", "GitHub", lambda: webbrowser.open(AUTHOR_GITHUB_URL))
        gh_pill.pack(side="right", padx=6)
        em_pill, em_lbl = tk_ui_kit.create_social_icon_pill(footer_bar, "email", AUTHOR_EMAIL, _copy_and_open_email)
        em_pill.pack(side="right", padx=6)
        email_lbl_ref[0] = em_lbl

    # 按序组装全部界面卡片
    _update_seq_badges, _refresh_master_seq = _build_header_and_transport()
    _build_mode_and_version_cards()
    _build_sublevel_matrix_card()
    _build_mrq_presets_card()
    _build_command_launchpad_and_footer()

    _update_seq_badges(master_seq, start_f, end_f_inc, prompt_missing_path=False)
    if callable(ui_refs.get("refresh_transport_ui")):
        ui_refs["refresh_transport_ui"]()

    # 离屏预绘 -> Alpha 0.0 映射 -> 解除 Cloak -> 瞬间显形 (0 白块)
    win.update_idletasks()
    tk_ui_kit.enable_windows_dark_titlebar_and_pure_icon(win, set_icon=True, icon_cache_attr="_LL_RENDER_ICON_REF")

    req_w = max(1160, win.winfo_reqwidth() + 24)
    req_h = win.winfo_reqheight() + 14
    scr_w = win.winfo_screenwidth()
    scr_h = win.winfo_screenheight()
    pos_x = max(10, int((scr_w - req_w) / 2))
    pos_y = max(10, int((scr_h - req_h) / 2))
    win.geometry(f"{req_w}x{req_h}+{pos_x}+{pos_y}")
    win.minsize(req_w, req_h)

    win.deiconify()
    try:
        win.attributes("-alpha", 1.0)
    except Exception:
        pass
    tk_ui_kit.enable_windows_dark_titlebar_and_pure_icon(win, set_icon=False, icon_cache_attr="_LL_RENDER_ICON_REF")
    tk_ui_kit.disable_dwm_window_transitions(win)
    win.update_idletasks()
    win.update()
    tk_ui_kit.set_win32_window_cloaked(win, False)
    win.lift()
    sys._LL_OPENING_RENDER_PANEL = False

    sys._LL_TK_PUMPING_LOCK = False
    sys._LL_IS_EXECUTING_ACTION = False

    def _auto_poll_sequencer_state(force_clear_if_none=False):
        nonlocal master_seq, start_f, end_f_inc
        if getattr(sys, "_LL_IS_EXECUTING_ACTION", False) or getattr(sys, "_LL_IS_EXECUTING_WORKFLOW", False):
            return
        try:
            cur_open = ue_helpers.get_open_level_sequence_in_editor()
            if pipe._is_uobject_valid(cur_open):
                _seq_confirmed_open_in_ue[0] = True
                resolved_master = pipe.get_active_master_sequence(allow_content_browser_selection=False)
                if pipe._is_uobject_valid(resolved_master):
                    new_pkg = resolved_master.get_path_name().split('.')[0]
                    sf, ef_inc, _ = pipe.get_exact_timeline_range(resolved_master)
                    if new_pkg != _last_synced_seq_pkg[0] or (sf, ef_inc) != _last_synced_range[0]:
                        seq_changed = (new_pkg != _last_synced_seq_pkg[0])
                        master_seq = resolved_master
                        start_f, end_f_inc = sf, ef_inc
                        _last_synced_seq_pkg[0] = new_pkg
                        _last_synced_range[0] = (sf, ef_inc)
                        _update_seq_badges(master_seq, start_f, end_f_inc, prompt_missing_path=False, sync_mode=seq_changed)
                        if bool(getattr(sys, "_LL_CAM_ACTOR_PILOT_ACTIVE", False)) and callable(ui_refs.get("pilot_camera")):
                            ui_refs["pilot_camera"](master_seq)
            elif _last_synced_seq_pkg[0] and (_seq_confirmed_open_in_ue[0] or force_clear_if_none):
                master_seq = None
                start_f = None
                end_f_inc = None
                _last_synced_seq_pkg[0] = ""
                _last_synced_range[0] = (None, None)
                _seq_confirmed_open_in_ue[0] = False
                _update_seq_badges(None, None, None, prompt_missing_path=False, sync_mode=True)
            if callable(ui_refs.get("refresh_transport_ui")):
                ui_refs["refresh_transport_ui"]()
        except Exception as exc:
            log_warn("RenderLayer", f"轮询 Sequencer 状态提示: {exc}")

    tk_ui_kit.keep_tk_vars_alive(
        mode_var, emiss_var, inc_ver_var, prefix_var, light_dir_var,
        topmost_var, linked_ue_dir_var, seq_filter_var,
        ui_refs["lvl_StringVars"], ui_refs["preset_vars"],
    )

    def _poll_interval_fn():
        try:
            return 0.05 if unreal.LevelSequenceEditorBlueprintLibrary.is_playing() else 0.25
        except Exception:
            return 0.25

    def _register_this_panel():
        tk_ui_kit.register_panel(
            "render_layer", win, on_poll=_auto_poll_sequencer_state, poll_interval_fn=_poll_interval_fn
        )

    win._ll_register_panel_fn = _register_this_panel
    win._ll_refresh_seq_fn = _refresh_master_seq
    win._ll_poll_seq_fn = _auto_poll_sequencer_state
    win._ll_refresh_ver_fn = lambda: _request_async_version_refresh(master_seq, linked_ue_dir_var.get().strip())
    _register_this_panel()


def run_single_layer_workflow(master_seq_path="", include_emiss=False, publish_dir="", new_version=True):
    pipe = UERenderLayerPipeline()
    ok, _ = pipe.execute_layer_split_and_queue(
        render_mode="single", master_seq_path=str(master_seq_path).strip(),
        create_emiss_layer=bool(include_emiss), custom_publish_dir=str(publish_dir).strip(),
        auto_increment_version=bool(new_version),
    )
    return ok


def run_multi_layer_workflow(master_seq_path="", include_emiss=False, publish_dir="", new_version=True):
    pipe = UERenderLayerPipeline()
    ok, _ = pipe.execute_layer_split_and_queue(
        render_mode="multi", master_seq_path=str(master_seq_path).strip(),
        create_emiss_layer=bool(include_emiss), custom_publish_dir=str(publish_dir).strip(),
        auto_increment_version=bool(new_version),
    )
    return ok


if __name__ == "__main__":
    show_render_layer_dialog()
