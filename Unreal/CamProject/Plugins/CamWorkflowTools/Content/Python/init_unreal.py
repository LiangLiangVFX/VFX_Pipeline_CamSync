# -*- coding: utf-8 -*-
"""
CamWorkflowTools 启动入口：精准挂载至 UE 5.4 顶部主工具栏 (纯Python免编译稳定版)
- 顶部主工具栏仅保留主入口按钮 [镜头装配] (打开 EUW_UECamImporter 面板)
- 底板测距与 Depth Pro 环境配置由 EUW_UECamImporter 内部按钮触发
- 预装全局单 Tcl/Tk 根解释器防崩溃钩子，彻底杜绝多面板同时开启或反复开关引发的 tcl86t.dll 闪退
Author: LiangLiangArtist
"""
import sys
import unreal


def _ensure_cam_workflow_loaded():
    """安全加载核心模块并激活全局 Tkinter 单根防崩保护"""
    mod = sys.modules.get("LiangLiangUECamWorkflow")
    if mod is None:
        import LiangLiangUECamWorkflow as mod
    if hasattr(mod, "_install_global_single_tk_root_hook"):
        try:
            mod._install_global_single_tk_root_hook()
        except Exception:
            pass
    if hasattr(mod, "_install_render_layer_interop_guard"):
        try:
            mod._install_render_layer_interop_guard()
        except Exception:
            pass
    return mod


def open_cam_importer_widget():
    """打开 EUW 面板 (符合 UE 5.4 PackageName 规范)"""
    _ensure_cam_workflow_loaded()
    widget_pkg_path = "/CamWorkflowTools/EUW_UECamImporter"

    if not unreal.EditorAssetLibrary.does_asset_exist(widget_pkg_path):
        widget_pkg_path = "/Game/EUW_UECamImporter"

    widget_asset = unreal.EditorAssetLibrary.load_asset(widget_pkg_path)
    if widget_asset:
        editor_subsystem = unreal.get_editor_subsystem(unreal.EditorUtilitySubsystem)
        editor_subsystem.spawn_and_register_tab(widget_asset)
        print("[CamWorkflowTools] 成功呼出镜头组装面板！")
    else:
        unreal.EditorDialog.show_message(
            "提示",
            f"未能找到 UI 微件资产:\n{widget_pkg_path}\n请确认已将其移至插件 Content 目录",
            unreal.AppMsgType.OK
        )


def open_image_plate_distance_tool():
    """供 EUW_UECamImporter 内部按钮调用：秒开 ImagePlate 实拍人物透视测距与深度校准面板"""
    mod = _ensure_cam_workflow_loaded()
    mod.show_image_plate_distance_dialog()


def register_toolbar_button():
    """使用 ToolMenus 将主按钮挂载进顶部主工具栏（自动清理旧版多余的独立测距图标）"""
    _ensure_cam_workflow_loaded()
    menus = unreal.ToolMenus.get()

    target_menu_names = [
        "LevelEditor.LevelEditorToolBar.PlayToolBar",
        "LevelEditor.LevelEditorToolBar.User",
        "LevelEditor.LevelEditorToolBar"
    ]

    toolbar = None
    for m_name in target_menu_names:
        toolbar = menus.find_menu(m_name)
        if toolbar:
            break

    if not toolbar:
        print("[CamWorkflowTools] 警告: 未找到合适的顶部工具栏位置")
        return

    section_name = unreal.Name("CamPipelineSection")

    # 清理旧版本曾经挂载在顶部工具栏的多余 [底板测距 / 配置环境] 按钮
    try:
        menus.remove_entry(toolbar.menu_name, section_name, unreal.Name("MeasureImagePlateBtn"))
    except Exception:
        pass

    # 仅保留唯一主按钮：镜头装配
    entry = unreal.ToolMenuEntry(
        name=unreal.Name("OpenCamImporterBtn"),
        type=unreal.MultiBlockType.TOOL_BAR_BUTTON
    )
    entry.set_label(unreal.Text("镜头装配"))
    entry.set_tool_tip(unreal.Text("点击打开 Maya 镜头交付与自动化组装面板"))
    entry.set_string_command(
        type=unreal.ToolMenuStringCommandType.PYTHON,
        custom_type="",
        string="import init_unreal; init_unreal.open_cam_importer_widget()"
    )
    entry.set_icon(unreal.Name("EditorStyle"), unreal.Name("ClassIcon.CineCameraActor"))
    toolbar.add_menu_entry(section_name, entry)

    menus.refresh_all_widgets()
    print("[CamWorkflowTools] 顶部工具栏主按钮 [镜头装配] 已挂载！")


try:
    register_toolbar_button()
except Exception as e:
    print(f"[CamWorkflowTools] 挂载按钮失败: {e}")