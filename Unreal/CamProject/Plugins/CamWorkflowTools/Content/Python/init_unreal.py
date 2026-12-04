# -*- coding: utf-8 -*-
"""
CamWorkflowTools 启动入口：精准挂载至 UE 5.4 顶部主工具栏 (纯Python免编译稳定版)
- 顶部主工具栏 [镜头装配] 相机下拉按钮提供三项选择：相机导入 / AI 测距 / 渲染分层
- 预装全局单 Tcl/Tk 根解释器防崩溃钩子与 MRQ 渲染完成监控，确保多面板稳定切换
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
    try:
        from ll_pipeline import mrq_monitor
        mrq_monitor.ensure_mrq_render_finish_monitor_active(tag="RenderLayer")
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
    """呼出 ImagePlate 实拍人物透视测距与深度校准面板"""
    mod = _ensure_cam_workflow_loaded()
    mod.show_image_plate_distance_dialog()


def open_render_layer_tool():
    """呼出场景渲染分层与 MRQ 队列管理面板"""
    _ensure_cam_workflow_loaded()
    try:
        from ll_pipeline import tk_ui_kit
        tk_ui_kit.ensure_unified_tick_pump_active()
    except Exception:
        pass
    mod = sys.modules.get("LiangLiangUERenderLayer")
    if mod is None:
        import LiangLiangUERenderLayer as mod
    mod.show_render_layer_dialog()


_TOOLBAR_MENU_ACTIONS = (
    (
        "ActionCamImporter",
        "相机导入",
        "打开 Maya 镜头交付与自动化组装面板",
        "ClassIcon.CineCameraActor",
        "import init_unreal; init_unreal.open_cam_importer_widget()",
    ),
    (
        "ActionAIDistance",
        "AI 测距",
        "打开 ImagePlate 实拍人物透视测距与深度校准面板",
        "Icons.Adjust",
        "import init_unreal; init_unreal.open_image_plate_distance_tool()",
    ),
    (
        "ActionRenderLayer",
        "渲染分层",
        "打开场景渲染分层与 MRQ 队列管理面板",
        "ClassIcon.LevelSequence",
        "import init_unreal; init_unreal.open_render_layer_tool()",
    ),
)


def register_toolbar_button():
    """使用 ToolMenus 在顶部工具栏挂载 [镜头装配] 下拉菜单按钮（相机导入 / AI 测距 / 渲染分层）"""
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
    combo_name = unreal.Name("OpenCamImporterBtn")
    sub_menu_name = unreal.Name(f"{toolbar.menu_name}.OpenCamImporterBtn")

    # 清理旧版本/重加载遗留的按钮和子菜单项，保证幂等注册
    for old_name in ("MeasureImagePlateBtn", "OpenCamImporterBtn"):
        try:
            menus.remove_entry(toolbar.menu_name, section_name, unreal.Name(old_name))
        except Exception:
            pass
    if hasattr(menus, "remove_menu"):
        try:
            menus.remove_menu(sub_menu_name)
        except Exception:
            pass

    combo_type = getattr(
        unreal.MultiBlockType,
        "TOOL_BAR_COMBO_BUTTON",
        unreal.MultiBlockType.TOOL_BAR_BUTTON,
    )
    combo_entry = unreal.ToolMenuEntry(
        name=combo_name,
        type=combo_type,
    )
    combo_entry.set_label(unreal.Text("镜头装配"))
    combo_entry.set_tool_tip(unreal.Text("点击选择：相机导入 / AI 测距 / 渲染分层"))
    combo_entry.set_icon(unreal.Name("EditorStyle"), unreal.Name("ClassIcon.CineCameraActor"))
    toolbar.add_menu_entry(section_name, combo_entry)

    if hasattr(menus, "register_menu") and hasattr(unreal, "MultiBoxType"):
        sub_menu = menus.register_menu(
            sub_menu_name,
            unreal.Name(),
            unreal.MultiBoxType.MENU,
            False,
        )
    else:
        sub_menu = menus.extend_menu(sub_menu_name)

    if sub_menu:
        menu_section = unreal.Name("CamWorkflowActions")
        if hasattr(sub_menu, "add_section"):
            sub_menu.add_section(menu_section, unreal.Text("镜头工作流"))
        item_type = getattr(
            unreal.MultiBlockType,
            "MENU_ENTRY",
            unreal.MultiBlockType.TOOL_BAR_BUTTON,
        )
        for item_name, label, tip, icon_name, py_cmd in _TOOLBAR_MENU_ACTIONS:
            item = unreal.ToolMenuEntry(
                name=unreal.Name(item_name),
                type=item_type,
            )
            item.set_label(unreal.Text(label))
            item.set_tool_tip(unreal.Text(tip))
            item.set_icon(unreal.Name("EditorStyle"), unreal.Name(icon_name))
            item.set_string_command(
                type=unreal.ToolMenuStringCommandType.PYTHON,
                custom_type="",
                string=py_cmd,
            )
            sub_menu.add_menu_entry(menu_section, item)

    menus.refresh_all_widgets()
    print("[CamWorkflowTools] 顶部工具栏主按钮 [镜头装配] 下拉菜单已挂载！")


try:
    register_toolbar_button()
except Exception as e:
    print(f"[CamWorkflowTools] 挂载按钮失败: {e}")