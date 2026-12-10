# -*- coding: utf-8 -*-
import os
import sys
import subprocess
import importlib
import traceback
import nuke


def _ll_is_valid_plugin_dir(cand_dir):
    if not cand_dir or not os.path.isdir(cand_dir):
        return False
    return (
        os.path.isfile(os.path.join(cand_dir, "menu.py"))
        and os.path.isfile(os.path.join(cand_dir, "LiangLiangNukeWorkflow.py"))
    )


def _ll_resolve_menu_and_dir(prefer_cached=False):
    """稳定解析 NukeWorkflowTool/menu.py 与插件目录，避免 __main__.__file__ 被其它插件覆盖或清空"""
    g = globals()
    candidates = []

    cached_list = [
        g.get("_LL_MENU_FILE"),
        getattr(sys, "_LL_MENU_FILE", None),
        g.get("_LL_PLUGIN_DIR"),
        getattr(sys, "_LL_PLUGIN_DIR", None),
    ]
    if prefer_cached:
        for cached in cached_list:
            if cached:
                norm_c = os.path.abspath(cached)
                candidates.append(os.path.dirname(norm_c) if os.path.isfile(norm_c) else norm_c)

    cur_file = g.get("__file__")
    if cur_file:
        candidates.append(os.path.dirname(os.path.abspath(cur_file)))

    if not prefer_cached:
        for cached in cached_list:
            if cached:
                norm_c = os.path.abspath(cached)
                candidates.append(os.path.dirname(norm_c) if os.path.isfile(norm_c) else norm_c)

    mod = sys.modules.get("LiangLiangNukeWorkflow")
    mod_file = getattr(mod, "__file__", None) if mod is not None else None
    if mod_file:
        candidates.append(os.path.dirname(os.path.abspath(mod_file)))

    for p in list(sys.path):
        if p:
            candidates.append(os.path.abspath(p))

    for cand in candidates:
        if _ll_is_valid_plugin_dir(cand):
            norm_dir = cand.replace("\\", "/")
            return os.path.join(norm_dir, "menu.py").replace("\\", "/"), norm_dir

    raise FileNotFoundError("未能定位 NukeWorkflowTool/menu.py 与 LiangLiangNukeWorkflow.py。")


def _ll_sync_main_namespace():
    """确保菜单命令行字符串在 __main__ 中始终指向最新模块与函数"""
    main_mod = sys.modules.get("__main__")
    if main_mod is None:
        return
    g = globals()
    ll_mod = sys.modules.get("LiangLiangNukeWorkflow") or g.get("LiangLiangNukeWorkflow")
    if ll_mod is not None:
        main_mod.__dict__["LiangLiangNukeWorkflow"] = ll_mod
    for sym in ("open_current_script_folder", "reload_liangliang_pipeline"):
        if sym in g:
            main_mod.__dict__[sym] = g[sym]


_LL_MENU_FILE, _LL_PLUGIN_DIR = _ll_resolve_menu_and_dir()
sys._LL_MENU_FILE = _LL_MENU_FILE
sys._LL_PLUGIN_DIR = _LL_PLUGIN_DIR
current_dir = _LL_PLUGIN_DIR

# 将插件目录置顶到 sys.path，防止其它路径的旧版本模块遮蔽
if _LL_PLUGIN_DIR in sys.path:
    sys.path.remove(_LL_PLUGIN_DIR)
sys.path.insert(0, _LL_PLUGIN_DIR)

# 1. 探测自定义图标库目录
icons_dir = os.path.join(_LL_PLUGIN_DIR, "icons").replace('\\', '/')
if os.path.exists(icons_dir):
    existing_paths = [os.path.normpath(p) for p in nuke.pluginPath()]
    if os.path.normpath(icons_dir) not in existing_paths:
        nuke.pluginAddPath(icons_dir)

# 2. 探测自定义主 Logo
user_main_logo = None
for ext in ['.png', '.jpg', '.jpeg', '.ico']:
    cand = os.path.join(icons_dir, f"icon{ext}").replace('\\', '/')
    if os.path.exists(cand):
        user_main_logo = cand
        break

if not user_main_logo:
    user_main_logo = os.path.join(icons_dir, "icon.png").replace('\\', '/')

# 3. 首次导入或自动更新 LiangLiangNukeWorkflow
try:
    importlib.invalidate_caches()
    if globals().get("_LL_SKIP_INITIAL_RELOAD") and "LiangLiangNukeWorkflow" in sys.modules:
        LiangLiangNukeWorkflow = sys.modules["LiangLiangNukeWorkflow"]
    elif "LiangLiangNukeWorkflow" in sys.modules:
        mod_existing = sys.modules["LiangLiangNukeWorkflow"]
        mod_dir = os.path.dirname(os.path.abspath(getattr(mod_existing, "__file__", "") or "")).replace("\\", "/")
        if mod_dir != _LL_PLUGIN_DIR:
            sys.modules.pop("LiangLiangNukeWorkflow", None)
            LiangLiangNukeWorkflow = importlib.import_module("LiangLiangNukeWorkflow")
        else:
            LiangLiangNukeWorkflow = importlib.reload(mod_existing)
    else:
        LiangLiangNukeWorkflow = importlib.import_module("LiangLiangNukeWorkflow")
except Exception as e:
    print(f"[LiangLiangVFX] 初始导入 LiangLiangNukeWorkflow 失败: {e}")


def _get_builtin_icon(candidates, fallback="Roto.png"):
    """在 Nuke 插件路径中自动校验并返回真实存在的内置图标，确保 100% 显示不留空"""
    plugin_paths = nuke.pluginPath()
    for icon_name in candidates:
        for p in plugin_paths:
            full_p = os.path.join(p, icon_name)
            if os.path.exists(full_p):
                return icon_name
    return fallback


# =============================================================================
# 新增功能：一键打开当前工程所在文件夹并高亮选中 .nk 文件
# =============================================================================
def open_current_script_folder():
    script_path = nuke.root().name()
    if not script_path or script_path == "Root":
        nuke.message("⚠️ 当前工程尚未保存，请先打开或保存一个 .nk 工程文件！")
        return

    norm_path = os.path.normpath(script_path)
    folder_path = os.path.dirname(norm_path)

    if not os.path.exists(folder_path):
        nuke.message(f"⚠️ 找不到工程所在目录：\n{folder_path}")
        return

    try:
        if os.name == 'nt':
            # Windows: 打开资源管理器并自动高亮选中当前 .nk 文件
            if os.path.exists(norm_path):
                subprocess.Popen(['explorer.exe', '/select,', norm_path])
            else:
                os.startfile(folder_path)
        elif sys.platform == 'darwin':
            # macOS: 在 Finder 中定位并选中文件
            subprocess.Popen(['open', '-R', norm_path])
        else:
            # Linux
            subprocess.Popen(['xdg-open', folder_path])
    except Exception as e:
        nuke.message(f"打开文件夹失败:\n{e}")


# =============================================================================
# 热重载核心函数 (一键同时刷新 LiangLiangNukeWorkflow.py + 左侧栏 + 顶部菜单栏)
# =============================================================================
def reload_liangliang_pipeline():
    try:
        menu_file, plugin_dir = _ll_resolve_menu_and_dir(prefer_cached=True)
        if plugin_dir in sys.path:
            sys.path.remove(plugin_dir)
        sys.path.insert(0, plugin_dir)
        importlib.invalidate_caches()

        mod_existing = sys.modules.get("LiangLiangNukeWorkflow")
        if mod_existing is not None:
            mod_dir = os.path.dirname(os.path.abspath(getattr(mod_existing, "__file__", "") or "")).replace("\\", "/")
            if mod_dir != plugin_dir:
                sys.modules.pop("LiangLiangNukeWorkflow", None)
                reloaded_mod = importlib.import_module("LiangLiangNukeWorkflow")
            else:
                reloaded_mod = importlib.reload(mod_existing)
        else:
            reloaded_mod = importlib.import_module("LiangLiangNukeWorkflow")

        globals()["LiangLiangNukeWorkflow"] = reloaded_mod
        _ll_sync_main_namespace()
        print(f">> [LiangLiangVFX] LiangLiangNukeWorkflow 热重载成功 ({getattr(reloaded_mod, '__file__', plugin_dir)})")
    except Exception as e:
        traceback.print_exc()
        nuke.message(f"LiangLiangNukeWorkflow 重载失败:\n{e}")
        return

    try:
        ns = globals()
        had_file = "__file__" in ns
        old_file = ns.get("__file__")
        ns["__file__"] = menu_file
        ns["_LL_SKIP_INITIAL_RELOAD"] = True
        try:
            with open(menu_file, "r", encoding="utf-8") as f:
                code = f.read()
            exec(compile(code, menu_file, "exec"), ns)
        finally:
            ns.pop("_LL_SKIP_INITIAL_RELOAD", None)
            if had_file:
                ns["__file__"] = old_file
            else:
                ns.pop("__file__", None)

        _ll_sync_main_namespace()
        nuke.message(
            "管线脚本已直接热重载并应用（无需重启 Nuke）！\n\n"
            f"• 模块路径: {getattr(sys.modules.get('LiangLiangNukeWorkflow'), '__file__', plugin_dir)}\n"
            "• LiangLiangNukeWorkflow 核心代码已立即生效\n"
            "• 左侧工具栏、顶部菜单栏与打开工程自动检测已同步更新"
        )
    except Exception as e:
        traceback.print_exc()
        nuke.message(f"菜单重载失败:\n{e}")


# =============================================================================
# 统一菜单项注册函数 (已隐藏备用 RVM，仅展示三大主力 AI 引擎)
# =============================================================================
def _populate_ll_menu(menu_obj):
    biref_icon = _get_builtin_icon(["RotoPaint.png", "FilterErode.png", "Keyer.png"], "Roto.png")
    sam2mat_icon = _get_builtin_icon(["Cryptomatte.png", "CameraTracker.png", "SmartVector.png", "Primatte.png"], "Tracker.png")
    folder_icon = _get_builtin_icon(["Read.png", "Write.png"], "Read.png")
    ver_icon = _get_builtin_icon(["Switch.png", "Read.png", "Refresh.png"], "Read.png")

    # 功能 1: 实拍预处理 (Keyer 图标)
    menu_obj.addCommand(
        "实拍预处理与输出UE底板",
        "LiangLiangNukeWorkflow.show_prep_menu()",
        icon="Keyer.png"
    )
    # 功能 2: [AI] BiRefNet 全自动高清万物抠像 (RotoPaint 图标)
    menu_obj.addCommand(
        "[AI] BiRefNet 全自动高清万物抠像 (HR精抠与原比例)",
        "LiangLiangNukeWorkflow.show_ai_birefnet_menu()",
        icon=biref_icon
    )
    # 功能 3: [AI] MatAnyone 2 发丝级目标锁定抠像 (Tracker 图标)
    menu_obj.addCommand(
        "[AI] MatAnyone 2 发丝级目标锁定抠像 (CVPR 2026)",
        "LiangLiangNukeWorkflow.show_ai_sam2_menu()",
        icon="Tracker.png"
    )
    # 功能 4: [AI] SAM2Matting 万物发丝级跟踪抠像 (Cryptomatte/CameraTracker 图标)
    menu_obj.addCommand(
        "[AI] SAM2Matting 万物发丝级跟踪抠像 (ECCV 2026)",
        "LiangLiangNukeWorkflow.show_ai_sam2matting_menu()",
        icon=sam2mat_icon
    )
    # 功能 5: [AI] CorridorKey 2.0 蓝/绿幕原生神经解混抠像 (Keyer/Primatte 图标)
    ck_icon = _get_builtin_icon(["Keylight.png", "Primatte.png", "IBKGizmo.png", "Keyer.png"], "Keyer.png")
    menu_obj.addCommand(
        "[AI] CorridorKey 2.0 蓝绿幕神经解混抠像 (Linear FG+Alpha)",
        "LiangLiangNukeWorkflow.show_ai_corridorkey_menu()",
        icon=ck_icon
    )
    # 功能 5: UE渲染分层自动预合成与 ID 拆层 (Shuffle 图标)
    menu_obj.addCommand(
        "UE渲染分层自动预合成与ID拆层",
        "LiangLiangNukeWorkflow.show_autocomp_menu()",
        icon="Shuffle.png"
    )
    # 功能 6: 更新UE渲染版本 (仅修改对应 UE Read 节点的 file 路径)
    menu_obj.addCommand(
        "更新UE渲染版本",
        "LiangLiangNukeWorkflow.show_switch_ue_version_menu()",
        icon=ver_icon
    )

    # 辅助工具区（位于“重新载入管线脚本”正上方）
    menu_obj.addSeparator()
    menu_obj.addCommand(
        "打开当前工程所在文件夹",
        "open_current_script_folder()",
        icon=folder_icon
    )
    menu_obj.addCommand(
        "热重载插件",
        "reload_liangliang_pipeline()",
        icon="Refresh.png"
    )


def _ll_on_script_load_callback():
    if not getattr(nuke, "GUI", False):
        return
    try:
        mod = sys.modules.get("LiangLiangNukeWorkflow")
        if mod is None:
            import LiangLiangNukeWorkflow as mod
        if hasattr(mod, "on_script_load_check_ue_version"):
            mod.on_script_load_check_ue_version()
    except Exception as exc:
        print(f"[LiangLiangVFX] 脚本加载 UE 版本检测异常: {exc}")


# 注册打开工程自动检测 UE 新版本回调（去重防热重载叠加）
_old_script_load_cb = getattr(sys, "_LL_NUKE_SCRIPT_LOAD_CB", None)
if _old_script_load_cb is not None:
    try:
        nuke.removeOnScriptLoad(_old_script_load_cb)
    except Exception:
        pass
sys._LL_NUKE_SCRIPT_LOAD_CB = _ll_on_script_load_callback
nuke.addOnScriptLoad(_ll_on_script_load_callback)


# 1. 注册到左侧节点工具栏 (Nodes)
_nodes_root = nuke.menu("Nodes")
toolbar = _nodes_root.findItem("LiangLiangVFX")
if toolbar is not None and hasattr(toolbar, "clearMenu"):
    toolbar.clearMenu()
else:
    toolbar = _nodes_root.addMenu("LiangLiangVFX", icon=user_main_logo)
_populate_ll_menu(toolbar)

# 2. 注册到顶部主菜单栏 (Nuke)
_topbar_root = nuke.menu("Nuke")
topbar = _topbar_root.findItem("LiangLiangVFX")
if topbar is not None and hasattr(topbar, "clearMenu"):
    topbar.clearMenu()
else:
    topbar = _topbar_root.addMenu("LiangLiangVFX")
_populate_ll_menu(topbar)

# 3. 同步最新模块与回调引用至 __main__，保证菜单字符串命令直调最新版本
_ll_sync_main_namespace()