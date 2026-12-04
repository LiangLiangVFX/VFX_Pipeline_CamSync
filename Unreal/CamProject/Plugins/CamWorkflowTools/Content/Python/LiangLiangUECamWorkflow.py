# -*- coding: utf-8 -*-
"""
UE5.4 镜头资产自动化交付管线 (AI Depth Pro 未抠像源片人物测距 + ImagePlate 透视深度联动版)
- 严格保留原有全部装配、定序器、Media轨道、焦距/Attach轨道、Nanite简模与 EUW 接口逻辑 100% 不变
- 测距数据源: 严格使用【未抠像源片目录】中的完整场景实拍帧（不使用已抠像 bg 素材）
- 性能优化: 采用本地常驻推理守护进程 (Resident Worker + FP16 + 0阻塞异步回传)，首帧加载后后续镜头仅需 ~0.4 秒
- 交互统一: 切换镜头逻辑与分层渲染面板 100% 一致（内置镜头前缀筛选舱 + 候选下拉 + 自动打开对应 LevelSequence）
- 防崩架构: 全局单泵事件循环移交锁 + 全链路 UObject 有效性校验，彻底杜绝 AI 测距后打开分层渲染面板崩溃
Author: LiangLiangArtist
"""

import os
import re
import sys
import json
import time
import socket
import shutil
import subprocess
import ctypes
import threading
import atexit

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
from ll_pipeline import tk_ui_kit

CONFIG_FILE_PATH = config_store.get_config_file_path()
_SAVED_DIR_FALLBACK = os.path.dirname(CONFIG_FILE_PATH)
TEMP_WORKER_DIR = os.path.normpath(os.path.join(_SAVED_DIR_FALLBACK, "Temp"))
DEPTH_PRO_WORKER_PATH = os.path.join(TEMP_WORKER_DIR, "ll_depth_pro_worker.py")
DEPTH_PRO_DAEMON_INFO_PATH = os.path.join(TEMP_WORKER_DIR, "ll_depth_pro_daemon.json")
DEPTH_PRO_DAEMON_STATUS_PATH = os.path.join(TEMP_WORKER_DIR, "ll_depth_pro_daemon_status.json")
DEPTH_PRO_DAEMON_LOG_PATH = os.path.join(TEMP_WORKER_DIR, "ll_depth_pro_daemon.log")

TOOL_VERSION_TAG = "5.16"
DEPTH_PRO_WORKER_VER = "2.0_progress_release"

_GLOBAL_DIST_WIN = getattr(sys, "_LL_PLATE_DIST_WIN", None)
_DIST_SLATE_TICK_HANDLE = getattr(sys, "_LL_DIST_SLATE_TICK_HANDLE", None)
_ASYNC_PLATE_JOBS = []
_ASYNC_JOB_TICK_HANDLE = None
_RAW_VERSION_CACHE = {}
_RESIDENT_DAEMON_PROC = None
_RESIDENT_DAEMON_CKPT = ""
_LAST_SHUTTING_DOWN_PROC = None
_PROJECT_PLUGINS_DIR_CACHE = ""


def _get_cached_project_plugins_dir():
    """仅允许主线程查询并缓存 unreal.Paths.project_plugins_dir()，避免后台线程跨线程调用 Unreal API"""
    global _PROJECT_PLUGINS_DIR_CACHE
    if _PROJECT_PLUGINS_DIR_CACHE:
        return _PROJECT_PLUGINS_DIR_CACHE
    if unreal is not None and tk_ui_kit.is_main_thread():
        try:
            p = str(unreal.Paths.project_plugins_dir() or "").strip()
            if p:
                _PROJECT_PLUGINS_DIR_CACHE = p
                return p
        except Exception:
            pass
    return ""


def _recv_socket_json_line(sock, chunk_size=4096):
    """按行完整读取本地 Daemon Socket 回包，避免超过单次 recv 缓冲区时被截断"""
    chunks = []
    while True:
        chunk = sock.recv(chunk_size)
        if not chunk:
            break
        chunks.append(chunk)
        if b"\n" in chunk:
            break
    raw_str = b"".join(chunks).decode("utf-8", errors="ignore").strip()
    if not raw_str:
        return {}
    first_line = raw_str.splitlines()[0].strip()
    return json.loads(first_line)


def _float_fps_to_frame_rate_pair(fps_val):
    """将常见影视浮点帧率精确换算为 UE FrameRate (numerator, denominator)"""
    try:
        fps_f = max(1.0, float(fps_val))
    except Exception:
        return 25, 1, 25.0
    ntsc_presets = (
        (23.976, 24000, 1001),
        (29.97, 30000, 1001),
        (47.952, 48000, 1001),
        (59.94, 60000, 1001),
        (119.88, 120000, 1001),
    )
    for ref_f, num, den in ntsc_presets:
        if abs(fps_f - ref_f) < 0.01:
            return num, den, float(num) / float(den)
    if abs(fps_f - round(fps_f)) < 1e-3:
        n_int = max(1, int(round(fps_f)))
        return n_int, 1, float(n_int)
    num = max(1000, int(round(fps_f * 1000.0)))
    return num, 1000, float(num) / 1000.0

DERIVED_SEQ_SUFFIXES = ue_helpers.DERIVED_SEQ_SUFFIXES

# =============================================================================
# 独立进程 Depth Pro 推理脚本模板 (支持实时进度上报 + 推理完成释放显存与进程占用)
# =============================================================================
DEPTH_PRO_WORKER_SCRIPT = """# -*- coding: utf-8 -*-
import os
import sys
import gc
import json
import time
import socket
import threading
import argparse
import dataclasses
import numpy as np
from PIL import Image

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

WORKER_VER = "2.0_progress_release"


def _write_atomic_json(json_path, payload):
    if not json_path:
        return
    try:
        parent_d = os.path.dirname(os.path.abspath(json_path))
        if parent_d:
            os.makedirs(parent_d, exist_ok=True)
        tmp_p = f"{json_path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp_p, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp_p, json_path)
    except Exception:
        pass


def _write_progress(json_path, pct, stage, message, extra=None):
    if not json_path:
        return
    payload = {
        "pct": int(max(0, min(100, pct))),
        "stage": str(stage or ""),
        "message": str(message or ""),
        "ts": time.time(),
        "pid": os.getpid(),
    }
    if isinstance(extra, dict):
        payload.update(extra)
    _write_atomic_json(json_path, payload)


def load_rgb_image(image_path):
    ext = os.path.splitext(image_path)[1].lower()
    if ext in (".exr", ".dpx", ".hdr"):
        try:
            import cv2
            img = cv2.imread(image_path, cv2.IMREAD_UNCHANGED)
            if img is None:
                raise RuntimeError(f"OpenCV 无法读取图像: {image_path}")
            if img.ndim == 3 and img.shape[2] >= 3:
                b, g, r = img[:, :, 0], img[:, :, 1], img[:, :, 2]
                rgb_f = np.stack([r, g, b], axis=-1).astype(np.float32)
            else:
                rgb_f = np.stack([img, img, img], axis=-1).astype(np.float32)

            rgb_f = np.maximum(rgb_f, 0.0)
            if rgb_f.max() > 1.5:
                rgb_f = rgb_f / (1.0 + rgb_f)
            rgb_u8 = (np.power(np.clip(rgb_f, 0.0, 1.0), 1.0 / 2.2) * 255.0).astype(np.uint8)
            return Image.fromarray(rgb_u8, mode="RGB")
        except ImportError:
            pass

    return Image.open(image_path).convert("RGB")


class DepthProEngineHolder(object):
    def __init__(self, checkpoint_path="", status_json_path=""):
        import types
        _write_progress(status_json_path, 20, "import_torch", "正在初始化 PyTorch / CUDA 运行时环境...")
        try:
            import pillow_heif
        except ImportError:
            _stub_heif = types.ModuleType("pillow_heif")
            _stub_heif.register_heif_opener = lambda *a, **kw: None
            sys.modules["pillow_heif"] = _stub_heif

        import torch
        import depth_pro

        self.torch = torch
        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        self.precision = torch.float16 if self.device == "cuda" else torch.float32
        self._lock = threading.Lock()
        self.model = None
        self.transform = None

        if self.device == "cuda":
            torch.backends.cudnn.benchmark = False

        dev_label = "CUDA FP16" if self.device == "cuda" else "CPU FP32"
        _write_progress(
            status_json_path, 35, "load_weights",
            f"正在加载 Depth Pro 权重至 {dev_label} 显存/内存（首次约 10~30s）...",
            {"device": self.device},
        )

        if checkpoint_path and os.path.isfile(checkpoint_path):
            cfg = dataclasses.replace(
                depth_pro.depth_pro.DEFAULT_MONODEPTH_CONFIG_DICT,
                checkpoint_uri=checkpoint_path
            )
            self.model, self.transform = depth_pro.create_model_and_transforms(
                config=cfg, device=self.device, precision=self.precision
            )
        else:
            self.model, self.transform = depth_pro.create_model_and_transforms(
                device=self.device, precision=self.precision
            )
        self.model.eval()
        _write_progress(
            status_json_path, 50, "daemon_ready",
            f"模型权重加载完成 ({dev_label})，准备分析源片...",
            {"device": self.device},
        )

    def release_resources(self):
        with self._lock:
            self.model = None
            self.transform = None
        try:
            gc.collect()
        except Exception:
            pass
        try:
            torch_mod = getattr(self, "torch", None)
            if torch_mod is not None and torch_mod.cuda.is_available():
                torch_mod.cuda.empty_cache()
                if hasattr(torch_mod.cuda, "ipc_collect"):
                    torch_mod.cuda.ipc_collect()
        except Exception:
            pass

    def infer_distance(self, image_path, focal_mm, sensor_width_mm=36.0, mask_path="", auto_person_seg=True, progress_json=""):
        t0 = time.time()
        result = {
            "ok": False,
            "error": "",
            "Z_depth_m": 4.0,
            "direct_distance_m": 4.0,
            "plate_distance_cm": 400.0,
            "XYZ_camera_m": [0.0, 0.0, 4.0],
            "mask_source": "none",
            "f_px": 0.0,
            "resolution": [0, 0],
            "device": self.device,
            "elapsed_sec": 0.0,
        }
        inp_tensor = None
        pred = None
        try:
            if not image_path or not os.path.isfile(image_path):
                raise FileNotFoundError(f"找不到未抠像源片文件: {image_path}")

            _write_progress(progress_json, 56, "load_image", f"正在读取并预处理源片: {os.path.basename(image_path)}...")
            pil_img = load_rgb_image(image_path)
            w, h = pil_img.size
            result["resolution"] = [w, h]

            focal_mm = max(1.0, float(focal_mm))
            sensor_w = max(1.0, float(sensor_width_mm))
            f_px = (focal_mm / sensor_w) * float(w)
            result["f_px"] = round(f_px, 2)

            inp_tensor = self.transform(pil_img)
            dev_label = "CUDA FP16" if self.device == "cuda" else "CPU FP32"
            _write_progress(
                progress_json, 68, "infer",
                f"正在执行 Depth Pro 深度神经网络推理 ({dev_label} · {w}x{h} · f={focal_mm:.1f}mm)...",
                {"device": self.device, "resolution": [w, h]},
            )
            with self._lock:
                if self.model is None:
                    raise RuntimeError("推理模型已释放，请重新触发测距")
                with self.torch.inference_mode():
                    if self.device == "cuda":
                        with self.torch.amp.autocast("cuda", dtype=self.torch.float16):
                            pred = self.model.infer(inp_tensor, f_px=self.torch.tensor(f_px, device=self.device))
                    else:
                        pred = self.model.infer(inp_tensor, f_px=self.torch.tensor(f_px, device=self.device))

            depth_map = pred["depth"].detach().cpu().float().numpy()

            # 推理张量即用即清，立刻腾出中间推理显存
            try:
                del pred
                pred = None
                del inp_tensor
                inp_tensor = None
                if self.device == "cuda":
                    self.torch.cuda.empty_cache()
            except Exception:
                pass

            _write_progress(progress_json, 86, "solve_depth", "正在过滤背景干扰并提取前景人物物理深度...")
            person_mask = None
            if mask_path and os.path.isfile(mask_path):
                m_img = Image.open(mask_path).convert("L").resize((w, h), Image.NEAREST)
                m_arr = np.array(m_img) > 128
                if m_arr.sum() > 50:
                    person_mask = m_arr
                    result["mask_source"] = f"external_mask:{os.path.basename(mask_path)}"

            if person_mask is not None and person_mask.sum() > 50:
                ys, xs = np.where(person_mask)
                u = float(np.median(xs))
                v = float(np.median(ys))
                valid_depths = depth_map[person_mask]
                valid_depths = valid_depths[np.isfinite(valid_depths) & (valid_depths > 0.1)]
                z_meters = float(np.median(valid_depths)) if len(valid_depths) > 0 else 4.0
            else:
                y0, y1 = int(h * 0.16), int(h * 0.88)
                x0, x1 = int(w * 0.25), int(w * 0.75)
                roi = depth_map[y0:y1, x0:x1]
                roi_valid = roi[np.isfinite(roi) & (roi > 0.1)]
                if len(roi_valid) > 0:
                    fg_thresh = float(np.percentile(roi_valid, 50))
                    fg_vals = roi_valid[roi_valid <= fg_thresh]
                    z_meters = float(np.median(fg_vals)) if len(fg_vals) > 0 else float(np.median(roi_valid))
                else:
                    z_meters = 4.0
                u, v = w / 2.0, h / 2.0
                result["mask_source"] = "raw_plate_subject_roi"

            x_meters = (u - w / 2.0) * z_meters / f_px
            y_meters = (v - h / 2.0) * z_meters / f_px
            direct_m = float(np.sqrt(x_meters ** 2 + y_meters ** 2 + z_meters ** 2))
            plate_cm = float(np.clip(z_meters * 100.0, 30.0, 50000.0))

            _write_progress(
                progress_json, 95, "postprocess",
                f"深度求解完成 ({z_meters:.2f}m -> {plate_cm:.1f} cm)，准备释放显存与进程占用..."
            )
            result.update({
                "ok": True,
                "Z_depth_m": round(z_meters, 3),
                "direct_distance_m": round(direct_m, 3),
                "plate_distance_cm": round(plate_cm, 1),
                "XYZ_camera_m": [round(x_meters, 3), round(y_meters, 3), round(z_meters, 3)],
            })
        except Exception as exc:
            result["error"] = str(exc)
            _write_progress(progress_json, 0, "error", f"推理异常: {exc}")
        finally:
            try:
                del pred, inp_tensor
            except Exception:
                pass
            try:
                if self.device == "cuda":
                    self.torch.cuda.empty_cache()
            except Exception:
                pass

        result["elapsed_sec"] = round(time.time() - t0, 2)
        return result


def _async_infer_and_write_file(engine, req):
    out_json = req.get("output_json", "")
    prog_json = req.get("progress_json", "")
    res = engine.infer_distance(
        image_path=req.get("image", ""),
        focal_mm=req.get("focal_mm", 35.0),
        sensor_width_mm=req.get("sensor_width_mm", 36.0),
        mask_path=req.get("mask", ""),
        auto_person_seg=bool(req.get("auto_person_seg", True)),
        progress_json=prog_json,
    )
    if out_json:
        _write_atomic_json(out_json, res)


def run_daemon_server(checkpoint_path, info_json_path, idle_timeout_sec=1800, status_json_path=""):
    _write_progress(status_json_path, 12, "boot", "已拉起独立 Depth Pro 推理进程，正在准备运行环境...")
    try:
        engine = DepthProEngineHolder(checkpoint_path=checkpoint_path, status_json_path=status_json_path)
    except Exception as exc:
        _write_progress(status_json_path, 0, "error", f"模型环境初始化失败: {exc}")
        raise

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    srv.settimeout(5.0)
    port = srv.getsockname()[1]

    _write_atomic_json(info_json_path, {
        "pid": os.getpid(),
        "port": port,
        "checkpoint": checkpoint_path,
        "worker_ver": WORKER_VER,
        "device": engine.device,
        "status_json": status_json_path,
    })

    last_active = time.time()
    try:
        while True:
            if time.time() - last_active > idle_timeout_sec:
                break
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except Exception:
                break

            last_active = time.time()
            try:
                raw_chunks = []
                while True:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    raw_chunks.append(chunk)
                    if b"\\n" in chunk:
                        break
                req_str = b"".join(raw_chunks).decode("utf-8", errors="ignore").strip()
                if not req_str:
                    conn.close()
                    continue
                req = json.loads(req_str)
                cmd_type = req.get("cmd", "infer")
                if cmd_type == "ping":
                    resp = {"ok": True, "pong": True, "pid": os.getpid(), "worker_ver": WORKER_VER}
                elif cmd_type == "shutdown":
                    engine.release_resources()
                    resp = {"ok": True, "shutdown": True, "released": True}
                    conn.sendall((json.dumps(resp, ensure_ascii=False) + "\\n").encode("utf-8"))
                    conn.close()
                    break
                elif cmd_type == "infer_async":
                    t = threading.Thread(target=_async_infer_and_write_file, args=(engine, req), daemon=True)
                    t.start()
                    resp = {"ok": True, "queued": True}
                else:
                    resp = engine.infer_distance(
                        image_path=req.get("image", ""),
                        focal_mm=req.get("focal_mm", 35.0),
                        sensor_width_mm=req.get("sensor_width_mm", 36.0),
                        mask_path=req.get("mask", ""),
                        auto_person_seg=bool(req.get("auto_person_seg", True)),
                        progress_json=req.get("progress_json", ""),
                    )
                conn.sendall((json.dumps(resp, ensure_ascii=False) + "\\n").encode("utf-8"))
            except Exception as exc:
                try:
                    conn.sendall((json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False) + "\\n").encode("utf-8"))
                except Exception:
                    pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
    finally:
        try:
            engine.release_resources()
        except Exception:
            pass
        try:
            srv.close()
        except Exception:
            pass
        try:
            if os.path.isfile(info_json_path):
                with open(info_json_path, "r", encoding="utf-8") as f:
                    cur_info = json.load(f)
                if int(cur_info.get("pid", 0)) == os.getpid():
                    os.remove(info_json_path)
        except Exception:
            pass
        try:
            if status_json_path and os.path.isfile(status_json_path):
                with open(status_json_path, "r", encoding="utf-8") as f:
                    cur_st = json.load(f)
                if int(cur_st.get("pid", 0)) == os.getpid():
                    os.remove(status_json_path)
        except Exception:
            pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--daemon", action="store_true")
    parser.add_argument("--info_json", default="")
    parser.add_argument("--status_json", default="")
    parser.add_argument("--idle_timeout", type=int, default=1800)
    parser.add_argument("--image", default="")
    parser.add_argument("--focal_mm", type=float, default=35.0)
    parser.add_argument("--sensor_width_mm", type=float, default=36.0)
    parser.add_argument("--mask", default="")
    parser.add_argument("--checkpoint", default="")
    parser.add_argument("--auto_person_seg", action="store_true")
    parser.add_argument("--output_json", default="")
    parser.add_argument("--progress_json", default="")
    args = parser.parse_args()

    if args.daemon:
        run_daemon_server(
            checkpoint_path=args.checkpoint,
            info_json_path=args.info_json,
            idle_timeout_sec=args.idle_timeout,
            status_json_path=args.status_json,
        )
        return

    engine = DepthProEngineHolder(checkpoint_path=args.checkpoint, status_json_path=args.status_json)
    result = engine.infer_distance(
        image_path=args.image,
        focal_mm=args.focal_mm,
        sensor_width_mm=args.sensor_width_mm,
        mask_path=args.mask,
        auto_person_seg=args.auto_person_seg,
        progress_json=args.progress_json,
    )
    engine.release_resources()
    if args.output_json:
        _write_atomic_json(args.output_json, result)


if __name__ == "__main__":
    main()
"""


# =============================================================================
# 原生暗黑标题栏 + 零白框离屏合成 (统一转发至 ll_pipeline.tk_ui_kit)
# =============================================================================
def _get_top_win32_hwnd(tk_win):
    return tk_ui_kit.get_top_win32_hwnd(tk_win)


def _set_win32_topmost(tk_win, is_topmost=True):
    return tk_ui_kit.set_win32_topmost(tk_win, is_topmost=is_topmost)


def _disable_dwm_window_transitions(tk_win):
    tk_ui_kit.disable_dwm_window_transitions(tk_win)


def _set_win32_alpha_fast(tk_win, alpha_byte=255):
    tk_ui_kit.set_win32_alpha_fast(tk_win, alpha_byte=alpha_byte)


def _restore_tk_window_smoothly(tk_win):
    tk_ui_kit.restore_tk_window_smoothly(tk_win)


def _paint_hwnd_dark_background(tk_win):
    tk_ui_kit.disable_dwm_window_transitions(tk_win)


def _set_win32_window_cloaked(tk_win, cloaked=True):
    tk_ui_kit.set_win32_window_cloaked(tk_win, cloaked=cloaked)


def _keep_tk_image_alive(img_obj):
    tk_ui_kit.keep_tk_image_alive(img_obj)


def _enable_windows_dark_titlebar_and_pure_icon(tk_win, set_icon=True):
    return tk_ui_kit.enable_windows_dark_titlebar_and_pure_icon(
        tk_win, set_icon=set_icon, icon_cache_attr="_LL_PLATE_ICON_REF"
    )


def _defer_tk_action(fn):
    tk_ui_kit.defer_tk_action(fn)


def _flush_deferred_tk_actions():
    tk_ui_kit.flush_deferred_tk_actions()


def _retire_tk_window_safely(win_obj):
    tk_ui_kit.retire_tk_window_safely(win_obj)


def _keep_tk_vars_alive(*vars_or_dicts):
    tk_ui_kit.keep_tk_vars_alive(*vars_or_dicts)


def _install_global_single_tk_root_hook():
    tk_ui_kit.install_global_tk_hooks()


def _install_render_layer_interop_guard():
    tk_ui_kit.install_global_tk_hooks()


def _acquire_single_tk_master_root():
    return tk_ui_kit.acquire_shared_tk_root(), False


class UECamWorkflowPipeline(object):
    def __init__(self):
        config_store.get_config_file_path()
        _get_cached_project_plugins_dir()

    # =========================================================================
    # 0. 配置文件读写与工程 Shot 目录探测
    # =========================================================================
    def load_config(self):
        return config_store.load_config(tag="CamWorkflow")

    def save_config(self, data, debounce_sec=0.0):
        return config_store.save_config(data, debounce_sec=debounce_sec, tag="CamWorkflow")

    def get_distance_settings(self):
        cfg = self.load_config()
        dist_cfg = cfg.get("image_plate_distance", {})
        defaults = {
            "mode": "manual",
            "manual_distance_cm": None,
            "fallback_distance_cm": 400.0,
            "ref_frame_offset": 0,
            "depth_pro_python_exe": "",
            "depth_pro_checkpoint": "",
            "raw_plate_dir_override": "",
            "raw_plate_base_root": "",
            "raw_plate_subpath": "",
            "auto_person_seg": True,
        }
        merged = dict(defaults)
        merged.update(dist_cfg)
        return merged

    def save_distance_settings(self, updates_dict, debounce_sec=0.0):
        cfg = self.load_config()
        cur = self.get_distance_settings()
        cur.update(updates_dict)
        if cfg.get("image_plate_distance") == cur:
            return cur
        cfg["image_plate_distance"] = cur
        self.save_config(cfg, debounce_sec=debounce_sec)
        return cur

    def scan_existing_shot_directory(self):
        try:
            content_dir = unreal.Paths.project_content_dir()
            content_dir_norm = os.path.normpath(content_dir).replace('\\', '/')

            for root, dirs, _ in os.walk(content_dir_norm):
                rel_depth = os.path.relpath(root, content_dir_norm).count(os.sep)
                if rel_depth > 2:
                    dirs[:] = []
                    continue
                for d in dirs:
                    if d.lower() == "shot":
                        full_shot_path = os.path.normpath(os.path.join(root, d)).replace('\\', '/')
                        relative_path = os.path.relpath(full_shot_path, content_dir_norm).replace('\\', '/')
                        ue_game_path = f"/Game/{relative_path}".rstrip('/')
                        return ue_game_path
        except Exception as e:
            print(f"[CamWorkflow] 扫描工程目录发生异常: {e}")
        return None

    def get_saved_root_dir(self, default_dir="/Game/Shot"):
        data = self.load_config()
        saved_root = str(data.get("root_dir", "")).strip()
        if saved_root and saved_root.startswith("/Game/"):
            rel_p = saved_root[len("/Game/"):].strip("/")
            disk_p = os.path.join(unreal.Paths.project_content_dir(), rel_p)
            if os.path.isdir(disk_p):
                return saved_root
        scanned_dir = self.scan_existing_shot_directory()
        if scanned_dir:
            data["root_dir"] = scanned_dir
            self.save_config(data)
            return scanned_dir
        return saved_root or default_dir

    def save_root_dir(self, root_dir, shot_key="", fbx_disk_path="", bg_seq_dir="", plate_dist_cm=None):
        data = self.load_config()
        data["root_dir"] = root_dir
        if shot_key and fbx_disk_path:
            if "shot_disk_map" not in data:
                data["shot_disk_map"] = {}
            data["shot_disk_map"][shot_key.upper()] = fbx_disk_path
            data["last_fbx_path"] = fbx_disk_path
            data["active_shot_key"] = shot_key.upper()
        if shot_key and bg_seq_dir:
            if "shot_bg_map" not in data:
                data["shot_bg_map"] = {}
            data["shot_bg_map"][shot_key.upper()] = bg_seq_dir
        if shot_key and plate_dist_cm is not None:
            if "shot_plate_distance_map" not in data:
                data["shot_plate_distance_map"] = {}
            data["shot_plate_distance_map"][shot_key.upper()] = round(float(plate_dist_cm), 1)
        self.save_config(data)

    # =========================================================================
    # 1. 元数据解析、真实工程母版序列扫描 (C++ 类索引极速版，耗时 < 2ms)
    # =========================================================================
    def _is_uobject_valid(self, obj):
        return ue_helpers.is_uobject_valid(obj)

    def _is_actor_valid(self, act):
        return ue_helpers.is_uobject_valid(act)

    def _is_derived_layer_sequence_name(self, seq_short_name):
        return ue_helpers.is_derived_layer_sequence_name(seq_short_name)

    def list_all_master_sequences_in_project(self):
        return ue_helpers.list_all_master_sequences_in_project()

    def list_valid_project_master_sequences(self):
        valid_seq_map = {}
        for a_name, pkg_path in self.list_all_master_sequences_in_project():
            m_cam = re.search(r'cam(\d+)', a_name, re.IGNORECASE)
            if not m_cam:
                continue
            shot_num = m_cam.group(1)

            m_ep = re.search(r'(ep\d+)', pkg_path, re.IGNORECASE)
            if not m_ep:
                m_ep = re.search(r'(ep\d+)', a_name, re.IGNORECASE)
            ep_str = m_ep.group(1).upper() if m_ep else "EP28"

            shot_key = f"{ep_str}_{shot_num}".upper()
            valid_seq_map[shot_key] = pkg_path
        return valid_seq_map

    def prune_deleted_ghost_shots_from_config(self, valid_seq_map=None):
        """自动清除配置文件中所有已被用户从 UE 工程中删除的幽灵镜头（如已删的 ep29）"""
        if valid_seq_map is None:
            valid_seq_map = self.list_valid_project_master_sequences()

        cfg = self.load_config()
        map_keys_to_clean = (
            "shot_disk_map",
            "shot_bg_map",
            "shot_plate_distance_map",
            "shot_ue_root_map",
            "shot_raw_dir_map",
            "shot_raw_explicit_map",
            "shot_raw_version_map",
        )

        valid_shots_in_map = {str(k).split("_")[-1].upper() for k in valid_seq_map.keys()}
        dirty = False
        for m_name in map_keys_to_clean:
            sub_dict = cfg.get(m_name)
            if not isinstance(sub_dict, dict):
                continue
            for sk in list(sub_dict.keys()):
                sk_up = str(sk).upper()
                if sk_up not in valid_seq_map:
                    sh_num = sk_up.split("_")[-1] if "_" in sk_up else sk_up
                    if sh_num in valid_shots_in_map:
                        # 同镜头号已被有效剧集占用，该旧集数键确认失效，直接清理防止跨集误保留
                        sub_dict.pop(sk, None)
                        dirty = True
                        continue
                    c_act, p_act = self.find_scene_camera_and_plate(sh_num)
                    if not self._is_actor_valid(c_act) and not self._is_actor_valid(p_act):
                        sub_dict.pop(sk, None)
                        dirty = True

        act_sk = str(cfg.get("active_shot_key", "")).upper()
        if act_sk and act_sk not in valid_seq_map:
            cfg.pop("active_shot_key", None)
            dirty = True

        if dirty:
            self.save_config(cfg)

        return valid_seq_map

    def parse_ep_and_shot_from_seq(self, master_seq):
        return ue_helpers.parse_ep_and_shot_from_seq(master_seq, default_ep="EP28", default_shot="")

    def parse_metadata_from_path(self, fbx_path):
        if not fbx_path:
            return "EP28", "2180", 1001, 1021, 21, 22

        clean_path = str(fbx_path).replace('\\', '/').strip()
        filename = os.path.splitext(os.path.basename(clean_path))[0]

        shot = "2180"
        start_f = 1001
        end_f = 1021
        raw_shot_len = 21
        duration = 22

        m = re.search(r'(\d+)_(\d+)_(\d+)', filename)
        if m:
            shot = m.group(1)
            start_f = int(m.group(2))
            end_f = int(m.group(3))
            raw_shot_len = end_f - start_f + 1
            duration = raw_shot_len + 1
        else:
            nums = re.findall(r'\d+', filename)
            if len(nums) >= 3:
                shot = nums[0]
                start_f = int(nums[1])
                end_f = int(nums[2])
                raw_shot_len = end_f - start_f + 1
                duration = raw_shot_len + 1
            elif len(nums) >= 1:
                shot = nums[0]

        ep = "EP28"
        ep_m = re.search(r'(ep\d+)', clean_path, re.IGNORECASE)
        if ep_m:
            ep = ep_m.group(1).upper()
        else:
            parent_dir = os.path.basename(os.path.dirname(clean_path))
            parent_ep = re.search(r'(ep\d+)', parent_dir, re.IGNORECASE)
            if parent_ep:
                ep = parent_ep.group(1).upper()

        return ep, shot, start_f, end_f, raw_shot_len, duration

    def set_camera_focus_to_do_not_override(self, cine_cam_actor):
        if not self._is_actor_valid(cine_cam_actor):
            return
        try:
            cam_comp = cine_cam_actor.get_cine_camera_component()
            focus_settings = cam_comp.get_editor_property("focus_settings")
            focus_settings.set_editor_property("focus_method", unreal.CameraFocusMethod.DO_NOT_OVERRIDE)
            cam_comp.set_editor_property("focus_settings", focus_settings)
        except Exception as e:
            print(f"[CamWorkflow] 设置焦点属性提示: {e}")

    def extract_camera_optics(self, cine_cam_actor, level_seq=None, frame_number_1based=1):
        focal_mm = 35.0
        sensor_width_mm = 36.0
        if not self._is_actor_valid(cine_cam_actor):
            return focal_mm, sensor_width_mm

        try:
            cam_comp = cine_cam_actor.get_cine_camera_component()
            if self._is_uobject_valid(cam_comp):
                fl_val = float(cam_comp.get_editor_property("current_focal_length"))
                if fl_val > 0.0:
                    focal_mm = fl_val
                filmback = cam_comp.get_editor_property("filmback")
                if filmback:
                    sw_val = float(filmback.get_editor_property("sensor_width"))
                    if sw_val > 0.0:
                        sensor_width_mm = sw_val
        except Exception as e:
            print(f"[CamWorkflow] 读取相机内参提示: {e}")

        if self._is_uobject_valid(level_seq):
            try:
                for b in level_seq.get_bindings():
                    for child in b.get_child_possessables():
                        for track in child.get_tracks():
                            if "focal" in track.get_track_name().lower():
                                for sec in track.get_sections():
                                    for m_name in ["get_channels", "find_channels"]:
                                        if hasattr(sec, m_name):
                                            chs = getattr(sec, m_name)()
                                            if chs and len(chs) > 0:
                                                keys = chs[0].get_keys()
                                                if keys:
                                                    target_fn = int(frame_number_1based)
                                                    best_k = min(keys, key=lambda k: abs(int(k.get_time().frame_number.value) - target_fn))
                                                    kv = float(best_k.get_value())
                                                    if kv > 0.0:
                                                        focal_mm = kv
                                                break
            except Exception:
                pass

        return focal_mm, sensor_width_mm

    # =========================================================================
    # 2. Apple Depth Pro 独立环境发现、未抠像源片多版本解析与常驻推理引擎
    # =========================================================================
    def _get_clean_external_env(self):
        clean_env = os.environ.copy()
        for k in list(clean_env.keys()):
            ku = k.upper()
            if ku in ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "PYTHONEXECUTABLE") or ku.startswith("UE_"):
                clean_env.pop(k, None)
        clean_env["HF_HUB_OFFLINE"] = "1"
        clean_env["TRANSFORMERS_OFFLINE"] = "1"
        return clean_env

    def _get_ai_suite_root(self):
        suite_root = os.environ.get("LL_AI_SUITE_ROOT", "").strip().strip('"')
        if suite_root and os.path.isdir(suite_root):
            return suite_root.replace('\\', '/')
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
                val, _ = winreg.QueryValueEx(key, "LL_AI_SUITE_ROOT")
                val = str(val).strip().strip('"')
                if val and os.path.isdir(val):
                    return val.replace('\\', '/')
        except Exception:
            pass
        return ""

    def _python_has_depth_pro(self, py_exe):
        if not py_exe or not os.path.isfile(py_exe):
            return False
        py_dir = os.path.dirname(os.path.abspath(py_exe))
        candidates = [
            os.path.join(py_dir, "Lib", "site-packages", "depth_pro"),
            os.path.join(os.path.dirname(py_dir), "Lib", "site-packages", "depth_pro"),
        ]
        if any(os.path.isdir(c) for c in candidates):
            return True
        sp_dirs = [
            os.path.join(py_dir, "Lib", "site-packages"),
            os.path.join(os.path.dirname(py_dir), "Lib", "site-packages"),
        ]
        for sp in sp_dirs:
            if os.path.isdir(sp):
                for fn in os.listdir(sp):
                    if "depth_pro" in fn.lower() or "depth-pro" in fn.lower():
                        return True
        return False

    def discover_depth_pro_checkpoint(self, py_exe=""):
        dist_cfg = self.get_distance_settings()
        saved_ckpt = str(dist_cfg.get("depth_pro_checkpoint", "")).strip()
        if saved_ckpt and os.path.isfile(saved_ckpt):
            return saved_ckpt.replace('\\', '/')

        cand_dirs = []
        suite_root = self._get_ai_suite_root()
        if suite_root:
            cand_dirs.extend([
                os.path.join(suite_root, "depth_pro", "checkpoints"),
                os.path.join(suite_root, "checkpoints"),
                os.path.join(suite_root, "models"),
            ])
        if py_exe and os.path.isfile(py_exe):
            py_parent = os.path.dirname(os.path.dirname(os.path.abspath(py_exe)))
            cand_dirs.extend([
                os.path.join(py_parent, "depth_pro", "checkpoints"),
                os.path.join(py_parent, "checkpoints"),
            ])
        cand_dirs.append(os.path.join(os.path.expanduser("~"), ".cache", "torch", "hub", "checkpoints"))

        for d in cand_dirs:
            ckpt = os.path.join(d, "depth_pro.pt")
            if os.path.isfile(ckpt):
                ckpt_norm = ckpt.replace('\\', '/')
                self.save_distance_settings({"depth_pro_checkpoint": ckpt_norm})
                return ckpt_norm
        return ""

    def discover_depth_pro_python(self):
        dist_cfg = self.get_distance_settings()
        saved_py = str(dist_cfg.get("depth_pro_python_exe", "")).strip()
        if saved_py and os.path.isfile(saved_py):
            self.discover_depth_pro_checkpoint(saved_py)
            return saved_py

        env_py = os.environ.get("DEPTH_PRO_PYTHON", "").strip()
        if env_py and os.path.isfile(env_py):
            self.discover_depth_pro_checkpoint(env_py)
            return env_py

        suite_root = self._get_ai_suite_root()
        if suite_root:
            for rel_py in ["python_embeded/python.exe", "venv/Scripts/python.exe", "python/python.exe"]:
                cand = os.path.join(suite_root, rel_py).replace('\\', '/')
                if self._python_has_depth_pro(cand):
                    self.save_distance_settings({"depth_pro_python_exe": cand})
                    self.discover_depth_pro_checkpoint(cand)
                    return cand

        user_home = os.path.expanduser("~")
        search_patterns = [
            os.path.join(user_home, "Documents", "GitHub", "AI_VFX_Pipeline_Suite"),
            os.path.join(user_home, "miniconda3", "envs"),
            os.path.join(user_home, "anaconda3", "envs"),
            os.path.join(user_home, ".conda", "envs"),
            "C:/ProgramData/miniconda3/envs",
            "C:/ProgramData/anaconda3/envs",
        ]

        plugins_dir = _get_cached_project_plugins_dir()
        if plugins_dir and os.path.isdir(plugins_dir):
            search_patterns.append(plugins_dir)

        for base_dir in search_patterns:
            if not os.path.isdir(base_dir):
                continue
            for root, dirs, files in os.walk(base_dir):
                depth = os.path.relpath(root, base_dir).count(os.sep)
                if depth > 3:
                    dirs[:] = []
                    continue
                if "python.exe" in [f.lower() for f in files]:
                    cand_py = os.path.join(root, "python.exe").replace('\\', '/')
                    if self._python_has_depth_pro(cand_py):
                        self.save_distance_settings({"depth_pro_python_exe": cand_py})
                        self.discover_depth_pro_checkpoint(cand_py)
                        return cand_py
        return ""

    def ensure_depth_pro_worker_script(self):
        os.makedirs(TEMP_WORKER_DIR, exist_ok=True)
        need_write = True
        if os.path.isfile(DEPTH_PRO_WORKER_PATH):
            try:
                with open(DEPTH_PRO_WORKER_PATH, "r", encoding="utf-8") as f:
                    if f.read() == DEPTH_PRO_WORKER_SCRIPT:
                        need_write = False
            except Exception:
                pass
        if need_write:
            with open(DEPTH_PRO_WORKER_PATH, "w", encoding="utf-8") as f:
                f.write(DEPTH_PRO_WORKER_SCRIPT)
        return DEPTH_PRO_WORKER_PATH

    def normalize_raw_plate_location(self, selected_path):
        clean = str(selected_path or "").strip().strip('"').replace('\\', '/').rstrip('/')
        if not clean:
            return "", "", ""

        parts = clean.split('/')
        ep_idx = -1
        ver_idx = -1
        picked_ver = ""

        for idx, part in enumerate(parts):
            if ep_idx == -1 and re.match(r'^ep\d+$', part, re.IGNORECASE):
                ep_idx = idx
            if re.match(r'^v\d+$', part, re.IGNORECASE):
                ver_idx = idx
                picked_ver = part.lower()

        if ep_idx > 0:
            base_root = '/'.join(parts[:ep_idx])
        elif ver_idx >= 2:
            base_root = '/'.join(parts[:ver_idx - 1])
        else:
            base_root = clean

        subpath = ""
        if ver_idx != -1 and ver_idx + 1 < len(parts):
            subpath = '/'.join(parts[ver_idx + 1:])

        return base_root, subpath, picked_ver

    def scan_raw_plate_versions(self, ep="", shot="", force_rescan=False, ttl_sec=10.0):
        dist_cfg = self.get_distance_settings()
        base_root = str(dist_cfg.get("raw_plate_base_root", "")).strip().replace('\\', '/').rstrip('/')
        subpath = str(dist_cfg.get("raw_plate_subpath", "")).strip().replace('\\', '/').strip('/')

        if not base_root:
            override_raw = str(dist_cfg.get("raw_plate_dir_override", "")).strip()
            if override_raw:
                base_root, subpath, _ = self.normalize_raw_plate_location(override_raw)

        if not base_root or not ue_helpers.is_dir_accessible_fast(base_root, timeout_sec=0.8):
            return []

        cache_k = (ep.upper(), str(shot), base_root.lower(), subpath.lower())
        state = get_runtime_state()
        now_m = time.monotonic()
        if not force_rescan:
            with state.raw_scan_lock:
                cached = _RAW_VERSION_CACHE.get(cache_k)
                if cached and (now_m - cached["ts"] <= ttl_sec):
                    return [dict(x) for x in cached["versions"]]

        valid_exts = ('.jpg', '.jpeg', '.png', '.tif', '.tiff', '.tga', '.exr', '.dpx')

        def _count_images_in_dir(d):
            if not d or not os.path.isdir(d):
                return 0
            cnt = 0
            try:
                with os.scandir(d) as it:
                    for entry in it:
                        if entry.name.lower().endswith(valid_exts) and entry.is_file():
                            cnt += 1
            except Exception:
                return 0
            return cnt

        def _resolve_leaf_in_version(v_dir):
            if subpath:
                cand = f"{v_dir}/{subpath}"
                c_cnt = _count_images_in_dir(cand)
                if c_cnt > 0:
                    return cand, c_cnt
            v_cnt = _count_images_in_dir(v_dir)
            if v_cnt > 0:
                return v_dir, v_cnt
            try:
                for entry in sorted(os.listdir(v_dir)):
                    sub_d = f"{v_dir}/{entry}"
                    if os.path.isdir(sub_d):
                        s_cnt = _count_images_in_dir(sub_d)
                        if s_cnt > 0:
                            return sub_d, s_cnt
            except Exception:
                pass
            return "", 0

        candidate_shot_dirs = []
        if ep and shot:
            candidate_shot_dirs.extend([
                f"{base_root}/{ep.lower()}/{shot}",
                f"{base_root}/{ep.upper()}/{shot}",
                f"{base_root}/{shot}",
            ])
        elif shot:
            candidate_shot_dirs.append(f"{base_root}/{shot}")
        candidate_shot_dirs.append(base_root)

        found_versions = []
        seen_vers = set()
        for s_dir in candidate_shot_dirs:
            if not os.path.isdir(s_dir):
                continue
            try:
                with os.scandir(s_dir) as it:
                    for entry in it:
                        if not entry.is_dir():
                            continue
                        m = re.match(r'^v(\d+)$', entry.name, re.IGNORECASE)
                        if m:
                            v_name = entry.name.lower()
                            if v_name in seen_vers:
                                continue
                            v_full = f"{s_dir}/{entry.name}"
                            leaf_dir, frame_cnt = _resolve_leaf_in_version(v_full)
                            if leaf_dir:
                                seen_vers.add(v_name)
                                found_versions.append({
                                    "version": v_name,
                                    "ver_num": int(m.group(1)),
                                    "dir": leaf_dir,
                                    "frame_count": frame_cnt,
                                })
            except Exception:
                pass
            if found_versions:
                break

        found_versions.sort(key=lambda x: x["ver_num"], reverse=True)
        with state.raw_scan_lock:
            _RAW_VERSION_CACHE[cache_k] = {"ts": time.monotonic(), "versions": [dict(x) for x in found_versions]}
        return found_versions

    def auto_infer_raw_plate_root_from_fbx(self, fbx_or_disk_path=""):
        cfg = self.load_config()
        ref_p = str(fbx_or_disk_path or cfg.get("last_fbx_path", "")).strip().replace('\\', '/')
        if not ref_p:
            return ""
        b_root, _, _ = self.normalize_raw_plate_location(ref_p)
        if not b_root:
            return ""
        if len(b_root) >= 3 and b_root[1] == ':':
            tail = b_root[2:]
            for drv in ['W', 'X', 'Z', 'Y', 'V', 'D', 'E']:
                cand = f"{drv}:{tail}"
                if cand.lower() != b_root.lower() and os.path.isdir(cand):
                    return cand
        return ""

    def sync_shot_raw_plate_dir(self, ep, shot, preferred_version="", force_rescan=False):
        ep = str(ep or "").strip()
        shot = str(shot or "").strip()
        shot_key = f"{ep}_{shot}".upper() if ep and shot else ""

        cfg = self.load_config()
        if not preferred_version and shot_key:
            preferred_version = cfg.get("shot_raw_version_map", {}).get(shot_key, "")

        versions = self.scan_raw_plate_versions(ep=ep, shot=shot, force_rescan=force_rescan)
        chosen = None
        pref_low = str(preferred_version or "").strip().lower()
        if pref_low:
            for item in versions:
                if item["version"] == pref_low:
                    chosen = item
                    break
        if chosen is None and versions:
            chosen = versions[0]

        resolved_dir = chosen["dir"] if chosen else ""
        used_ver = chosen["version"] if chosen else ""

        if not resolved_dir and shot_key:
            explicit_shot_dir = cfg.get("shot_raw_explicit_map", {}).get(shot_key, "")
            if explicit_shot_dir and os.path.isdir(explicit_shot_dir):
                resolved_dir = explicit_shot_dir
                used_ver = "custom"

        if resolved_dir and shot_key:
            changed = False
            if cfg.get("shot_raw_dir_map", {}).get(shot_key) != resolved_dir:
                cfg.setdefault("shot_raw_dir_map", {})[shot_key] = resolved_dir
                changed = True
            if used_ver and used_ver != "custom" and cfg.get("shot_raw_version_map", {}).get(shot_key) != used_ver:
                cfg.setdefault("shot_raw_version_map", {})[shot_key] = used_ver
                changed = True
            if changed:
                self.save_config(cfg)

        return resolved_dir, used_ver, versions

    def resolve_unkeyed_raw_plate_frame(self, ep="", shot="", frame_offset=0, preferred_version=""):
        resolved_dir, used_ver, _ = self.sync_shot_raw_plate_dir(ep=ep, shot=shot, preferred_version=preferred_version)
        if not resolved_dir or not os.path.isdir(resolved_dir):
            return "", "", ""

        valid_exts = ('.jpg', '.jpeg', '.png', '.tif', '.tiff', '.tga', '.exr', '.dpx')
        try:
            files = sorted([f for f in os.listdir(resolved_dir) if f.lower().endswith(valid_exts)])
            if not files:
                return "", used_ver, resolved_dir
            idx = max(0, min(int(frame_offset), len(files) - 1))
            return f"{resolved_dir}/{files[idx]}", used_ver, resolved_dir
        except Exception:
            return "", used_ver, resolved_dir

    # -------------------------------------------------------------------------
    # 常驻后台推理守护进程 (Resident Daemon) & 0阻塞文件异步回传
    # -------------------------------------------------------------------------
    def _build_distance_cache_key(self, shot_key, version_tag, frame_offset, focal_mm):
        return f"{str(shot_key).upper()}|{version_tag or 'novers'}|f{int(frame_offset)}|fl{round(float(focal_mm), 1)}"

    def get_cached_plate_distance(self, cache_key):
        if not cache_key:
            return None
        cfg = self.load_config()
        return cfg.get("shot_plate_distance_cache", {}).get(cache_key)

    def save_cached_plate_distance(self, cache_key, payload_dict):
        if not cache_key:
            return
        cfg = self.load_config()
        if "shot_plate_distance_cache" not in cfg:
            cfg["shot_plate_distance_cache"] = {}
        cfg["shot_plate_distance_cache"][cache_key] = payload_dict
        self.save_config(cfg)

    def _query_running_daemon_port(self, expected_ckpt=""):
        global _RESIDENT_DAEMON_PROC, _RESIDENT_DAEMON_CKPT
        if not os.path.isfile(DEPTH_PRO_DAEMON_INFO_PATH):
            return 0
        try:
            with open(DEPTH_PRO_DAEMON_INFO_PATH, "r", encoding="utf-8") as f:
                info = json.load(f)
            port = int(info.get("port", 0))
            if port <= 0:
                return 0
            exp_norm = os.path.normpath(expected_ckpt).replace("\\", "/").lower() if expected_ckpt else ""
            run_ckpt = str(info.get("checkpoint", "")).strip()
            run_norm = os.path.normpath(run_ckpt).replace("\\", "/").lower() if run_ckpt else ""
            ckpt_mismatch = (
                bool(exp_norm and run_norm and exp_norm != run_norm)
                or (bool(exp_norm) and not run_norm)
                or (str(info.get("worker_ver", "")) != DEPTH_PRO_WORKER_VER)
            )

            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(0.15)
            s.connect(("127.0.0.1", port))
            if ckpt_mismatch:
                try:
                    s.sendall(b'{"cmd":"shutdown"}\n')
                    _recv_socket_json_line(s)
                except Exception:
                    pass
                s.close()
                try:
                    if os.path.isfile(DEPTH_PRO_DAEMON_INFO_PATH):
                        os.remove(DEPTH_PRO_DAEMON_INFO_PATH)
                except Exception:
                    pass
                _RESIDENT_DAEMON_PROC = None
                _RESIDENT_DAEMON_CKPT = ""
                return 0

            s.sendall(b'{"cmd":"ping"}\n')
            resp_data = _recv_socket_json_line(s)
            s.close()
            if resp_data.get("pong"):
                return port
        except Exception:
            pass
        return 0

    def ensure_resident_daemon_started(self, py_exe, ckpt_path=""):
        global _RESIDENT_DAEMON_PROC, _RESIDENT_DAEMON_CKPT, _LAST_SHUTTING_DOWN_PROC
        port = self._query_running_daemon_port(ckpt_path)
        if port > 0:
            return port

        if _RESIDENT_DAEMON_PROC is not None and _RESIDENT_DAEMON_PROC.poll() is None:
            exp_norm = os.path.normpath(ckpt_path).replace("\\", "/").lower() if ckpt_path else ""
            if not exp_norm or exp_norm == _RESIDENT_DAEMON_CKPT:
                # 守护进程已处于模型加载启动窗口期，避免重复拉起多个重进程
                return 0

        # 若上一轮推理进程正在异步释放 CUDA 上下文，稍作短等待避免双进程抢占显存
        prev_proc = _LAST_SHUTTING_DOWN_PROC
        if prev_proc is not None and prev_proc.poll() is None:
            try:
                prev_proc.wait(timeout=1.2)
            except Exception:
                try:
                    prev_proc.terminate()
                except Exception:
                    pass
            _LAST_SHUTTING_DOWN_PROC = None

        worker_py = self.ensure_depth_pro_worker_script()
        cmd = [
            py_exe,
            worker_py,
            "--daemon",
            "--info_json", DEPTH_PRO_DAEMON_INFO_PATH,
            "--status_json", DEPTH_PRO_DAEMON_STATUS_PATH,
            "--idle_timeout", "600",
        ]
        if ckpt_path and os.path.isfile(ckpt_path):
            cmd.extend(["--checkpoint", ckpt_path])

        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            os.makedirs(TEMP_WORKER_DIR, exist_ok=True)
            for p_clean in (DEPTH_PRO_DAEMON_STATUS_PATH, DEPTH_PRO_DAEMON_INFO_PATH):
                try:
                    if os.path.isfile(p_clean):
                        os.remove(p_clean)
                except Exception:
                    pass
            log_fh = open(DEPTH_PRO_DAEMON_LOG_PATH, "w", encoding="utf-8", errors="replace")
            try:
                _RESIDENT_DAEMON_PROC = subprocess.Popen(
                    cmd,
                    env=self._get_clean_external_env(),
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    creationflags=creation_flags
                )
            finally:
                log_fh.close()
            _RESIDENT_DAEMON_CKPT = os.path.normpath(ckpt_path).replace("\\", "/").lower() if ckpt_path else ""
        except Exception as e:
            print(f"[CamWorkflow] 启动常驻推理守护进程提示: {e}")
        return 0

    def _prepare_raw_plate_inference_params(self, focal_mm, sensor_width_mm=36.0,
                                            ep="", shot="", frame_offset=0, preferred_version=""):
        dist_cfg = self.get_distance_settings()
        py_exe = self.discover_depth_pro_python()
        if not py_exe:
            return None, "未配置 Depth Pro Python 路径 (可在「底板测距」面板指定一次)"

        raw_frame_path, used_ver, resolved_dir = self.resolve_unkeyed_raw_plate_frame(
            ep=ep, shot=shot, frame_offset=frame_offset, preferred_version=preferred_version
        )
        if not raw_frame_path or not os.path.isfile(raw_frame_path):
            return None, f"未找到 {ep} Shot {shot} 的未抠像源片序列，请在「底板测距」面板指定源片目录"

        infer_local_path = raw_frame_path
        copied_temp_path = ""
        try:
            os.makedirs(TEMP_WORKER_DIR, exist_ok=True)
            ext = os.path.splitext(raw_frame_path)[1] or ".jpg"
            unique_tag = f"{int(time.time() * 1000)}_{threading.get_ident()}"
            cached_frame = os.path.join(TEMP_WORKER_DIR, f"ll_raw_ref_{ep}_{shot}_{unique_tag}{ext}").replace('\\', '/')
            shutil.copy2(raw_frame_path, cached_frame)
            infer_local_path = cached_frame
            copied_temp_path = cached_frame
        except Exception:
            infer_local_path = raw_frame_path

        ckpt_path = self.discover_depth_pro_checkpoint(py_exe)
        return {
            "py_exe": py_exe,
            "ckpt_path": ckpt_path,
            "image": infer_local_path,
            "temp_image_copy": copied_temp_path,
            "orig_image": raw_frame_path,
            "used_ver": used_ver,
            "resolved_dir": resolved_dir,
            "focal_mm": float(focal_mm),
            "sensor_width_mm": float(sensor_width_mm),
            "auto_person_seg": bool(dist_cfg.get("auto_person_seg", True)),
        }, ""

    def start_async_plate_distance_job(self, shot_name, shot_key, focal_mm,
                                       sensor_width_mm=36.0, ep="", frame_offset=0,
                                       preferred_version="", on_complete_cb=None, on_progress_cb=None):
        global _ASYNC_PLATE_JOBS

        params, err_reason = self._prepare_raw_plate_inference_params(
            focal_mm=focal_mm,
            sensor_width_mm=sensor_width_mm,
            ep=ep,
            shot=shot_name,
            frame_offset=frame_offset,
            preferred_version=preferred_version
        )
        if not params:
            print(f"[CamWorkflow] 跳过后台 AI 测距: {err_reason}")
            return False, err_reason

        port = self.ensure_resident_daemon_started(params["py_exe"], params["ckpt_path"])
        cache_key = self._build_distance_cache_key(shot_key, params["used_ver"], frame_offset, focal_mm)
        uid = f"{int(time.time() * 1000)}_{os.getpid()}_{len(_ASYNC_PLATE_JOBS)}"
        out_json = os.path.join(TEMP_WORKER_DIR, f"ll_dp_async_{uid}.json").replace('\\', '/')
        progress_json = os.path.join(TEMP_WORKER_DIR, f"ll_dp_prog_{uid}.json").replace('\\', '/')

        job_info = {
            "port": port,
            "dispatched": False,
            "out_json": out_json,
            "progress_json": progress_json,
            "params": params,
            "shot_name": shot_name,
            "shot_key": shot_key,
            "cache_key": cache_key,
            "infer_rgb_path": params["image"],
            "used_ver": params["used_ver"],
            "focal_mm": float(focal_mm),
            "sensor_width_mm": float(sensor_width_mm),
            "frame_offset": int(frame_offset),
            "start_time": time.time(),
            "last_prog_ui_ts": 0.0,
            "last_stage": "",
            "last_pct": 5,
            "last_msg": "正在准备未抠像源片并检测 Depth Pro 推理引擎...",
            "on_complete_cb": on_complete_cb,
            "on_progress_cb": on_progress_cb,
        }
        _ASYNC_PLATE_JOBS.append(job_info)
        if callable(on_progress_cb):
            try:
                on_progress_cb(5, "prepare", job_info["last_msg"], 0.0, True)
            except Exception:
                pass
        _ensure_async_job_ticker()

        ver_note = f" | 版本 {params['used_ver']}" if params["used_ver"] else ""
        print(f"[CamWorkflow] 已派发未抠像源片 AI 测距任务: {os.path.basename(params['image'])}{ver_note}")
        return True, f"正在使用未抠像源片测距 ({os.path.basename(params['image'])}{ver_note})"

    # =========================================================================
    # 3. 共享媒体套件与 ImagePlate 距离-透视联动
    # =========================================================================
    def get_or_create_shared_media_suite(self, user_root_path):
        asset_sub = unreal.get_editor_subsystem(unreal.EditorAssetSubsystem)
        asset_tools = unreal.AssetToolsHelpers.get_asset_tools()

        media_root_folder = f"{user_root_path.rstrip('/')}/Media"
        if not asset_sub.does_directory_exist(media_root_folder):
            asset_sub.make_directory(media_root_folder)

        player_path = f"{media_root_folder}/Global_MediaPlayer"
        tex_path = f"{media_root_folder}/Global_MediaTexture"
        mat_path = f"{media_root_folder}/M_Global_MediaPlate"

        if asset_sub.does_asset_exist(player_path):
            shared_player = asset_sub.load_asset(player_path)
        else:
            shared_player = asset_tools.create_asset("Global_MediaPlayer", media_root_folder, unreal.MediaPlayer, unreal.MediaPlayerFactoryNew())

        if asset_sub.does_asset_exist(tex_path):
            shared_media_tex = asset_sub.load_asset(tex_path)
        else:
            shared_media_tex = asset_tools.create_asset("Global_MediaTexture", media_root_folder, unreal.MediaTexture, unreal.MediaTextureFactoryNew())

        if shared_media_tex and shared_player:
            shared_media_tex.set_editor_property("media_player", shared_player)

        if asset_sub.does_asset_exist(mat_path):
            shared_mat = asset_sub.load_asset(mat_path)
        else:
            mat_factory = unreal.MaterialFactoryNew()
            shared_mat = asset_tools.create_asset("M_Global_MediaPlate", media_root_folder, unreal.Material, mat_factory)
            if shared_mat:
                shared_mat.set_editor_property("shading_model", unreal.MaterialShadingModel.MSM_UNLIT)
                shared_mat.set_editor_property("blend_mode", unreal.BlendMode.BLEND_TRANSLUCENT)
                shared_mat.set_editor_property("two_sided", True)

                ts_node = unreal.MaterialEditingLibrary.create_material_expression(shared_mat, unreal.MaterialExpressionTextureSample, -300, 0)
                ts_node.set_editor_property("texture", shared_media_tex)

                unreal.MaterialEditingLibrary.connect_material_property(ts_node, "RGB", unreal.MaterialProperty.MP_EMISSIVE_COLOR)
                unreal.MaterialEditingLibrary.connect_material_property(ts_node, "A", unreal.MaterialProperty.MP_OPACITY)

                if hasattr(unreal.MaterialEditingLibrary, "recompile_material"):
                    unreal.MaterialEditingLibrary.recompile_material(shared_mat)
                elif hasattr(unreal.MaterialEditingLibrary, "update_material"):
                    unreal.MaterialEditingLibrary.update_material(shared_mat)

        return shared_media_tex, shared_mat

    def get_image_plate_distance_cm(self, plate_actor, fallback_cm=400.0):
        if not self._is_actor_valid(plate_actor):
            return float(fallback_cm)
        try:
            if hasattr(plate_actor, "get_actor_relative_location"):
                return round(float(plate_actor.get_actor_relative_location().x), 1)
        except Exception:
            pass
        try:
            root_comp = plate_actor.root_component
            if self._is_uobject_valid(root_comp):
                rel_loc = root_comp.get_editor_property("relative_location")
                if rel_loc is not None:
                    return round(float(rel_loc.x), 1)
        except Exception:
            pass
        return float(fallback_cm)

    def apply_image_plate_distance(self, plate_actor, distance_cm):
        if not self._is_actor_valid(plate_actor):
            return False
        dist_val = float(distance_cm)
        plate_actor.set_actor_relative_location(unreal.Vector(dist_val, 0.0, 0.0), False, False)
        plate_actor.set_actor_relative_rotation(unreal.Rotator(0.0, 0.0, 0.0), False, False)
        plate_actor.set_actor_relative_scale3d(unreal.Vector(1.0, 1.0, 1.0))

        try:
            for comp in plate_actor.get_components_by_class(unreal.PrimitiveComponent):
                if self._is_uobject_valid(comp) and hasattr(comp, "mark_render_state_dirty"):
                    comp.mark_render_state_dirty()
            unreal.EditorLevelLibrary.editor_invalidate_viewports()
        except Exception:
            pass
        return True

    def spawn_native_image_plate(self, parent_cam, level_seq, shot_name, shared_mat=None, distance=400.0):
        if not self._is_actor_valid(parent_cam):
            return None
        actor_sub = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
        plate_class = unreal.load_class(None, "/Script/ImagePlate.ImagePlate")
        if not plate_class:
            plate_class = getattr(unreal, "ImagePlate", None)

        if plate_class:
            plate_actor = actor_sub.spawn_actor_from_class(
                plate_class, parent_cam.get_actor_location(), parent_cam.get_actor_rotation()
            )
            plate_actor.set_actor_label(f"ImagePlate_{shot_name}")
            plate_actor.set_folder_path("/!Cam")

            plate_actor.attach_to_actor(
                parent_cam, unreal.Name(),
                unreal.AttachmentRule.KEEP_RELATIVE, unreal.AttachmentRule.KEEP_RELATIVE, unreal.AttachmentRule.KEEP_RELATIVE, False
            )
            self.apply_image_plate_distance(plate_actor, distance)

            if shared_mat:
                try:
                    for comp in plate_actor.get_components_by_class(unreal.PrimitiveComponent):
                        comp.set_material(0, shared_mat)
                    img_comps = plate_actor.get_components_by_class(unreal.ImagePlateComponent)
                    for ic in img_comps:
                        if hasattr(ic, "set_editor_property"):
                            try:
                                ic.set_editor_property("material", shared_mat)
                            except Exception:
                                pass
                except Exception as e:
                    print(f"[CamWorkflow] 赋予 ImagePlate 材质提示: {e}")

            level_seq.add_possessable(plate_actor)
            return plate_actor
        return None

    def ensure_camera_cuts_full_range(self, level_seq, duration):
        try:
            for track in level_seq.get_tracks():
                if isinstance(track, unreal.MovieSceneCameraCutTrack):
                    for sec in track.get_sections():
                        sec.set_range(1, duration + 1)
        except Exception as e:
            print(f"[CamWorkflow] 铺满 Camera Cuts 轨道提示: {e}")

    def ensure_camera_focal_length_track(self, level_seq, cam_binding, cine_cam_actor, duration):
        try:
            cam_comp = cine_cam_actor.get_cine_camera_component()
            current_fl = float(cam_comp.get_editor_property("current_focal_length"))
            if current_fl <= 0.0:
                current_fl = 14.0

            comp_binding = None
            for child in cam_binding.get_child_possessables():
                child_name = child.get_name().lower()
                if "cameracomponent" in child_name or "cinecamera" in child_name:
                    comp_binding = child
                    break

            if not comp_binding:
                comp_binding = level_seq.add_possessable(cam_comp)
                comp_binding.set_parent(cam_binding)

            has_fl_track = False
            for track in comp_binding.get_tracks():
                t_name = track.get_track_name().lower()
                if "focal" in t_name or "currentfocallength" in t_name:
                    has_fl_track = True
                    break

            if not has_fl_track:
                fl_track = comp_binding.add_track(unreal.MovieSceneFloatTrack)
                if fl_track:
                    fl_track.set_property_name_and_path("CurrentFocalLength", "CurrentFocalLength")
                    sec = fl_track.add_section()
                    sec.set_range(1, duration + 1)
                    t1 = unreal.FrameNumber(1)
                    t2 = unreal.FrameNumber(duration)

                    for method_name in ["get_channels", "find_channels"]:
                        if hasattr(sec, method_name):
                            try:
                                chs = getattr(sec, method_name)()
                                if chs and len(chs) > 0:
                                    chs[0].add_key(t1, current_fl)
                                    chs[0].add_key(t2, current_fl)
                                    break
                            except Exception:
                                pass

                    cam_comp.set_editor_property("current_focal_length", current_fl)
        except Exception as e:
            print(f"[CamWorkflow] 构建焦距轨道提示: {e}")

    def add_sequencer_attach_track(self, level_seq, child_binding, parent_binding, duration):
        try:
            attach_track = child_binding.add_track(unreal.MovieScene3DAttachTrack)
            if attach_track:
                section = attach_track.add_section()
                section.set_range(1, duration + 1)

                binding_id = unreal.MovieSceneObjectBindingID()
                binding_id.set_editor_property("guid", parent_binding.get_id())
                section.set_editor_property("constraint_binding_id", binding_id)
                return True
        except Exception as e:
            print(f"[CamWorkflow] Attach Track 提示: {e}")
        return False

    def find_potential_bg_sequence_path(self, fbx_cam_path):
        clean_path = str(fbx_cam_path).replace('\\', '/').strip()
        current_dir = os.path.dirname(clean_path)

        keywords = ['plate', 'plates', 'bg', 'background', 'source', 'images', 'render']
        image_extensions = ('.exr', '.png', '.jpg', '.jpeg', '.tga', '.dpx', '.tif')

        search_dirs = [current_dir]
        p = current_dir
        for _ in range(3):
            parent = os.path.dirname(p)
            if parent and parent != p:
                search_dirs.append(parent)
                p = parent

        for s_dir in search_dirs:
            if not os.path.exists(s_dir):
                continue
            try:
                for entry in os.listdir(s_dir):
                    sub_path = os.path.join(s_dir, entry).replace('\\', '/')
                    if os.path.isdir(sub_path):
                        if any(k in entry.lower() for k in keywords):
                            files = os.listdir(sub_path)
                            if any(f.lower().endswith(image_extensions) for f in files):
                                return sub_path
            except Exception:
                pass
        return ""

    def setup_media_background(self, target_folder, user_root_path, ep, shot, fps_val, level_seq, raw_shot_len, fbx_cam_path, user_bg_path=""):
        try:
            asset_tools = unreal.AssetToolsHelpers.get_asset_tools()
            asset_sub = unreal.get_editor_subsystem(unreal.EditorAssetSubsystem)

            bg_folder = f"{target_folder}/bg"
            if not asset_sub.does_directory_exist(bg_folder):
                asset_sub.make_directory(bg_folder)

            final_bg_path = ""
            if user_bg_path and str(user_bg_path).strip() and os.path.exists(str(user_bg_path).strip()):
                final_bg_path = str(user_bg_path).replace('\\', '/').strip()
            else:
                final_bg_path = self.find_potential_bg_sequence_path(fbx_cam_path)

            actual_media_len = raw_shot_len
            if final_bg_path and os.path.exists(final_bg_path):
                image_extensions = ('.exr', '.png', '.jpg', '.jpeg', '.tga', '.dpx', '.tif')
                try:
                    img_files = [f for f in os.listdir(final_bg_path) if f.lower().endswith(image_extensions)]
                    if img_files:
                        actual_media_len = len(img_files)
                except Exception:
                    pass

            source_name = f"{ep.lower()}_cam{shot}_bg"
            source_asset_path = f"{bg_folder}/{source_name}"

            if asset_sub.does_asset_exist(source_asset_path):
                img_source = asset_sub.load_asset(source_asset_path)
            else:
                img_source_factory = unreal.ImgMediaSourceFactoryNew()
                img_source = asset_tools.create_asset(source_name, bg_folder, unreal.ImgMediaSource, img_source_factory)

            if img_source:
                fps_num, fps_den, _ = _float_fps_to_frame_rate_pair(fps_val)
                frame_rate = unreal.FrameRate(numerator=fps_num, denominator=fps_den)
                img_source.set_editor_property("frame_rate_override", frame_rate)

                if final_bg_path and os.path.exists(final_bg_path):
                    norm_bg_dir = str(final_bg_path).replace('\\', '/').rstrip('/') + '/'
                    dir_struct = unreal.DirectoryPath(path=norm_bg_dir)
                    img_source.set_editor_property("sequence_path", dir_struct)
                    if hasattr(img_source, "set_sequence_path"):
                        try:
                            img_source.set_sequence_path(norm_bg_dir)
                        except Exception:
                            pass

            shared_media_tex, shared_mat = self.get_or_create_shared_media_suite(user_root_path)

            for old_tr in list(level_seq.get_tracks()):
                if isinstance(old_tr, unreal.MovieSceneMediaTrack):
                    level_seq.remove_track(old_tr)
            media_track = level_seq.add_track(unreal.MovieSceneMediaTrack)
            if media_track:
                media_section = media_track.add_section()
                media_section.set_range(1, actual_media_len + 1)
                if img_source:
                    media_section.set_editor_property("media_source", img_source)
                if shared_media_tex:
                    media_section.set_editor_property("media_texture", shared_media_tex)

            return shared_mat
        except Exception as e:
            print(f"[CamWorkflow] 创建 Media 背景资产与轨道提示: {e}")
            return None

    # =========================================================================
    # 4. 主工作流执行入口
    # =========================================================================
    def execute_workflow(self, fbx_cam_path, user_root_path="/Game/Shot", custom_ep="", fps_val=25.0,
                         create_root_parent=True, create_image_plane=True, disable_focus=True, import_mesh_ref=True,
                         bg_sequence_path="", add_media_track=True,
                         plate_distance_mode="", manual_plate_distance=None, ref_frame_offset=None):
        sys._LL_IS_EXECUTING_WORKFLOW = True
        sys._LL_IS_EXECUTING_ACTION = True
        try:
            return self._execute_workflow_impl(
                fbx_cam_path=fbx_cam_path,
                user_root_path=user_root_path,
                custom_ep=custom_ep,
                fps_val=fps_val,
                create_root_parent=create_root_parent,
                create_image_plane=create_image_plane,
                disable_focus=disable_focus,
                import_mesh_ref=import_mesh_ref,
                bg_sequence_path=bg_sequence_path,
                add_media_track=add_media_track,
                plate_distance_mode=plate_distance_mode,
                manual_plate_distance=manual_plate_distance,
                ref_frame_offset=ref_frame_offset,
            )
        finally:
            sys._LL_IS_EXECUTING_WORKFLOW = False
            sys._LL_IS_EXECUTING_ACTION = False
            live_cb = getattr(sys, "_LL_PLATE_DIST_REFRESH_CB", None)
            if callable(live_cb):
                try:
                    live_cb()
                except Exception:
                    pass

    def _execute_workflow_impl(self, fbx_cam_path, user_root_path="/Game/Shot", custom_ep="", fps_val=25.0,
                               create_root_parent=True, create_image_plane=True, disable_focus=True, import_mesh_ref=True,
                               bg_sequence_path="", add_media_track=True,
                               plate_distance_mode="", manual_plate_distance=None, ref_frame_offset=None):

        clean_fbx = str(fbx_cam_path).replace('\\', '/').strip()
        if not clean_fbx or not os.path.exists(clean_fbx):
            unreal.EditorDialog.show_message("错误", f"找不到相机文件:\n{clean_fbx}", unreal.AppMsgType.OK)
            return False

        ep_det, shot, plate_s, plate_e, raw_shot_len, duration = self.parse_metadata_from_path(clean_fbx)
        ep = custom_ep.strip() if custom_ep.strip() else ep_det
        shot_key_str = f"{ep}_{shot}".upper()

        self.save_root_dir(user_root_path, shot_key=shot_key_str, fbx_disk_path=clean_fbx)
        synced_raw_dir, synced_ver, _ = self.sync_shot_raw_plate_dir(ep=ep, shot=shot)

        dist_cfg = self.get_distance_settings()
        fallback_cm = float(dist_cfg.get("fallback_distance_cm", 400.0))
        use_mode = str(plate_distance_mode).strip().lower() if str(plate_distance_mode).strip() else str(dist_cfg.get("mode", "manual")).lower()

        saved_manual = dist_cfg.get("manual_distance_cm")
        if manual_plate_distance is not None:
            use_manual_cm = float(manual_plate_distance)
        elif saved_manual is not None and str(saved_manual).strip() != "":
            use_manual_cm = float(saved_manual)
        else:
            use_manual_cm = fallback_cm

        use_frame_offset = int(ref_frame_offset) if ref_frame_offset is not None else int(dist_cfg.get("ref_frame_offset", 0))

        target_folder = f"{user_root_path.rstrip('/')}/{ep}/Shot_{shot}"
        seq_name = f"{ep.lower()}_cam{shot}"
        seq_asset_path = f"{target_folder}/{seq_name}"

        asset_sub = unreal.get_editor_subsystem(unreal.EditorAssetSubsystem)
        actor_sub = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
        if not asset_sub.does_directory_exist(target_folder):
            asset_sub.make_directory(target_folder)

        asset_tools = unreal.AssetToolsHelpers.get_asset_tools()
        if asset_sub.does_asset_exist(seq_asset_path):
            level_seq = asset_sub.load_asset(seq_asset_path)
            actors_to_destroy = []
            try:
                unreal.LevelSequenceEditorBlueprintLibrary.open_level_sequence(level_seq)
                for b in list(level_seq.get_bindings() or []):
                    try:
                        b_id = unreal.MovieSceneObjectBindingID()
                        b_id.set_editor_property("guid", b.get_id())
                        for bound_obj in (unreal.LevelSequenceEditorBlueprintLibrary.get_bound_objects(b_id) or []):
                            if self._is_actor_valid(bound_obj) and isinstance(bound_obj, unreal.Actor) and bound_obj not in actors_to_destroy:
                                actors_to_destroy.append(bound_obj)
                    except Exception:
                        pass
            except Exception:
                pass

            try:
                unreal.LevelSequenceEditorBlueprintLibrary.close_level_sequence()
            except Exception:
                pass

            for tr in list(level_seq.get_tracks() or []):
                try:
                    level_seq.remove_track(tr)
                except Exception:
                    pass

            for _ in range(2):
                for b in list(level_seq.get_bindings() or []):
                    try:
                        b.remove()
                    except Exception:
                        pass

            world_cur = unreal.EditorLevelLibrary.get_editor_world()
            target_labels = {f"shot_root_{shot}".lower(), f"imageplate_{shot}".lower(), f"sm_ref_{shot}".lower()}
            has_shot_root_already = any(
                self._is_actor_valid(a) and a.get_actor_label().lower() == f"shot_root_{shot}".lower()
                for a in actors_to_destroy
            )
            plate_cls = unreal.load_class(None, "/Script/ImagePlate.ImagePlate") or getattr(unreal, "ImagePlate", None)
            cand_acts = []
            cand_acts.extend(ue_helpers.find_actors_of_class(world_cur, unreal.CineCameraActor))
            if plate_cls is not None:
                cand_acts.extend(ue_helpers.find_actors_of_class(world_cur, plate_cls))
            cand_acts.extend(ue_helpers.find_actors_of_class(world_cur, unreal.StaticMeshActor))
            if not has_shot_root_already:
                cand_acts.extend(actor_sub.get_all_level_actors() or [])

            for act in cand_acts:
                if not self._is_actor_valid(act) or act in actors_to_destroy:
                    continue
                try:
                    lbl_low = act.get_actor_label().lower()
                    folder_low = str(act.get_folder_path()).lower() if hasattr(act, "get_folder_path") else ""
                    if lbl_low in target_labels:
                        actors_to_destroy.append(act)
                    elif isinstance(act, unreal.CineCameraActor) and ue_helpers.matches_shot_token(lbl_low, shot) and "!cam" in folder_low:
                        actors_to_destroy.append(act)
                except Exception:
                    pass

            for old_act in actors_to_destroy:
                if self._is_actor_valid(old_act):
                    try:
                        actor_sub.destroy_actor(old_act)
                    except Exception:
                        pass

            unreal.LevelSequenceEditorBlueprintLibrary.open_level_sequence(level_seq)
        else:
            factory = unreal.LevelSequenceFactoryNew()
            level_seq = asset_tools.create_asset(seq_name, target_folder, unreal.LevelSequence, factory)
            unreal.LevelSequenceEditorBlueprintLibrary.open_level_sequence(level_seq)

        fps_num, fps_den, fps_exact = _float_fps_to_frame_rate_pair(fps_val)
        level_seq.set_display_rate(unreal.FrameRate(numerator=fps_num, denominator=fps_den))

        import_settings = unreal.MovieSceneUserImportFBXSettings()
        import_settings.set_editor_property("create_cameras", True)
        import_settings.set_editor_property("reduce_keys", False)
        import_settings.set_editor_property("match_by_name_only", False)
        import_settings.set_editor_property("force_front_x_axis", False)

        for focal_prop in ["import_camera_focal_length", "bImportCameraFocalLength"]:
            try:
                import_settings.set_editor_property(focal_prop, True)
            except Exception:
                pass

        world = unreal.EditorLevelLibrary.get_editor_world()
        old_bindings = [b.get_id() for b in level_seq.get_bindings() or []]

        st = getattr(unreal, "SequencerTools", None)
        if st and hasattr(st, "import_level_sequence_fbx"):
            st.import_level_sequence_fbx(world, level_seq, [], import_settings, clean_fbx)

        imported_cam_actor = None
        imported_cam_binding = None
        for b in (level_seq.get_bindings() or []):
            if b.get_id() not in old_bindings:
                try:
                    b_id = unreal.MovieSceneObjectBindingID()
                    b_id.set_editor_property("guid", b.get_id())
                    bound_objs = unreal.LevelSequenceEditorBlueprintLibrary.get_bound_objects(b_id) or []
                    for obj in bound_objs:
                        if self._is_actor_valid(obj) and isinstance(obj, unreal.CineCameraActor):
                            imported_cam_actor = obj
                            imported_cam_binding = b
                            break
                except Exception:
                    pass
            if imported_cam_actor:
                break

        if not self._is_actor_valid(imported_cam_actor):
            imported_cam_actor = None
            for act in ue_helpers.find_actors_of_class(world, unreal.CineCameraActor):
                if ue_helpers.matches_shot_token(act.get_actor_label(), shot):
                    imported_cam_actor = act
                    if not imported_cam_binding:
                        imported_cam_binding = level_seq.add_possessable(act)
                    break

        level_seq.set_playback_start(1)
        level_seq.set_playback_end(duration + 1)
        level_seq.set_view_range_start(1.0 / fps_exact)
        level_seq.set_view_range_end(float(duration + 1) / fps_exact)
        level_seq.set_work_range_start(1.0 / fps_exact)
        level_seq.set_work_range_end(float(duration + 1) / fps_exact)

        self.ensure_camera_cuts_full_range(level_seq, duration)

        shared_mat = None
        if add_media_track:
            shared_mat = self.setup_media_background(target_folder, user_root_path, ep, shot, fps_val, level_seq, raw_shot_len, clean_fbx, bg_sequence_path)

        plate_distance_report = "未生成 ImagePlate"
        if self._is_actor_valid(imported_cam_actor) and imported_cam_binding:
            imported_cam_actor.set_folder_path("/!Cam")

            if disable_focus:
                self.set_camera_focus_to_do_not_override(imported_cam_actor)

            self.ensure_camera_focal_length_track(level_seq, imported_cam_binding, imported_cam_actor, duration)

            if create_root_parent:
                actor_sub = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
                root_actor = actor_sub.spawn_actor_from_class(unreal.Actor, unreal.Vector(0, 0, 0), unreal.Rotator(0, 0, 0))
                root_actor.set_actor_label(f"Shot_Root_{shot}")
                root_actor.root_component.set_mobility(unreal.ComponentMobility.MOVABLE)
                root_actor.set_folder_path("/!Cam")
                root_binding = level_seq.add_possessable(root_actor)

                imported_cam_actor.attach_to_actor(
                    root_actor, unreal.Name(),
                    unreal.AttachmentRule.KEEP_WORLD, unreal.AttachmentRule.KEEP_WORLD, unreal.AttachmentRule.KEEP_WORLD, False
                )
                self.add_sequencer_attach_track(level_seq, imported_cam_binding, root_binding, duration)

            if create_image_plane:
                focal_mm, sensor_w_mm = self.extract_camera_optics(
                    imported_cam_actor, level_seq=level_seq, frame_number_1based=use_frame_offset + 1
                )

                if use_mode == "manual":
                    final_plate_dist_cm = use_manual_cm
                    plate_distance_report = f"{final_plate_dist_cm:.1f} cm ({final_plate_dist_cm / 100.0:.2f}m | 默认/手动设定)"
                    self.save_root_dir(
                        user_root_path, shot_key=shot_key_str, fbx_disk_path=clean_fbx, plate_dist_cm=final_plate_dist_cm
                    )
                    self.spawn_native_image_plate(
                        imported_cam_actor, level_seq, shot, shared_mat=shared_mat, distance=final_plate_dist_cm
                    )
                    sync_measured_distance_to_all_uis(
                        final_plate_dist_cm,
                        shot_label=f"{ep} Shot {shot}",
                        save_as_manual=(abs(final_plate_dist_cm - fallback_cm) > 0.1)
                    )
                else:
                    saved_ver = self.load_config().get("shot_raw_version_map", {}).get(shot_key_str, "")
                    _, peek_ver, _ = self.resolve_unkeyed_raw_plate_frame(
                        ep=ep, shot=shot, frame_offset=use_frame_offset, preferred_version=saved_ver
                    )
                    c_key = self._build_distance_cache_key(shot_key_str, peek_ver, use_frame_offset, focal_mm)
                    cached_res = self.get_cached_plate_distance(c_key)

                    if cached_res and "distance_cm" in cached_res:
                        final_plate_dist_cm = float(cached_res["distance_cm"])
                        z_m = float(cached_res.get("Z_depth_m", final_plate_dist_cm / 100.0))
                        ver_txt = f" | 版本 {peek_ver}" if peek_ver else ""
                        plate_distance_report = (
                            f"{final_plate_dist_cm:.1f} cm ({z_m:.2f}m | 已命中未抠像源片测距缓存, 焦距 {focal_mm:.1f}mm{ver_txt})"
                        )
                        self.save_root_dir(
                            user_root_path, shot_key=shot_key_str, fbx_disk_path=clean_fbx, plate_dist_cm=final_plate_dist_cm
                        )
                        self.spawn_native_image_plate(
                            imported_cam_actor, level_seq, shot, shared_mat=shared_mat, distance=final_plate_dist_cm
                        )
                        sync_measured_distance_to_all_uis(
                            final_plate_dist_cm, shot_label=f"{ep} Shot {shot}", save_as_manual=False
                        )
                    else:
                        final_plate_dist_cm = fallback_cm
                        sync_measured_distance_to_all_uis(
                            fallback_cm, shot_label=f"{ep} Shot {shot}", save_as_manual=False
                        )
                        self.spawn_native_image_plate(
                            imported_cam_actor, level_seq, shot, shared_mat=shared_mat, distance=final_plate_dist_cm
                        )
                        started, start_msg = self.start_async_plate_distance_job(
                            shot_name=shot,
                            shot_key=shot_key_str,
                            focal_mm=focal_mm,
                            sensor_width_mm=sensor_w_mm,
                            ep=ep,
                            frame_offset=use_frame_offset,
                            preferred_version=saved_ver
                        )
                        if started:
                            plate_distance_report = f"默认距离 ({fallback_cm:.1f} cm) 秒开，后台 AI 正在分析未抠像源片并自动更新..."
                        else:
                            plate_distance_report = f"保持默认距离 {fallback_cm:.1f} cm ({start_msg})"

        dir_name = os.path.dirname(clean_fbx)
        cam_base = os.path.basename(clean_fbx).lower()
        if import_mesh_ref and os.path.exists(dir_name):
            for f in os.listdir(dir_name):
                if f.lower().endswith('.fbx') and f.lower() != cam_base:
                    mesh_path = os.path.join(dir_name, f).replace('\\', '/')
                    mesh_name = f"SM_Ref_{shot}"
                    asset_pkg_path = f"{target_folder}/{mesh_name}"

                    asset_sub = unreal.get_editor_subsystem(unreal.EditorAssetSubsystem)
                    actor_sub = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)

                    if asset_sub.does_asset_exist(asset_pkg_path):
                        asset_sub.delete_asset(asset_pkg_path)

                    import_options = unreal.FbxImportUI()
                    import_options.set_editor_property("mesh_type_to_import", unreal.FBXImportType.FBXIT_STATIC_MESH)
                    import_options.set_editor_property("import_as_skeletal", False)
                    import_options.set_editor_property("import_mesh", True)
                    import_options.set_editor_property("import_animations", False)
                    import_options.set_editor_property("import_materials", False)
                    import_options.set_editor_property("import_textures", False)

                    sm_data = import_options.static_mesh_import_data
                    sm_data.set_editor_property("combine_meshes", True)
                    sm_data.set_editor_property("generate_lightmap_u_vs", False)

                    try:
                        nanite_settings = sm_data.get_editor_property("nanite_settings")
                        nanite_settings.set_editor_property("enabled", True)
                        sm_data.set_editor_property("nanite_settings", nanite_settings)
                    except Exception:
                        pass

                    task = unreal.AssetImportTask()
                    task.filename = mesh_path
                    task.destination_path = target_folder
                    task.destination_name = mesh_name
                    task.replace_existing = True
                    task.save = True
                    task.options = import_options
                    task.automated = True

                    unreal.AssetToolsHelpers.get_asset_tools().import_asset_tasks([task])
                    imported_mesh = asset_sub.load_asset(asset_pkg_path)

                    if imported_mesh and isinstance(imported_mesh, unreal.StaticMesh):
                        try:
                            mesh_nanite = imported_mesh.get_editor_property("nanite_settings")
                            if not mesh_nanite.get_editor_property("enabled"):
                                mesh_nanite.set_editor_property("enabled", True)
                                imported_mesh.set_editor_property("nanite_settings", mesh_nanite)
                                asset_sub.save_asset(asset_pkg_path, only_if_is_dirty=False)
                        except Exception:
                            pass

                        mesh_act = actor_sub.spawn_actor_from_class(unreal.StaticMeshActor, unreal.Vector(0, 0, 0), unreal.Rotator(0, 0, 0))
                        mesh_act.static_mesh_component.set_static_mesh(imported_mesh)
                        mesh_act.static_mesh_component.set_mobility(unreal.ComponentMobility.MOVABLE)
                        mesh_act.set_actor_label(f"SM_Ref_{shot}")
                        mesh_act.set_folder_path("/!Cam")
                        level_seq.add_possessable(mesh_act)
                    break

        unreal.LevelSequenceEditorBlueprintLibrary.refresh_current_level_sequence()
        return True

    # =========================================================================
    # 5. 对场景中已存在的 ImagePlate 进行实时重新测距 / 手动距离调节
    # =========================================================================
    def find_scene_camera_and_plate(self, shot_hint=""):
        if getattr(sys, "_LL_IS_EXECUTING_WORKFLOW", False) or getattr(sys, "_LL_IS_EXECUTING_ACTION", False):
            return None, None
        try:
            world = unreal.EditorLevelLibrary.get_editor_world()
            if not self._is_uobject_valid(world):
                return None, None
            cam_actors = ue_helpers.find_actors_of_class(world, unreal.CineCameraActor)
            plate_cls = unreal.load_class(None, "/Script/ImagePlate.ImagePlate") or getattr(unreal, "ImagePlate", None)
            plate_actors = ue_helpers.find_actors_of_class(world, plate_cls) if plate_cls else []
        except Exception:
            return None, None

        target_plate = None
        target_cam = None
        s_clean = str(shot_hint or "").strip()

        for act in plate_actors:
            if not self._is_actor_valid(act):
                continue
            try:
                lbl = act.get_actor_label()
                if not s_clean or ue_helpers.matches_shot_token(lbl, s_clean):
                    target_plate = act
                    break
            except Exception:
                continue

        if self._is_actor_valid(target_plate):
            try:
                parent_act = target_plate.get_attach_parent_actor()
                if self._is_actor_valid(parent_act) and isinstance(parent_act, unreal.CineCameraActor):
                    if not s_clean or ue_helpers.matches_shot_token(parent_act.get_actor_label(), s_clean):
                        target_cam = parent_act
            except Exception:
                pass

        if not self._is_actor_valid(target_cam):
            for act in cam_actors:
                if not self._is_actor_valid(act):
                    continue
                try:
                    lbl = act.get_actor_label()
                    folder_low = str(act.get_folder_path()).lower() if hasattr(act, "get_folder_path") else ""
                    if (s_clean and ue_helpers.matches_shot_token(lbl, s_clean)) or (not s_clean and "!cam" in folder_low):
                        target_cam = act
                        break
                except Exception:
                    continue

        return target_cam, target_plate

    def get_active_shot_context(self, require_open_sequence=False):
        if getattr(sys, "_LL_IS_EXECUTING_WORKFLOW", False) or getattr(sys, "_LL_IS_EXECUTING_ACTION", False):
            return "", "", None, None, None

        valid_seq_map = self.prune_deleted_ghost_shots_from_config()

        cur_seq = ue_helpers.get_open_level_sequence_in_editor()
        if not self._is_uobject_valid(cur_seq):
            cur_seq = None

        if require_open_sequence and not cur_seq:
            return "", "", None, None, None

        shot_hint = ""
        ep_hint = ""
        if cur_seq:
            ep_hint, shot_hint = self.parse_ep_and_shot_from_seq(cur_seq)

        cam_act, plate_act = self.find_scene_camera_and_plate(shot_hint)
        if not cur_seq:
            if not shot_hint and self._is_actor_valid(plate_act):
                try:
                    m_p = re.search(r'imageplate_(\d+)', plate_act.get_actor_label(), re.IGNORECASE)
                    if m_p:
                        shot_hint = m_p.group(1)
                except Exception:
                    pass

            if not shot_hint and self._is_actor_valid(cam_act):
                try:
                    folder_low = str(cam_act.get_folder_path()).lower() if hasattr(cam_act, "get_folder_path") else ""
                    if "!cam" in folder_low:
                        m_c = re.search(r'(\d{3,5})', cam_act.get_actor_label())
                        if m_c:
                            shot_hint = m_c.group(1)
                except Exception:
                    pass

        if shot_hint and not self._is_actor_valid(cam_act) and not self._is_actor_valid(plate_act) and not cur_seq:
            shot_hint = ""

        if shot_hint and not ep_hint:
            for k in valid_seq_map.keys():
                if str(k).upper().endswith(f"_{shot_hint}".upper()):
                    ep_hint = str(k).split("_", 1)[0].upper()
                    break
            if not ep_hint:
                ep_hint = "EP28"

        return ep_hint, shot_hint, cam_act, plate_act, cur_seq

    def remeasure_and_apply_scene_plate(self, frame_offset=0, preferred_version="", async_callback=None,
                                        explicit_ep="", explicit_shot="", progress_callback=None):
        ep_hint, shot_hint, cam_act, plate_act, cur_seq = self.get_active_shot_context(require_open_sequence=False)
        if explicit_shot:
            shot_hint = str(explicit_shot)
            if explicit_ep:
                ep_hint = str(explicit_ep).upper()
            cam_act, plate_act = self.find_scene_camera_and_plate(shot_hint)
        if not self._is_actor_valid(plate_act):
            return False, "当前关卡中未找到有效的 ImagePlate Actor，请先执行镜头组装！"

        cfg = self.load_config()
        shot_key = f"{ep_hint}_{shot_hint}".upper() if ep_hint and shot_hint else ""

        if shot_key and preferred_version:
            if "shot_raw_version_map" not in cfg:
                cfg["shot_raw_version_map"] = {}
            cfg["shot_raw_version_map"][shot_key] = str(preferred_version).strip().lower()
            self.save_config(cfg)

        focal_mm, sensor_w_mm = self.extract_camera_optics(cam_act, level_seq=cur_seq, frame_number_1based=int(frame_offset) + 1)

        ok, msg = self.start_async_plate_distance_job(
            shot_name=shot_hint,
            shot_key=shot_key,
            focal_mm=focal_mm,
            sensor_width_mm=sensor_w_mm,
            ep=ep_hint,
            frame_offset=frame_offset,
            preferred_version=preferred_version,
            on_complete_cb=async_callback,
            on_progress_cb=progress_callback,
        )
        return ok, msg


def _handle_plate_distance_failure(pipe, shot_name, shot_key, reason_txt, on_complete_cb=None):
    dist_cfg = pipe.get_distance_settings()
    default_cm = float(dist_cfg.get("fallback_distance_cm", 400.0))

    _, plate_act = pipe.find_scene_camera_and_plate(shot_name)
    if pipe._is_actor_valid(plate_act):
        pipe.apply_image_plate_distance(plate_act, default_cm)

    if shot_key:
        cfg = pipe.load_config()
        pipe.save_root_dir(cfg.get("root_dir", "/Game/Shot"), shot_key=shot_key, plate_dist_cm=default_cm)

    sync_measured_distance_to_all_uis(
        default_cm,
        shot_label=shot_key or f"Shot {shot_name}",
        failed_reason=reason_txt,
        save_as_manual=False
    )

    fail_msg = f"Depth Pro 推理未成功 ({reason_txt})，底板与界面已恢复为默认距离 ({default_cm:.1f} cm)"
    print(f"[CamWorkflow] ⚠️ {fail_msg}")
    if on_complete_cb:
        try:
            on_complete_cb(False, fail_msg)
        except Exception:
            pass


def _safe_print(msg):
    try:
        print(msg)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "utf-8"
        print(str(msg).encode(enc, errors="replace").decode(enc, errors="replace"))


def _cleanup_temp_job_image(job):
    temp_copy = (job.get("params") or {}).get("temp_image_copy", "")
    prog_json = job.get("progress_json", "")
    for tmp_f in (temp_copy, prog_json):
        if tmp_f and os.path.isfile(tmp_f):
            try:
                os.remove(tmp_f)
            except Exception:
                pass


def _read_json_file_safe(json_path):
    if not json_path or not os.path.isfile(json_path):
        return {}
    try:
        with open(json_path, "r", encoding="utf-8", errors="replace") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _read_daemon_failure_tail(max_lines=3):
    if not os.path.isfile(DEPTH_PRO_DAEMON_LOG_PATH):
        return ""
    try:
        with open(DEPTH_PRO_DAEMON_LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
            lines = [ln.strip() for ln in f.read().splitlines() if ln.strip()]
        if lines:
            return " | ".join(lines[-max_lines:])
    except Exception:
        pass
    return ""


def shutdown_depth_pro_daemon(wait_proc=False, timeout_sec=1.5):
    """
    推理结束后立即释放 Depth Pro 后台推理进程与 CUDA/RAM 显存占用。
    仅在纯 Python 线程中收尾 socket 与子进程，不调用任何 Unreal API。
    """
    global _RESIDENT_DAEMON_PROC, _RESIDENT_DAEMON_CKPT, _LAST_SHUTTING_DOWN_PROC
    proc = _RESIDENT_DAEMON_PROC
    _RESIDENT_DAEMON_PROC = None
    _RESIDENT_DAEMON_CKPT = ""

    port = 0
    info_data = _read_json_file_safe(DEPTH_PRO_DAEMON_INFO_PATH)
    if info_data:
        try:
            port = int(info_data.get("port", 0))
        except Exception:
            port = 0

    for p_rm in (DEPTH_PRO_DAEMON_INFO_PATH, DEPTH_PRO_DAEMON_STATUS_PATH):
        try:
            if os.path.isfile(p_rm):
                os.remove(p_rm)
        except Exception:
            pass

    if port <= 0 and (proc is None or proc.poll() is not None):
        pending_proc = _LAST_SHUTTING_DOWN_PROC
        if wait_proc and pending_proc is not None and pending_proc.poll() is None:
            try:
                pending_proc.wait(timeout=max(0.2, float(timeout_sec or 1.5)))
            except Exception:
                try:
                    pending_proc.terminate()
                    pending_proc.wait(timeout=0.5)
                except Exception:
                    pass
            _LAST_SHUTTING_DOWN_PROC = None
        return False

    if proc is not None:
        _LAST_SHUTTING_DOWN_PROC = proc

    def _do_shutdown():
        if port > 0:
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(0.5)
                s.connect(("127.0.0.1", port))
                s.sendall(b'{"cmd":"shutdown"}\n')
                _recv_socket_json_line(s)
                s.close()
            except Exception:
                pass
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=max(0.2, float(timeout_sec or 1.5)))
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=0.6)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

    if wait_proc:
        _do_shutdown()
    else:
        threading.Thread(target=_do_shutdown, name="LL_DepthProRelease", daemon=True).start()
    return True


sys._LL_DP_SHUTDOWN_FN = shutdown_depth_pro_daemon
if not getattr(sys, "_LL_DP_ATEXIT_HOOKED", False):
    atexit.register(lambda: sys._LL_DP_SHUTDOWN_FN(wait_proc=True, timeout_sec=0.8) if callable(getattr(sys, "_LL_DP_SHUTDOWN_FN", None)) else None)
    sys._LL_DP_ATEXIT_HOOKED = True


def _emit_job_progress(job, pct, stage, msg, elapsed, is_milestone=False):
    pct_i = int(max(0, min(100, pct)))
    stage_changed = (stage != job.get("last_stage") or msg != job.get("last_msg"))
    now_t = time.time()
    if not stage_changed and not is_milestone and (now_t - float(job.get("last_prog_ui_ts", 0.0) or 0.0) < 0.14):
        return

    job["last_prog_ui_ts"] = now_t
    job["last_stage"] = stage
    job["last_pct"] = pct_i
    job["last_msg"] = msg

    if stage_changed or is_milestone:
        _safe_print(f"[CamWorkflow] [{pct_i:3d}%] {msg}")

    prog_cb = job.get("on_progress_cb") or getattr(sys, "_LL_PLATE_DIST_PROGRESS_CB", None)
    if callable(prog_cb):
        try:
            prog_cb(pct_i, stage, msg, elapsed, stage_changed or is_milestone)
        except Exception:
            pass


def _compute_stage_creep_pct(base_pct, stage_name, now_t, stage_enter_t):
    caps = {
        "boot": (12, 19, 1.5),
        "import_torch": (20, 33, 4.0),
        "load_weights": (35, 49, 18.0),
        "daemon_ready": (50, 51, 1.0),
        "dispatched": (52, 55, 1.0),
        "load_image": (56, 65, 3.0),
        "infer": (68, 84, 8.0),
        "solve_depth": (86, 93, 2.0),
        "postprocess": (95, 98, 1.0),
    }
    cfg = caps.get(stage_name)
    if not cfg:
        return int(base_pct)
    lo, hi, span_sec = cfg
    start_p = max(int(base_pct), lo)
    dt = max(0.0, now_t - float(stage_enter_t or now_t))
    creep = min(hi, int(start_p + (hi - start_p) * min(1.0, dt / span_sec)))
    return max(start_p, creep)


def _poll_async_plate_jobs(delta_time):
    global _ASYNC_PLATE_JOBS, _ASYNC_JOB_TICK_HANDLE, _RESIDENT_DAEMON_PROC
    if getattr(sys, "_LL_IS_EXECUTING_WORKFLOW", False) or getattr(sys, "_LL_IS_EXECUTING_ACTION", False):
        return

    if not _ASYNC_PLATE_JOBS:
        if _ASYNC_JOB_TICK_HANDLE is not None:
            try:
                unreal.unregister_slate_post_tick_callback(_ASYNC_JOB_TICK_HANDLE)
            except Exception:
                pass
            _ASYNC_JOB_TICK_HANDLE = None
        return

    pipe = UECamWorkflowPipeline()
    remaining = []
    finished_events = []
    now_t = time.time()

    for job in _ASYNC_PLATE_JOBS:
        elapsed = now_t - job["start_time"]
        shot_name = job.get("shot_name", "")
        shot_key = job.get("shot_key", "")
        cb = job.get("on_complete_cb")
        out_json = job["out_json"]

        if elapsed > 180:
            _cleanup_temp_job_image(job)
            finished_events.append(("fail", job, shot_name, shot_key, "推理超时 (180s)", cb, elapsed))
            continue

        if not job.get("dispatched", False):
            # 读取守护进程启动与加载权重的实时阶段进度
            st_data = _read_json_file_safe(DEPTH_PRO_DAEMON_STATUS_PATH)
            if st_data:
                st_stage = str(st_data.get("stage", ""))
                st_msg = str(st_data.get("message", ""))
                st_pct = int(st_data.get("pct", job.get("last_pct", 10)) or 10)
                if st_stage == "error":
                    _cleanup_temp_job_image(job)
                    finished_events.append(("fail", job, shot_name, shot_key, f"Depth Pro 初始化失败: {st_msg}", cb, elapsed))
                    continue
                if st_stage != job.get("last_raw_stage"):
                    job["last_raw_stage"] = st_stage
                    job["stage_enter_ts"] = now_t
                show_pct = max(job.get("last_pct", 5), _compute_stage_creep_pct(st_pct, st_stage, now_t, job.get("stage_enter_ts", now_t)))
                _emit_job_progress(job, show_pct, st_stage or "boot", st_msg or "正在初始化 Depth Pro 推理引擎...", elapsed)

            # 若外部 Depth Pro 守护进程提前崩溃退出，立即读取日志反馈失败，不再干等 180s
            proc = _RESIDENT_DAEMON_PROC
            if proc is not None and proc.poll() is not None:
                exit_code = proc.returncode
                _RESIDENT_DAEMON_PROC = None
                err_tail = _read_daemon_failure_tail() or f"进程异常退出 (exit={exit_code})"
                _cleanup_temp_job_image(job)
                finished_events.append(("fail", job, shot_name, shot_key, f"Depth Pro 启动失败: {err_tail}", cb, elapsed))
                continue

            params = job["params"]
            port = job.get("port", 0)
            if port <= 0:
                last_probe = float(job.get("last_probe_ts", 0.0) or 0.0)
                if now_t - last_probe < 0.25:
                    remaining.append(job)
                    continue
                job["last_probe_ts"] = now_t
                port = pipe._query_running_daemon_port(params.get("ckpt_path", ""))
                job["port"] = port

            if port <= 0:
                remaining.append(job)
                continue

            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(1.0)
                s.connect(("127.0.0.1", port))
                req_payload = {
                    "cmd": "infer_async",
                    "image": params["image"],
                    "focal_mm": params["focal_mm"],
                    "sensor_width_mm": params["sensor_width_mm"],
                    "auto_person_seg": params["auto_person_seg"],
                    "output_json": out_json,
                    "progress_json": job.get("progress_json", ""),
                }
                s.sendall((json.dumps(req_payload, ensure_ascii=False) + "\n").encode("utf-8"))
                ack = _recv_socket_json_line(s)
                s.close()
                if ack.get("ok"):
                    job["dispatched"] = True
                    job["last_raw_stage"] = "dispatched"
                    job["stage_enter_ts"] = now_t
                    _emit_job_progress(job, 52, "dispatched", "引擎已就绪，正在读取并分析未抠像源片...", elapsed, True)
                    remaining.append(job)
                else:
                    _cleanup_temp_job_image(job)
                    finished_events.append(("fail", job, shot_name, shot_key, ack.get("error", "投递失败"), cb, elapsed))
            except Exception as exc:
                _cleanup_temp_job_image(job)
                finished_events.append(("fail", job, shot_name, shot_key, str(exc), cb, elapsed))
            continue

        if not os.path.isfile(out_json):
            proc = _RESIDENT_DAEMON_PROC
            if proc is not None and proc.poll() is not None and not os.path.isfile(out_json):
                exit_code = proc.returncode
                _RESIDENT_DAEMON_PROC = None
                err_tail = _read_daemon_failure_tail() or f"推理进程意外中断 (exit={exit_code})"
                _cleanup_temp_job_image(job)
                finished_events.append(("fail", job, shot_name, shot_key, err_tail, cb, elapsed))
                continue

            p_data = _read_json_file_safe(job.get("progress_json", ""))
            if p_data:
                p_stage = str(p_data.get("stage", ""))
                p_msg = str(p_data.get("message", ""))
                p_pct = int(p_data.get("pct", job.get("last_pct", 52)) or 52)
                if p_stage != job.get("last_raw_stage"):
                    job["last_raw_stage"] = p_stage
                    job["stage_enter_ts"] = now_t
                show_pct = max(job.get("last_pct", 52), _compute_stage_creep_pct(p_pct, p_stage, now_t, job.get("stage_enter_ts", now_t)))
                _emit_job_progress(job, show_pct, p_stage or "infer", p_msg or "正在执行 Depth Pro 深度推理...", elapsed)
            elif job.get("last_stage"):
                show_pct = max(job.get("last_pct", 52), _compute_stage_creep_pct(job.get("last_pct", 52), job.get("last_stage"), now_t, job.get("stage_enter_ts", now_t)))
                _emit_job_progress(job, show_pct, job.get("last_stage"), job.get("last_msg", "正在执行深度推理..."), elapsed)
            remaining.append(job)
            continue

        res_data = {}
        try:
            with open(out_json, "r", encoding="utf-8") as f:
                res_data = json.load(f)
        except Exception:
            remaining.append(job)
            continue

        try:
            os.remove(out_json)
        except Exception:
            pass
        _cleanup_temp_job_image(job)

        if res_data.get("ok"):
            finished_events.append(("ok", job, shot_name, shot_key, res_data, cb, elapsed))
        else:
            err_txt = res_data.get("error", "未知推理异常")
            finished_events.append(("fail", job, shot_name, shot_key, err_txt, cb, elapsed))

    _ASYNC_PLATE_JOBS = remaining
    if not _ASYNC_PLATE_JOBS:
        # 队列全部结束后立即触发模型/显存与外部推理进程释放
        shutdown_depth_pro_daemon(wait_proc=False)
        if _ASYNC_JOB_TICK_HANDLE is not None:
            try:
                unreal.unregister_slate_post_tick_callback(_ASYNC_JOB_TICK_HANDLE)
            except Exception:
                pass
            _ASYNC_JOB_TICK_HANDLE = None

    for ev_type, job, shot_name, shot_key, payload, cb, elapsed in finished_events:
        if ev_type == "ok":
            res_data = payload
            dist_cm = float(res_data.get("plate_distance_cm", 400.0))
            z_m = float(res_data.get("Z_depth_m", dist_cm / 100.0))
            direct_m = float(res_data.get("direct_distance_m", dist_cm / 100.0))
            mask_src = str(res_data.get("mask_source", ""))
            used_ver = job.get("used_ver", "")
            dev_str = str(res_data.get("device", "")).upper()
            infer_sec = res_data.get("elapsed_sec", round(time.time() - job["start_time"], 2))
            total_sec = round(time.time() - job["start_time"], 2)

            pipe.save_cached_plate_distance(job["cache_key"], {
                "distance_cm": dist_cm,
                "Z_depth_m": z_m,
                "direct_distance_m": direct_m,
                "mask_source": mask_src,
            })

            _, plate_act = pipe.find_scene_camera_and_plate(shot_name)
            if pipe._is_actor_valid(plate_act):
                pipe.apply_image_plate_distance(plate_act, dist_cm)

            if shot_key:
                cfg = pipe.load_config()
                pipe.save_root_dir(cfg.get("root_dir", "/Game/Shot"), shot_key=shot_key, plate_dist_cm=dist_cm)

            sync_measured_distance_to_all_uis(
                dist_cm, shot_label=shot_key or f"Shot {shot_name}", save_as_manual=False
            )

            rel_note = "已释放 GPU 显存与推理进程占用" if not _ASYNC_PLATE_JOBS else "队列尚有任务，暂留引擎加速"
            ver_txt = f" (版本 {used_ver})" if used_ver else ""
            dev_note = f" | 设备: {dev_str}" if dev_str else ""
            info_msg = (
                f"未抠像源片: {os.path.basename(job['infer_rgb_path'])}{ver_txt} (第 {int(job['frame_offset']) + 1} 帧)\n"
                f"相机内参: 焦距 {job['focal_mm']:.2f}mm | 传感器 {job['sensor_width_mm']:.2f}mm{dev_note} | 推理耗时: {infer_sec}s (总耗时 {total_sec}s)\n"
                f"实测人物深度: {z_m:.3f}m (直线 {direct_m:.3f}m) -> ImagePlate_{shot_name} 已更新至 {dist_cm:.1f} cm ({rel_note})"
            )
            _emit_job_progress(job, 100, "done", f"测距完成 ({dist_cm:.1f} cm) · {rel_note}", total_sec, True)
            _safe_print(f"[CamWorkflow] ✅ AI 测距完成！ImagePlate_{shot_name} -> {dist_cm:.1f} cm ({z_m:.2f}m{ver_txt}, {rel_note})")
            if cb:
                try:
                    cb(True, info_msg)
                except Exception:
                    pass
        else:
            _emit_job_progress(job, 0, "error", f"推理未成功，已释放占用并回退默认距离: {payload}", elapsed, True)
            _handle_plate_distance_failure(pipe, shot_name, shot_key, payload, on_complete_cb=cb)


def _ensure_async_job_ticker():
    global _ASYNC_JOB_TICK_HANDLE
    if unreal is None or not tk_ui_kit.is_main_thread():
        return
    if _ASYNC_JOB_TICK_HANDLE is None:
        _ASYNC_JOB_TICK_HANDLE = unreal.register_slate_post_tick_callback(_poll_async_plate_jobs)


def sync_measured_distance_to_all_uis(distance_cm, shot_label="", failed_reason="", save_as_manual=False):
    pipe = UECamWorkflowPipeline()
    dist_cfg = pipe.get_distance_settings()
    fallback_cm = float(dist_cfg.get("fallback_distance_cm", 400.0))

    effective_cm = round(float(fallback_cm if distance_cm is None else distance_cm), 1)
    is_default = abs(effective_cm - fallback_cm) < 0.1
    display_box_str = f"{effective_cm:.1f}"

    if save_as_manual and not is_default:
        pipe.save_distance_settings({"manual_distance_cm": effective_cm})
    elif is_default:
        pipe.save_distance_settings({"manual_distance_cm": None})

    dist_var_ref = getattr(sys, "_LL_PLATE_DIST_VAR_REF", None)
    win_ref = getattr(sys, "_LL_PLATE_DIST_WIN", None)
    if dist_var_ref is not None and win_ref is not None:
        try:
            if win_ref.winfo_exists():
                dist_var_ref.set(display_box_str)
        except Exception:
            pass

    for w_obj in _find_active_euw_importer_widgets():
        try:
            tb_dist = w_obj.get_editor_property("TextBox_PlateDist")
            if tb_dist and unreal.SystemLibrary.is_valid(tb_dist):
                tb_dist.set_text(unreal.Text(display_box_str))
        except Exception:
            pass
        try:
            txt_status = w_obj.get_editor_property("Text_ShotStatus")
            if txt_status and unreal.SystemLibrary.is_valid(txt_status):
                prefix = f"[{shot_label}] " if shot_label else ""
                if failed_reason:
                    txt_status.set_editor_property(
                        "text",
                        unreal.Text(f"⚠️ {prefix}AI 测距未成功 ({failed_reason})，底板已保持默认距离 {fallback_cm:.1f} cm")
                    )
                elif not is_default:
                    txt_status.set_editor_property(
                        "text",
                        unreal.Text(f"✓ {prefix}底板距离已同步: {effective_cm:.1f} cm ({effective_cm / 100.0:.2f}m)")
                    )
        except Exception:
            pass


# =============================================================================
# 6. 非阻塞悬浮微调与环境配置面板 (与分层面板 100% 统一的镜头选择与前缀筛选交互)
# =============================================================================
def _open_folder_in_windows_explorer(folder_path):
    return ue_helpers.open_folder_in_explorer(folder_path, tag="CamWorkflow")


def _close_active_plate_dropdown_popup():
    tk_ui_kit.close_active_dropdown_popup()


def _cleanup_existing_plate_dialog(destroy_shared_root=False):
    tk_ui_kit.close_active_dropdown_popup()
    tk_ui_kit.deactivate_panel("plate_dist")

    old_win = getattr(sys, "_LL_PLATE_DIST_WIN", None)
    if old_win is not None:
        try:
            if old_win.winfo_exists():
                old_win.withdraw()
        except Exception:
            sys._LL_PLATE_DIST_WIN = None


def _PlateSlateDropdownMenu(root_win, anchor_widget, before_open_cb=None):
    return tk_ui_kit.SlateDropdownMenu(root_win, anchor_widget, before_open_cb=before_open_cb, viewport_h=280)


def _create_plate_slate_dropdown_button(
    parent, text_str, root_win,
    style="secondary", padx=10, pady=3, before_open_cb=None
):
    return tk_ui_kit.create_slate_dropdown_button(
        parent, text_str, root_win, style=style, padx=padx, pady=pady,
        before_open_cb=before_open_cb, viewport_h=280, return_label=True,
    )


def _create_plate_social_icon_pill(parent, platform_type, label_text, on_click_cmd, bg_norm="#171B22", bg_hover="#232936"):
    return tk_ui_kit.create_social_icon_pill(
        parent, platform_type, label_text, on_click_cmd, bg_norm=bg_norm, bg_hover=bg_hover
    )


def show_image_plate_distance_dialog():
    import webbrowser
    import tkinter as tk

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

    _install_global_single_tk_root_hook()
    tk_ui_kit.ensure_unified_tick_pump_active()
    _get_cached_project_plugins_dir()

    existing_win = getattr(sys, "_LL_PLATE_DIST_WIN", None)
    existing_ver = getattr(sys, "_LL_PLATE_DIST_WIN_VER", "")
    if existing_win is not None and existing_ver == TOOL_VERSION_TAG:
        try:
            if existing_win.winfo_exists():
                if existing_win.state() != "normal":
                    _set_win32_alpha_fast(existing_win, 0)
                    existing_win.deiconify()
                    _restore_tk_window_smoothly(existing_win)
                reg_fn = getattr(existing_win, "_ll_register_panel_fn", None)
                if callable(reg_fn):
                    reg_fn()
                poll_fn = getattr(existing_win, "_ll_poll_shot_fn", None)
                if callable(poll_fn):
                    try:
                        poll_fn(force_clear_if_none=True)
                    except TypeError:
                        poll_fn()
                    except Exception:
                        pass
                if getattr(existing_win, "_ll_needs_refresh", False):
                    existing_win._ll_needs_refresh = False
                    force_fn = getattr(existing_win, "_ll_force_refresh_fn", None)
                    if callable(force_fn):
                        force_fn()
                existing_win.lift()
                existing_win.focus_force()
                return
        except Exception:
            sys._LL_PLATE_DIST_WIN = None

    _cleanup_existing_plate_dialog(destroy_shared_root=False)
    if existing_win is not None and existing_ver != TOOL_VERSION_TAG:
        sys._LL_PLATE_DIST_WIN = None
        sys._LL_PLATE_DIST_WIN_VER = ""
        tk_ui_kit.retire_tk_window_safely(existing_win)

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

    pipe = UECamWorkflowPipeline()
    dist_cfg = pipe.get_distance_settings()
    fallback_cm = float(dist_cfg.get("fallback_distance_cm", 400.0))
    saved_py_fast = str(dist_cfg.get("depth_pro_python_exe", "")).strip()

    ep_hint, shot_hint, _, plate_act, init_seq_obj = pipe.get_active_shot_context(require_open_sequence=True)
    shot_key_hint = f"{ep_hint}_{shot_hint}".upper() if ep_hint and shot_hint else ""
    active_seq_name_ref = [init_seq_obj.get_name() if pipe._is_uobject_valid(init_seq_obj) else ""]

    cur_dist_cm = fallback_cm
    init_plate_label = ""
    if pipe._is_actor_valid(plate_act):
        cur_dist_cm = pipe.get_image_plate_distance_cm(plate_act, fallback_cm)
        try:
            init_plate_label = plate_act.get_actor_label()
        except Exception:
            init_plate_label = f"ImagePlate_{shot_hint}"
    elif shot_hint and dist_cfg.get("manual_distance_cm") is not None:
        cur_dist_cm = float(dist_cfg.get("manual_distance_cm"))

    init_dist_text = f"{cur_dist_cm:.1f}"

    master_root, _ = _acquire_single_tk_master_root()
    win = tk.Toplevel(master_root, bg=C_BG_MAIN)
    win.withdraw()
    try:
        win.attributes("-alpha", 0.0)
    except Exception:
        pass
    _set_win32_window_cloaked(win, True)
    _paint_hwnd_dark_background(win)
    sys._LL_PLATE_DIST_WIN = win
    sys._LL_PLATE_DIST_WIN_VER = TOOL_VERSION_TAG
    win.title(f"UE5 ImagePlate Depth Pro Studio  —  v{TOOL_VERSION_TAG} 实拍人物透视测距与深度校准中心  |  By LiangLiangArtist")
    win.configure(bg=C_BG_MAIN, highlightthickness=0, bd=0)
    win.attributes('-topmost', True)
    win.resizable(True, True)
    tk_ui_kit.bind_dialog_dismiss_dropdown(win)

    win.option_add("*Frame.takeFocus", 0)
    win.option_add("*Label.takeFocus", 0)
    win.option_add("*Button.takeFocus", 0)
    win.option_add("*Button.highlightThickness", 0)
    win.option_add("*Checkbutton.takeFocus", 0)
    win.option_add("*Radiobutton.takeFocus", 0)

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
                        _close_active_plate_dropdown_popup()
                if not isinstance(w, tk.Entry):
                    _dummy_focus_sink.focus_set()
        except Exception:
            pass

    win.bind("<Button-1>", _clear_entry_focus_on_click, add="+")
    win.bind("<Escape>", lambda e: _close_active_plate_dropdown_popup(), add="+")

    def _on_close_win():
        _cleanup_existing_plate_dialog(destroy_shared_root=False)

    win.protocol("WM_DELETE_WINDOW", _on_close_win)

    def _bind_hover(btn_widget, normal_bg, hover_bg, normal_fg=None, hover_fg=None):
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

    def _create_section_header(parent_card, step_num_str, title_cn, subtitle_en="", bar_color=C_ACCENT_BLUE):
        hdr = tk.Frame(parent_card, bg=C_CARD_HEADER, padx=12, pady=6)
        hdr.pack(fill="x")
        tk.Frame(hdr, bg=bar_color, width=3, height=15).pack(side="left", padx=(0, 8))
        tk.Label(
            hdr, text=f" {step_num_str} ", fg="#FFFFFF", bg=bar_color,
            font=(FONT_MONO, 8, "bold"), padx=4, pady=0
        ).pack(side="left", padx=(0, 9))
        tk.Label(
            hdr, text=title_cn, fg=C_TEXT_MAIN, bg=C_CARD_HEADER,
            font=(FONT_UI, 9, "bold")
        ).pack(side="left")
        if subtitle_en:
            tk.Label(
                hdr, text=subtitle_en, fg=C_TEXT_MUTED, bg=C_CARD_HEADER,
                font=(FONT_MONO, 8)
            ).pack(side="right")
        tk.Frame(parent_card, bg=C_DIVIDER, height=1).pack(fill="x")
        return hdr

    mode_var = tk.StringVar(master=win, value=dist_cfg.get("mode", "manual"))
    dist_cm_var = tk.StringVar(master=win, value=init_dist_text)
    sys._LL_PLATE_DIST_VAR_REF = dist_cm_var
    frame_off_var = tk.StringVar(master=win, value=str(dist_cfg.get("ref_frame_offset", 0)))
    raw_root_var = tk.StringVar(master=win, value=dist_cfg.get("raw_plate_base_root", ""))
    cur_shot_raw_var = tk.StringVar(master=win, value="")
    py_exe_var = tk.StringVar(master=win, value=saved_py_fast)
    ckpt_var = tk.StringVar(master=win, value=dist_cfg.get("depth_pro_checkpoint", ""))
    auto_seg_var = tk.BooleanVar(master=win, value=bool(dist_cfg.get("auto_person_seg", True)))
    topmost_var = tk.BooleanVar(master=win, value=True)
    seq_filter_var = tk.StringVar(master=win, value="")

    logo_photo = _enable_windows_dark_titlebar_and_pure_icon(win, set_icon=True)

    header_bar = tk.Frame(
        win, bg=C_DOCK_BG,
        highlightbackground=C_CARD_BORDER, highlightcolor=C_CARD_BORDER, highlightthickness=1
    )
    header_bar.pack(side="top", fill="x", padx=14, pady=(10, 5))

    tk.Frame(header_bar, bg=C_ACCENT_BLUE, height=2).pack(fill="x")

    header_body = tk.Frame(header_bar, bg=C_DOCK_BG, padx=14, pady=8)
    header_body.pack(fill="x")

    title_row = tk.Frame(header_body, bg=C_DOCK_BG)
    title_row.pack(fill="x", pady=(0, 7))

    if logo_photo is not None:
        try:
            w_ico = logo_photo.width()
            if w_ico > 28:
                factor = max(1, int(round(w_ico / 22.0)))
                small_logo = logo_photo.subsample(factor, factor)
                _keep_tk_image_alive(small_logo)
                sys._LL_PLATE_SMALL_LOGO_REF = small_logo
            else:
                small_logo = logo_photo
            tk.Label(title_row, image=small_logo, bg=C_DOCK_BG).pack(side="left", padx=(0, 8))
        except Exception:
            pass

    tk.Frame(title_row, bg=C_ACCENT_BLUE, width=4, height=18).pack(side="left", padx=(0, 8))
    tk.Label(
        title_row, text="UE5 PIPELINE", fg="#FFFFFF", bg=C_ACCENT_BLUE,
        font=(FONT_MONO, 8, "bold"), padx=6, pady=1
    ).pack(side="left", padx=(0, 8))
    tk.Label(
        title_row, text="实拍底板人物透视测距与深度校准中心",
        fg=C_TEXT_MAIN, bg=C_DOCK_BG, font=(FONT_UI, 11, "bold")
    ).pack(side="left")
    tk.Label(
        title_row, text="  //  IMAGEPLATE METRIC DEPTH",
        fg=C_TEXT_MUTED, bg=C_DOCK_BG, font=(FONT_MONO, 8)
    ).pack(side="left", pady=(2, 0))

    tk.Checkbutton(
        title_row, text="窗口置顶", variable=topmost_var,
        command=lambda: _set_win32_topmost(win, bool(topmost_var.get())),
        fg=C_TEXT_SUB, bg=C_DOCK_BG, selectcolor=C_INPUT_BG,
        activebackground=C_DOCK_BG, activeforeground=C_TEXT_MAIN,
        font=(FONT_UI, 8), highlightthickness=0, bd=0, cursor="hand2"
    ).pack(side="right", padx=(12, 0))

    tk.Label(
        title_row, text=f" DEPTH PRO v{TOOL_VERSION_TAG} ",
        fg="#0E1015", bg=C_ACCENT_CYAN, font=(FONT_MONO, 8, "bold"), padx=7, pady=1
    ).pack(side="right")

    # 上下文栏拆分为双微行卡片：行1展示当前打开的母版序列+底板状态+外部快捷入口；行2提供序列筛选与手动选取，彻底避免拥挤遮挡
    ctx_box = tk.Frame(
        header_body, bg=C_SUBBAR_BG,
        highlightbackground="#222938", highlightcolor="#222938", highlightthickness=1,
        padx=10, pady=6
    )
    ctx_box.pack(fill="x")

    ctx_status_row = tk.Frame(ctx_box, bg=C_SUBBAR_BG)
    ctx_status_row.pack(fill="x")

    def _open_render_layer_panel():
        try:
            import LiangLiangUERenderLayer
            LiangLiangUERenderLayer.show_render_layer_dialog()
        except Exception as exc:
            _set_log(f"⚠️ 打开渲染分层面板失败: {exc}", "#F87171", "● ERROR", C_ACCENT_RED)

    btn_open_render_layer = tk.Button(
        ctx_status_row, text="渲染分层面板 ↗",
        command=lambda: _defer_tk_action(_open_render_layer_panel),
        bg="#16324F", fg=C_ACCENT_CYAN, activebackground=C_ACCENT_BLUE, activeforeground="#FFFFFF",
        font=(FONT_UI, 8, "bold"), relief="flat", bd=0, padx=10, pady=3, cursor="hand2"
    )
    btn_open_render_layer.pack(side="right", padx=(4, 0))
    _bind_hover(btn_open_render_layer, "#16324F", C_ACCENT_BLUE, C_ACCENT_CYAN, "#FFFFFF")

    btn_open_raw_dir = tk.Button(
        ctx_status_row, text="打开源片目录 ↗",
        command=lambda: _defer_tk_action(lambda: _open_folder_in_windows_explorer(cur_shot_raw_var.get().strip() or raw_root_var.get().strip())),
        bg=C_BTN_DARK, fg=C_ACCENT_AMBER, activebackground=C_BTN_HOVER, activeforeground="#FFFFFF",
        font=(FONT_UI, 8, "bold"), relief="flat", bd=0, padx=10, pady=3, cursor="hand2"
    )
    btn_open_raw_dir.pack(side="right", padx=(4, 0))
    _bind_hover(btn_open_raw_dir, C_BTN_DARK, C_BTN_HOVER)

    tk.Label(ctx_status_row, text="ACTIVE SHOT", fg=C_ACCENT_GREEN, bg="#091512", font=(FONT_MONO, 7, "bold"), padx=5, pady=1).pack(side="left", padx=(0, 6))
    tk.Label(ctx_status_row, text="母版序列:", fg=C_TEXT_SUB, bg=C_SUBBAR_BG, font=(FONT_UI, 9, "bold")).pack(side="left")

    shot_badge_wrap = tk.Frame(
        ctx_status_row,
        bg="#0B211B" if shot_hint else "#241215",
        highlightbackground=C_ACCENT_GREEN if shot_hint else C_ACCENT_RED,
        highlightthickness=1
    )
    shot_badge_wrap.pack(side="left", padx=(6, 10))
    init_seq_disp = active_seq_name_ref[0] or (f"{ep_hint.lower()}_cam{shot_hint}" if shot_hint else "")
    lbl_shot_badge = tk.Label(
        shot_badge_wrap,
        text=f"● {init_seq_disp}" if shot_hint else "● 未打开母版序列 (请先在UE打开或右侧选择)",
        fg="#34D399" if shot_hint else C_ACCENT_RED,
        bg="#0B211B" if shot_hint else "#241215",
        font=(FONT_MONO, 9, "bold"),
        padx=10,
        pady=2
    )
    lbl_shot_badge.pack()

    tk.Frame(ctx_status_row, bg=C_CARD_BORDER, width=1, height=18).pack(side="left", padx=(0, 10))

    tk.Label(ctx_status_row, text="底板状态:", fg=C_TEXT_SUB, bg=C_SUBBAR_BG, font=(FONT_UI, 9, "bold")).pack(side="left")
    plate_badge_wrap = tk.Frame(ctx_status_row, bg="#151922", highlightbackground="#2A3242", highlightthickness=1)
    plate_badge_wrap.pack(side="left", padx=(6, 8))
    lbl_plate_badge = tk.Label(
        plate_badge_wrap,
        text="● 暂无 ImagePlate",
        fg=C_TEXT_MUTED,
        bg="#151922",
        font=(FONT_MONO, 9, "bold"),
        padx=10,
        pady=2
    )
    lbl_plate_badge.pack()

    def _update_ctx_badges(plate_label_str, d_cm):
        if shot_hint:
            seq_disp = active_seq_name_ref[0] or f"{ep_hint.lower()}_cam{shot_hint}"
            shot_badge_wrap.config(bg="#0B211B", highlightbackground=C_ACCENT_GREEN)
            lbl_shot_badge.config(text=f"● {seq_disp}", fg="#34D399", bg="#0B211B")
        else:
            shot_badge_wrap.config(bg="#241215", highlightbackground=C_ACCENT_RED)
            lbl_shot_badge.config(text="● 未打开母版序列 (请先在UE打开或右侧选择)", fg=C_ACCENT_RED, bg="#241215")

        if not shot_hint:
            plate_badge_wrap.config(bg="#151922", highlightbackground="#2A3242")
            lbl_plate_badge.config(text=f"● 未绑定序列底板 (默认 {fallback_cm:.1f} cm)", fg=C_TEXT_MUTED, bg="#151922")
        elif not plate_label_str:
            plate_badge_wrap.config(bg="#151922", highlightbackground="#2A3242")
            lbl_plate_badge.config(text=f"● 暂无 ImagePlate (默认 {fallback_cm:.1f} cm)", fg=C_TEXT_MUTED, bg="#151922")
        elif abs(d_cm - fallback_cm) < 0.1:
            plate_badge_wrap.config(bg="#231B0E", highlightbackground=C_ACCENT_AMBER)
            lbl_plate_badge.config(text=f"● {plate_label_str} (默认 {d_cm:.1f} cm / {d_cm / 100.0:.2f}m)", fg=C_ACCENT_AMBER, bg="#231B0E")
        else:
            plate_badge_wrap.config(bg="#0B211B", highlightbackground=C_ACCENT_GREEN)
            lbl_plate_badge.config(text=f"● {plate_label_str} ({d_cm:.1f} cm / {d_cm / 100.0:.2f}m)", fg="#34D399", bg="#0B211B")

    _update_ctx_badges(init_plate_label, cur_dist_cm)

    tk.Frame(ctx_box, bg="#1E2430", height=1).pack(fill="x", pady=(6, 5))

    ctx_nav_row = tk.Frame(ctx_box, bg=C_SUBBAR_BG)
    ctx_nav_row.pack(fill="x")

    tk.Label(ctx_nav_row, text="AUTO-SYNC", fg=C_ACCENT_CYAN, bg="#0D1926", font=(FONT_MONO, 7, "bold"), padx=5, pady=1).pack(side="left", padx=(0, 6))
    tk.Label(
        ctx_nav_row, text="UE Sequencer 打开/关闭时自动同步，或从右侧手动筛选及拾取序列",
        fg=C_TEXT_MUTED, bg=C_SUBBAR_BG, font=(FONT_UI, 8), anchor="w"
    ).pack(side="left")

    btn_sync_scene = tk.Button(
        ctx_nav_row, text="拾取UE选中序列",
        command=lambda: _pick_ue_selected_sequence(),
        bg=C_BTN_DARK, fg=C_TEXT_MAIN, activebackground=C_BTN_HOVER, activeforeground="#FFFFFF",
        font=(FONT_UI, 8), relief="flat", bd=0, padx=10, pady=3, cursor="hand2"
    )
    btn_sync_scene.pack(side="right", padx=(4, 0))
    _bind_hover(btn_sync_scene, C_BTN_DARK, C_BTN_HOVER)

    mb_shot_switch, menu_shot_switch, _ = _create_plate_slate_dropdown_button(
        ctx_nav_row, "选择母版镜头 ▾", win, style="primary", padx=11, pady=3,
        before_open_cb=lambda: _populate_shot_switch_menu()
    )
    mb_shot_switch.pack(side="right", padx=(4, 0))

    # --- 与 LiangLiangUERenderLayer.py 一致的镜头前缀筛选舱 ---
    flt_capsule = tk.Frame(
        ctx_nav_row, bg="#0F131A",
        highlightbackground="#283142", highlightcolor=C_ACCENT_BLUE, highlightthickness=1,
        padx=6, pady=2
    )
    flt_capsule.pack(side="right", padx=(4, 2))

    tk.Label(
        flt_capsule, text="镜头前缀:", fg=C_TEXT_SUB, bg="#0F131A",
        font=(FONT_UI, 8)
    ).pack(side="left", padx=(2, 4))

    ent_seq_filter = tk.Entry(
        flt_capsule, textvariable=seq_filter_var, width=10,
        bg=C_INPUT_BG, fg=C_TEXT_MAIN, insertbackground="#FFFFFF",
        relief="flat", highlightbackground=C_INPUT_BORDER, highlightcolor=C_ACCENT_BLUE, highlightthickness=1,
        font=(FONT_MONO, 8, "bold")
    )
    ent_seq_filter.pack(side="left", ipady=2)

    seq_flt_menu_ref = [None]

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
                fm.add_command(
                    label=f"  设为前缀: '{pfx_str}'   ({cnt} 个镜头)",
                    command=lambda v=pfx_str: seq_filter_var.set(v)
                )

    mb_seq_flt, seq_flt_menu, _ = _create_plate_slate_dropdown_button(
        flt_capsule, "▾", win, style="secondary", padx=5, pady=1,
        before_open_cb=_populate_seq_prefix_candidates
    )
    seq_flt_menu_ref[0] = seq_flt_menu
    mb_seq_flt.pack(side="left", padx=(2, 0))

    btn_clr_seq_flt = tk.Label(
        flt_capsule, text="×", fg=C_TEXT_MUTED, bg="#0F131A",
        font=(FONT_MONO, 9, "bold"), padx=4, cursor="hand2"
    )
    btn_clr_seq_flt.pack(side="left", padx=(1, 0))
    btn_clr_seq_flt.bind("<Button-1>", lambda e: seq_filter_var.set(""))
    btn_clr_seq_flt.bind("<Enter>", lambda e: btn_clr_seq_flt.config(fg="#FFFFFF"))
    btn_clr_seq_flt.bind("<Leave>", lambda e: btn_clr_seq_flt.config(fg=C_ACCENT_AMBER if seq_filter_var.get().strip() else C_TEXT_MUTED))

    def _on_seq_filter_var_changed(*args):
        has_flt = bool(seq_filter_var.get().strip())
        flt_capsule.config(highlightbackground=C_ACCENT_BLUE if has_flt else "#283142")
        btn_clr_seq_flt.config(fg=C_ACCENT_AMBER if has_flt else C_TEXT_MUTED)

    seq_filter_var.trace_add("write", _on_seq_filter_var_changed)

    # 底部先锚定 (Bottom-First)：命令底座与 Footer 先占底边，杜绝缩放/高DPI下按钮掉出屏幕或被挤压
    footer_bar = tk.Frame(
        win, bg=C_DOCK_BG,
        highlightbackground="#202530", highlightcolor="#202530", highlightthickness=1,
        padx=14, pady=6
    )
    footer_bar.pack(side="bottom", fill="x", padx=14, pady=(2, 10))

    btn_bar = tk.Frame(
        win, bg=C_DOCK_BG,
        highlightbackground=C_CARD_BORDER, highlightcolor=C_CARD_BORDER, highlightthickness=1,
        padx=12, pady=8
    )
    btn_bar.pack(side="bottom", fill="x", padx=14, pady=(4, 4))

    card_mode = tk.Frame(
        win, bg=C_CARD_BG,
        highlightbackground=C_CARD_BORDER, highlightcolor=C_CARD_BORDER, highlightthickness=1
    )
    card_mode.pack(side="top", fill="x", padx=14, pady=4)

    _create_section_header(
        card_mode, "01", "底板深度策略与参数设置 (METRIC DEPTH & PARAMETERS)",
        subtitle_en="CM / REAL-TIME SYNC", bar_color=C_ACCENT_BLUE
    )

    body_mode = tk.Frame(card_mode, bg=C_CARD_BG, padx=14, pady=9)
    body_mode.pack(fill="x")

    mode_grid = tk.Frame(body_mode, bg=C_CARD_BG)
    mode_grid.pack(fill="x", pady=(0, 8))
    mode_grid.columnconfigure(0, weight=1, uniform="m_cols")
    mode_grid.columnconfigure(1, weight=1, uniform="m_cols")

    opt_row_auto = tk.Frame(
        mode_grid, bg=C_SUBBAR_BG,
        highlightbackground="#222834", highlightcolor="#222834", highlightthickness=1,
        padx=12, pady=6, cursor="hand2"
    )
    opt_row_auto.grid(row=0, column=0, sticky="nsew", padx=(0, 6))

    top_auto = tk.Frame(opt_row_auto, bg=C_SUBBAR_BG, cursor="hand2")
    top_auto.pack(fill="x")
    rb_auto = tk.Radiobutton(
        top_auto,
        text="模式一：AI 自动测距模式",
        variable=mode_var, value="auto",
        fg=C_TEXT_MAIN, bg=C_SUBBAR_BG, selectcolor=C_INPUT_BG,
        activebackground=C_SUBBAR_BG, activeforeground="#FFFFFF",
        font=(FONT_UI, 9, "bold"), highlightthickness=0, bd=0, cursor="hand2"
    )
    rb_auto.pack(side="left")
    lbl_tag_auto = tk.Label(top_auto, text="● DEPTH PRO", fg=C_ACCENT_CYAN, bg=C_SUBBAR_BG, font=(FONT_MONO, 8, "bold"), cursor="hand2")
    lbl_tag_auto.pack(side="right")
    lbl_sub_auto = tk.Label(
        opt_row_auto, text="分析未抠像源片人物透视深度，并自动实时同步 ImagePlate 底板",
        fg=C_TEXT_MUTED, bg=C_SUBBAR_BG, font=(FONT_UI, 8), anchor="w", cursor="hand2"
    )
    lbl_sub_auto.pack(fill="x", pady=(2, 0), padx=(20, 0))

    opt_row_manual = tk.Frame(
        mode_grid, bg=C_SUBBAR_BG,
        highlightbackground="#222834", highlightcolor="#222834", highlightthickness=1,
        padx=12, pady=6, cursor="hand2"
    )
    opt_row_manual.grid(row=0, column=1, sticky="nsew", padx=(6, 0))

    top_manual = tk.Frame(opt_row_manual, bg=C_SUBBAR_BG, cursor="hand2")
    top_manual.pack(fill="x")
    rb_manual = tk.Radiobutton(
        top_manual,
        text="模式二：默认 / 手动距离模式",
        variable=mode_var, value="manual",
        fg=C_TEXT_SUB, bg=C_SUBBAR_BG, selectcolor=C_INPUT_BG,
        activebackground=C_SUBBAR_BG, activeforeground="#FFFFFF",
        font=(FONT_UI, 9, "bold"), highlightthickness=0, bd=0, cursor="hand2"
    )
    rb_manual.pack(side="left")
    lbl_tag_manual = tk.Label(top_manual, text="DEFAULT / CM", fg=C_TEXT_MUTED, bg=C_SUBBAR_BG, font=(FONT_MONO, 8, "bold"), cursor="hand2")
    lbl_tag_manual.pack(side="right")
    lbl_sub_manual = tk.Label(
        opt_row_manual, text=f"锁定默认 {fallback_cm:.1f} cm，支持随时手动微调或直接覆盖场景距离",
        fg=C_TEXT_MUTED, bg=C_SUBBAR_BG, font=(FONT_UI, 8), anchor="w", cursor="hand2"
    )
    lbl_sub_manual.pack(fill="x", pady=(2, 0), padx=(20, 0))

    for w in (opt_row_auto, top_auto, lbl_tag_auto, lbl_sub_auto):
        w.bind("<Button-1>", lambda e: mode_var.set("auto"))
    for w in (opt_row_manual, top_manual, lbl_tag_manual, lbl_sub_manual):
        w.bind("<Button-1>", lambda e: mode_var.set("manual"))

    def _sync_mode_visuals(*args):
        if mode_var.get() == "auto":
            opt_row_auto.config(bg="#112421", highlightbackground=C_ACCENT_GREEN, highlightcolor=C_ACCENT_GREEN)
            top_auto.config(bg="#112421")
            rb_auto.config(bg="#112421", fg="#FFFFFF", activebackground="#112421")
            lbl_tag_auto.config(bg="#112421", fg="#34D399", text="● 当前启用")
            lbl_sub_auto.config(bg="#112421", fg="#A7F3D0")

            opt_row_manual.config(bg=C_SUBBAR_BG, highlightbackground="#222834", highlightcolor="#222834")
            top_manual.config(bg=C_SUBBAR_BG)
            rb_manual.config(bg=C_SUBBAR_BG, fg=C_TEXT_SUB, activebackground=C_SUBBAR_BG)
            lbl_tag_manual.config(bg=C_SUBBAR_BG, fg=C_TEXT_MUTED, text="DEFAULT / CM")
            lbl_sub_manual.config(bg=C_SUBBAR_BG, fg=C_TEXT_MUTED)
        else:
            opt_row_manual.config(bg=C_ACTIVE_ROW_BG, highlightbackground=C_ACCENT_BLUE, highlightcolor=C_ACCENT_BLUE)
            top_manual.config(bg=C_ACTIVE_ROW_BG)
            rb_manual.config(bg=C_ACTIVE_ROW_BG, fg="#FFFFFF", activebackground=C_ACTIVE_ROW_BG)
            lbl_tag_manual.config(bg=C_ACTIVE_ROW_BG, fg=C_ACCENT_CYAN, text="● 当前启用")
            lbl_sub_manual.config(bg=C_ACTIVE_ROW_BG, fg="#BAE6FD")

            opt_row_auto.config(bg=C_SUBBAR_BG, highlightbackground="#222834", highlightcolor="#222834")
            top_auto.config(bg=C_SUBBAR_BG)
            rb_auto.config(bg=C_SUBBAR_BG, fg=C_TEXT_SUB, activebackground=C_SUBBAR_BG)
            lbl_tag_auto.config(bg=C_SUBBAR_BG, fg=C_TEXT_MUTED, text="DEPTH PRO")
            lbl_sub_auto.config(bg=C_SUBBAR_BG, fg=C_TEXT_MUTED)

    mode_var.trace_add("write", _sync_mode_visuals)
    _sync_mode_visuals()

    param_strip = tk.Frame(
        body_mode, bg=C_SUBBAR_BG,
        highlightbackground="#222834", highlightcolor="#222834", highlightthickness=1,
        padx=12, pady=7
    )
    param_strip.pack(fill="x")

    p_row1 = tk.Frame(param_strip, bg=C_SUBBAR_BG)
    p_row1.pack(fill="x")

    mb_frame_preset, menu_frame_preset, _ = _create_plate_slate_dropdown_button(
        p_row1, "快速选帧 ▾", win, style="secondary", padx=9, pady=2,
        before_open_cb=lambda: _populate_frame_preset_menu()
    )
    mb_frame_preset.pack(side="right", padx=(4, 0))

    ent_off = tk.Entry(
        p_row1, textvariable=frame_off_var, width=6, bg=C_INPUT_BG, fg=C_TEXT_MAIN,
        insertbackground="#FFFFFF", relief="flat",
        highlightbackground=C_INPUT_BORDER, highlightcolor=C_ACCENT_BLUE, highlightthickness=1,
        font=(FONT_MONO, 9, "bold")
    )
    ent_off.pack(side="right", padx=(6, 4), ipady=3)
    tk.Label(p_row1, text="测距参考帧偏移:", fg=C_TEXT_SUB, bg=C_SUBBAR_BG, font=(FONT_UI, 8, "bold")).pack(side="right")

    tk.Label(p_row1, text="METRIC", fg=C_ACCENT_CYAN, bg="#0A121E", font=(FONT_MONO, 7, "bold"), padx=5, pady=1).pack(side="left", padx=(0, 6))
    tk.Label(p_row1, text="底板距离 (cm):", fg=C_TEXT_MAIN, bg=C_SUBBAR_BG, font=(FONT_UI, 9, "bold")).pack(side="left")
    ent_dist = tk.Entry(
        p_row1, textvariable=dist_cm_var, width=11, bg=C_INPUT_BG, fg=C_ACCENT_CYAN,
        insertbackground="#FFFFFF", relief="flat",
        highlightbackground=C_INPUT_BORDER, highlightcolor=C_ACCENT_BLUE, highlightthickness=1,
        font=(FONT_MONO, 9, "bold")
    )
    ent_dist.pack(side="left", padx=(8, 8), ipady=3)
    tk.Label(p_row1, text=f"(默认 {fallback_cm:.1f} cm，AI 测距后自动更新，也可手动输入微调)", fg=C_TEXT_MUTED, bg=C_SUBBAR_BG, font=(FONT_UI, 8)).pack(side="left")

    tk.Frame(param_strip, bg="#1E2430", height=1).pack(fill="x", pady=(6, 5))

    p_row2 = tk.Frame(param_strip, bg=C_SUBBAR_BG)
    p_row2.pack(fill="x")

    tk.Checkbutton(
        p_row2, text="启用前景人物主体识别 (自动过滤远山/天空背景干扰)",
        variable=auto_seg_var, fg=C_TEXT_SUB, bg=C_SUBBAR_BG, selectcolor=C_INPUT_BG,
        activebackground=C_SUBBAR_BG, activeforeground=C_TEXT_MAIN,
        font=(FONT_UI, 8), highlightthickness=0, bd=0, cursor="hand2"
    ).pack(side="left")
    tk.Label(
        p_row2, text="ⓘ 测距完成后自动更新距离框并实时对齐当前场景 ImagePlate 深度",
        fg=C_TEXT_MUTED, bg=C_SUBBAR_BG, font=(FONT_UI, 8)
    ).pack(side="right")

    card_raw = tk.Frame(
        win, bg=C_CARD_BG,
        highlightbackground=C_CARD_BORDER, highlightcolor=C_CARD_BORDER, highlightthickness=1
    )
    card_raw.pack(side="top", fill="x", padx=14, pady=4)

    hdr_raw = _create_section_header(
        card_raw, "02", "未抠像源片目录与多版本联动 (UNKEYED RAW PLATE & VERSIONS)",
        subtitle_en="", bar_color=C_ACCENT_GREEN
    )
    badge_ver = tk.Label(hdr_raw, text="● 待打开母版序列", fg=C_TEXT_MUTED, bg=C_CARD_HEADER, font=(FONT_UI, 8, "bold"))
    badge_ver.pack(side="right")

    grid_raw = tk.Frame(card_raw, bg=C_CARD_BG, padx=14, pady=8)
    grid_raw.pack(fill="x")
    grid_raw.columnconfigure(1, weight=1)

    t_r0 = tk.Frame(grid_raw, bg=C_CARD_BG)
    t_r0.grid(row=0, column=0, sticky="w", padx=(2, 8), pady=4)
    tk.Label(t_r0, text="RAW ROOT", fg=C_ACCENT_CYAN, bg="#0D1016", font=(FONT_MONO, 7, "bold"), padx=4, pady=1).pack(side="left", padx=(0, 6))
    tk.Label(t_r0, text="项目源片根目录:", fg=C_TEXT_MAIN, bg=C_CARD_BG, font=(FONT_UI, 9, "bold")).pack(side="left")

    ent_raw_root = tk.Entry(
        grid_raw, textvariable=raw_root_var, bg=C_INPUT_BG, fg=C_TEXT_MAIN,
        insertbackground="#FFFFFF", relief="flat",
        highlightbackground=C_INPUT_BORDER, highlightcolor=C_ACCENT_BLUE, highlightthickness=1,
        font=(FONT_MONO, 9)
    )
    ent_raw_root.grid(row=0, column=1, sticky="ew", padx=6, pady=4, ipady=3)

    btns_r0 = tk.Frame(grid_raw, bg=C_CARD_BG)
    btns_r0.grid(row=0, column=2, sticky="e", padx=(2, 2), pady=4)

    btn_auto_root = tk.Button(
        btns_r0, text="⚡ 自动推断", command=lambda: _on_auto_infer_raw_root(),
        bg=C_BTN_DARK, fg=C_ACCENT_CYAN, activebackground=C_BTN_HOVER, activeforeground="#FFFFFF",
        relief="flat", bd=0, font=(FONT_UI, 8, "bold"), padx=9, pady=3, cursor="hand2"
    )
    btn_auto_root.pack(side="left", padx=(0, 4))
    _bind_hover(btn_auto_root, C_BTN_DARK, C_BTN_HOVER)

    btn_br_root = tk.Button(
        btns_r0, text="浏览目录...", command=lambda: _browse_raw_root(),
        bg=C_BTN_DARK, fg=C_TEXT_MAIN, activebackground=C_BTN_HOVER, activeforeground="#FFFFFF",
        relief="flat", bd=0, font=(FONT_UI, 8), padx=10, pady=3, cursor="hand2"
    )
    btn_br_root.pack(side="left", padx=(0, 4))
    _bind_hover(btn_br_root, C_BTN_DARK, C_BTN_HOVER)

    btn_clr_root = tk.Button(
        btns_r0, text="清空", command=lambda: _clear_raw_root(),
        bg=C_BTN_DARK, fg=C_TEXT_SUB, activebackground=C_BTN_HOVER, activeforeground=C_ACCENT_RED,
        relief="flat", bd=0, font=(FONT_UI, 8), padx=8, pady=3, cursor="hand2"
    )
    btn_clr_root.pack(side="left")
    _bind_hover(btn_clr_root, C_BTN_DARK, C_BTN_HOVER, C_TEXT_SUB, C_ACCENT_RED)

    t_r1 = tk.Frame(grid_raw, bg=C_CARD_BG)
    t_r1.grid(row=1, column=0, sticky="w", padx=(2, 8), pady=4)
    tk.Label(t_r1, text="SHOT RAW", fg=C_ACCENT_GREEN, bg="#0D1016", font=(FONT_MONO, 7, "bold"), padx=4, pady=1).pack(side="left", padx=(0, 6))
    tk.Label(t_r1, text="当前镜头源片:", fg=C_TEXT_MAIN, bg=C_CARD_BG, font=(FONT_UI, 9, "bold")).pack(side="left")

    ent_cur_shot = tk.Entry(
        grid_raw, textvariable=cur_shot_raw_var, bg=C_INPUT_BG, fg=C_ACCENT_CYAN,
        insertbackground="#FFFFFF", relief="flat",
        highlightbackground=C_INPUT_BORDER, highlightcolor=C_ACCENT_BLUE, highlightthickness=1,
        font=(FONT_MONO, 9)
    )
    ent_cur_shot.grid(row=1, column=1, sticky="ew", padx=6, pady=4, ipady=3)

    btn_br_shot = tk.Button(
        grid_raw, text="单独指定...", command=lambda: _browse_single_shot_raw(),
        bg=C_BTN_DARK, fg=C_TEXT_MAIN, activebackground=C_BTN_HOVER, activeforeground="#FFFFFF",
        relief="flat", bd=0, font=(FONT_UI, 8), padx=12, pady=3, cursor="hand2"
    )
    btn_br_shot.grid(row=1, column=2, sticky="e", padx=(2, 2), pady=4)
    _bind_hover(btn_br_shot, C_BTN_DARK, C_BTN_HOVER)

    t_r2 = tk.Frame(grid_raw, bg=C_CARD_BG)
    t_r2.grid(row=2, column=0, sticky="w", padx=(2, 8), pady=(4, 2))
    tk.Label(t_r2, text="VERSION ", fg=C_ACCENT_AMBER, bg="#0D1016", font=(FONT_MONO, 7, "bold"), padx=4, pady=1).pack(side="left", padx=(0, 6))
    tk.Label(t_r2, text="源片版本选择:", fg=C_TEXT_MAIN, bg=C_CARD_BG, font=(FONT_UI, 9, "bold")).pack(side="left")

    ver_row_right = tk.Frame(grid_raw, bg=C_CARD_BG)
    ver_row_right.grid(row=2, column=1, columnspan=2, sticky="ew", padx=6, pady=(4, 2))

    mb_ver, menu_ver, lbl_ver_btn_text = _create_plate_slate_dropdown_button(
        ver_row_right, "待打开母版序列 ▾", win, style="primary", padx=12, pady=3
    )
    mb_ver.pack(side="left", padx=(0, 12))

    tk.Label(
        ver_row_right,
        text="说明：自动扫描当前镜头下 v001~v006 等未抠像版本并锁定最新版；若存在运动模糊可下拉切旧版对比测距",
        fg=C_TEXT_MUTED, bg=C_CARD_BG, font=(FONT_UI, 8), anchor="w", justify="left", wraplength=620,
    ).pack(side="left", fill="x", expand=True)

    card_env = tk.Frame(
        win, bg=C_CARD_BG,
        highlightbackground=C_CARD_BORDER, highlightcolor=C_CARD_BORDER, highlightthickness=1
    )
    card_env.pack(side="top", fill="x", padx=14, pady=4)

    hdr_env = _create_section_header(
        card_env, "03", "DEPTH PRO 算力引擎环境 (OPTIONAL ENGINE — 无环境自动回退默认距离)",
        subtitle_en="", bar_color=C_ACCENT_AMBER
    )
    env_status_lbl = tk.Label(
        hdr_env,
        text="● 引擎已就绪 (推理后自动释放)" if saved_py_fast else "● 检测中...",
        fg=C_ACCENT_GREEN if saved_py_fast else C_TEXT_MUTED,
        bg=C_CARD_HEADER,
        font=(FONT_UI, 8, "bold")
    )
    env_status_lbl.pack(side="right")

    grid_env = tk.Frame(card_env, bg=C_CARD_BG, padx=14, pady=8)
    grid_env.pack(fill="x")
    grid_env.columnconfigure(1, weight=1)

    env_rows_spec = [
        ("PYTHON",  "Python.exe 路径:", py_exe_var, C_TEXT_MAIN, lambda: _browse_py()),
        ("WEIGHTS", "权重 (.pt) 路径:", ckpt_var, C_TEXT_SUB, lambda: _browse_ckpt()),
    ]
    for r_i, (tag_s, lbl_s, s_var, fg_c, browse_cb) in enumerate(env_rows_spec):
        t_cell = tk.Frame(grid_env, bg=C_CARD_BG)
        t_cell.grid(row=r_i, column=0, sticky="w", padx=(2, 8), pady=3)
        tk.Label(t_cell, text=f"{tag_s:^8}", fg=C_ACCENT_CYAN, bg="#0D1016", font=(FONT_MONO, 7, "bold"), padx=4, pady=1).pack(side="left", padx=(0, 6))
        tk.Label(t_cell, text=lbl_s, fg=C_TEXT_MAIN, bg=C_CARD_BG, font=(FONT_UI, 9, "bold")).pack(side="left")

        tk.Entry(
            grid_env, textvariable=s_var, bg=C_INPUT_BG, fg=fg_c,
            insertbackground="#FFFFFF", relief="flat",
            highlightbackground=C_INPUT_BORDER, highlightcolor=C_ACCENT_BLUE, highlightthickness=1,
            font=(FONT_MONO, 9)
        ).grid(row=r_i, column=1, sticky="ew", padx=6, pady=3, ipady=3)

        btn_br = tk.Button(
            grid_env, text="选择文件...", command=browse_cb,
            bg=C_BTN_DARK, fg=C_TEXT_MAIN, activebackground=C_BTN_HOVER, activeforeground="#FFFFFF",
            relief="flat", bd=0, font=(FONT_UI, 8), padx=12, pady=3, cursor="hand2"
        )
        btn_br.grid(row=r_i, column=2, sticky="e", padx=(2, 2), pady=3)
        _bind_hover(btn_br, C_BTN_DARK, C_BTN_HOVER)

    card_log = tk.Frame(
        win, bg=C_CARD_BG,
        highlightbackground=C_CARD_BORDER, highlightcolor=C_CARD_BORDER, highlightthickness=1
    )
    card_log.pack(side="top", fill="both", expand=True, padx=14, pady=4)

    hdr_log = _create_section_header(
        card_log, "04", "测距状态与实时输出结果 (TELEMETRY & RESULT LOG)",
        subtitle_en="", bar_color=C_ACCENT_CYAN
    )
    badge_log_status = tk.Label(hdr_log, text="● READY", fg=C_ACCENT_GREEN, bg=C_CARD_HEADER, font=(FONT_MONO, 8, "bold"))
    badge_log_status.pack(side="right")

    lbl_vram_pill = tk.Label(
        hdr_log, text="● 显存占用: 待命 (0 MB)", fg=C_TEXT_MUTED, bg=C_CARD_HEADER, font=(FONT_UI, 8, "bold")
    )
    lbl_vram_pill.pack(side="right", padx=(0, 12))

    body_log = tk.Frame(card_log, bg=C_CARD_BG, padx=14, pady=7)
    body_log.pack(fill="both", expand=True)

    prog_panel = tk.Frame(body_log, bg=C_CARD_BG)
    prog_panel.pack(fill="x", pady=(0, 6))

    prog_meta_row = tk.Frame(prog_panel, bg=C_CARD_BG)
    prog_meta_row.pack(fill="x", pady=(0, 4))

    lbl_prog_stage = tk.Label(
        prog_meta_row, text="● 待命 · 等待下发测距指令", fg=C_TEXT_SUB, bg=C_CARD_BG,
        font=(FONT_UI, 8, "bold"), anchor="w"
    )
    lbl_prog_stage.pack(side="left", fill="x", expand=True)

    lbl_prog_elapsed = tk.Label(
        prog_meta_row, text="耗时 0.0s", fg=C_TEXT_MUTED, bg=C_CARD_BG, font=(FONT_MONO, 8)
    )
    lbl_prog_elapsed.pack(side="right", padx=(8, 0))

    lbl_prog_pct = tk.Label(
        prog_meta_row, text="  0%", fg=C_ACCENT_CYAN, bg=C_CARD_BG, font=(FONT_MONO, 9, "bold")
    )
    lbl_prog_pct.pack(side="right")

    prog_track = tk.Frame(
        prog_panel, bg="#111622", height=6,
        highlightbackground="#222938", highlightcolor="#222938", highlightthickness=1
    )
    prog_track.pack(fill="x")
    prog_track.pack_propagate(False)
    prog_fill = tk.Frame(prog_track, bg=C_ACCENT_BLUE, height=6)
    prog_fill.place(x=0, y=0, relwidth=0.0, relheight=1.0)

    txt_log = tk.Text(
        body_log, height=5, bg=C_INPUT_BG, fg=C_ACCENT_CYAN,
        relief="flat", bd=0, highlightbackground=C_INPUT_BORDER, highlightcolor=C_ACCENT_BLUE, highlightthickness=1,
        font=(FONT_UI, 9), wrap="word", padx=10, pady=6
    )
    txt_log.pack(fill="both", expand=True)

    _last_appended_log_line = [""]

    def _set_progress_ui(pct_val, stage_txt, elapsed_sec=0.0, bar_color=C_ACCENT_BLUE, vram_txt=None, vram_color=None):
        try:
            ratio = max(0.0, min(1.0, float(pct_val) / 100.0))
            prog_fill.config(bg=bar_color)
            prog_fill.place(x=0, y=0, relwidth=ratio, relheight=1.0)
            lbl_prog_pct.config(text=f"{int(round(ratio * 100.0)):3d}%", fg=bar_color if ratio > 0 else C_TEXT_MUTED)
            lbl_prog_elapsed.config(text=f"耗时 {float(elapsed_sec):.1f}s")
            if stage_txt:
                lbl_prog_stage.config(text=stage_txt, fg=C_TEXT_MAIN if ratio > 0 else C_TEXT_SUB)
            if vram_txt is not None:
                lbl_vram_pill.config(text=vram_txt, fg=vram_color or C_TEXT_SUB)
        except Exception:
            pass

    def _append_log_line(line_text, fg_color=C_ACCENT_CYAN, reset=False):
        try:
            if not reset and line_text == _last_appended_log_line[0]:
                return
            _last_appended_log_line[0] = line_text
            txt_log.config(state="normal", fg=fg_color)
            if reset:
                txt_log.delete("1.0", "end")
                txt_log.insert("1.0", line_text)
            else:
                cur_txt = txt_log.get("1.0", "end-1c")
                prefix = "\n" if cur_txt.strip() else ""
                txt_log.insert("end", prefix + line_text)
            txt_log.see("end")
            txt_log.config(state="disabled")
        except Exception:
            pass

    def _set_log(msg_text, fg_color=C_ACCENT_CYAN, pill_text="● READY", pill_color=C_ACCENT_GREEN):
        try:
            _last_appended_log_line[0] = ""
            txt_log.config(state="normal", fg=fg_color)
            txt_log.delete("1.0", "end")
            txt_log.insert("1.0", msg_text)
            txt_log.see("end")
            txt_log.config(state="disabled")
            badge_log_status.config(text=pill_text, fg=pill_color)
            if not _ASYNC_PLATE_JOBS and pill_text in ("● READY", "● CLEARED", "● APPLIED", "● SAVED", "● DEFAULT"):
                _set_progress_ui(0, "● 待命 · 等待下发测距指令", 0.0, C_ACCENT_BLUE, "● 显存占用: 待命 (0 MB)", C_TEXT_MUTED)
        except Exception:
            pass

    if init_plate_label:
        cur_state_desc = f"默认距离 {cur_dist_cm:.1f} cm" if abs(cur_dist_cm - fallback_cm) < 0.1 else f"{cur_dist_cm:.1f} cm ({cur_dist_cm / 100.0:.2f}m)"
        init_msg = (
            f"已就绪 · 当前底板 {init_plate_label} 处于 [{cur_state_desc}]。\n"
            f"点击下方绿色按钮将读取【未抠像源片】测算人物深度，成功后自动将结果填入距离框与主面板。"
        )
    else:
        init_msg = (
            f"已就绪 · 当前 UE 未打开任何母版镜头序列（默认底板距离 {fallback_cm:.1f} cm）。\n"
            f"请在 UE Sequencer 中打开母版序列，或使用顶部【选择母版镜头 ▾】/【拾取UE选中序列】。"
        )
    _set_log(init_msg, C_ACCENT_CYAN, "● READY", C_ACCENT_GREEN)

    selected_ver_holder = {"ver": ""}
    manual_shot_override = {"active": False}
    last_polled_sig = [("", "", fallback_cm)]
    _last_polled_seq_pkg = [init_seq_obj.get_path_name().split('.')[0] if pipe._is_uobject_valid(init_seq_obj) else ""]
    _seq_confirmed_open_in_ue = [bool(pipe._is_uobject_valid(init_seq_obj))]

    def _set_ver_button_label(txt):
        if lbl_ver_btn_text:
            lbl_ver_btn_text.config(text=txt)

    def _populate_frame_preset_menu():
        menu_frame_preset.delete(0, "end")
        menu_frame_preset.add_command(label="  0  (序列首帧)", command=lambda: frame_off_var.set("0"))
        cur_d = cur_shot_raw_var.get().strip()
        total_imgs = 0
        if cur_d and ue_helpers.is_dir_accessible_fast(cur_d, timeout_sec=0.5):
            valid_exts = ('.jpg', '.jpeg', '.png', '.tif', '.tiff', '.tga', '.exr', '.dpx')
            try:
                with os.scandir(cur_d) as it:
                    total_imgs = sum(1 for entry in it if entry.is_file() and entry.name.lower().endswith(valid_exts))
            except Exception:
                total_imgs = 0
        if total_imgs > 2:
            mid_idx = total_imgs // 2
            end_idx = total_imgs - 1
            menu_frame_preset.add_command(label=f"  {mid_idx}  (序列中间帧 / 共{total_imgs}帧)", command=lambda v=str(mid_idx): frame_off_var.set(v))
            menu_frame_preset.add_command(label=f"  {end_idx}  (序列末帧 / 第{total_imgs}帧)", command=lambda v=str(end_idx): frame_off_var.set(v))
        else:
            menu_frame_preset.add_command(label="  10  (第 11 帧)", command=lambda: frame_off_var.set("10"))
            menu_frame_preset.add_command(label="  20  (第 21 帧)", command=lambda: frame_off_var.set("20"))

    def _on_select_version_item(ver_raw, ver_lbl, ver_dir):
        selected_ver_holder["ver"] = ver_raw
        _set_ver_button_label(ver_lbl)
        cur_shot_raw_var.set(ver_dir)
        if shot_key_hint:
            cfg = pipe.load_config()
            cfg.setdefault("shot_raw_version_map", {})[shot_key_hint] = ver_raw
            cfg.setdefault("shot_raw_dir_map", {})[shot_key_hint] = ver_dir
            pipe.save_config(cfg)

    def _load_seq_asset_compat(pkg_p):
        if not pkg_p:
            return None
        try:
            ed_sub = unreal.get_editor_subsystem(unreal.EditorAssetSubsystem)
            if ed_sub and ed_sub.does_asset_exist(pkg_p):
                return ed_sub.load_asset(pkg_p)
        except Exception:
            pass
        try:
            if hasattr(unreal, "EditorAssetLibrary") and hasattr(unreal.EditorAssetLibrary, "does_asset_exist"):
                if unreal.EditorAssetLibrary.does_asset_exist(pkg_p):
                    return unreal.EditorAssetLibrary.load_asset(pkg_p)
        except Exception:
            pass
        return None

    def _is_seq_like(obj):
        if not pipe._is_uobject_valid(obj):
            return False
        if hasattr(unreal, "LevelSequence") and isinstance(obj, unreal.LevelSequence):
            return True
        return hasattr(obj, "get_playback_start") and hasattr(obj, "get_bindings")

    def _select_and_open_seq_by_path(seq_pkg_path):
        """
        与 LiangLiangUERenderLayer.py 100% 一致的镜头切换逻辑：
        加载并在编辑器中直接打开对应的 LevelSequence，然后刷新面板状态！
        """
        nonlocal ep_hint, shot_hint, shot_key_hint
        seq_obj = _load_seq_asset_compat(seq_pkg_path)
        if _is_seq_like(seq_obj):
            try:
                unreal.LevelSequenceEditorBlueprintLibrary.open_level_sequence(seq_obj)
            except Exception as e:
                print(f"[CamWorkflow] 打开序列提示: {e}")
            ep_parsed, shot_parsed = pipe.parse_ep_and_shot_from_seq(seq_obj)
            manual_shot_override["active"] = True
            ep_hint = ep_parsed.upper()
            shot_hint = str(shot_parsed)
            shot_key_hint = f"{ep_hint}_{shot_hint}"
            active_seq_name_ref[0] = seq_obj.get_name()
            _last_polled_seq_pkg[0] = seq_obj.get_path_name().split('.')[0]
            _seq_confirmed_open_in_ue[0] = pipe._is_uobject_valid(ue_helpers.get_open_level_sequence_in_editor())
            _refresh_shot_and_versions(manual_override_shot=True)

    def _pick_ue_selected_sequence():
        """与 LiangLiangUERenderLayer.py 一致的【拾取UE选中序列】逻辑"""
        nonlocal ep_hint, shot_hint, shot_key_hint
        cand_seq = ue_helpers.get_open_level_sequence_in_editor()
        if not pipe._is_uobject_valid(cand_seq):
            cand_seq = None
        if not cand_seq:
            try:
                for asset in (unreal.EditorUtilityLibrary.get_selected_assets() or []):
                    if _is_seq_like(asset):
                        cand_seq = asset
                        break
            except Exception:
                pass
        if pipe._is_uobject_valid(cand_seq):
            _select_and_open_seq_by_path(cand_seq.get_path_name().split('.')[0])
        else:
            manual_shot_override["active"] = False
            ep_hint = ""
            shot_hint = ""
            shot_key_hint = ""
            active_seq_name_ref[0] = ""
            _last_polled_seq_pkg[0] = ""
            _seq_confirmed_open_in_ue[0] = False
            _refresh_shot_and_versions(manual_override_shot=False)

    def _populate_shot_switch_menu():
        """与 LiangLiangUERenderLayer.py 100% 一致的下拉菜单构建与前缀过滤"""
        menu_shot_switch.delete(0, "end")
        pipe.prune_deleted_ghost_shots_from_config()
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
                menu_shot_switch.add_command(
                    label=f"  [筛选前缀 '{raw_flt}' : 共匹配 {len(filtered_items)} / {len(master_items)} 个镜头]",
                    state="disabled"
                )
                menu_shot_switch.add_separator()
            for short_name, pkg_p in filtered_items:
                is_cur = (pkg_p == _last_polled_seq_pkg[0])
                mark = "✓ " if is_cur else "  "
                menu_shot_switch.add_command(
                    label=f"{mark}{short_name}",
                    command=lambda p=pkg_p: _select_and_open_seq_by_path(p)
                )
        else:
            if flt_low:
                menu_shot_switch.add_command(label=f"  (未找到匹配前缀 '{raw_flt}' 的母版序列)", state="disabled")
                menu_shot_switch.add_separator()
                menu_shot_switch.add_command(label="  ✖ 清空筛选前缀并显示全部镜头", command=lambda: seq_filter_var.set(""))
            else:
                menu_shot_switch.add_command(label="  (工程中暂未找到母版主镜头序列)", state="disabled")

    _raw_scan_token = [0]

    def _apply_raw_scan_result(ep_snap, shot_snap, root_in_snap, resolved_dir, used_ver, ver_items):
        if not win.winfo_exists():
            return
        menu_ver.delete(0, "end")
        cur_shot_raw_var.set(resolved_dir or "")

        if ver_items:
            matched_lbl = ""
            matched_raw = ""
            for idx, item in enumerate(ver_items):
                fc = item.get("frame_count", 0)
                fc_str = f" · {fc}帧" if fc > 0 else ""
                base_v = "默认目录" if item["version"] == "default" else item["version"]
                lbl = f"{base_v} (最新{fc_str})" if idx == 0 else f"{base_v}{fc_str}"
                v_raw = item["version"]
                v_dir = item["dir"]
                menu_ver.add_command(
                    label=f"  {lbl}",
                    command=lambda vr=v_raw, vl=lbl, vd=v_dir: _on_select_version_item(vr, vl, vd)
                )
                if used_ver and v_raw == used_ver.lower():
                    matched_lbl = lbl
                    matched_raw = v_raw
                    cur_shot_raw_var.set(v_dir)
            if not matched_lbl:
                fc0 = ver_items[0].get("frame_count", 0)
                fc0_str = f" · {fc0}帧" if fc0 > 0 else ""
                base_v0 = "默认目录" if ver_items[0]["version"] == "default" else ver_items[0]["version"]
                matched_lbl = f"{base_v0} (最新{fc0_str})"
                matched_raw = ver_items[0]["version"]
            menu_ver.add_separator()
            menu_ver.add_command(label="  🔄 重新扫描版本目录", command=lambda: _refresh_shot_and_versions(manual_override_shot=manual_shot_override["active"], force_rescan=True))
            menu_ver.add_command(label="  📂 单独指定此镜头其他源片目录...", command=lambda: _browse_single_shot_raw())
            selected_ver_holder["ver"] = matched_raw
            _set_ver_button_label(matched_lbl)
            badge_ver.config(text=f"● {ep_snap} {shot_snap} · 共 {len(ver_items)} 个版本", fg=C_ACCENT_GREEN)
        else:
            selected_ver_holder["ver"] = ""
            if resolved_dir and used_ver == "custom":
                menu_ver.add_command(label="  ✓ 已单独指定此镜头源片目录", state="disabled")
                menu_ver.add_separator()
                menu_ver.add_command(label="  📂 重新指定此镜头源片目录...", command=lambda: _browse_single_shot_raw())
                menu_ver.add_command(label="  📂 设置全局「项目源片根目录」...", command=lambda: _browse_raw_root())
                _set_ver_button_label("已单独指定目录")
                badge_ver.config(text=f"● {ep_snap} {shot_snap} · 单镜头指定", fg=C_ACCENT_CYAN)
            elif not root_in_snap:
                menu_ver.add_command(label="  📂 第一步：浏览并设置「项目源片根目录」...", command=lambda: _browse_raw_root())
                menu_ver.add_command(label="  ⚡ 尝试从相机路径自动推断源片根目录", command=lambda: _on_auto_infer_raw_root())
                menu_ver.add_separator()
                menu_ver.add_command(label="  📂 仅为此镜头单独指定源片目录...", command=lambda: _browse_single_shot_raw())
                _set_ver_button_label("未设源片根目录")
                badge_ver.config(text="● 未设项目源片根目录", fg=C_ACCENT_AMBER)
            else:
                menu_ver.add_command(label=f"  (根目录下未找到 {ep_snap}/{shot_snap}/vXXX)", state="disabled")
                menu_ver.add_separator()
                menu_ver.add_command(label="  🔄 重新扫描版本目录", command=lambda: _refresh_shot_and_versions(manual_override_shot=manual_shot_override["active"], force_rescan=True))
                menu_ver.add_command(label="  📂 重新选择项目源片根目录...", command=lambda: _browse_raw_root())
                menu_ver.add_command(label="  📂 单独指定当前镜头源片目录...", command=lambda: _browse_single_shot_raw())
                _set_ver_button_label("未检测到版本")
                badge_ver.config(text="● 未找到对应版本", fg=C_ACCENT_AMBER)

    def _refresh_shot_and_versions(preferred_ver="", manual_override_shot=False, explicit_ep="", explicit_shot="", force_rescan=False):
        nonlocal ep_hint, shot_hint, shot_key_hint
        if getattr(sys, "_LL_IS_EXECUTING_WORKFLOW", False) or getattr(sys, "_LL_IS_EXECUTING_ACTION", False):
            return

        if explicit_ep and explicit_shot:
            manual_shot_override["active"] = True
            ep_hint = explicit_ep.upper()
            shot_hint = str(explicit_shot)
            shot_key_hint = f"{ep_hint}_{shot_hint}"
            active_seq_name_ref[0] = f"{ep_hint.lower()}_cam{shot_hint}"
        elif not manual_override_shot:
            manual_shot_override["active"] = False
            ep_hint, shot_hint, _, _, cur_seq_now = pipe.get_active_shot_context(require_open_sequence=True)
            shot_key_hint = f"{ep_hint}_{shot_hint}".upper() if ep_hint and shot_hint else ""
            active_seq_name_ref[0] = cur_seq_now.get_name() if pipe._is_uobject_valid(cur_seq_now) else ""
            _last_polled_seq_pkg[0] = cur_seq_now.get_path_name().split('.')[0] if pipe._is_uobject_valid(cur_seq_now) else ""
            _seq_confirmed_open_in_ue[0] = pipe._is_uobject_valid(cur_seq_now)

        root_in = raw_root_var.get().strip()
        if root_in:
            b_root, s_path, p_ver = pipe.normalize_raw_plate_location(root_in)
            cur_saved = pipe.get_distance_settings()
            if not s_path:
                s_path = cur_saved.get("raw_plate_subpath", "")
            if cur_saved.get("raw_plate_base_root") != b_root or cur_saved.get("raw_plate_subpath") != s_path:
                pipe.save_distance_settings({
                    "raw_plate_base_root": b_root,
                    "raw_plate_subpath": s_path,
                })
            if not preferred_ver and p_ver:
                preferred_ver = p_ver
        else:
            cur_saved = pipe.get_distance_settings()
            if cur_saved.get("raw_plate_base_root") or cur_saved.get("raw_plate_dir_override"):
                pipe.save_distance_settings({
                    "raw_plate_base_root": "",
                    "raw_plate_dir_override": "",
                })

        if not ep_hint or not shot_hint:
            _raw_scan_token[0] += 1
            active_seq_name_ref[0] = ""
            menu_ver.delete(0, "end")
            cur_shot_raw_var.set("")
            selected_ver_holder["ver"] = ""
            if not root_in:
                menu_ver.add_command(label="  📂 第一步：浏览并设置「项目源片根目录」...", command=lambda: _browse_raw_root())
                menu_ver.add_command(label="  ⚡ 从历史相机路径自动推断「项目源片根目录」", command=lambda: _on_auto_infer_raw_root())
                menu_ver.add_separator()
            menu_ver.add_command(label="  (请先在 UE Sequencer 打开序列或从顶部选择母版镜头)", state="disabled")
            _set_ver_button_label("待打开母版序列")
            badge_ver.config(text="● 待打开母版序列", fg=C_TEXT_MUTED)
            dist_cm_var.set(f"{fallback_cm:.1f}")
            _update_ctx_badges("", fallback_cm)
            if last_polled_sig[0][0] or last_polled_sig[0][1]:
                _set_log(
                    f"已同步 · UE 当前未打开任何母版镜头序列（默认底板距离 {fallback_cm:.1f} cm）。\n"
                    f"请在 UE Sequencer 打开对应序列，或使用顶部【选择母版镜头 ▾】/【拾取UE选中序列】。",
                    C_ACCENT_CYAN, "● READY", C_ACCENT_GREEN,
                )
            last_polled_sig[0] = ("", "", fallback_cm)
            return

        # 立即更新场景底板距离和下拉，不等待网络盘目录扫描
        _, p_fresh = pipe.find_scene_camera_and_plate(shot_hint)
        p_lbl = ""
        d_now = fallback_cm
        if pipe._is_actor_valid(p_fresh):
            d_now = pipe.get_image_plate_distance_cm(p_fresh, fallback_cm)
            try:
                p_lbl = p_fresh.get_actor_label()
            except Exception:
                p_lbl = f"ImagePlate_{shot_hint}"
        elif shot_key_hint:
            saved_shot_d = pipe.load_config().get("shot_plate_distance_map", {}).get(shot_key_hint)
            if saved_shot_d is not None:
                d_now = float(saved_shot_d)

        dist_cm_var.set(f"{d_now:.1f}")
        _update_ctx_badges(p_lbl, d_now)
        last_polled_sig[0] = (ep_hint, shot_hint, round(d_now, 1))

        # 后台线程扫描网盘源片版本，主线程 0 冻结
        _raw_scan_token[0] += 1
        my_tok = _raw_scan_token[0]
        ep_snap, shot_snap, pref_snap, root_snap = ep_hint, shot_hint, preferred_ver, root_in
        badge_ver.config(text=f"● {ep_snap} {shot_snap} · 扫描版本中...", fg=C_ACCENT_CYAN)
        _set_ver_button_label("扫描版本中...")

        def _bg_raw_scan():
            resolved_dir, used_ver, ver_items = pipe.sync_shot_raw_plate_dir(
                ep=ep_snap, shot=shot_snap, preferred_version=pref_snap, force_rescan=force_rescan
            )

            def _apply_if_latest():
                if my_tok != _raw_scan_token[0] or not win.winfo_exists():
                    return
                _apply_raw_scan_result(ep_snap, shot_snap, root_snap, resolved_dir, used_ver, ver_items)

            _defer_tk_action(_apply_if_latest)

        tk_ui_kit.spawn_bg_ui_worker(_bg_raw_scan, name="LL_PlateRawScan")

    def _on_auto_infer_raw_root():
        inferred = pipe.auto_infer_raw_plate_root_from_fbx()
        if inferred:
            raw_root_var.set(inferred)
            pipe.save_distance_settings({
                "raw_plate_dir_override": inferred,
                "raw_plate_base_root": inferred,
            })
            _refresh_shot_and_versions(manual_override_shot=manual_shot_override["active"], force_rescan=True)
            _set_log(f"✅ 已自动探测并绑定项目源片根目录: {inferred}", C_ACCENT_GREEN, "● INFERRED", C_ACCENT_GREEN)
        else:
            _set_log("⚠️ 未能自动探测到同结构的其他盘符源片根目录，请点击「浏览目录...」手动指定一次。", C_ACCENT_AMBER, "● NOT FOUND", C_ACCENT_AMBER)

    def _browse_raw_root():
        d = tk_ui_kit.ask_directory_safe(
            parent=win,
            title="选择项目未抠像源片根目录 (如 W:/.../shot/wgzqz 或任意镜头目录)",
            initialdir=raw_root_var.get().strip(),
        )
        if d:
            clean_d = d.replace('\\', '/')
            b_root, s_path, p_ver = pipe.normalize_raw_plate_location(clean_d)
            raw_root_var.set(b_root if b_root else clean_d)
            pipe.save_distance_settings({
                "raw_plate_dir_override": clean_d,
                "raw_plate_base_root": b_root,
                "raw_plate_subpath": s_path,
            })
            _refresh_shot_and_versions(preferred_ver=p_ver, manual_override_shot=manual_shot_override["active"], force_rescan=True)

    def _browse_single_shot_raw():
        d = tk_ui_kit.ask_directory_safe(
            parent=win,
            title="单独指定当前镜头的未抠像源片序列文件夹",
            initialdir=cur_shot_raw_var.get().strip() or raw_root_var.get().strip(),
        )
        if d:
            clean_d = d.replace('\\', '/')
            cur_shot_raw_var.set(clean_d)
            b_root, s_path, p_ver = pipe.normalize_raw_plate_location(clean_d)
            if b_root and not raw_root_var.get().strip():
                raw_root_var.set(b_root)
            pipe.save_distance_settings({
                "raw_plate_dir_override": clean_d,
                "raw_plate_base_root": b_root or raw_root_var.get().strip(),
                "raw_plate_subpath": s_path,
            })
            if shot_key_hint:
                cfg = pipe.load_config()
                cfg.setdefault("shot_raw_explicit_map", {})[shot_key_hint] = clean_d
                cfg.setdefault("shot_raw_dir_map", {})[shot_key_hint] = clean_d
                if p_ver:
                    cfg.setdefault("shot_raw_version_map", {})[shot_key_hint] = p_ver
                pipe.save_config(cfg)
            _refresh_shot_and_versions(preferred_ver=p_ver, manual_override_shot=manual_shot_override["active"], force_rescan=True)

    def _clear_raw_root():
        raw_root_var.set("")
        cur_shot_raw_var.set("")
        with get_runtime_state().raw_scan_lock:
            _RAW_VERSION_CACHE.clear()
        pipe.save_distance_settings({
            "raw_plate_dir_override": "",
            "raw_plate_base_root": "",
            "raw_plate_subpath": "",
        })
        cfg = pipe.load_config()
        cfg["shot_raw_dir_map"] = {}
        cfg["shot_raw_explicit_map"] = {}
        cfg["shot_raw_version_map"] = {}
        pipe.save_config(cfg)
        _refresh_shot_and_versions(manual_override_shot=manual_shot_override["active"], force_rescan=True)
        _set_log(f"已清空全部未抠像源片目录与版本记忆，后续将安全使用底层默认距离 ({fallback_cm:.1f} cm)。", C_TEXT_MUTED, "● CLEARED", C_TEXT_MUTED)

    def _browse_py():
        p = tk_ui_kit.ask_openfilename_safe(
            parent=win,
            title="选择装有 depth_pro 的 python.exe",
            filetypes=[("Python 解释器", "python.exe"), ("所有文件", "*.*")],
            initialdir=os.path.dirname(py_exe_var.get().strip()) if py_exe_var.get().strip() else "",
        )
        if p:
            py_exe_var.set(p.replace('\\', '/'))
            env_status_lbl.config(text="● 引擎已就绪 (推理后自动释放)", fg=C_ACCENT_GREEN)

    def _browse_ckpt():
        p = tk_ui_kit.ask_openfilename_safe(
            parent=win,
            title="选择 depth_pro.pt 权重文件",
            filetypes=[("PyTorch 权重", "*.pt *.pth"), ("所有文件", "*.*")],
            initialdir=os.path.dirname(ckpt_var.get().strip()) if ckpt_var.get().strip() else "",
        )
        if p:
            ckpt_var.set(p.replace('\\', '/'))

    def _save_ui_settings():
        raw_d_txt = dist_cm_var.get().strip()
        if raw_d_txt:
            try:
                d_val = float(raw_d_txt)
            except Exception:
                d_val = fallback_cm
        else:
            d_val = fallback_cm

        dist_cm_var.set(f"{d_val:.1f}")
        is_custom_non_default = bool(raw_d_txt) and (abs(d_val - fallback_cm) > 0.1)

        try:
            f_off = int(frame_off_var.get())
        except Exception:
            f_off = 0

        root_in = raw_root_var.get().strip()
        shot_in = cur_shot_raw_var.get().strip()
        b_root, s_path, _ = pipe.normalize_raw_plate_location(root_in)
        if not s_path and shot_in:
            _, s_path, _ = pipe.normalize_raw_plate_location(shot_in)
        cur_saved = pipe.get_distance_settings()
        if not s_path:
            s_path = cur_saved.get("raw_plate_subpath", "")

        pipe.save_distance_settings({
            "mode": mode_var.get(),
            "manual_distance_cm": d_val if is_custom_non_default else None,
            "fallback_distance_cm": fallback_cm,
            "ref_frame_offset": f_off,
            "depth_pro_python_exe": py_exe_var.get().strip(),
            "depth_pro_checkpoint": ckpt_var.get().strip(),
            "raw_plate_dir_override": root_in,
            "raw_plate_base_root": b_root,
            "raw_plate_subpath": s_path,
            "auto_person_seg": bool(auto_seg_var.get()),
        })
        if shot_key_hint and shot_in and os.path.isdir(shot_in):
            cfg = pipe.load_config()
            cfg.setdefault("shot_raw_dir_map", {})[shot_key_hint] = shot_in
            pipe.save_config(cfg)
        return d_val, is_custom_non_default, f_off, selected_ver_holder.get("ver", "")

    def _on_live_progress(pct, stage_key, msg_txt, elapsed_sec, is_milestone=False):
        try:
            if not win.winfo_exists():
                return
        except Exception:
            return
        if stage_key == "error":
            badge_log_status.config(text="● ERROR", fg=C_ACCENT_RED)
            _set_progress_ui(0, f"⚠️ {msg_txt}", elapsed_sec, C_ACCENT_RED, "● 已释放显存与进程", C_ACCENT_AMBER)
            if is_milestone:
                ts = time.strftime("%H:%M:%S")
                _append_log_line(f"[{ts}] ⚠️ {msg_txt}", fg_color="#F87171")
            return

        if stage_key == "done":
            badge_log_status.config(text="● 100% DONE", fg=C_ACCENT_GREEN)
            _set_progress_ui(100, f"✅ {msg_txt}", elapsed_sec, C_ACCENT_GREEN, "● 已释放显存与进程", "#34D399")
            return

        badge_log_status.config(text=f"● {int(pct)}% RUNNING", fg=C_ACCENT_AMBER)
        if stage_key in ("boot", "import_torch", "load_weights"):
            bar_col = C_ACCENT_AMBER
            vram_txt, vram_col = "● 正在加载模型权重至显存", C_ACCENT_AMBER
        elif stage_key in ("infer", "solve_depth", "postprocess"):
            bar_col = C_ACCENT_CYAN
            vram_txt, vram_col = "● GPU/CPU 推理占用中", C_ACCENT_CYAN
        else:
            bar_col = C_ACCENT_BLUE
            vram_txt, vram_col = "● 准备源片与引擎", C_ACCENT_BLUE

        _set_progress_ui(pct, f"⏳ {msg_txt}", elapsed_sec, bar_col, vram_txt, vram_col)
        if is_milestone:
            ts = time.strftime("%H:%M:%S")
            _append_log_line(f"[{ts}] [{int(pct):2d}%] {msg_txt}", fg_color=C_ACCENT_CYAN)

    sys._LL_PLATE_DIST_PROGRESS_CB = _on_live_progress

    def _on_remeasure_ai_now():
        if not shot_hint:
            _set_log("⚠️ 当前尚未打开任何母版镜头序列，请先在 UE Sequencer 打开序列或从顶部选择镜头！", "#F87171", "● NO SHOT", C_ACCENT_RED)
            return
        if _ASYNC_PLATE_JOBS:
            _append_log_line(f"[{time.strftime('%H:%M:%S')}] ⏳ 当前已有 AI 测距任务正在执行中，请等待本轮测距及显存释放完成...", fg_color=C_ACCENT_AMBER)
            return
        _, _, f_off, sel_ver = _save_ui_settings()
        ver_note = f" [版本 {sel_ver}]" if sel_ver else ""
        ts_now = time.strftime("%H:%M:%S")
        _set_progress_ui(5, f"⏳ 准备未抠像源片{ver_note}，即将启动 Depth Pro...", 0.0, C_ACCENT_BLUE, "● 初始化推理任务", C_ACCENT_BLUE)
        badge_log_status.config(text="●  5% RUNNING", fg=C_ACCENT_AMBER)
        _append_log_line(f"[{ts_now}] [ 5%] 启动 AI 测距{ver_note}（完成后自动释放 CUDA 显存与后台进程）", fg_color=C_ACCENT_CYAN, reset=True)

        def _on_async_done(ok, info_txt):
            win_ref = getattr(sys, '_LL_PLATE_DIST_WIN', None)
            if win_ref is None:
                return
            try:
                if not win_ref.winfo_exists():
                    return
                _, p_act = pipe.find_scene_camera_and_plate(shot_hint)
                p_lbl = p_act.get_actor_label() if pipe._is_actor_valid(p_act) else ""
                if ok:
                    new_cm = pipe.get_image_plate_distance_cm(p_act, fallback_cm) if pipe._is_actor_valid(p_act) else fallback_cm
                    dist_cm_var.set(f"{new_cm:.1f}")
                    _update_ctx_badges(p_lbl, new_cm)
                    badge_log_status.config(text="● SUCCESS", fg=C_ACCENT_GREEN)
                    _append_log_line(f"[{time.strftime('%H:%M:%S')}] ✅ AI 测距完成并已释放占用，结果已同步：\n{info_txt}", fg_color=C_ACCENT_GREEN)
                else:
                    dist_cm_var.set(f"{fallback_cm:.1f}")
                    _update_ctx_badges(p_lbl, fallback_cm)
                    badge_log_status.config(text="● FALLBACK", fg=C_ACCENT_RED)
                    _append_log_line(f"[{time.strftime('%H:%M:%S')}] ⚠️ {info_txt}", fg_color="#F87171")
            except Exception:
                pass

        started, start_msg = pipe.remeasure_and_apply_scene_plate(
            frame_offset=f_off,
            preferred_version=sel_ver,
            async_callback=_on_async_done,
            explicit_ep=ep_hint,
            explicit_shot=shot_hint,
            progress_callback=_on_live_progress,
        )
        if not started:
            shutdown_depth_pro_daemon(wait_proc=False)
            _set_progress_ui(0, f"⚠️ {start_msg}", 0.0, C_ACCENT_RED, "● 已释放 (0 MB)", C_TEXT_MUTED)
            _handle_plate_distance_failure(pipe, shot_hint, shot_key_hint, start_msg, on_complete_cb=_on_async_done)

    def _on_apply_manual_now():
        d_val, is_custom_non_default, _, _ = _save_ui_settings()
        _, p_act = pipe.find_scene_camera_and_plate(shot_hint)
        dist_cm_var.set(f"{d_val:.1f}")
        if pipe._is_actor_valid(p_act):
            pipe.apply_image_plate_distance(p_act, d_val)
            sync_measured_distance_to_all_uis(d_val, shot_label=shot_key_hint, save_as_manual=is_custom_non_default)
            p_lbl = p_act.get_actor_label()
            _update_ctx_badges(p_lbl, d_val)
            desc = f"默认距离 {d_val:.1f} cm" if not is_custom_non_default else f"{d_val:.1f} cm ({d_val / 100.0:.2f}m)"
            _set_log(f"✅ 已将 {p_lbl} 移动至 [{desc}]，并已同步回主面板！", C_ACCENT_GREEN, "● APPLIED", C_ACCENT_GREEN)
        else:
            sync_measured_distance_to_all_uis(d_val, shot_label=shot_key_hint, save_as_manual=is_custom_non_default)
            _set_log(f"✅ 自定义距离 ({d_val:.1f} cm) 已保存并同步回主面板！下次装配镜头时自动生效。", C_ACCENT_GREEN, "● SAVED", C_ACCENT_GREEN)

    def _on_reset_default_now():
        dist_cm_var.set(f"{fallback_cm:.1f}")
        _save_ui_settings()
        _, p_act = pipe.find_scene_camera_and_plate(shot_hint)
        p_lbl = ""
        if pipe._is_actor_valid(p_act):
            pipe.apply_image_plate_distance(p_act, fallback_cm)
            p_lbl = p_act.get_actor_label()
        sync_measured_distance_to_all_uis(fallback_cm, shot_label=shot_key_hint, save_as_manual=False)
        _update_ctx_badges(p_lbl, fallback_cm)
        _set_log(f"✅ 已恢复底板至默认深度位置 ({fallback_cm:.1f} cm)。", C_ACCENT_CYAN, "● DEFAULT", C_ACCENT_CYAN)

    def _build_command_pod(parent, step_tag, btn_label, cmd_cb, top_glow_col, btn_bg, btn_hover_bg, pad_x):
        pod = tk.Frame(
            parent, bg="#141821",
            highlightbackground="#283040", highlightcolor=top_glow_col, highlightthickness=1
        )
        pod.pack(side="left", fill="x", expand=True, padx=pad_x)
        tk.Frame(pod, bg=top_glow_col, height=2).pack(fill="x")

        sub_strip = tk.Frame(pod, bg="#141821", padx=10, pady=2)
        sub_strip.pack(fill="x")
        tk.Label(sub_strip, text=step_tag, fg=top_glow_col, bg="#141821", font=(FONT_MONO, 7, "bold")).pack(side="left")
        tk.Label(sub_strip, text="READY", fg=C_TEXT_MUTED, bg="#141821", font=(FONT_MONO, 7)).pack(side="right")

        btn = tk.Button(
            pod, text=btn_label, command=cmd_cb,
            bg=btn_bg, fg="#FFFFFF", activebackground=btn_hover_bg, activeforeground="#FFFFFF",
            font=(FONT_UI, 9, "bold"), relief="flat", bd=0, pady=7, cursor="hand2"
        )
        btn.pack(fill="both", expand=True)

        def _en(e):
            btn.config(bg=btn_hover_bg)
            pod.config(highlightbackground=top_glow_col)

        def _lv(e):
            btn.config(bg=btn_bg)
            pod.config(highlightbackground="#283040")

        btn.bind("<Enter>", _en)
        btn.bind("<Leave>", _lv)
        return btn

    _build_command_pod(
        btn_bar, "STEP 01  //  AI METRIC DEPTH",
        "1. AI 测距并同步底板",
        _on_remeasure_ai_now, "#34D399", "#0D9468", "#10B981", (0, 5)
    )

    _build_command_pod(
        btn_bar, "STEP 02  //  MANUAL OVERRIDE",
        "2. 应用手动修改距离",
        _on_apply_manual_now, "#38BDF8", "#0066CC", "#0A84FF", 5
    )

    _build_command_pod(
        btn_bar, "STEP 03  //  RESET DEFAULT",
        "3. 恢复默认底板距离",
        _on_reset_default_now, "#FBBF24", "#D97706", "#F59E0B", (5, 0)
    )

    tk.Label(
        footer_bar, text="AUTHOR", fg="#0E1015", bg=C_ACCENT_AMBER,
        font=(FONT_MONO, 8, "bold"), padx=6, pady=1
    ).pack(side="left")

    tk.Label(
        footer_bar, text="  LiangLiangArtist", fg=C_TEXT_MAIN, bg=C_DOCK_BG,
        font=(FONT_UI, 9, "bold")
    ).pack(side="left")

    tk.Label(
        footer_bar, text="   |   VFX Pipeline & Unreal Engine Technical Artist",
        fg=C_TEXT_MUTED, bg=C_DOCK_BG, font=(FONT_UI, 8)
    ).pack(side="left")

    email_lbl_ref = [None]

    def _copy_and_open_email():
        email_addr = "liangliangvfx@gmail.com"
        try:
            win.clipboard_clear()
            win.clipboard_append(email_addr)
            if email_lbl_ref[0]:
                email_lbl_ref[0].config(text=f"✓ 已复制: {email_addr}")
                tk_ui_kit.schedule_ui_timer(
                    "plate_email_reset",
                    2.0,
                    lambda: email_lbl_ref[0].config(text=email_addr) if (email_lbl_ref[0] and email_lbl_ref[0].winfo_exists()) else None,
                )
        except Exception:
            pass
        try:
            webbrowser.open(f"mailto:{email_addr}")
        except Exception:
            pass

    bili_pill, _ = _create_plate_social_icon_pill(footer_bar, "bilibili", "Bilibili", lambda: webbrowser.open("https://space.bilibili.com/75504176"))
    bili_pill.pack(side="right", padx=(6, 0))

    yt_pill, _ = _create_plate_social_icon_pill(footer_bar, "youtube", "YouTube", lambda: webbrowser.open("https://www.youtube.com/@zhaol2259"))
    yt_pill.pack(side="right", padx=6)

    gh_pill, _ = _create_plate_social_icon_pill(footer_bar, "github", "GitHub", lambda: webbrowser.open("https://github.com/LiangLiangVFX"))
    gh_pill.pack(side="right", padx=6)

    em_pill, em_lbl = _create_plate_social_icon_pill(footer_bar, "email", "liangliangvfx@gmail.com", _copy_and_open_email)
    em_pill.pack(side="right", padx=6)
    email_lbl_ref[0] = em_lbl

    _refresh_shot_and_versions(manual_override_shot=False)
    win.update_idletasks()
    _enable_windows_dark_titlebar_and_pure_icon(win, set_icon=False)

    scr_w = win.winfo_screenwidth()
    scr_h = win.winfo_screenheight()
    max_w = max(920, scr_w - 40)
    max_h = max(560, scr_h - 60)
    req_w = min(max(1040, win.winfo_reqwidth() + 24), max_w)
    req_h = min(win.winfo_reqheight() + 18, max_h)
    pos_x = max(10, int((scr_w - req_w) / 2))
    pos_y = max(10, int((scr_h - req_h) / 2))
    win.geometry(f"{req_w}x{req_h}+{pos_x}+{pos_y}")
    win.minsize(min(960, max_w), min(580, max_h))

    win.deiconify()
    try:
        win.attributes("-alpha", 1.0)
    except Exception:
        pass
    _disable_dwm_window_transitions(win)
    win.update_idletasks()
    win.update()
    _set_win32_window_cloaked(win, False)
    win.lift()

    def _deferred_initial_sync():
        try:
            if not win.winfo_exists() or py_exe_var.get().strip():
                return
        except Exception:
            return

        def _bg_discover_py():
            found_py = pipe.discover_depth_pro_python()

            def _apply_py():
                try:
                    if not win.winfo_exists():
                        return
                    if found_py:
                        py_exe_var.set(found_py)
                        saved_ck = pipe.get_distance_settings().get("depth_pro_checkpoint", "")
                        if saved_ck and not ckpt_var.get().strip():
                            ckpt_var.set(saved_ck)
                        env_status_lbl.config(text="● 引擎已就绪 (推理后自动释放)", fg=C_ACCENT_GREEN)
                    else:
                        env_status_lbl.config(text="● 可选模块 (未配置时自动使用默认距离)", fg=C_TEXT_MUTED)
                except Exception:
                    pass

            _defer_tk_action(_apply_py)

        _get_cached_project_plugins_dir()
        try:
            tk_ui_kit.spawn_bg_ui_worker(_bg_discover_py, name="LL_DepthProDiscover")
        except Exception:
            pass

    def _on_auto_persist_plate_opts(*_args):
        try:
            f_off_val = int(frame_off_var.get().strip() or 0)
        except Exception:
            f_off_val = 0
        pipe.save_distance_settings({
            "mode": mode_var.get(),
            "ref_frame_offset": f_off_val,
            "auto_person_seg": bool(auto_seg_var.get()),
        }, debounce_sec=0.25)

    mode_var.trace_add("write", _on_auto_persist_plate_opts)
    auto_seg_var.trace_add("write", _on_auto_persist_plate_opts)
    frame_off_var.trace_add("write", _on_auto_persist_plate_opts)

    def _external_live_refresh_hook(ep_override="", shot_override=""):
        try:
            if not win.winfo_exists() or getattr(sys, "_LL_IS_EXECUTING_WORKFLOW", False):
                return
            if win.state() != "normal":
                # 面板已关闭隐藏时不启动后台扫描，仅标记待重开时补刷，避免孤立后台线程与多余开销
                win._ll_needs_refresh = True
                return
            win._ll_needs_refresh = False
            _refresh_shot_and_versions(
                manual_override_shot=False,
                explicit_ep=ep_override,
                explicit_shot=shot_override
            )
        except Exception:
            pass

    sys._LL_PLATE_DIST_REFRESH_CB = _external_live_refresh_hook

    def _auto_poll_live_shot_context(force_clear_if_none=False):
        nonlocal ep_hint, shot_hint, shot_key_hint
        if getattr(sys, "_LL_IS_EXECUTING_WORKFLOW", False) or getattr(sys, "_LL_IS_EXECUTING_ACTION", False):
            return
        try:
            cur_seq = ue_helpers.get_open_level_sequence_in_editor()
            seq_pkg_now = cur_seq.get_path_name().split('.')[0] if pipe._is_uobject_valid(cur_seq) else ""
            if seq_pkg_now:
                _seq_confirmed_open_in_ue[0] = True
                if seq_pkg_now != _last_polled_seq_pkg[0]:
                    _last_polled_seq_pkg[0] = seq_pkg_now
                    active_seq_name_ref[0] = cur_seq.get_name()
                    manual_shot_override["active"] = False
                    win._ll_needs_refresh = False
                    _refresh_shot_and_versions(manual_override_shot=False)
            elif (
                (_last_polled_seq_pkg[0] or shot_hint or ep_hint)
                and (_seq_confirmed_open_in_ue[0] or force_clear_if_none or not manual_shot_override["active"])
            ):
                ep_hint = ""
                shot_hint = ""
                shot_key_hint = ""
                active_seq_name_ref[0] = ""
                _last_polled_seq_pkg[0] = ""
                _seq_confirmed_open_in_ue[0] = False
                manual_shot_override["active"] = False
                win._ll_needs_refresh = False
                _refresh_shot_and_versions(manual_override_shot=False)
        except Exception:
            pass

    _keep_tk_vars_alive(
        mode_var, dist_cm_var, frame_off_var, raw_root_var,
        cur_shot_raw_var, py_exe_var, ckpt_var, auto_seg_var,
        topmost_var, seq_filter_var
    )

    def _register_this_panel():
        tk_ui_kit.register_panel(
            "plate_dist", win, on_poll=_auto_poll_live_shot_context, poll_interval_fn=lambda: 0.5
        )

    win._ll_register_panel_fn = _register_this_panel
    win._ll_poll_shot_fn = _auto_poll_live_shot_context
    win._ll_force_refresh_fn = lambda: _refresh_shot_and_versions(manual_override_shot=False)
    win._ll_needs_refresh = False
    _register_this_panel()
    _defer_tk_action(_deferred_initial_sync)


# =============================================================================
# 7. EUW 蓝图公开调用接口
# =============================================================================
def _remember_euw_widget_path(widget_path):
    if widget_path:
        pipe = UECamWorkflowPipeline()
        cfg = pipe.load_config()
        if cfg.get("last_euw_widget_path") != widget_path:
            cfg["last_euw_widget_path"] = widget_path
            pipe.save_config(cfg)


def _is_valid_live_euw_instance(w_obj):
    if w_obj is None:
        return False
    try:
        if not unreal.SystemLibrary.is_valid(w_obj):
            return False
        name_low = w_obj.get_name().lower()
        path_low = w_obj.get_path_name().lower()
        if name_low.startswith("default__") or name_low.startswith("skel_") or name_low.startswith("reinst_"):
            return False
        if "default__" in path_low:
            return False
        return "euw_uecamimporter" in name_low
    except Exception:
        return False


def _find_active_euw_importer_widgets():
    cached_w = getattr(sys, "_LL_CACHED_EUW_WIDGET_OBJ", None)
    if _is_valid_live_euw_instance(cached_w):
        return [cached_w]

    pipe = UECamWorkflowPipeline()
    cfg = pipe.load_config()
    saved_w_path = cfg.get("last_euw_widget_path", "")
    if saved_w_path:
        try:
            w_obj = unreal.find_object(None, saved_w_path)
            if _is_valid_live_euw_instance(w_obj):
                sys._LL_CACHED_EUW_WIDGET_OBJ = w_obj
                return [w_obj]
        except Exception:
            pass
    return []


def _read_euw_ai_distance_checkbox_state():
    preferred_names = (
        "Check_AutoPlateDist", "Check_AIDepth", "Check_AIMeasure",
        "Check_PlateDist", "CheckBox_AI", "CheckBox_AutoPlateDist", "Check_AutoDepth"
    )
    for w_obj in _find_active_euw_importer_widgets():
        for p_name in preferred_names:
            try:
                if hasattr(w_obj, p_name):
                    cb = w_obj.get_editor_property(p_name)
                    if cb and isinstance(cb, unreal.CheckBox) and unreal.SystemLibrary.is_valid(cb):
                        return bool(cb.is_checked())
            except Exception:
                pass
    return None


def _read_euw_manual_plate_dist_text():
    for w_obj in _find_active_euw_importer_widgets():
        for tb_name in ("TextBox_PlateDist", "TextBox_Depth", "EditableTextBox_PlateDist"):
            try:
                if hasattr(w_obj, tb_name):
                    tb = w_obj.get_editor_property(tb_name)
                    if tb and unreal.SystemLibrary.is_valid(tb) and hasattr(tb, "get_text"):
                        return str(tb.get_text()).strip()
            except Exception:
                pass
    return ""


def sync_distance_widgets_to_ui(widget_path):
    _remember_euw_widget_path(widget_path)
    try:
        widget_obj = unreal.find_object(None, widget_path) if widget_path else None
    except Exception:
        widget_obj = None
    if not _is_valid_live_euw_instance(widget_obj):
        return
    sys._LL_CACHED_EUW_WIDGET_OBJ = widget_obj
    pipeline = UECamWorkflowPipeline()
    dist_cfg = pipeline.get_distance_settings()
    fallback_cm = float(dist_cfg.get("fallback_distance_cm", 400.0))
    saved_cm = dist_cfg.get("manual_distance_cm")
    show_val = float(saved_cm) if saved_cm is not None else fallback_cm

    try:
        if hasattr(widget_obj, "TextBox_PlateDist"):
            tb_dist = widget_obj.get_editor_property("TextBox_PlateDist")
            if tb_dist and unreal.SystemLibrary.is_valid(tb_dist):
                tb_dist.set_text(unreal.Text(f"{show_val:.1f}"))
    except Exception:
        pass


def open_plate_distance_dialog_from_ui(widget_path=""):
    if getattr(sys, "_LL_TK_PUMPING_LOCK", False):
        _defer_tk_action(lambda: open_plate_distance_dialog_from_ui(widget_path))
        return
    _remember_euw_widget_path(widget_path)
    show_image_plate_distance_dialog()
    if widget_path:
        sync_distance_widgets_to_ui(widget_path)


def browse_and_fill_ui_directly(widget_path):
    if getattr(sys, "_LL_TK_PUMPING_LOCK", False):
        _defer_tk_action(lambda: browse_and_fill_ui_directly(widget_path))
        return

    _remember_euw_widget_path(widget_path)
    widget_obj = unreal.find_object(None, widget_path) if widget_path else None
    if _is_valid_live_euw_instance(widget_obj):
        sys._LL_CACHED_EUW_WIDGET_OBJ = widget_obj

    pipeline = UECamWorkflowPipeline()
    last_fbx = str(pipeline.load_config().get("last_fbx_path", "")).strip()
    sys._LL_IS_EXECUTING_WORKFLOW = True
    try:
        master_root, _ = _acquire_single_tk_master_root()
        file_path = tk_ui_kit.ask_openfilename_safe(
            parent=master_root,
            title="选择 Maya 导出的相机 FBX 文件",
            filetypes=[("FBX 镜头文件", "*.fbx"), ("所有文件", "*.*")],
            initialdir=os.path.dirname(last_fbx) if last_fbx else "",
        )
    finally:
        sys._LL_IS_EXECUTING_WORKFLOW = False

    if not file_path:
        return

    clean_path = str(file_path).replace('\\', '/').strip()
    pipeline = UECamWorkflowPipeline()
    ep, shot, start_f, end_f, raw_len, dur = pipeline.parse_metadata_from_path(clean_path)

    shot_key = f"{ep}_{shot}".upper()
    cfg = pipeline.load_config()
    cfg["active_shot_key"] = shot_key
    cfg["last_fbx_path"] = clean_path
    pipeline.save_config(cfg)

    dist_win = getattr(sys, "_LL_PLATE_DIST_WIN", None)
    dist_win_open = False
    if dist_win is not None:
        try:
            dist_win_open = bool(dist_win.winfo_exists() and dist_win.state() == "normal")
        except Exception:
            dist_win_open = False

    if dist_win_open:
        live_cb = getattr(sys, "_LL_PLATE_DIST_REFRESH_CB", None)
        if callable(live_cb):
            _defer_tk_action(lambda: live_cb(ep, shot))
    elif dist_win is not None:
        try:
            if dist_win.winfo_exists():
                dist_win._ll_needs_refresh = True
        except Exception:
            pass

    if _is_valid_live_euw_instance(widget_obj):
        tb_fbx = widget_obj.get_editor_property("TextBox_FBXPath")
        if tb_fbx:
            tb_fbx.set_text(unreal.Text(clean_path))

        tb_ep = widget_obj.get_editor_property("TextBox_EP")
        if tb_ep:
            tb_ep.set_text(unreal.Text(ep))

        txt_status = widget_obj.get_editor_property("Text_ShotStatus")
        if txt_status:
            dist_cfg = pipeline.get_distance_settings()
            cur_mode = str(dist_cfg.get("mode", "manual")).lower()
            fallback_d = float(dist_cfg.get("fallback_distance_cm", 400.0))
            saved_manual = dist_cfg.get("manual_distance_cm")
            try:
                disp_cm = float(saved_manual) if (saved_manual is not None and str(saved_manual).strip() != "") else fallback_d
            except Exception:
                disp_cm = fallback_d
            dist_tag = "AI自动测距模式" if cur_mode == "auto" else f"手动/默认距离({disp_cm:.1f}cm)"
            status_str = f"✓ 识别成功: Shot {shot} | 集数: {ep} | 实拍: {raw_len}帧 ({start_f}~{end_f}) | 底板: {dist_tag}"
            txt_status.set_editor_property("text", unreal.Text(status_str))


def browse_bg_sequence_directory(widget_path):
    if getattr(sys, "_LL_TK_PUMPING_LOCK", False):
        _defer_tk_action(lambda: browse_bg_sequence_directory(widget_path))
        return

    _remember_euw_widget_path(widget_path)
    sys._LL_IS_EXECUTING_WORKFLOW = True
    try:
        master_root, _ = _acquire_single_tk_master_root()
        folder_selected = tk_ui_kit.ask_directory_safe(
            parent=master_root,
            title="选择实拍背景图片序列所在文件夹 (可选，留空则自动检测)",
        )
    finally:
        sys._LL_IS_EXECUTING_WORKFLOW = False

    if not folder_selected:
        return

    clean_folder = str(folder_selected).replace('\\', '/').strip()
    widget_obj = unreal.find_object(None, widget_path) if widget_path else None
    if _is_valid_live_euw_instance(widget_obj):
        tb_bg = widget_obj.get_editor_property("TextBox_BGPath")
        if tb_bg:
            tb_bg.set_text(unreal.Text(clean_folder))


def load_initial_root_dir_to_ui(widget_path):
    if getattr(sys, "_LL_TK_PUMPING_LOCK", False):
        _defer_tk_action(lambda: load_initial_root_dir_to_ui(widget_path))
        return
    _remember_euw_widget_path(widget_path)
    widget_obj = unreal.find_object(None, widget_path) if widget_path else None
    if _is_valid_live_euw_instance(widget_obj):
        tb_root = widget_obj.get_editor_property("TextBox_RootDir")
        if tb_root:
            pipeline = UECamWorkflowPipeline()
            saved_dir = pipeline.get_saved_root_dir(default_dir="/Game/Shot")
            tb_root.set_text(unreal.Text(saved_dir))
    sync_distance_widgets_to_ui(widget_path)


def run_cam_workflow(fbx_path, root_dir="/Game/Shot", custom_ep="", fps_val="25.0",
                     create_root=True, create_plane=True, disable_focus=True, import_mesh=True, bg_path="",
                     add_media_track=True, plate_distance_mode="", manual_plate_distance=None,
                     ref_frame_offset=None, auto_plate_dist=None, manual_plate_dist_str=""):
    if getattr(sys, "_LL_TK_PUMPING_LOCK", False):
        _defer_tk_action(lambda: run_cam_workflow(
            fbx_path, root_dir, custom_ep, fps_val,
            create_root, create_plane, disable_focus, import_mesh, bg_path,
            add_media_track, plate_distance_mode, manual_plate_distance,
            ref_frame_offset, auto_plate_dist, manual_plate_dist_str
        ))
        return True
    pipeline = UECamWorkflowPipeline()
    dist_cfg = pipeline.get_distance_settings()
    fallback_cm = float(dist_cfg.get("fallback_distance_cm", 400.0))

    final_fps = 25.0
    try:
        if fps_val:
            m = re.search(r'(\d+(\.\d+)?)', str(fps_val))
            if m:
                final_fps = float(m.group(1))
    except Exception:
        final_fps = 25.0

    def parse_bool(v):
        if isinstance(v, bool):
            return v
        return str(v).strip().lower() in ['true', '1', 'yes']

    resolved_mode = str(plate_distance_mode).strip().lower()
    euw_cb_state = _read_euw_ai_distance_checkbox_state()
    if not resolved_mode:
        if auto_plate_dist is not None and str(auto_plate_dist).strip() != "":
            is_ai_enabled = parse_bool(auto_plate_dist)
            resolved_mode = "auto" if is_ai_enabled else "manual"
        elif euw_cb_state is not None:
            resolved_mode = "auto" if euw_cb_state else "manual"
        else:
            resolved_mode = str(dist_cfg.get("mode", "manual")).lower()

    resolved_manual_cm = manual_plate_distance
    if euw_cb_state is False and resolved_manual_cm is None:
        resolved_manual_cm = fallback_cm
    else:
        raw_dist_str = str(manual_plate_dist_str).strip() or _read_euw_manual_plate_dist_text()
        if resolved_manual_cm is None and raw_dist_str != "":
            try:
                resolved_manual_cm = float(raw_dist_str)
            except Exception:
                resolved_manual_cm = None

        if resolved_mode == "manual" and resolved_manual_cm is None:
            resolved_manual_cm = fallback_cm

    pipeline.save_distance_settings({"mode": resolved_mode})

    return pipeline.execute_workflow(
        fbx_cam_path=fbx_path,
        user_root_path=root_dir,
        custom_ep=custom_ep,
        fps_val=final_fps,
        create_root_parent=parse_bool(create_root),
        create_image_plane=parse_bool(create_plane),
        disable_focus=parse_bool(disable_focus),
        import_mesh_ref=parse_bool(import_mesh),
        bg_sequence_path=bg_path,
        add_media_track=parse_bool(add_media_track),
        plate_distance_mode=resolved_mode,
        manual_plate_distance=resolved_manual_cm,
        ref_frame_offset=ref_frame_offset
    )