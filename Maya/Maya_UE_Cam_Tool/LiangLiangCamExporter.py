# -*- coding: utf-8 -*-
"""
Maya -> UE 镜头交付标准工具 v1.0.0
- 智能向上嗅探 ue/workarea 交付路径
- 原样保留集数大小写格式
- 底部集成 GitHub 与 YouTube 链接跳转
Author: LiangLiangArtist
Contact: liangliangvfx@gmail.com
"""

import os
import re
import time
import importlib
import subprocess
import webbrowser
import maya.cmds as cmds
import maya.mel as mel

VERSION = "v1.0.0"

class MayaToUECamExporterUI(object):
    def __init__(self):
        self.win_name = "MayaToUECamExporter_Layout_Win"
        self.ref_dummy_grp = "UE_Mannequin_Ref_TempGrp"
        self.interactive_scale_grp = "UE_Interactive_Scale_Pivot_Grp"
        self.original_grp_pos = None
        self._is_dragging_scale = False
        self._drag_start_scale = None
        self._scale_updating = False
        self._last_drag_val = None
        self._last_refresh_ts = 0.0
        self._pending_refresh_seq = 0
        self._trailing_refresh_scheduled = False
        self._drag_clip_checked = False
        self._last_feedback_state = None
        self.scale_badge_lbl = None
        self.scale_status_lbl = None
        self._focus_filter = None
        self._qt_app_ref = None
        self.show_ui()

    def get_readable_fps(self):
        time_unit = cmds.currentUnit(query=True, time=True)
        fps_map = {
            'film': '24 fps (Film)',
            'pal': '25 fps (PAL)',
            'ntsc': '30 fps (NTSC)',
            'show': '48 fps',
            'palf': '50 fps',
            'ntscf': '60 fps',
            '23.976fps': '23.976 fps',
            '24fps': '24 fps',
            '25fps': '25 fps',
            '29.97fps': '29.97 fps',
            '30fps': '30 fps',
            '48fps': '48 fps',
            '50fps': '50 fps',
            '59.94fps': '59.94 fps',
            '60fps': '60 fps',
            'game': '15 fps'
        }
        return fps_map.get(time_unit, f"{time_unit}")

    def resolve_default_export_dir(self, scene_path):
        """
        向上回溯检测 UE 规范目录：
        路径规范：.../{ShotID}/ue/workarea/
        若向上逐级遍历找到已存在的 ue/workarea，则优先使用；
        否则兜底默认保存至当前 Maya 工程同级文件夹。
        """
        if not scene_path:
            return cmds.workspace(query=True, rootDirectory=True).replace('\\', '/')

        current_dir = os.path.normpath(os.path.dirname(scene_path)).replace('\\', '/')
        fallback_dir = current_dir

        check_dir = current_dir
        for _ in range(6):
            target_ue_workarea = os.path.normpath(os.path.join(check_dir, "ue", "workarea")).replace('\\', '/')
            if os.path.exists(target_ue_workarea) and os.path.isdir(target_ue_workarea):
                print(f"[CamExporter] 成功智能嗅探到 UE 工作区目录: {target_ue_workarea}")
                return target_ue_workarea

            if os.path.basename(check_dir).lower() == "workarea":
                parent = os.path.basename(os.path.dirname(check_dir)).lower()
                if parent == "ue" and os.path.exists(check_dir):
                    return check_dir

            parent_dir = os.path.dirname(check_dir)
            if parent_dir == check_dir:
                break
            check_dir = parent_dir

        print(f"[CamExporter] 未检测到 ue/workarea 文件夹，回退至工程同级目录: {fallback_dir}")
        return fallback_dir

    def show_ui(self):
        self._cleanup_focus_filter()
        if cmds.window(self.win_name, exists=True):
            cmds.deleteUI(self.win_name)

        self.win = cmds.window(
            self.win_name, 
            title=f"Maya -> UE 镜头交付工具 {VERSION} [LiangLiangArtist]", 
            widthHeight=(410, 745), 
            sizeable=True
        )
        
        main_layout = cmds.columnLayout(adjustableColumn=True, rowSpacing=4, columnOffset=["both", 12])
        
        cmds.separator(height=5, style='none')
        cmds.text(label=f"【 Maya -> UE 镜头交付工具 {VERSION} 】", font="boldLabelFont", align="center")
        cmds.separator(height=4, style='in')

        # ----------------- 区域 1：镜头基本信息与帧率规范 -----------------
        scene_path = cmds.file(query=True, sceneName=True)
        shot_name, ep_name, is_empty_scene = self.parse_shot_info(scene_path)

        orig_start_f = int(cmds.playbackOptions(query=True, minTime=True))
        orig_end_f = int(cmds.playbackOptions(query=True, maxTime=True))
        duration = orig_end_f - orig_start_f + 1

        plate_start_default = 1001 if orig_start_f in [0, 1] else orig_start_f
        plate_end_default = plate_start_default + duration - 1

        fps_text = self.get_readable_fps()

        cmds.frameLayout(label=" 镜头基本信息与帧率规范 ", collapsable=False, marginWidth=6, marginHeight=5)
        cmds.columnLayout(adjustableColumn=True, rowSpacing=2)

        if is_empty_scene:
            cmds.text(
                label="⚠️ 当前为未命名的空工程，未能识别镜头信息，请核对输入", 
                backgroundColor=[0.42, 0.35, 0.18], 
                height=22,
                align="center",
                font="boldLabelFont"
            )
            cmds.separator(height=2, style='none')
        
        self.shot_field = cmds.textFieldGrp(
            label="镜头号 (Shot):", 
            text=shot_name, 
            placeholderText="如: 2180 (空场景请手动输入)",
            columnWidth2=(120, 235),
            changeCommand=lambda x: self.update_preview_lbl()
        )
        self.ep_field = cmds.textFieldGrp(
            label="集数 (Episode):", 
            text=ep_name, 
            placeholderText="如: ep28 或 EP28",
            columnWidth2=(120, 235)
        )
        self.scene_frame_grp = cmds.intFieldGrp(
            numberOfFields=2, 
            label="Maya 原始帧区间:", 
            value1=orig_start_f, 
            value2=orig_end_f, 
            enable=False,
            columnWidth3=(120, 105, 105)
        )
        self.fps_field = cmds.textFieldGrp(
            label="原始跟踪数据帧速率:", 
            text=fps_text, 
            enable=False,
            columnWidth2=(120, 235)
        )
        self.total_frames_field = cmds.textFieldGrp(
            label="跟踪文件总帧数:", 
            text=f"{duration} 帧 (Frames)", 
            enable=False,
            columnWidth2=(120, 235)
        )
        self.plate_frame_grp = cmds.intFieldGrp(
            numberOfFields=2, 
            label="素材帧命名区间:", 
            value1=plate_start_default, 
            value2=plate_end_default, 
            columnWidth3=(120, 105, 105),
            changeCommand=lambda x: self.update_preview_lbl()
        )
        
        display_shot = shot_name if shot_name else "Shot"
        self.preview_lbl = cmds.text(
            label=f"输出命名: cam{display_shot}_{plate_start_default}_{plate_end_default}.fbx (内部平移至 1~{duration} 帧)", 
            align="center", 
            font="obliqueLabelFont"
        )
        cmds.setParent(main_layout)

        # ----------------- 区域 2：场景缩放与比例对准 -----------------
        cmds.frameLayout(label=" 场景缩放与比例对准 (UE 厘米标准) ", collapsable=False, marginWidth=6, marginHeight=5)
        cmds.columnLayout(adjustableColumn=True, rowSpacing=3)
        
        # 按钮三等分均分布局 (选集打组 -> 参考人偶 -> 清理人偶)
        btn_form = cmds.formLayout(numberOfDivisions=100)
        btn_grp = cmds.button(label="📦 选集打组 (Ctrl+G)", height=25, backgroundColor=[0.25, 0.38, 0.42], command=self.do_native_ctrl_g)
        btn_dummy = cmds.button(label="🧍 生成参考人偶", height=25, backgroundColor=[0.3, 0.35, 0.42], command=self.spawn_ue_dummy)
        btn_clean = cmds.button(label="❌ 清理人偶", height=25, command=self.remove_ue_dummy)

        cmds.formLayout(
            btn_form, edit=True,
            attachForm=[
                (btn_grp, 'top', 0), (btn_grp, 'bottom', 0), (btn_grp, 'left', 0),
                (btn_dummy, 'top', 0), (btn_dummy, 'bottom', 0),
                (btn_clean, 'top', 0), (btn_clean, 'bottom', 0), (btn_clean, 'right', 0)
            ],
            attachPosition=[
                (btn_grp, 'right', 2, 33),
                (btn_dummy, 'left', 2, 33), (btn_dummy, 'right', 2, 66),
                (btn_clean, 'left', 2, 66)
            ]
        )
        cmds.setParent('..')

        cmds.button(
            label="🎯 选跟踪人偶 -> 吸附标准模型并对齐轴心", 
            height=26, 
            backgroundColor=[0.32, 0.42, 0.52], 
            command=self.align_pivot_and_dummy_to_target
        )

        scale_form = cmds.formLayout(numberOfDivisions=100)
        btn_1x = cmds.button(label="🔄 1x (原比例)", height=23, command=lambda x: self.set_scale_val(1))
        btn_100x = cmds.button(label="🚀 100x (标准放大)", height=23, command=lambda x: self.set_scale_val(100))

        initial_scale_val = 100
        initial_max_slider = 500
        if cmds.objExists(self.interactive_scale_grp):
            try:
                scene_s = int(round(cmds.getAttr(f"{self.interactive_scale_grp}.scaleX")))
                if scene_s > 0:
                    initial_scale_val = scene_s
                    if initial_scale_val >= initial_max_slider:
                        initial_max_slider = initial_scale_val * 2
            except Exception:
                pass

        self.scale_badge_lbl = cmds.text(
            label=f"实时倍数: {initial_scale_val}x",
            align="center",
            font="boldLabelFont"
        )

        cmds.formLayout(
            scale_form, edit=True,
            attachForm=[
                (btn_1x, 'top', 0), (btn_1x, 'bottom', 0), (btn_1x, 'left', 0),
                (btn_100x, 'top', 0), (btn_100x, 'bottom', 0),
                (self.scale_badge_lbl, 'top', 0), (self.scale_badge_lbl, 'bottom', 0), (self.scale_badge_lbl, 'right', 0)
            ],
            attachPosition=[
                (btn_1x, 'right', 2, 33),
                (btn_100x, 'left', 2, 33), (btn_100x, 'right', 2, 66),
                (self.scale_badge_lbl, 'left', 2, 66)
            ]
        )
        cmds.setParent('..')

        self.scale_slider = cmds.intSliderGrp(
            label="缩放倍数(整数):",
            field=True,
            minValue=1,
            maxValue=initial_max_slider,
            fieldMinValue=1,
            fieldMaxValue=1000000,
            value=initial_scale_val,
            step=1,
            columnWidth3=(120, 60, 180),
            dragCommand=self.on_scale_slider_dragged,
            changeCommand=self.on_scale_slider_committed
        )
        self._last_feedback_state = None
        self.scale_status_lbl = cmds.text(
            label="",
            align="center",
            font="smallPlainLabelFont",
            height=20
        )
        self.update_scale_feedback(initial_scale_val, is_dragging=False)
        cmds.setParent(main_layout)

        # ----------------- 区域 3：虚幻空间重定向 (按需选用) -----------------
        cmds.frameLayout(label=" 虚幻空间坐标重定向 (可选：解决进UE原点偏远乱晃) ", collapsable=False, marginWidth=6, marginHeight=5)
        cmds.columnLayout(adjustableColumn=True, rowSpacing=3)
        
        recenter_form = cmds.formLayout(numberOfDivisions=100)
        btn_recenter_cam = cmds.button(
            label="🧭 相机首帧水平归零", 
            height=26, 
            backgroundColor=[0.35, 0.45, 0.40],
            annotation="【按需点击】将第1帧相机对准世界(0,0)，在UE挂Actor不会乱晃。不点则保持原位不变！",
            command=self.recenter_cam_start_to_origin
        )
        btn_recenter_sel = cmds.button(
            label="📍 选中目标对准零点", 
            height=26, 
            backgroundColor=[0.38, 0.40, 0.48],
            annotation="【按需点击】单选场景中特定台阶/简模点，将其对准原点",
            command=self.recenter_selection_to_origin
        )
        btn_restore = cmds.button(
            label="↩️ 还原原始世界坐标", 
            height=26, 
            backgroundColor=[0.45, 0.35, 0.35],
            annotation="点击可一键撤销归零操作，完全还原跟踪文件原始绝对坐标",
            command=self.restore_original_coordinates
        )

        cmds.formLayout(
            recenter_form, edit=True,
            attachForm=[
                (btn_recenter_cam, 'top', 0), (btn_recenter_cam, 'bottom', 0), (btn_recenter_cam, 'left', 0),
                (btn_recenter_sel, 'top', 0), (btn_recenter_sel, 'bottom', 0),
                (btn_restore, 'top', 0), (btn_restore, 'bottom', 0), (btn_restore, 'right', 0)
            ],
            attachPosition=[
                (btn_recenter_cam, 'right', 2, 33),
                (btn_recenter_sel, 'left', 2, 33), (btn_recenter_sel, 'right', 2, 66),
                (btn_restore, 'left', 2, 66)
            ]
        )
        cmds.setParent('..')
        cmds.setParent(main_layout)

        # ----------------- 区域 4：资产输出配置 -----------------
        cmds.frameLayout(label=" 导出发布选项 ", collapsable=False, marginWidth=6, marginHeight=5)
        cmds.columnLayout(adjustableColumn=True, rowSpacing=3)

        default_dir = self.resolve_default_export_dir(scene_path)

        cmds.rowLayout(numberOfColumns=3, columnWidth3=(120, 195, 55), adjustableColumn=2)
        cmds.text(label="导出路径:  ", align="right", width=120)
        self.path_field = cmds.textField(text=default_dir)
        cmds.button(label="📂 浏览..", width=55, command=self.browse_dir)
        cmds.setParent('..')

        self.export_mesh_chk = cmds.checkBox(
            label="同时导出选中的匹配简模/点云 (自动排除参考人偶)", 
            value=False
        )
        cmds.setParent(main_layout)

        # ----------------- 底部主按钮与完整作者信息 -----------------
        cmds.separator(height=3, style='none')
        cmds.button(
            label="一键打包导出并输出目录", 
            height=38, 
            backgroundColor=[0.24, 0.46, 0.33], 
            command=self.do_export
        )
        
        cmds.separator(height=3, style='none')
        cmds.text(label=f"Pipeline Tool {VERSION} developed by LiangLiangArtist", align="center", font="obliqueLabelFont")
        cmds.text(label="Contact: liangliangvfx@gmail.com", align="center", font="smallPlainLabelFont")
        
        # GitHub & YouTube 链接跳转按钮行
        social_form = cmds.formLayout(numberOfDivisions=100)
        btn_github = cmds.button(
            label="🐙 GitHub", 
            height=24, 
            backgroundColor=[0.22, 0.24, 0.28],
            command=lambda x: webbrowser.open_new_tab("https://github.com/LiangLiangVFX")
        )
        btn_youtube = cmds.button(
            label="▶️ YouTube", 
            height=24, 
            backgroundColor=[0.38, 0.20, 0.20],
            command=lambda x: webbrowser.open_new_tab("https://www.youtube.com/@zhaol2259")
        )

        cmds.formLayout(
            social_form, edit=True,
            attachForm=[
                (btn_github, 'top', 0), (btn_github, 'bottom', 0), (btn_github, 'left', 20),
                (btn_youtube, 'top', 0), (btn_youtube, 'bottom', 0), (btn_youtube, 'right', 20)
            ],
            attachPosition=[
                (btn_github, 'right', 4, 50),
                (btn_youtube, 'left', 4, 50)
            ]
        )
        cmds.setParent('..')

        cmds.separator(height=4, style='none')
        cmds.showWindow(self.win)
        self._install_click_outside_clear_focus()

    @staticmethod
    def _import_maya_qt():
        """安全加载 Maya 当前版本内置的 PySide6 / PySide2 与 OpenMayaUI"""
        for qt_pkg, shib_pkg in (("PySide6", "shiboken6"), ("PySide2", "shiboken2")):
            try:
                qt_core = importlib.import_module(f"{qt_pkg}.QtCore")
                qt_widgets = importlib.import_module(f"{qt_pkg}.QtWidgets")
                shiboken = importlib.import_module(shib_pkg)
                omui = importlib.import_module("maya.OpenMayaUI")
                return qt_core, qt_widgets, shiboken, omui
            except Exception:
                continue
        return None, None, None, None

    def _cleanup_focus_filter(self):
        old_filter = getattr(self, "_focus_filter", None)
        app = getattr(self, "_qt_app_ref", None)
        if old_filter is not None and app is not None:
            try:
                app.removeEventFilter(old_filter)
            except Exception:
                pass
        self._focus_filter = None
        self._qt_app_ref = None

    def _install_click_outside_clear_focus(self):
        """
        为 Maya 工具窗口安装 Qt 事件过滤：
        点击窗口空白处、滑块、按钮或窗口外（如视口）时，立即清除本工具输入框焦点，停止光标闪烁。
        """
        qt_core, qt_widgets, shiboken, omui = self._import_maya_qt()
        if not all((qt_core, qt_widgets, shiboken, omui)):
            return False

        try:
            app = qt_widgets.QApplication.instance() if hasattr(qt_widgets, "QApplication") else None
            if app is None:
                return False

            win_key = getattr(self, "win", None) or self.win_name
            ptr = omui.MQtUtil.findWindow(win_key)
            if ptr is None and win_key != self.win_name:
                ptr = omui.MQtUtil.findWindow(self.win_name)
            if ptr is None:
                return False

            qt_win = shiboken.wrapInstance(int(ptr), qt_widgets.QWidget)
            if qt_win is None or not shiboken.isValid(qt_win):
                return False

            click_focus = getattr(qt_core.Qt, "ClickFocus", None)
            if click_focus is None:
                fp_enum = getattr(qt_core.Qt, "FocusPolicy", None)
                click_focus = getattr(fp_enum, "ClickFocus", None) if fp_enum is not None else None
            if click_focus is not None and hasattr(qt_win, "setFocusPolicy"):
                qt_win.setFocusPolicy(click_focus)

            ev_cls = qt_core.QEvent
            ev_mouse_press = getattr(ev_cls, "MouseButtonPress", None) or getattr(getattr(ev_cls, "Type", None), "MouseButtonPress", None)
            ev_win_deact = getattr(ev_cls, "WindowDeactivate", None) or getattr(getattr(ev_cls, "Type", None), "WindowDeactivate", None)
            ev_app_deact = getattr(ev_cls, "ApplicationDeactivate", None) or getattr(getattr(ev_cls, "Type", None), "ApplicationDeactivate", None)

            input_types = [t for t in (
                getattr(qt_widgets, "QLineEdit", None),
                getattr(qt_widgets, "QTextEdit", None),
                getattr(qt_widgets, "QPlainTextEdit", None),
                getattr(qt_widgets, "QAbstractSpinBox", None),
            ) if t is not None]
            input_tuple = tuple(input_types)
            menu_cls = getattr(qt_widgets, "QMenu", None)

            def _is_text_input(widget):
                cur = widget
                steps = 0
                while cur is not None and steps < 5:
                    if not shiboken.isValid(cur):
                        return False
                    if input_tuple and isinstance(cur, input_tuple):
                        return True
                    if cur is qt_win:
                        break
                    cur = cur.parentWidget() if hasattr(cur, "parentWidget") else None
                    steps += 1
                return False

            class _ClearFocusEventFilter(qt_core.QObject):
                def eventFilter(self, obj, event):
                    try:
                        if not shiboken.isValid(qt_win):
                            return False
                        ev_type = event.type()
                        if ev_type not in (ev_mouse_press, ev_win_deact, ev_app_deact):
                            return False

                        focus_w = app.focusWidget()
                        if focus_w is None or not shiboken.isValid(focus_w):
                            return False
                        if not qt_win.isAncestorOf(focus_w) or not _is_text_input(focus_w):
                            return False

                        if ev_type in (ev_win_deact, ev_app_deact):
                            if ev_type == ev_app_deact or obj is qt_win:
                                focus_w.clearFocus()
                            return False

                        if not isinstance(obj, qt_widgets.QWidget) or not shiboken.isValid(obj):
                            return False
                        if menu_cls is not None and isinstance(obj, menu_cls):
                            return False
                        if _is_text_input(obj):
                            return False

                        focus_w.clearFocus()
                        if (obj is qt_win or qt_win.isAncestorOf(obj)) and hasattr(qt_win, "setFocus"):
                            qt_win.setFocus()
                    except Exception:
                        pass
                    return False

            self._cleanup_focus_filter()
            flt = _ClearFocusEventFilter(qt_win)
            self._focus_filter = flt
            self._qt_app_ref = app
            app.installEventFilter(flt)
            if hasattr(qt_win, "destroyed"):
                try:
                    qt_win.destroyed.connect(self._cleanup_focus_filter)
                except Exception:
                    pass
            return True
        except Exception:
            return False

    def parse_shot_info(self, scene_path):
        """解析工程名。保留原始大小写格式，不进行大写强制转换"""
        if not scene_path:
            return "", "", True

        shot, ep = "", ""
        file_name = os.path.splitext(os.path.basename(scene_path))[0]
        
        # 识别集数：保持原样大小写
        ep_match = re.search(r'(ep[_\-]?\d+)', file_name, re.IGNORECASE)
        if ep_match:
            ep = ep_match.group(1).replace('_', '').replace('-', '')

        cleaned_name = re.sub(r'[_\-]v\d+', '', file_name, flags=re.IGNORECASE)
        cleaned_name = re.sub(r'[_\-]version\d+', '', cleaned_name, flags=re.IGNORECASE)

        ep_shot_match = re.search(r'ep[_\-]?\d+[_\-](\d{3,5})', file_name, re.IGNORECASE)
        if ep_shot_match:
            shot = ep_shot_match.group(1)
        else:
            tokens = re.split(r'[_\-\s]+', cleaned_name)
            found_shot = None
            for token in tokens:
                if token.isdigit() and 3 <= len(token) <= 5:
                    if ep and token not in ep:
                        found_shot = token
                        break
                    elif not ep:
                        found_shot = token
                        break
            if found_shot:
                shot = found_shot
            else:
                shot_matches = re.findall(r'(\d{3,5})', cleaned_name)
                if shot_matches:
                    for sm in reversed(shot_matches):
                        if ep and sm not in ep:
                            shot = sm
                            break
                        elif not ep:
                            shot = sm
                            break

        is_empty = (not shot and not ep)
        return shot, ep, is_empty

    def recenter_cam_start_to_origin(self, *args):
        src_cam, _ = self.find_target_camera()
        if not src_cam:
            cmds.confirmDialog(title="提示", message="请先选定跟踪相机！", button=["好的"], icon="warning")
            return

        if not cmds.objExists(self.interactive_scale_grp):
            self.do_native_ctrl_g()

        if not cmds.objExists(self.interactive_scale_grp):
            return

        if self.original_grp_pos is None:
            self.original_grp_pos = cmds.xform(self.interactive_scale_grp, query=True, worldSpace=True, translation=True)

        orig_start = cmds.intFieldGrp(self.scene_frame_grp, query=True, value1=True)
        cur_t = cmds.currentTime(query=True)
        cmds.currentTime(orig_start)
        cam_pos = cmds.xform(src_cam, query=True, worldSpace=True, translation=True)
        cmds.currentTime(cur_t)

        delta_x = -cam_pos[0]
        delta_z = -cam_pos[2]

        grp_pos = cmds.xform(self.interactive_scale_grp, query=True, worldSpace=True, translation=True)
        cmds.xform(self.interactive_scale_grp, worldSpace=True, translation=[grp_pos[0] + delta_x, grp_pos[1], grp_pos[2] + delta_z])

        if cmds.objExists(self.ref_dummy_grp):
            d_pos = cmds.xform(self.ref_dummy_grp, query=True, worldSpace=True, translation=True)
            cmds.xform(self.ref_dummy_grp, worldSpace=True, translation=[d_pos[0] + delta_x, d_pos[1], d_pos[2] + delta_z])

        cmds.inViewMessage(
            amg='已将 <hl>相机首帧水平坐标归零</hl>！相机与简模相对运动保持 100% 无损。若需原位可点【还原】。', 
            pos='topCenter', 
            fade=True
        )

    def recenter_selection_to_origin(self, *args):
        sel = cmds.ls(selection=True, long=True) or []
        candidates = [s for s in sel if self.ref_dummy_grp not in s and self.interactive_scale_grp != s]
        if not candidates:
            cmds.confirmDialog(title="提示", message="请在场景中先选中一个你想作为世界原点的物体或顶点！", button=["好的"], icon="information")
            return

        if not cmds.objExists(self.interactive_scale_grp):
            self.do_native_ctrl_g()

        if not cmds.objExists(self.interactive_scale_grp):
            return

        if self.original_grp_pos is None:
            self.original_grp_pos = cmds.xform(self.interactive_scale_grp, query=True, worldSpace=True, translation=True)

        target_obj = candidates[0]
        bbox = cmds.exactWorldBoundingBox(target_obj)
        target_center = [(bbox[0] + bbox[3]) * 0.5, bbox[1], (bbox[2] + bbox[5]) * 0.5]

        delta_x = -target_center[0]
        delta_y = -target_center[1]
        delta_z = -target_center[2]

        grp_pos = cmds.xform(self.interactive_scale_grp, query=True, worldSpace=True, translation=True)
        cmds.xform(self.interactive_scale_grp, worldSpace=True, translation=[grp_pos[0] + delta_x, grp_pos[1] + delta_y, grp_pos[2] + delta_z])

        if cmds.objExists(self.ref_dummy_grp):
            cmds.xform(self.ref_dummy_grp, worldSpace=True, translation=[0, 0, 0])

        cmds.inViewMessage(amg='已将所选目标基准点 <hl>对齐世界零点 (0,0,0)</hl>！', pos='topCenter', fade=True)

    def restore_original_coordinates(self, *args):
        if self.original_grp_pos and cmds.objExists(self.interactive_scale_grp):
            cmds.xform(self.interactive_scale_grp, worldSpace=True, translation=self.original_grp_pos)
            cmds.inViewMessage(amg='已 <hl>100% 还原为原始世界坐标位置</hl>！与简模原位保持绝对一致。', pos='topCenter', fade=True)
        else:
            cmds.inViewMessage(amg='当前场景本就在原始世界坐标状态，无需还原。', pos='topCenter', fade=True)

    def align_pivot_and_dummy_to_target(self, *args):
        sel = cmds.ls(selection=True, long=True) or []
        target_candidates = [s for s in sel if self.ref_dummy_grp not in s and self.interactive_scale_grp != s]
        
        if not target_candidates:
            cmds.confirmDialog(
                title="选择提示", 
                message="请先在场景中【单选跟踪师自带的参考物/人偶】！\n然后再次点击此按钮即可完成吸附对准。", 
                button=["好的"], 
                icon="information"
            )
            return

        target_obj = target_candidates[0]
        bbox = cmds.exactWorldBoundingBox(target_obj)
        foot_x = (bbox[0] + bbox[3]) * 0.5
        foot_y = bbox[1]
        foot_z = (bbox[2] + bbox[5]) * 0.5

        if cmds.objExists(self.interactive_scale_grp):
            # 在已缩放状态下直接改枢轴会导致子物体世界偏移，先测算代表子节点坐标并在改完后补偿位移
            children = cmds.listRelatives(self.interactive_scale_grp, children=True, fullPath=True) or []
            probe = children[0] if children else None
            before_pos = cmds.xform(probe, query=True, worldSpace=True, rotatePivot=True) if probe else None

            cmds.xform(self.interactive_scale_grp, worldSpace=True, pivots=[foot_x, foot_y, foot_z])

            if probe and before_pos:
                after_pos = cmds.xform(probe, query=True, worldSpace=True, rotatePivot=True)
                comp_x = before_pos[0] - after_pos[0]
                comp_y = before_pos[1] - after_pos[1]
                comp_z = before_pos[2] - after_pos[2]
                if abs(comp_x) > 1e-6 or abs(comp_y) > 1e-6 or abs(comp_z) > 1e-6:
                    grp_pos = cmds.xform(self.interactive_scale_grp, query=True, worldSpace=True, translation=True)
                    cmds.xform(
                        self.interactive_scale_grp,
                        worldSpace=True,
                        translation=[grp_pos[0] + comp_x, grp_pos[1] + comp_y, grp_pos[2] + comp_z]
                    )
                    if self.original_grp_pos is not None:
                        self.original_grp_pos = [
                            self.original_grp_pos[0] + comp_x,
                            self.original_grp_pos[1] + comp_y,
                            self.original_grp_pos[2] + comp_z,
                        ]

        if cmds.objExists(self.ref_dummy_grp):
            dummy_bbox = cmds.exactWorldBoundingBox(self.ref_dummy_grp)
            dummy_foot_y = dummy_bbox[1]
            cur_pos = cmds.xform(self.ref_dummy_grp, query=True, worldSpace=True, translation=True)
            offset_y = cur_pos[1] - dummy_foot_y
            cmds.xform(self.ref_dummy_grp, worldSpace=True, translation=[foot_x, foot_y + offset_y, foot_z])
        else:
            self.spawn_ue_dummy()
            if cmds.objExists(self.ref_dummy_grp):
                dummy_bbox = cmds.exactWorldBoundingBox(self.ref_dummy_grp)
                dummy_foot_y = dummy_bbox[1]
                cur_pos = cmds.xform(self.ref_dummy_grp, query=True, worldSpace=True, translation=True)
                offset_y = cur_pos[1] - dummy_foot_y
                cmds.xform(self.ref_dummy_grp, worldSpace=True, translation=[foot_x, foot_y + offset_y, foot_z])

        cmds.inViewMessage(
            amg='已完成 <hl>轴心对齐 + 人偶吸附</hl>！现在调整缩放，物体将原地缩放，小人不再飞走！', 
            pos='topCenter', 
            fade=True
        )

    def update_preview_lbl(self):
        shot = cmds.textFieldGrp(self.shot_field, query=True, text=True).strip() or "Shot"
        p_start = cmds.intFieldGrp(self.plate_frame_grp, query=True, value1=True)
        p_end = cmds.intFieldGrp(self.plate_frame_grp, query=True, value2=True)
        orig_s = cmds.intFieldGrp(self.scene_frame_grp, query=True, value1=True)
        orig_e = cmds.intFieldGrp(self.scene_frame_grp, query=True, value2=True)
        duration = orig_e - orig_s + 1
        
        cmds.textFieldGrp(self.total_frames_field, edit=True, text=f"{duration} 帧 (Frames)")
        cmds.textFieldGrp(self.fps_field, edit=True, text=self.get_readable_fps())
        cmds.text(self.preview_lbl, edit=True, label=f"输出命名: cam{shot}_{p_start}_{p_end}.fbx (内部平移至 1~{duration} 帧)")

    def fix_viewport_clipping(self):
        cameras = cmds.ls(type='camera') or []
        for c in cameras:
            try:
                cur_far = cmds.getAttr(f"{c}.farClipPlane")
                if cur_far is None or float(cur_far) < 10000000.0:
                    cmds.setAttr(f"{c}.farClipPlane", 10000000.0)
                cur_near = cmds.getAttr(f"{c}.nearClipPlane")
                if cur_near is None or abs(float(cur_near) - 1.0) > 1e-4:
                    cmds.setAttr(f"{c}.nearClipPlane", 1.0)
            except Exception:
                pass

    def get_dummy_file_path(self):
        possible_dirs = []
        try:
            cur_script = os.path.abspath(__file__)
            possible_dirs.append(os.path.dirname(cur_script))
        except:
            pass

        user_script_dir = cmds.internalVar(userScriptDir=True)
        possible_dirs.append(user_script_dir)
        user_home = os.path.expanduser('~')
        possible_dirs.append(os.path.join(user_home, "Documents", "maya", "scripts"))
        possible_dirs.append(os.path.join(user_home, "Documents", "maya", "2023", "scripts"))
        possible_dirs.append(os.path.join(user_home, "Documents", "maya", "2023", "zh_CN", "scripts"))
        possible_dirs.append(os.path.join(user_home, "Documents", "maya", "2024", "scripts"))
        possible_dirs.append(os.path.join(user_home, "Documents", "maya", "2024", "zh_CN", "scripts"))

        scene_dir = cmds.workspace(query=True, rootDirectory=True)
        if scene_dir:
            possible_dirs.append(scene_dir)

        for d in possible_dirs:
            if not d: continue
            for name in ["SM_Pose.fbx", "SM_Pose.obj", "sm_pose.fbx", "sm_pose.obj"]:
                chk_path = os.path.join(d, name).replace('\\', '/')
                if os.path.exists(chk_path):
                    return chk_path
        return None

    def spawn_ue_dummy(self, *args):
        self.remove_ue_dummy()
        
        if not cmds.pluginInfo('fbxmaya', query=True, loaded=True):
            try: cmds.loadPlugin('fbxmaya')
            except: pass

        dummy_model_path = self.get_dummy_file_path()

        if dummy_model_path and os.path.exists(dummy_model_path):
            imported = cmds.file(
                dummy_model_path, 
                i=True, 
                returnNewNodes=True, 
                ignoreVersion=True, 
                namespace="SM_POSE_REF",
                options="fbx"
            )
            dummy_grp = cmds.group(imported, name=self.ref_dummy_grp)
            cmds.inViewMessage(amg=f'成功载入专属模型: <hl>{os.path.basename(dummy_model_path)}</hl>！', pos='topCenter', fade=True)
        else:
            body = cmds.polyCylinder(r=22, h=145, sx=12, sy=1, sz=1, name="UE_Dummy_Body")[0]
            cmds.move(0, 72.5, 0, body)
            head = cmds.polySphere(r=16, sx=12, sy=8, name="UE_Dummy_Head")[0]
            cmds.move(0, 162.5, 0, head)
            dummy_grp = cmds.group(body, head, name=self.ref_dummy_grp)
            cmds.inViewMessage(amg='<hl>未找到 SM_Pose.fbx</hl>，已生成临时参考人偶。', pos='topCenter', fade=True)

        cmds.setAttr(f"{dummy_grp}.overrideEnabled", 1)
        cmds.setAttr(f"{dummy_grp}.overrideDisplayType", 2)

        src_cam, _ = self.find_target_camera()
        if src_cam:
            cam_pos = cmds.xform(src_cam, query=True, worldSpace=True, translation=True)
            cmds.xform(dummy_grp, worldSpace=True, translation=[cam_pos[0], cam_pos[1], cam_pos[2]])

        self.fix_viewport_clipping()

    def remove_ue_dummy(self, *args):
        if cmds.objExists(self.ref_dummy_grp):
            cmds.delete(self.ref_dummy_grp)
        if cmds.namespace(exists="SM_POSE_REF"):
            cmds.namespace(removeNamespace="SM_POSE_REF", mergeNamespaceWithRoot=True)

    def _safe_set_uniform_scale(self, target_grp, scale_xyz):
        """安全设置统一缩放值：跳过锁定/不可写通道并防止 <= 0 引起视口矩阵异常"""
        if not target_grp or not cmds.objExists(target_grp):
            return False
        if isinstance(scale_xyz, (list, tuple)) and len(scale_xyz) == 3:
            vals = [max(1.0, float(v)) for v in scale_xyz]
        else:
            v = max(1.0, float(scale_xyz))
            vals = [v, v, v]

        for axis, val_f in zip(("scaleX", "scaleY", "scaleZ"), vals):
            plug = f"{target_grp}.{axis}"
            if not cmds.objExists(plug):
                continue
            try:
                if cmds.getAttr(plug, lock=True):
                    cmds.setAttr(plug, lock=False)
            except Exception:
                pass
            try:
                if cmds.getAttr(plug, settable=True):
                    cmds.setAttr(plug, val_f)
            except Exception:
                pass
        return True

    def _exec_viewport_refresh(self):
        try:
            cmds.refresh(currentView=True)
        except Exception:
            try:
                cmds.refresh()
            except Exception:
                pass

    def _safe_refresh_viewport(self, throttled=False):
        """安全请求当前视口刷新：拖拽时限频 <= ~40fps 防止重绘积压卡顿，停手时通过单次 evalDeferred 补齐尾帧"""
        self._pending_refresh_seq += 1
        if not throttled:
            self._last_refresh_ts = time.monotonic()
            self._trailing_refresh_scheduled = False
            self._exec_viewport_refresh()
            return

        now_t = time.monotonic()
        if (now_t - self._last_refresh_ts) >= 0.025:
            self._last_refresh_ts = now_t
            self._trailing_refresh_scheduled = False
            self._exec_viewport_refresh()
            return

        if not self._trailing_refresh_scheduled and hasattr(cmds, "evalDeferred"):
            self._trailing_refresh_scheduled = True
            scheduled_seq = self._pending_refresh_seq

            def _trailing_refresh():
                cur_seq = self._pending_refresh_seq
                self._trailing_refresh_scheduled = False
                if cur_seq >= scheduled_seq and self._is_dragging_scale and not self._scale_updating:
                    self._last_refresh_ts = time.monotonic()
                    self._exec_viewport_refresh()

            try:
                cmds.evalDeferred(_trailing_refresh)
            except Exception:
                self._trailing_refresh_scheduled = False

    def update_scale_feedback(self, val, is_dragging=False):
        """实时更新缩放倍数文本与状态反馈条"""
        try:
            safe_val = max(1, int(round(float(val))))
        except Exception:
            safe_val = 1

        has_grp = bool(cmds.objExists(self.interactive_scale_grp))
        cur_state = (has_grp, bool(is_dragging))
        state_changed = (cur_state != self._last_feedback_state)
        self._last_feedback_state = cur_state

        if self.scale_badge_lbl and cmds.text(self.scale_badge_lbl, exists=True):
            try:
                kw = {"edit": True, "label": f"实时倍数: {safe_val}x"}
                if state_changed:
                    kw["backgroundColor"] = [0.22, 0.36, 0.30] if has_grp else [0.35, 0.30, 0.20]
                cmds.text(self.scale_badge_lbl, **kw)
            except Exception:
                pass

        if self.scale_status_lbl and cmds.text(self.scale_status_lbl, exists=True):
            try:
                if has_grp:
                    grp_short = self.interactive_scale_grp.split('|')[-1]
                    if is_dragging:
                        status_txt = f"⚡ 实时预览中: {safe_val}x（组: {grp_short} · 松手记录撤销）"
                        bg_col = [0.20, 0.33, 0.28]
                    else:
                        status_txt = f"✅ 已同步: {safe_val}x（组: {grp_short} · 来回拖滑块即时生效）"
                        bg_col = [0.22, 0.26, 0.29]
                else:
                    status_txt = f"⚠️ 暂未打组（当前预设 {safe_val}x）：请先选中相机与模型点击「选集打组」"
                    bg_col = [0.36, 0.28, 0.18]
                kw = {"edit": True, "label": status_txt}
                if state_changed:
                    kw["backgroundColor"] = bg_col
                cmds.text(self.scale_status_lbl, **kw)
            except Exception:
                pass

    def do_native_ctrl_g(self, *args):
        sel = cmds.ls(selection=True, long=True) or []
        if not sel:
            cmds.confirmDialog(title="提示", message="请先在视口或大纲中【全选】需要缩放的相机和所有碎模块！", button=["好的"], icon="information")
            return

        valid_items = [i for i in sel if self.ref_dummy_grp not in i]
        if not valid_items:
            return

        # 若已存在同名缩放组，先恢复1x再安全解组重打组，防止 cmds.delete 误删旧资产或被双倍叠乘缩放
        if cmds.objExists(self.interactive_scale_grp):
            old_grp_long = (cmds.ls(self.interactive_scale_grp, long=True) or [self.interactive_scale_grp])[0]
            old_children = cmds.listRelatives(self.interactive_scale_grp, children=True, fullPath=True) or []
            if old_children:
                try:
                    self._safe_set_uniform_scale(self.interactive_scale_grp, 1.0)
                    ungrouped = cmds.ungroup(self.interactive_scale_grp) or []
                    expanded = []
                    for item in valid_items:
                        if item in (old_grp_long, self.interactive_scale_grp):
                            expanded.extend(ungrouped)
                        else:
                            expanded.append(item)
                    valid_items = expanded
                except Exception:
                    pass
            else:
                try:
                    cmds.delete(self.interactive_scale_grp)
                except Exception:
                    pass
            valid_items = [i for i in (cmds.ls(valid_items, long=True) or []) if self.ref_dummy_grp not in i]
            if not valid_items:
                valid_items = [i for i in (cmds.ls(selection=True, long=True) or []) if self.ref_dummy_grp not in i]

        if not valid_items:
            return

        cmds.select(valid_items, replace=True)
        mel.eval('doGroup 0 1 1;')

        new_sel = cmds.ls(selection=True, long=True) or []
        if not new_sel:
            return
        created_grp = new_sel[0]
        self.interactive_scale_grp = cmds.rename(created_grp, "UE_Interactive_Scale_Pivot_Grp")
        self.original_grp_pos = cmds.xform(self.interactive_scale_grp, query=True, worldSpace=True, translation=True)

        cur_val = cmds.intSliderGrp(self.scale_slider, query=True, value=True)
        self._safe_set_uniform_scale(self.interactive_scale_grp, cur_val)
        self.fix_viewport_clipping()
        self._drag_clip_checked = True
        self.update_scale_feedback(cur_val, is_dragging=False)
        self._safe_refresh_viewport(throttled=False)
        cmds.inViewMessage(amg='已完成<hl>原生 Ctrl+G 打组</hl>！拖动缩放滑块即可实时缩放。', pos='topCenter', fade=True)

    def on_scale_slider_dragged(self, val):
        """
        滑块实时拖动回调：
        - 重入锁 + 同值跳过，防止事件风暴；
        - 临时关闭 Undo 记录做纯内存视口预览，绝不触碰 DAG 结构与 maxValue，确保来回拖拽不崩溃。
        """
        if self._scale_updating:
            return
        try:
            safe_val = max(1, int(round(float(val))))
        except Exception:
            return

        self._scale_updating = True
        try:
            if not cmds.objExists(self.interactive_scale_grp):
                self._is_dragging_scale = False
                self._drag_start_scale = None
                self.update_scale_feedback(safe_val, is_dragging=True)
                return

            if not self._is_dragging_scale:
                try:
                    sx = float(cmds.getAttr(f"{self.interactive_scale_grp}.scaleX"))
                    sy = float(cmds.getAttr(f"{self.interactive_scale_grp}.scaleY"))
                    sz = float(cmds.getAttr(f"{self.interactive_scale_grp}.scaleZ"))
                    self._drag_start_scale = (max(1.0, sx), max(1.0, sy), max(1.0, sz))
                except Exception:
                    self._drag_start_scale = (float(safe_val), float(safe_val), float(safe_val))
                self._is_dragging_scale = True

            if self._last_drag_val == safe_val:
                self.update_scale_feedback(safe_val, is_dragging=True)
                return

            self._last_drag_val = safe_val
            try:
                cmds.undoInfo(stateWithoutFlush=False)
            except Exception:
                pass
            try:
                if not self._drag_clip_checked:
                    self.fix_viewport_clipping()
                    self._drag_clip_checked = True
                self._safe_set_uniform_scale(self.interactive_scale_grp, safe_val)
            finally:
                try:
                    cmds.undoInfo(stateWithoutFlush=True)
                except Exception:
                    pass

            self.update_scale_feedback(safe_val, is_dragging=True)
            self._safe_refresh_viewport(throttled=True)
        finally:
            self._scale_updating = False

    def on_scale_slider_committed(self, val):
        """
        滑块松手 / 输入框回车提交回调：
        - 若之前经过拖拽预览，先恢复起点再打包为单步可撤销的 Undo Chunk 正式提交；
        - 仅在松手提交阶段安全扩展滑槽上限与刷新相机裁剪面。
        """
        if self._scale_updating:
            return
        try:
            safe_val = max(1, int(round(float(val))))
        except Exception:
            return

        self._scale_updating = True
        try:
            if self.scale_slider and cmds.intSliderGrp(self.scale_slider, exists=True):
                cur_max = cmds.intSliderGrp(self.scale_slider, query=True, maxValue=True)
                if safe_val > cur_max:
                    cmds.intSliderGrp(self.scale_slider, edit=True, maxValue=safe_val * 2)

            if not cmds.objExists(self.interactive_scale_grp):
                self._is_dragging_scale = False
                self._drag_start_scale = None
                self._last_drag_val = None
                sel = cmds.ls(selection=True) or []
                if sel:
                    self._scale_updating = False
                    self.do_native_ctrl_g()
                    return
                self.update_scale_feedback(safe_val, is_dragging=False)
                return

            was_dragging = self._is_dragging_scale
            start_scale = self._drag_start_scale
            self._is_dragging_scale = False
            self._drag_start_scale = None
            self._last_drag_val = None

            if was_dragging and start_scale is not None:
                try:
                    cmds.undoInfo(stateWithoutFlush=False)
                except Exception:
                    pass
                try:
                    self._safe_set_uniform_scale(self.interactive_scale_grp, start_scale)
                finally:
                    try:
                        cmds.undoInfo(stateWithoutFlush=True)
                    except Exception:
                        pass

                same_as_start = (
                    abs(start_scale[0] - float(safe_val)) < 1e-6
                    and abs(start_scale[1] - float(safe_val)) < 1e-6
                    and abs(start_scale[2] - float(safe_val)) < 1e-6
                )
                if same_as_start:
                    self.update_scale_feedback(safe_val, is_dragging=False)
                    self._safe_refresh_viewport(throttled=False)
                    return

            chunk_opened = False
            try:
                cmds.undoInfo(openChunk=True, chunkName="UE_Interactive_Scale")
                chunk_opened = True
            except Exception:
                pass
            try:
                self._safe_set_uniform_scale(self.interactive_scale_grp, safe_val)
                self.fix_viewport_clipping()
                self._drag_clip_checked = True
            finally:
                if chunk_opened:
                    try:
                        cmds.undoInfo(closeChunk=True)
                    except Exception:
                        pass

            self.update_scale_feedback(safe_val, is_dragging=False)
            self._safe_refresh_viewport(throttled=False)
        finally:
            self._scale_updating = False

    def set_scale_val(self, val):
        try:
            safe_val = max(1, int(round(float(val))))
        except Exception:
            safe_val = 1
        self._is_dragging_scale = False
        self._drag_start_scale = None
        self._last_drag_val = None

        if self.scale_slider and cmds.intSliderGrp(self.scale_slider, exists=True):
            cur_max = cmds.intSliderGrp(self.scale_slider, query=True, maxValue=True)
            if safe_val > cur_max:
                cmds.intSliderGrp(self.scale_slider, edit=True, maxValue=safe_val * 2)
            cmds.intSliderGrp(self.scale_slider, edit=True, value=safe_val)
        self.on_scale_slider_committed(safe_val)

    def browse_dir(self, *args):
        chosen = None
        if hasattr(cmds, "fileDialog2"):
            res = cmds.fileDialog2(fileMode=3, dialogStyle=2, caption="选择导出目录")
            if res:
                chosen = res[0]
        if chosen:
            norm_dir = os.path.normpath(chosen).replace('\\', '/')
            cmds.textField(self.path_field, edit=True, text=norm_dir)

    def find_target_camera(self):
        default_cams = ['persp', 'top', 'front', 'side']
        selected = cmds.ls(selection=True, long=True) or []

        for item in selected:
            if cmds.nodeType(item) == 'camera':
                p = cmds.listRelatives(item, parent=True, fullPath=True)
                return (p[0], item) if p else (item, item)
            shapes = cmds.listRelatives(item, shapes=True, fullPath=True) or []
            for s in shapes:
                if cmds.nodeType(s) == 'camera':
                    return item, s
            desc = cmds.listRelatives(item, allDescendents=True, fullPath=True) or []
            for d in desc:
                if cmds.nodeType(d) == 'camera':
                    p = cmds.listRelatives(d, parent=True, fullPath=True)
                    return (p[0], d) if p else (d, d)

        all_cams = cmds.ls(type='camera', long=True) or []
        for c in all_cams:
            p = cmds.listRelatives(c, parent=True, fullPath=True)
            if p:
                name_short = p[0].split('|')[-1]
                if name_short not in default_cams and "SM_POSE" not in name_short:
                    return p[0], c

        return None, None

    def is_true_zoom_camera(self, cam_shape, start_frame, end_frame):
        focal_keys = cmds.keyframe(cam_shape, attribute='focalLength', query=True, keyframeCount=True)
        if not focal_keys or focal_keys <= 1:
            return False

        key_values = cmds.keyframe(cam_shape, attribute='focalLength', query=True, valueChange=True) or []
        if key_values:
            max_v = max(key_values)
            min_v = min(key_values)
            if abs(max_v - min_v) > 0.001:
                return True
        return False

    @staticmethod
    def _scale_unwrapped_cam_translation(cam_node, scale_factor):
        """未建缩放组直接导出时，按世界原点等比放大临时相机位移（兼顾关键帧与静态数值）"""
        factor = float(scale_factor)
        if abs(factor - 1.0) < 1e-6:
            return
        for ax in ("translateX", "translateY", "translateZ"):
            plug = f"{cam_node}.{ax}"
            has_keys = False
            try:
                key_cnt = cmds.keyframe(cam_node, attribute=ax, query=True, keyframeCount=True)
                has_keys = bool(key_cnt and key_cnt > 0)
            except Exception:
                has_keys = False
            if has_keys:
                cmds.scaleKey(cam_node, attribute=ax, valueScale=factor, valuePivot=0.0)
            else:
                cur_v = float(cmds.getAttr(plug))
                cmds.setAttr(plug, cur_v * factor)

    def do_export(self, *args):
        shot = cmds.textFieldGrp(self.shot_field, query=True, text=True).strip()
        if not shot:
            cmds.confirmDialog(title="输入缺失", message="请在上方输入有效的【镜头号 (Shot)】后再执行导出！", button=["确定"], icon="warning")
            return

        orig_start = cmds.intFieldGrp(self.scene_frame_grp, query=True, value1=True)
        orig_end = cmds.intFieldGrp(self.scene_frame_grp, query=True, value2=True)
        if orig_end < orig_start:
            cmds.confirmDialog(title="帧区间异常", message="结束帧不能小于起始帧！", button=["确定"], icon="warning")
            return

        plate_start = cmds.intFieldGrp(self.plate_frame_grp, query=True, value1=True)
        plate_end = cmds.intFieldGrp(self.plate_frame_grp, query=True, value2=True)

        export_mesh = cmds.checkBox(self.export_mesh_chk, query=True, value=True)
        export_dir = cmds.textField(self.path_field, query=True, text=True).strip()

        # 先备份进入导出时的原始选区，避免后续 cmds.camera() / cmds.select(final_cam) 清空模型选区
        initial_selection = cmds.ls(selection=True, long=True) or []

        has_scale_grp = bool(cmds.objExists(self.interactive_scale_grp))
        scale_val = cmds.intSliderGrp(self.scale_slider, query=True, value=True)
        if has_scale_grp:
            try:
                scale_val = int(round(cmds.getAttr(f"{self.interactive_scale_grp}.scaleX")))
            except Exception:
                pass
        scale_val = max(1, int(scale_val))

        if not export_dir or not os.path.exists(export_dir):
            cmds.confirmDialog(title="路径错误", message="导出目录不存在，请点击浏览重新选择！", button=["确定"], icon="critical")
            return

        src_cam, src_cam_shape = self.find_target_camera()
        if not src_cam:
            cmds.confirmDialog(title="未找到相机", message="全场景未找到摄像机节点，请先框选相机！", button=["确定"], icon="critical")
            return

        duration = orig_end - orig_start + 1
        offset_val = 1 - orig_start

        if has_scale_grp:
            self._safe_set_uniform_scale(self.interactive_scale_grp, scale_val)

        attrs = ['tx', 'ty', 'tz', 'rx', 'ry', 'rz', 'sx', 'sy', 'sz', 'v']
        orig_locks = {}
        for a in attrs:
            plug = f"{src_cam}.{a}"
            try:
                orig_locks[a] = bool(cmds.getAttr(plug, lock=True))
                if orig_locks[a]:
                    cmds.setAttr(plug, lock=False)
            except Exception:
                pass

        new_cam_nodes = cmds.camera()
        temp_cam = new_cam_nodes[0]
        new_cam_shape = new_cam_nodes[1]

        final_cam_name = f"Cam{shot}_{plate_start}_{plate_end}"
        bak_existing_name = None
        created_temp_nodes = [temp_cam]

        try:
            constraint = cmds.parentConstraint(src_cam, temp_cam, maintainOffset=False)[0]
            cmds.bakeResults(
                temp_cam,
                time=(orig_start, orig_end),
                simulation=True,
                sampleBy=1,
                disableImplicitControl=True,
                shape=False
            )
            if cmds.objExists(constraint):
                cmds.delete(constraint)

            allowed_attrs = ['translateX', 'translateY', 'translateZ', 'rotateX', 'rotateY', 'rotateZ']
            animatable_trans = cmds.listAnimatable(temp_cam) or []
            for anim_plug in animatable_trans:
                attr_short = anim_plug.split('.')[-1]
                if attr_short not in allowed_attrs:
                    cmds.cutKey(anim_plug, clear=True)

            if not has_scale_grp and scale_val != 1:
                self._scale_unwrapped_cam_translation(temp_cam, scale_val)

            for sa in ['sx', 'sy', 'sz']:
                cmds.setAttr(f"{temp_cam}.{sa}", 1.0)
            cmds.setAttr(f"{temp_cam}.v", 1)

            cmds.cutKey(new_cam_shape, clear=True)
            is_zoom = self.is_true_zoom_camera(src_cam_shape, orig_start, orig_end)

            if is_zoom:
                cmds.copyKey(src_cam_shape, attribute='focalLength', time=(orig_start, orig_end))
                cmds.pasteKey(new_cam_shape, attribute='focalLength', option='replace')
                if offset_val != 0:
                    cmds.keyframe(new_cam_shape, attribute='focalLength', edit=True, relative=True, timeChange=offset_val)
            else:
                fl_val = cmds.getAttr(f"{src_cam_shape}.focalLength")
                fl_conn = cmds.listConnections(f"{new_cam_shape}.focalLength", source=True, destination=False, plugs=True) or []
                for c in fl_conn:
                    cmds.disconnectAttr(c, f"{new_cam_shape}.focalLength")
                cmds.setAttr(f"{new_cam_shape}.focalLength", fl_val)

            try:
                h_ap = cmds.getAttr(f"{src_cam_shape}.horizontalFilmAperture")
                v_ap = cmds.getAttr(f"{src_cam_shape}.verticalFilmAperture")
                cmds.setAttr(f"{new_cam_shape}.horizontalFilmAperture", h_ap)
                cmds.setAttr(f"{new_cam_shape}.verticalFilmAperture", v_ap)
            except Exception:
                pass

            if offset_val != 0:
                cmds.keyframe(temp_cam, edit=True, relative=True, timeChange=offset_val)

            if cmds.objExists(final_cam_name):
                bak_existing_name = cmds.rename(final_cam_name, f"__LL_EXPORT_BAK_{final_cam_name}")
            final_cam = cmds.rename(temp_cam, final_cam_name)
            created_temp_nodes = [final_cam]

            fbx_name = f"cam{shot}_{plate_start}_{plate_end}.fbx"
            cam_fbx_path = os.path.join(export_dir, fbx_name).replace('\\', '/')

            if not cmds.pluginInfo('fbxmaya', query=True, loaded=True):
                cmds.loadPlugin('fbxmaya')

            cmds.select(final_cam, replace=True)
            mel.eval('FBXResetExport;')
            mel.eval('FBXExportBakeComplexAnimation -v false;')
            mel.eval('FBXExportInputConnections -v false;')
            mel.eval('FBXExportEmbeddedTextures -v false;')
            mel.eval(f'FBXExport -f "{cam_fbx_path}" -s true;')

            mesh_fbx_path = None
            if export_mesh:
                export_models = []
                if has_scale_grp:
                    children = cmds.listRelatives(self.interactive_scale_grp, children=True, fullPath=True) or []
                    export_models = [
                        c for c in children
                        if c != src_cam and not c.startswith(src_cam + "|") and self.ref_dummy_grp not in c
                    ]
                else:
                    src_models = [
                        item for item in initial_selection
                        if item != src_cam and not item.startswith(src_cam + "|")
                        and self.ref_dummy_grp not in item and cmds.objExists(item)
                    ]
                    if src_models and scale_val != 1 and hasattr(cmds, "duplicate"):
                        dup_nodes = []
                        temp_grp = None
                        try:
                            for m in src_models:
                                dup = cmds.duplicate(m, returnRootsOnly=True) or []
                                dup_nodes.extend(dup)
                            if dup_nodes:
                                temp_grp = cmds.group(dup_nodes, name="__LL_Temp_Mesh_Scale_Grp")
                                created_temp_nodes.append(temp_grp)
                                self._safe_set_uniform_scale(temp_grp, scale_val)
                                try:
                                    cmds.makeIdentity(temp_grp, apply=True, t=False, r=False, s=True, n=False)
                                except Exception:
                                    pass
                                export_models = [temp_grp]
                        except Exception:
                            export_models = src_models
                    else:
                        export_models = src_models

                if export_models:
                    cmds.select(export_models, replace=True)
                    mesh_fbx_path = os.path.join(export_dir, f"{shot}_model_ref.fbx").replace('\\', '/')
                    mel.eval(f'FBXExport -f "{mesh_fbx_path}" -s true;')
        finally:
            # 清理临时节点并恢复可能避让的同名节点，再恢复源相机锁定状态与初始选区
            for tmp_n in reversed(created_temp_nodes):
                if tmp_n and cmds.objExists(tmp_n):
                    try:
                        cmds.delete(tmp_n)
                    except Exception:
                        pass
            if bak_existing_name and cmds.objExists(bak_existing_name):
                try:
                    cmds.rename(bak_existing_name, final_cam_name)
                except Exception:
                    pass
            for a, was_locked in orig_locks.items():
                if was_locked:
                    try:
                        cmds.setAttr(f"{src_cam}.{a}", lock=True)
                    except Exception:
                        pass
            valid_restore = [s for s in initial_selection if cmds.objExists(s)]
            if valid_restore:
                try:
                    cmds.select(valid_restore, replace=True)
                except Exception:
                    pass

        self.remove_ue_dummy()
        self._cleanup_focus_filter()
        cmds.deleteUI(self.win)

        current_fps = self.get_readable_fps()

        msg = f"导出已完成！\n\n"
        msg += f"相机节点与文件: {fbx_name}\n"
        msg += f"保存目录: {cam_fbx_path}\n\n"
        msg += f"【状态校验】\n"
        msg += f"• 关键帧白名单: 100% 仅保留 Translate 与 Rotate 动画\n"
        msg += f"• 焦距状态: {'动态变焦 (已平移对齐变焦曲线)' if is_zoom else '纯净定焦 (已断连全部关键帧，静态纯数值)'}\n"
        msg += f"• 帧率核对: {current_fps}\n"
        msg += f"• 相机命名: 严格对齐素材规范 ({plate_start} ~ {plate_end})\n"
        msg += f"• 内部动画: 已自动平移至 1 ~ {duration} 帧 (对齐 UE 0001)\n"
        msg += f"• 缩放状态: 真实缩放系数为 {scale_val}x ({'已继承场景缩放组' if has_scale_grp else '已自动按倍数导出'})\n"
        if mesh_fbx_path:
            msg += f"• 参考简模: {mesh_fbx_path}\n"

        cmds.confirmDialog(title="发布成功", message=msg, button=["完成"])
        try:
            norm_export_dir = os.path.normpath(export_dir)
            if os.name == 'nt':
                subprocess.Popen(['explorer', norm_export_dir])
            elif sys.platform == 'darwin':
                subprocess.Popen(['open', norm_export_dir])
            else:
                subprocess.Popen(['xdg-open', norm_export_dir])
        except Exception:
            pass

def main():
    MayaToUECamExporterUI()

if __name__ == '__main__':
    main()