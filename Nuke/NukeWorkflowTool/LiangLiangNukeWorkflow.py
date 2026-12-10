# -*- coding: utf-8 -*-
"""
LiangLiang Nuke Pipeline Workflow (工业级极简正交布局版·横向四模块对齐 + 四大AI引擎并存)
-------------------------------------------------------------------------
模块从左至右顺序：
1. 实拍预处理与输出UE底板 (X: -60 ~ 580)
2. 【AI 抠像与修补模块】CorridorKey 2.0 / MatAnyone 2 / SAM2Matting / BiRefNet (X: 680 ~ 1240)
3. UE 预合成主干区 [单层/多层自适应] (X: 1340 ~ 1960)
4. 分层 AOV 与 Cryptomatte (供合成提取) (X: 2060 ~ 2980)
-------------------------------------------------------------------------
Author: LiangLiangArtist
Contact: liangliangvfx@gmail.com
"""

import os
import re
import time
import json
import shutil
import importlib
import threading
import subprocess
import nuke

try:
    import nukescripts
except ImportError:
    nukescripts = None

_SCRIPT_LOAD_CHECK_LOCK = threading.Lock()
_SCRIPT_LOAD_CHECK_SEQ = 0
_VERSION_DIALOG_OPEN = False


class LiangLiangNukePipeline(object):
    def __init__(self):
        pass

    def _parse_script_context_silent(self):
        """静默解析当前打开 .nk 工程的 (ep, shot, workarea_dir, shot_root_dir, script_path)"""
        script_path = nuke.root().name()
        if not script_path or script_path == "Root":
            return "", "", "", "", ""

        norm_path = os.path.normpath(script_path).replace('\\', '/')
        workarea_dir = os.path.dirname(norm_path)
        nk_filename = os.path.basename(norm_path)

        ep_match = re.search(r'(ep\d+)', nk_filename, re.IGNORECASE)
        ep = ep_match.group(1).lower() if ep_match else "ep"

        shot_match = re.search(r'ep\d+[_\-](\d{3,5})', nk_filename, re.IGNORECASE)
        if shot_match:
            shot = shot_match.group(1)
        else:
            nums = re.findall(r'(\d{3,5})', nk_filename)
            shot = nums[-1] if nums else "2110"

        shot_root_dir = ""
        check_dir = workarea_dir
        for _ in range(4):
            if os.path.basename(check_dir).lower() == "workarea":
                parent = os.path.basename(os.path.dirname(check_dir)).lower()
                if parent == "ue":
                    shot_root_dir = os.path.dirname(os.path.dirname(check_dir)).replace('\\', '/')
                    break
            check_dir = os.path.dirname(check_dir)

        return ep, shot, workarea_dir, shot_root_dir, script_path

    def get_current_pipeline_context(self):
        """解析平台生成的工程信息与目录结构"""
        ep, shot, workarea_dir, shot_root_dir, _ = self._parse_script_context_silent()
        if not workarea_dir:
            nuke.message("⚠️ 请先在 Nuke 中打开平台在 workarea 生成的工程文件！\n例如: ..._ep28_2160_ue_zl_v001.nk")
            return None, None, None, None
        return ep, shot, workarea_dir, shot_root_dir

    def _setup_project_root_settings(self, first_frame=None, last_frame=None):
        fmt_name = "2048x1152_Film"
        target_fmt_str = "2048 1152 1.0 2048x1152_Film"
        try:
            nuke.addFormat(target_fmt_str)
        except Exception:
            pass

        root = nuke.root()
        try:
            root['format'].setValue(fmt_name)
        except Exception:
            try:
                root['format'].setValue("2048 1152")
            except Exception:
                pass

        root['fps'].setValue(25.0)
        if first_frame is not None and last_frame is not None:
            root['first_frame'].setValue(int(first_frame))
            root['last_frame'].setValue(int(last_frame))

    def _update_watermark_position(self):
        """
        将『模版由脚本自动生成 v1.0.0』统一放置在上方所有模块背板的正下方，绝不与任何节点或背板重叠
        """
        for n in nuke.allNodes("StickyNote"):
            if "Pipeline_Watermark" in n.name():
                nuke.delete(n)

        max_bottom_y = 600
        min_left_x = -60
        bds = nuke.allNodes("BackdropNode")
        if bds:
            min_left_x = min([int(b.xpos()) for b in bds])
            max_bottom_y = max([int(b.ypos() + b['bdheight'].value()) for b in bds])

        note = nuke.createNode("StickyNote", inpanel=False)
        note.setName("Pipeline_Watermark")
        note['label'].setValue("<font color='#888888' size='3'><b>模版由脚本自动生成 v1.0.0</b></font>")
        note['note_font_size'].setValue(11)
        note.setXYpos(min_left_x, max_bottom_y + 50)
        return note

    def _connect_viewer1(self, target_node, xpos=None, ypos=None):
        """统一获取或创建 Viewer1 并连接到目标节点正下方"""
        if not target_node:
            return None
        viewer_node = nuke.toNode("Viewer1")
        if not viewer_node:
            all_viewers = nuke.allNodes("Viewer")
            viewer_node = all_viewers[0] if all_viewers else nuke.createNode("Viewer", inpanel=False)
            viewer_node.setName("Viewer1")
        viewer_node.setInput(0, target_node)
        vx = xpos if xpos is not None else int(target_node.xpos())
        vy = ypos if ypos is not None else int(target_node.ypos() + 90)
        viewer_node.setXYpos(vx, vy)
        return viewer_node

    def _set_safe_write_colorspace(self, write_node, preferred_spaces):
        cs_knob = None
        for k_name in ['colorspace', 'out_colorspace', 'ocio_output']:
            if k_name in write_node.knobs():
                cs_knob = write_node[k_name]
                break
        if not cs_knob:
            return
        try:
            available = cs_knob.values()
            for pref in preferred_spaces:
                for avail in available:
                    if pref.lower() == avail.lower():
                        cs_knob.setValue(avail)
                        return
            for pref in preferred_spaces:
                for avail in available:
                    if pref.lower() in avail.lower():
                        cs_knob.setValue(avail)
                        return
        except Exception:
            pass
        try:
            cs_knob.setValue(preferred_spaces[0])
        except Exception:
            pass

    def _get_valid_colorspace_value(self, knob, preferred_candidates):
        try:
            available_values = knob.values()
            for cand in preferred_candidates:
                for avail in available_values:
                    if avail.lower() == cand.lower():
                        return avail
            return knob.value()
        except Exception:
            return None

    def _create_despill_group(self, node_name, input_node=None, xpos=0, ypos=0, default_screen="blue"):
        """
        构建零外部依赖的纯原生 Nuke 去溢色 (Despill) Group 节点：
        - 内部仅使用 Input / Expression / Output 原生节点，无外部 .gizmo 依赖
        - 默认采用蓝幕 (Blue) 模式并按 Rec.709 亮度权重还原边缘亮度，同时支持绿幕与直通切换
        - 只作用于未预乘 RGB，完整保留上游或后续拷入的 Alpha 通道
        """
        for n in nuke.selectedNodes():
            n.setSelected(False)

        grp = nuke.createNode("Group", inpanel=False)
        grp.setName(node_name)
        grp['tile_color'].setValue(0x2d6aa6ff)
        grp['label'].setValue("[value screen_type]\n去溢色 (Despill)")

        grp.addKnob(nuke.Tab_Knob("despill_tab", "去溢色 (Despill)"))

        screen_idx = 0
        if str(default_screen).lower() == "green":
            screen_idx = 1
        elif str(default_screen).lower() == "bypass":
            screen_idx = 2

        k_screen = nuke.Enumeration_Knob("screen_type", "屏幕类型", [
            "蓝幕 (Blue)",
            "绿幕 (Green)",
            "直通关闭 (Bypass)"
        ])
        k_screen.setValue(screen_idx)
        k_screen.setTooltip("选择抠像背景幕布颜色；若为非绿/蓝幕实拍素材，可切至「直通关闭 (Bypass)」")
        grp.addKnob(k_screen)

        k_algo = nuke.Enumeration_Knob("despill_algo", "去溢色算法", [
            "均值平衡 (推荐发丝)",
            "高保真保蓝绿 (Max)",
            "强力抑制 (Min)"
        ])
        k_algo.setValue(0)
        k_algo.setTooltip("均值平衡：发丝自然、不伤肤色；Max：仅切纯溢色，保蓝/绿衣物；Min：强力去蓝/绿边")
        grp.addKnob(k_algo)

        k_bal = nuke.Double_Knob("balance", "通道平衡 (Balance)")
        k_bal.setRange(0.0, 1.0)
        k_bal.setValue(0.5)
        k_bal.setTooltip("蓝幕下：往右(1.0)偏向红色参考(护肤色)，往左(0.0)偏向绿色参考；绿幕下：往右偏向红色，往左偏向蓝色")
        grp.addKnob(k_bal)

        k_gain = nuke.Double_Knob("spill_gain", "溢色阈值增益 (Gain)")
        k_gain.setRange(0.5, 2.0)
        k_gain.setValue(1.0)
        k_gain.setTooltip("大于 1.0 会压低去溢阈值，进一步清除发丝边缘的轻微泛蓝/泛绿")
        grp.addKnob(k_gain)

        k_mix = nuke.Double_Knob("despill_mix", "去溢色强度 (Strength)")
        k_mix.setRange(0.0, 1.0)
        k_mix.setValue(1.0)
        k_mix.setTooltip("控制整体去溢色混合强度 (0=不处理, 1=完全去溢)")
        grp.addKnob(k_mix)

        k_luma = nuke.Double_Knob("luma_restore", "亮度补偿 (Luma Restore)")
        k_luma.setRange(0.0, 2.0)
        k_luma.setValue(1.0)
        k_luma.setTooltip("按 Rec.709 亮度权重补回被压暗的边缘亮度（默认 1.0 等亮度还原，防止蓝/绿幕发丝发黑）")
        grp.addKnob(k_luma)

        k_rep_col = nuke.Color_Knob("replace_color", "边缘替色 (Replace Color)")
        k_rep_col.setValue([0.18, 0.18, 0.18])
        k_rep_col.setTooltip("可选：配合下方「替色强度」将溢色区域染向背景光色，帮助发丝融入 UE 场景")
        grp.addKnob(k_rep_col)

        k_rep_mix = nuke.Double_Knob("replace_mix", "替色强度 (Replace Mix)")
        k_rep_mix.setRange(0.0, 1.0)
        k_rep_mix.setValue(0.0)
        k_rep_mix.setTooltip("大于 0 时，将溢色区域额外染向「边缘替色」")
        grp.addKnob(k_rep_mix)

        k_preview = nuke.Boolean_Knob("preview_spill_matte", "查看溢色遮罩 (Spill Matte)")
        k_preview.setValue(False)
        k_preview.setTooltip("开启后直接在 RGB 中预览被压掉的溢色范围（Alpha 通道始终保持原样）")
        grp.addKnob(k_preview)

        grp.begin()
        try:
            inp = nuke.nodes.Input(name="Input1")
            expr = nuke.nodes.Expression(name="Expr_Despill")
            expr.setInput(0, inp)
            expr['temp_name0'].setValue("other1")
            expr['temp_expr0'].setValue("r")
            expr['temp_name1'].setValue("other2")
            expr['temp_expr1'].setValue("parent.screen_type == 0 ? g : b")
            expr['temp_name2'].setValue("limit")
            expr['temp_expr2'].setValue(
                "max(0, parent.despill_algo == 0 ? (other1 * parent.balance + other2 * (1 - parent.balance)) : "
                "(parent.despill_algo == 1 ? max(other1 * min(parent.balance * 2, 1), other2 * min((1 - parent.balance) * 2, 1)) : "
                "(parent.balance >= 0.5 ? min(other1, other2) + (other1 - min(other1, other2)) * (parent.balance - 0.5) * 2 : "
                "min(other1, other2) + (other2 - min(other1, other2)) * (0.5 - parent.balance) * 2)))"
            )
            expr['temp_name3'].setValue("spill")
            expr['temp_expr3'].setValue(
                "parent.screen_type == 2 ? 0 : max(0, (parent.screen_type == 0 ? b : g) - limit / max(parent.spill_gain, 0.001)) * parent.despill_mix"
            )
            add_expr = "spill * ((parent.screen_type == 0 ? 0.0722 : 0.7152) * parent.luma_restore)"
            expr['expr0'].setValue(
                f"parent.preview_spill_matte ? spill : (r + {add_expr} + spill * parent.replace_mix * parent.replace_color.r)"
            )
            expr['expr1'].setValue(
                f"parent.preview_spill_matte ? spill : ((parent.screen_type == 1 ? g - spill : g) + {add_expr} + spill * parent.replace_mix * parent.replace_color.g)"
            )
            expr['expr2'].setValue(
                f"parent.preview_spill_matte ? spill : ((parent.screen_type == 0 ? b - spill : b) + {add_expr} + spill * parent.replace_mix * parent.replace_color.b)"
            )
            expr['expr3'].setValue("a")

            out = nuke.nodes.Output(name="Output1")
            out.setInput(0, expr)
        finally:
            grp.end()

        if input_node is not None:
            grp.setInput(0, input_node)
        grp.setXYpos(xpos, ypos)
        return grp

    # =========================================================================
    # 模块 1 (最左 X: -60 ~ 580)：实拍预处理与输出UE底板
    # =========================================================================
    def build_plate_prep_network(self):
        ep, shot, workarea_dir, shot_root_dir = self.get_current_pipeline_context()
        if not workarea_dir:
            return

        if nuke.toNode("Read_Plate") or nuke.toNode("Write_Final_PNG"):
            if not nuke.ask("⚠️ 检测到当前工程已存在「实拍预处理」节点！\n\n是否清除旧节点并重新构建？"):
                return
            for name in ["Read_Plate", "Colorspace_LogC_to_Linear", "ColorMode_Switch",
                         "Holdout_Roto_KEEP", "Blur_InM", "Garbage_Roto_REMOVE", "Blur_OutM",
                         "Keyer_Alpha", "Copy_Alpha", "Despill_Plate", "Premult_Plate",
                         "Write_Final_PNG", "Backdrop_PlatePrep"]:
                n = nuke.toNode(name)
                if n:
                    nuke.delete(n)
            for bd in nuke.allNodes("BackdropNode"):
                if "实拍预处理" in bd['label'].value():
                    nuke.delete(bd)

        filter_exts = "*.exr *.dpx *.tif *.tiff *.png *.jpg *.jpeg *.mov *.mp4 *.mxf"
        chosen_file = nuke.getFilename(f"【选择 Shot {shot} 实拍原始素材】", filter_exts)
        if not chosen_file:
            return

        chosen_file = os.path.normpath(chosen_file).replace('\\', '/')
        file_dir = os.path.dirname(chosen_file)
        base_name = os.path.basename(chosen_file)
        name_ext = os.path.splitext(base_name)[1].lower()

        video_exts = ('.mov', '.mp4', '.mxf', '.avi')
        is_video = name_ext in video_exts
        seq_pattern = chosen_file
        first_f, last_f = 1001, 1039

        if is_video:
            temp_read = nuke.nodes.Read(file=seq_pattern)
            first_f = int(temp_read['first'].value())
            last_f = int(temp_read['last'].value())
            nuke.delete(temp_read)
        else:
            ext_files = [f for f in os.listdir(file_dir) if f.lower().endswith(name_ext)]
            ext_files.sort()
            if not ext_files:
                nuke.message("所选目录未检测到有效素材序列！")
                return
            m_first = re.search(r'(\d+)' + re.escape(name_ext) + r'$', ext_files[0], re.IGNORECASE)
            m_last = re.search(r'(\d+)' + re.escape(name_ext) + r'$', ext_files[-1], re.IGNORECASE)
            if m_first and m_last:
                first_f = int(m_first.group(1))
                last_f = int(m_last.group(1))
                pad_len = len(m_first.group(1))
                seq_pattern = re.sub(r'(\d+)' + re.escape(name_ext) + r'$', f"%0{pad_len}d{name_ext}", chosen_file, flags=re.IGNORECASE)
            else:
                first_f = 1001
                last_f = first_f + len(ext_files) - 1

        target_bg_dir = os.path.join(workarea_dir, "bg").replace('\\', '/')
        if not os.path.exists(target_bg_dir):
            try:
                os.makedirs(target_bg_dir)
            except Exception:
                pass

        self._setup_project_root_settings(first_frame=first_f, last_frame=last_f)

        for n in nuke.allNodes():
            n.setSelected(False)

        read_plate = nuke.createNode("Read", inpanel=False)
        read_plate.setName("Read_Plate")
        read_plate['file'].setValue(seq_pattern)
        read_plate['first'].setValue(first_f)
        read_plate['last'].setValue(last_f)
        read_plate['origfirst'].setValue(first_f)
        read_plate['origlast'].setValue(last_f)
        if 'raw' in read_plate.knobs():
            read_plate['raw'].setValue(True)
        read_plate.setXYpos(0, 0)

        col_convert = nuke.createNode("Colorspace", inpanel=False)
        col_convert.setInput(0, read_plate)
        col_convert.setName("Colorspace_LogC_to_Linear")
        valid_in = self._get_valid_colorspace_value(col_convert['colorspace_in'], ["AlexaV3LogC", "LogC", "linear"])
        valid_out = self._get_valid_colorspace_value(col_convert['colorspace_out'], ["linear", "scene_linear", "ACEScg", "Linear"])
        if valid_in:
            col_convert['colorspace_in'].setValue(valid_in)
        if valid_out:
            col_convert['colorspace_out'].setValue(valid_out)
        col_convert.setXYpos(140, 60)

        color_switch = nuke.createNode("Switch", inpanel=False)
        color_switch.setName("ColorMode_Switch")
        color_switch.setInput(0, read_plate)
        color_switch.setInput(1, col_convert)
        mode_knob = nuke.Enumeration_Knob("color_mode", "素材色彩模式", [
            "标准普通素材 (sRGB / 直通)",
            "电影机灰片 (LogC -> Linear 转正)"
        ])
        mode_knob.setValue(1)
        color_switch.addKnob(mode_knob)
        color_switch['which'].setExpression("color_mode")
        color_switch.setXYpos(0, 130)

        if 'raw' in read_plate.knobs():
            read_plate['raw'].setExpression(f"{color_switch.name()}.which == 1")

        holdout_roto = nuke.createNode("Roto", inpanel=False)
        holdout_roto.setInput(0, read_plate)
        holdout_roto.setName("Holdout_Roto_KEEP")
        holdout_roto['label'].setValue("【圈要的: 补实心 / AI首帧引导】")
        holdout_roto.setXYpos(280, 0)

        blur_inm = nuke.createNode("Blur", inpanel=False)
        blur_inm.setInput(0, holdout_roto)
        blur_inm.setName("Blur_InM")
        blur_inm['channels'].setValue("alpha")
        blur_inm['size'].setValue(4.0)
        blur_inm.setXYpos(280, 80)

        garbage_roto = nuke.createNode("Roto", inpanel=False)
        garbage_roto.setInput(0, read_plate)
        garbage_roto.setName("Garbage_Roto_REMOVE")
        garbage_roto['label'].setValue("【圈不要的: 切杂物】")
        garbage_roto.setXYpos(440, 0)

        blur_outm = nuke.createNode("Blur", inpanel=False)
        blur_outm.setInput(0, garbage_roto)
        blur_outm.setName("Blur_OutM")
        blur_outm['channels'].setValue("alpha")
        blur_outm['size'].setValue(6.0)
        blur_outm.setXYpos(440, 80)

        kl = nuke.createNode("OFXuk.co.thefoundry.keylight.keylight_v201", inpanel=False)
        kl.setName("Keyer_Alpha")
        kl.setInput(0, color_switch)
        kl.setInput(1, blur_inm)
        kl.setInput(2, blur_outm)
        kl.setXYpos(280, 220)

        if "insideComponent" in kl.knobs():
            kl["insideComponent"].setValue("None")
        if "outsideComponent" in kl.knobs():
            kl["outsideComponent"].setValue("None")
        for cw in ['clipwhite', 'clipWhite', 'clip_white']:
            if cw in kl.knobs():
                kl[cw].setValue(1.0)
                break
        for cb in ['clipblack', 'clipBlack', 'clip_black']:
            if cb in kl.knobs():
                kl[cb].setValue(0.0)
                break
        for sh in ['show', 'view']:
            if sh in kl.knobs():
                kl[sh].setValue("Final Result")
                break

        copy_alpha = nuke.createNode("Copy", inpanel=False)
        copy_alpha.setName("Copy_Alpha")
        copy_alpha.setInput(0, color_switch)
        copy_alpha.setInput(1, kl)
        copy_alpha['from0'].setValue("rgba.alpha")
        copy_alpha['to0'].setValue("rgba.alpha")
        copy_alpha.setXYpos(0, 220)

        despill_plate = self._create_despill_group(
            "Despill_Plate", input_node=copy_alpha, xpos=0, ypos=300, default_screen="blue"
        )

        premult = nuke.createNode("Premult", inpanel=False)
        premult.setName("Premult_Plate")
        premult.setInput(0, despill_plate)
        premult.setXYpos(0, 390)

        png_out_pattern = f"{target_bg_dir}/bg_{shot}_####.png"
        write_ue = nuke.createNode("Write", inpanel=False)
        write_ue.setInput(0, premult)
        write_ue.setName("Write_Final_PNG")
        write_ue['file'].setValue(png_out_pattern)
        write_ue['channels'].setValue("rgba")
        write_ue['file_type'].setValue("png")
        write_ue['datatype'].setValue("8 bit")
        self._set_safe_write_colorspace(write_ue, ["default (sRGB)", "default", "sRGB", "Output - sRGB"])

        open_script = (
            "import os, subprocess;\n"
            "f_path = nuke.thisNode()['file'].evaluate();\n"
            "d_path = os.path.dirname(f_path);\n"
            "if os.path.exists(d_path):\n"
            "    os.startfile(d_path) if os.name == 'nt' else subprocess.Popen(['open', d_path])"
        )
        write_ue['afterRender'].setValue(open_script)
        btn_open = nuke.PyScript_Knob("btn_open_bg_dir", "  📂 打开输出文件夹  ", open_script)
        write_ue.addKnob(btn_open)
        write_ue.setXYpos(0, 470)

        bd = nuke.createNode("BackdropNode", inpanel=False)
        bd.setName("Backdrop_PlatePrep")
        bd['label'].setValue(f"<center><b><font size='4'>Shot {shot} 实拍预处理与输出UE底板</font></b></center>")
        bd['note_font_size'].setValue(14)
        bd['tile_color'].setValue(0x1a402500)
        bd.setXYpos(-60, -60)
        bd['bdwidth'].setValue(640)
        bd['bdheight'].setValue(660)
        if 'z_order' in bd.knobs():
            bd['z_order'].setValue(-1)

        self._update_watermark_position()
        nuke.scriptSave()

        self._connect_viewer1(kl, xpos=280, ypos=320)
        nuke.show(kl)
        nuke.message(f"【✅ 实拍预处理网络就绪】\n\n• 尺寸规格: 2048x1152 / 25fps\n• 帧数范围: {first_f} - {last_f}\n• 输出配置: default (sRGB) + 渲染完自动弹窗")

    # =========================================================================
    # 模块 4 (最右 X: 2060 ~ 2980)：分层 AOV 与 Cryptomatte (供合成提取)
    # =========================================================================
    def _create_single_aov_shuffle(self, target_node, layer_name, node_name, xpos, ypos):
        try:
            nuke.tcl(f"add_layer {{{layer_name} {layer_name}.red {layer_name}.green {layer_name}.blue {layer_name}.alpha}}")
        except Exception:
            pass
        shuf = nuke.createNode("Shuffle", inpanel=False)
        shuf.setInput(0, target_node)
        shuf.setName(node_name)
        if 'in' in shuf.knobs():
            shuf['in'].setValue(layer_name)
        elif 'in1' in shuf.knobs():
            shuf['in1'].setValue(layer_name)
        if 'postage_stamp' in shuf.knobs():
            shuf['postage_stamp'].setValue(True)
        shuf.setXYpos(xpos, ypos)
        return shuf

    def _create_cryptomatte_node(self, target_node, node_name, xpos, ypos):
        try:
            crypto = nuke.createNode("Cryptomatte", inpanel=False)
        except Exception:
            crypto = nuke.createNode("NoOp", inpanel=False)
            crypto['label'].setValue("Cryptomatte")
        crypto.setInput(0, target_node)
        crypto.setName(node_name)
        crypto.setXYpos(xpos, ypos)
        return crypto

    def _find_matching_layer(self, node, keyword):
        try:
            channels = node.channels()
            layers = list(set([c.split('.')[0] for c in channels]))
            for lyr in layers:
                if f"World{keyword.capitalize()}" in lyr:
                    return lyr
            for lyr in layers:
                if keyword.lower() in lyr.lower():
                    return lyr
        except Exception:
            pass
        return f"FinalImageMovieRenderQueue_World{keyword.capitalize()}"

    def _scan_exr_sequences(self, render_dir, max_depth=4):
        """使用 os.scandir 极速递归扫描 render 目录（默认最多 4 层子目录，兼容符号链接）"""
        if not render_dir or not os.path.isdir(render_dir):
            return {}
        sequences = {}
        visited_realdirs = set()
        stack = [(os.path.normpath(render_dir).replace('\\', '/'), "", 0)]

        while stack:
            dir_path, rel_sub, depth = stack.pop()
            try:
                real_d = os.path.normcase(os.path.realpath(dir_path))
                if real_d in visited_realdirs:
                    continue
                visited_realdirs.add(real_d)
                with os.scandir(dir_path) as it:
                    sub_items = []
                    for entry in it:
                        name = entry.name
                        if not name.lower().endswith(".exr"):
                            if depth < max_depth and not name.startswith("."):
                                try:
                                    if entry.is_dir(follow_symlinks=True):
                                        next_rel = f"{rel_sub}/{name}" if rel_sub else name
                                        sub_items.append((entry.path.replace('\\', '/'), next_rel, depth + 1))
                                except Exception:
                                    pass
                            continue
                        try:
                            if not entry.is_file(follow_symlinks=True):
                                continue
                            if entry.stat(follow_symlinks=True).st_size < 64:
                                continue
                        except Exception:
                            continue
                        m = re.search(r'^(.*?)([._])(\d+)\.exr$', name, re.IGNORECASE)
                        if m:
                            prefix, sep, digits = m.group(1), m.group(2), m.group(3)
                            frame, pad = int(digits), len(digits)
                            seq_key = f"{rel_sub}/{prefix}" if rel_sub else prefix
                            if seq_key not in sequences:
                                sequences[seq_key] = {
                                    "prefix": prefix,
                                    "rel_dir": rel_sub,
                                    "frames": [],
                                    "sep": sep,
                                    "pad": pad,
                                }
                            sequences[seq_key]["frames"].append(frame)
                    for sub in reversed(sub_items):
                        stack.append(sub)
            except Exception:
                continue
        return sequences

    def _dir_has_valid_exr_fast(self, render_dir, max_depth=4):
        """极速探测目录（含子目录与符号链接）是否存在至少 1 个有效 >=64B 的 .exr 文件，命中首帧立即返回"""
        if not render_dir or not os.path.isdir(render_dir):
            return False
        visited_realdirs = set()
        stack = [(os.path.normpath(render_dir).replace('\\', '/'), 0)]
        while stack:
            dir_path, depth = stack.pop()
            try:
                real_d = os.path.normcase(os.path.realpath(dir_path))
                if real_d in visited_realdirs:
                    continue
                visited_realdirs.add(real_d)
                sub_items = []
                with os.scandir(dir_path) as it:
                    for entry in it:
                        name = entry.name
                        if name.lower().endswith(".exr"):
                            try:
                                if entry.is_file(follow_symlinks=True) and entry.stat(follow_symlinks=True).st_size >= 64:
                                    return True
                            except Exception:
                                continue
                        elif depth < max_depth and not name.startswith("."):
                            try:
                                if entry.is_dir(follow_symlinks=True):
                                    sub_items.append((entry.path.replace('\\', '/'), depth + 1))
                            except Exception:
                                pass
                for sub in reversed(sub_items):
                    stack.append(sub)
            except Exception:
                continue
        return False

    def _format_exr_seq_path(self, render_dir, seq_key, data):
        prefix = data.get("prefix") or seq_key
        rel_dir = data.get("rel_dir", "")
        base_dir = f"{render_dir}/{rel_dir}" if rel_dir else render_dir
        return f"{base_dir}/{prefix}{data['sep']}%0{data['pad']}d.exr"

    def _clean_layer_name(self, raw_name):
        base_name = str(raw_name or "").split("/")[-1]
        n = re.sub(r'^(cam\d+_|ep\d+_|shot\d+_)', '', base_name, flags=re.IGNORECASE)
        return re.sub(r'[^a-zA-Z0-9_]', '_', n)

    def _extract_layer_role_token(self, name_str, strip_version=True):
        """剥离 Read_、epXX_、shotXXXX_、camXXXX_ 及版本号前后缀，提取纯净图层角色标识"""
        raw = str(name_str or "").strip().split("/")[-1]
        if raw.lower().startswith("read_"):
            raw = raw[5:]
        cleaned = re.sub(r'^(?:ep\d+[_-]|shot\d+[_-]|cam\d+[_-]|sc\d+[_-]|sq\d+[_-])+', '', raw, flags=re.IGNORECASE)
        cleaned = re.sub(r'[^a-zA-Z0-9_]', '_', cleaned).strip('_').lower()
        if strip_version:
            cleaned = re.sub(r'(?:^|_)v\d+(?=_|$)', '', cleaned)
            cleaned = re.sub(r'_+', '_', cleaned).strip('_')
        return cleaned

    def _build_layer_aliases(self, raw_name, rel_dir=""):
        """为节点名或序列前缀生成从精准到宽容的多级匹配别名（兼容子目录与早期版本命名差异）"""
        aliases = []
        raw_base = str(raw_name or "").strip().split("/")[-1]
        short_base = raw_base[5:] if raw_base.lower().startswith("read_") else raw_base

        candidates = [raw_base, short_base]
        if rel_dir:
            rel_parts = [p for p in str(rel_dir).replace('\\', '/').split('/') if p and not re.match(r'^v\d+$', p, re.IGNORECASE)]
            if rel_parts:
                candidates.append(rel_parts[-1])

        for cand in candidates:
            if not cand:
                continue
            for item in (
                self._clean_layer_name(cand).lower(),
                cand.lower(),
                self._extract_layer_role_token(cand, strip_version=True),
            ):
                tok = re.sub(r'_+', '_', str(item or "")).strip('_')
                if tok and tok not in aliases:
                    aliases.append(tok)

        # 去纯尾部数字编号别名（例如 Read_sky1 -> sky），仅保留非纯数字结果
        for base_tok in list(aliases):
            no_digit = re.sub(r'(?<=[a-z_])\d+$', '', base_tok).strip('_')
            if no_digit and not no_digit.isdigit() and no_digit not in aliases:
                aliases.append(no_digit)
        return aliases

    @staticmethod
    def _has_light_role_token(seq_key):
        tokens = [t for t in re.split(r'[._/\-]+', str(seq_key or "").lower()) if t]
        light_set = {'env', 'key', 'fill', 'sky', 'fog', 'heightfog', 'easyfog', 'emi', 'emission', 'lgt', 'light'}
        for tok in tokens:
            stripped = re.sub(r'(?:^cam\d+$|^ep\d+$|^shot\d+$)', '', tok)
            if tok in light_set or any(tok == lk or re.search(rf'(^|_){re.escape(lk)}($|_|\d)', tok) for lk in light_set):
                if stripped or tok in light_set:
                    return True
        return False

    def _classify_exr_sequences(self, sequences):
        """将扫描到的 EXR 序列统一分类为 (actor_seq, material_seq, content_layers, is_multi)"""
        actor_seq, material_seq = None, None
        unclassified = {}
        for prefix, data in (sequences or {}).items():
            p_lower = prefix.lower()
            if any(k in p_lower for k in ["material", "shd"]) or re.search(r'(^|[._/])mat([._/]|$)', p_lower):
                material_seq = (prefix, data)
            elif "actor" in p_lower:
                actor_seq = (prefix, data)
            else:
                unclassified[prefix] = data

        content_layers = {}
        for prefix, data in unclassified.items():
            p_lower = prefix.lower()
            if "id" in p_lower:
                if not actor_seq:
                    actor_seq = (prefix, data)
                elif not material_seq:
                    material_seq = (prefix, data)
                else:
                    content_layers[prefix] = data
            else:
                content_layers[prefix] = data

        if len(sequences or {}) == 3 and actor_seq and not material_seq and len(content_layers) == 2:
            sorted_items = sorted(content_layers.items(), key=lambda x: len(x[0]))
            material_seq = sorted_items[1]
            content_layers = {sorted_items[0][0]: sorted_items[0][1]}

        is_multi = (
            len(content_layers) > 1
            or (len(content_layers) == 1 and self._has_light_role_token(list(content_layers.keys())[0]))
        )
        return actor_seq, material_seq, content_layers, is_multi

    def _extract_version_from_path(self, path_str):
        """从 UE 渲染/预览路径提取 (ver_str, ver_num, publish_dir)"""
        norm_p = os.path.normpath(str(path_str or "")).replace('\\', '/') if path_str else ""
        if not norm_p:
            return "", 0, ""
        m = re.search(r'^(.*?[/\\]publish)[/\\](v(\d+))(?:[/\\]|$)', norm_p, re.IGNORECASE)
        if m:
            pub_dir = m.group(1).replace('\\', '/')
            v_num = int(m.group(3))
            return f"v{v_num:03d}", v_num, pub_dir
        m2 = re.search(r'^(.*?)[/\\](v(\d+))[/\\](?:render|preview)(?:[/\\]|$)', norm_p, re.IGNORECASE)
        if m2:
            pub_dir = m2.group(1).replace('\\', '/')
            v_num = int(m2.group(3))
            return f"v{v_num:03d}", v_num, pub_dir
        return "", 0, ""

    def _collect_ue_comp_nodes(self):
        """收集画布中属于模块 3 & 模块 4 (UE 预合成与 ID 拆层) 的全部 Read 与 Write 节点"""
        excluded_reads = {
            "Read_Plate",
            "Read_MatAnyone2_Alpha",
            "Read_MatAnyone2_RGBA",
            "Read_AI_FG",
            "Read_AI_RVM_Plate",
            "Read_Exported_PNG",
        }
        explicit_ue_reads = {"Read_UE_BG", "Read_Actor_ID", "Read_Material_ID"}

        ue_reads = []
        seen_names = set()
        for r_node in nuke.allNodes("Read"):
            r_name = r_node.name()
            if r_name in excluded_reads or r_name in seen_names:
                continue
            r_low = r_name.lower()
            f_val = str(r_node['file'].value() or "").replace('\\', '/')
            _, v_num, pub_dir = self._extract_version_from_path(f_val)
            is_id_name = any(kw in r_low for kw in ("actor_id", "id_actor", "material_id", "id_material"))
            is_light_name = any(kw in r_low for kw in ("_ue_", "_sky", "_env", "_key", "_fill", "_fog", "_emi"))
            if (
                r_name in explicit_ue_reads
                or is_id_name
                or pub_dir
                or v_num > 0
                or ((r_node.xpos() >= 700 or is_light_name) and f_val.lower().endswith(".exr"))
            ):
                ue_reads.append(r_node)
                seen_names.add(r_name)

        h_write = nuke.toNode("HorizonWriteNode")
        if h_write is None:
            for w_node in nuke.allNodes("Write"):
                if w_node.name() == "Write_Final_PNG":
                    continue
                wf = str(w_node['file'].value() or "").replace('\\', '/')
                if "horizon" in w_node.knobs() or re.search(r'[/\\]v\d+[/\\]preview[/\\]', wf, re.IGNORECASE):
                    h_write = w_node
                    break

        has_backdrop = any(
            any(kw in str(bd['label'].value() or "") for kw in ("UE 预合成主干区", "分层 AOV 与 Cryptomatte"))
            for bd in nuke.allNodes("BackdropNode")
        )
        has_network = bool(
            ue_reads
            or h_write
            or nuke.toNode("Merge_Comp_Over")
            or has_backdrop
        )
        return {
            "read_nodes": ue_reads,
            "write_node": h_write,
            "has_network": has_network,
        }

    def _detect_current_ue_version_state(self):
        """探测当前工程画布中 UE 节点正在使用的版本与路径信息"""
        comp_info = self._collect_ue_comp_nodes()
        ver_map = {}
        pub_dirs = []
        node_versions = {}

        # 优先仅以画布中 UE Read 节点的路径作为当前版本判断依据，避免其它节点路径残留造成误判
        targets = list(comp_info["read_nodes"])
        if not targets and comp_info["write_node"] is not None:
            targets.append(comp_info["write_node"])

        for node in targets:
            f_val = str(node['file'].value() or "").replace('\\', '/')
            v_str, v_num, pub_dir = self._extract_version_from_path(f_val)
            if v_num > 0:
                ver_map[v_num] = v_str
                node_versions[node.name()] = v_str
            if pub_dir and pub_dir not in pub_dirs:
                pub_dirs.append(pub_dir)

        sorted_nums = sorted(ver_map.keys())
        ver_list = [ver_map[n] for n in sorted_nums]
        if not ver_list:
            disp_ver = "未知"
        elif len(ver_list) == 1:
            disp_ver = ver_list[0]
        else:
            disp_ver = f"{ver_list[0]}~{ver_list[-1]} (混用: {', '.join(ver_list)})"

        return {
            "has_network": comp_info["has_network"],
            "read_nodes": comp_info["read_nodes"],
            "write_node": comp_info["write_node"],
            "versions": ver_list,
            "min_ver_num": sorted_nums[0] if sorted_nums else 0,
            "max_ver_num": sorted_nums[-1] if sorted_nums else 0,
            "display_version": disp_ver,
            "publish_dir": pub_dirs[0] if pub_dirs else "",
            "node_versions": node_versions,
        }

    def _resolve_publish_dir(self, shot_root_dir="", current_state=None):
        """解析 UE publish 根目录：优先当前镜头 ue/publish，其次从画布现有节点反推"""
        candidates = []
        if shot_root_dir:
            candidates.append(os.path.normpath(os.path.join(shot_root_dir, "ue", "publish")).replace('\\', '/'))
        if current_state and current_state.get("publish_dir"):
            candidates.append(current_state["publish_dir"])

        for cand in candidates:
            if cand and os.path.isdir(cand):
                return cand
        return candidates[0] if candidates else ""

    def _ensure_version_scanned(self, ver_info):
        """按需懒扫描单个版本的 EXR 序列并缓存结果，避免打开弹窗前全版本阻塞扫盘"""
        if not ver_info:
            return {}
        if ver_info.get("_seq_cache") is not None:
            return ver_info["_seq_cache"]

        sequences = self._scan_exr_sequences(ver_info["render_dir"])
        all_frames = []
        for seq_d in sequences.values():
            all_frames.extend(seq_d.get("frames", []))
        min_f = min(all_frames) if all_frames else 1
        max_f = max(all_frames) if all_frames else 1
        _, _, content_layers, is_multi = self._classify_exr_sequences(sequences)

        ver_info["_seq_cache"] = sequences
        ver_info["sequences"] = sequences
        ver_info["layer_count"] = len(sequences)
        ver_info["content_count"] = len(content_layers)
        ver_info["is_multi"] = is_multi
        ver_info["frame_range"] = (min_f, max_f)
        return sequences

    def _scan_available_ue_versions(self, publish_dir, scan_all_details=False):
        """
        极速扫描 ue/publish 下含有效 EXR 的版本目录（按版本号降序，最新有效版本置顶）。
        默认仅对每个版本首帧早停校验（毫秒级），需要时按需懒扫描具体版本的序列详情。
        """
        if not publish_dir or not os.path.isdir(publish_dir):
            return []

        raw_vers = []
        try:
            with os.scandir(publish_dir) as it:
                for entry in it:
                    m = re.match(r'^v(\d+)$', entry.name, re.IGNORECASE)
                    if m and entry.is_dir(follow_symlinks=False):
                        raw_vers.append((int(m.group(1)), entry.name, entry.path))
        except Exception:
            return []

        raw_vers.sort(key=lambda x: x[0], reverse=True)

        valid_versions = []
        for ver_num, dir_name, full_v in raw_vers:
            render_dir = os.path.normpath(os.path.join(full_v, "render")).replace('\\', '/')
            if not self._dir_has_valid_exr_fast(render_dir):
                continue

            v_entry = {
                "version": f"v{ver_num:03d}",
                "dir_name": dir_name,
                "ver_num": ver_num,
                "render_dir": render_dir,
                "_seq_cache": None,
                "sequences": None,
                "layer_count": 0,
                "content_count": 0,
                "is_multi": False,
                "frame_range": (1, 1),
                "is_latest": False,
            }
            if scan_all_details:
                self._ensure_version_scanned(v_entry)
            valid_versions.append(v_entry)

        if valid_versions:
            valid_versions[0]["is_latest"] = True
        return valid_versions

    def _match_existing_reads_to_sequences(self, read_nodes, sequences):
        """将当前画布 UE Read 节点（含主层/灯光层、Actor ID、Material ID）精准匹配至目标版本序列"""
        actor_seq, material_seq, content_layers, target_is_multi = self._classify_exr_sequences(sequences)
        has_single_bg = any(n.name().lower().startswith("read_ue_bg") for n in read_nodes)

        def _is_actor_read(r_name_low, old_low):
            return "actor" in r_name_low or "actor" in old_low

        def _is_material_read(r_name_low, old_low):
            return (
                any(k in r_name_low for k in ("material", "shd"))
                or any(k in old_low for k in ("material", "shd"))
                or bool(re.search(r'(^|[._/])mat([._/]|$)', r_name_low))
                or bool(re.search(r'(^|[._/])mat([._/]|$)', old_low))
            )

        non_id_reads = []
        for n in read_nodes:
            nl = n.name().lower()
            old_p = str(n['file'].value() or "").replace('\\', '/')
            fb = os.path.basename(old_p)
            pm = re.search(r'^(.*?)[._](?:\d+|%\d*d|#+)\.exr$', fb, re.IGNORECASE)
            op = pm.group(1).lower() if pm else ""
            if not nl.startswith("read_ue_bg") and not _is_actor_read(nl, op) and not _is_material_read(nl, op):
                non_id_reads.append(n)
        cur_is_multi = bool(non_id_reads) and not has_single_bg

        matches = []
        missing_nodes = []
        matched_prefixes = set()

        # 为所有 content_layers 建立主索引与多级别名索引（兼容子目录名、去版本标识、去数字尾缀）
        content_by_alias = {}
        for seq_key, data in content_layers.items():
            raw_prefix = data.get("prefix") or seq_key
            rel_dir = data.get("rel_dir", "")
            for idx, tok in enumerate(self._build_layer_aliases(raw_prefix, rel_dir=rel_dir)):
                content_by_alias.setdefault(tok, []).append((idx, seq_key, data))

        pending_content_reads = []
        for r_node in read_nodes:
            r_name = r_node.name()
            r_low = r_name.lower()
            full_old = str(r_node['file'].value() or "").replace('\\', '/')
            old_file_base = os.path.basename(full_old)
            old_parent = os.path.basename(os.path.dirname(full_old))
            if re.match(r'^(?:render|v\d+)$', old_parent, re.IGNORECASE):
                old_parent = ""
            old_prefix_m = re.search(r'^(.*?)[._](?:\d+|%\d*d|#+)\.exr$', old_file_base, re.IGNORECASE)
            old_prefix = old_prefix_m.group(1) if old_prefix_m else ""
            old_low = f"{old_parent}/{old_prefix}".lower() if old_parent else old_prefix.lower()

            if _is_actor_read(r_low, old_low):
                if actor_seq:
                    matches.append((r_node, actor_seq[0], actor_seq[1]))
                    matched_prefixes.add(actor_seq[0])
                else:
                    missing_nodes.append(r_name)
                continue

            if _is_material_read(r_low, old_low):
                if material_seq:
                    matches.append((r_node, material_seq[0], material_seq[1]))
                    matched_prefixes.add(material_seq[0])
                else:
                    missing_nodes.append(r_name)
                continue

            if r_low.startswith("read_ue_bg"):
                # 若目录内非 ID 序列一共仅 1 层（即使层名碰巧含关键字），Read_UE_BG 也直接对接该层
                if len(content_layers) == 1 and (not target_is_multi or not cur_is_multi):
                    p, d = list(content_layers.items())[0]
                    matches.append((r_node, p, d))
                    matched_prefixes.add(p)
                else:
                    missing_nodes.append(r_name)
                continue

            # 多层模式优先按精确 -> 去版本/目录别名逐级匹配，避免同一序列被多节点争抢
            node_aliases = self._build_layer_aliases(r_name)
            file_aliases = self._build_layer_aliases(old_prefix, rel_dir=old_parent) if (old_prefix or old_parent) else []
            combined_aliases = []
            for a in node_aliases + file_aliases:
                if a not in combined_aliases:
                    combined_aliases.append(a)

            picked = None
            for tok in combined_aliases:
                cands = content_by_alias.get(tok) or []
                avail = [(rank, sk, dt) for rank, sk, dt in cands if sk not in matched_prefixes]
                if avail:
                    avail.sort(key=lambda x: x[0])
                    picked = (avail[0][1], avail[0][2])
                    break
            if picked is None:
                for tok in combined_aliases:
                    cands = content_by_alias.get(tok) or []
                    if cands:
                        picked = (cands[0][1], cands[0][2])
                        break

            if picked:
                matches.append((r_node, picked[0], picked[1]))
                matched_prefixes.add(picked[0])
            else:
                pending_content_reads.append((r_node, combined_aliases))

        # 兜底：若尚有未匹配的内容层节点与未使用的内容层序列，仅在唯一明确关联（如唯1剩余或含专属角色关键词）时配对
        if pending_content_reads:
            remaining_seqs = [(sk, dt) for sk, dt in content_layers.items() if sk not in matched_prefixes]
            role_tokens = ("heightfog", "easyfog", "fog", "sky", "env", "key", "fill", "emission", "emi", "beauty", "main", "bg")
            still_missing = []
            for r_node, aliases in pending_content_reads:
                matched_fb = None
                if len(pending_content_reads) == 1 and len(remaining_seqs) == 1:
                    matched_fb = remaining_seqs[0]
                else:
                    joined_a = "_".join(aliases)
                    for rt in role_tokens:
                        if re.search(rf'(^|_){rt}($|_|\d)', joined_a):
                            if rt == "fog" and "heightfog" in joined_a:
                                continue
                            for sk, dt in remaining_seqs:
                                sk_tok = f"{dt.get('rel_dir', '')}_{dt.get('prefix', sk)}".lower()
                                if rt == "fog" and "heightfog" in sk_tok:
                                    continue
                                if re.search(rf'(^|[._/\-]){rt}($|[._/\-]|\d)', sk_tok):
                                    matched_fb = (sk, dt)
                                    break
                        if matched_fb:
                            break
                if matched_fb:
                    matches.append((r_node, matched_fb[0], matched_fb[1]))
                    matched_prefixes.add(matched_fb[0])
                    remaining_seqs = [(sk, dt) for sk, dt in remaining_seqs if sk not in matched_prefixes]
                else:
                    still_missing.append(r_node.name())
            missing_nodes.extend(still_missing)

        added_layers = [p for p in sequences.keys() if p not in matched_prefixes]
        mode_changed = (has_single_bg and target_is_multi and len(content_layers) > 1) or (cur_is_multi and not target_is_multi)
        return {
            "matches": matches,
            "added_layers": added_layers,
            "missing_nodes": missing_nodes,
            "mode_changed": mode_changed,
            "target_is_multi": target_is_multi,
        }

    def update_ue_version_in_place(self, target_render_dir, target_version="", pre_scanned_sequences=None):
        """只更新画布中匹配到的 UE Read 节点（含主层/灯光层、Actor ID、Material ID）的 file 路径，不改动任何其他节点与参数"""
        norm_render = os.path.normpath(target_render_dir).replace('\\', '/')
        sequences = pre_scanned_sequences if pre_scanned_sequences is not None else self._scan_exr_sequences(norm_render)
        if not sequences:
            nuke.message(f"目标目录未找到有效的 EXR 序列文件：\n{norm_render}")
            return False

        comp_info = self._collect_ue_comp_nodes()
        read_nodes = comp_info["read_nodes"]
        if not read_nodes:
            nuke.message("⚠️ 当前工程中未检测到可更新的 UE Read 节点！\n请先执行「UE渲染分层自动预合成与ID拆层」构建网络。")
            return False

        diff = self._match_existing_reads_to_sequences(read_nodes, sequences)
        if not diff["matches"]:
            nuke.message(
                "⚠️ 当前工程节点与目标版本未能匹配到任何对应 UE 图层，未改动任何节点。\n\n"
                "若目录图层结构已彻底调整，可单独运行「UE渲染分层自动预合成与ID拆层」。"
            )
            return False

        if not target_version:
            v_str, _, _ = self._extract_version_from_path(norm_render)
            target_version = v_str or os.path.basename(os.path.dirname(norm_render))

        undo_cls = getattr(nuke, "Undo", None)
        if undo_cls and hasattr(undo_cls, "begin"):
            undo_cls.begin(f"Update UE Version ({target_version})")

        updated_names = []
        try:
            for r_node, seq_key, data in diff["matches"]:
                seq_path = self._format_exr_seq_path(norm_render, seq_key, data)
                r_node['file'].setValue(seq_path)
                updated_names.append(r_node.name())
        finally:
            if undo_cls and hasattr(undo_cls, "end"):
                undo_cls.end()

        summary_lines = [
            f"【✅ 已更新 UE {target_version or '目标版本'} Read 路径】",
            "",
            f"• 已仅修改 {len(updated_names)} 个 Read 节点的 file 路径: {', '.join(updated_names)}",
            "• 未更改任何其他节点（Write / Grade / TimeOffset / Cryptomatte 等）及节点其他参数",
        ]
        if diff["added_layers"]:
            summary_lines.append(f"• ℹ️ 提示：目标版本中还包含 {len(diff['added_layers'])} 个未在画布中建立节点的图层 ({', '.join(diff['added_layers'])})，本次未新建节点。")
        if diff["missing_nodes"]:
            summary_lines.append(f"• ℹ️ 提示：目标版本未匹配到序列的节点 ({', '.join(diff['missing_nodes'])}) 已保持原样未改动。")
        summary_lines.append("\n提示：确认效果后请按 Ctrl+S 保存或另存为新版本 .nk 工程。")

        nuke.message("\n".join(summary_lines))
        return True

    def _analyze_version_dialog_diff(self, current_state, ver_info=None, allow_auto_rebuild=True):
        """生成结构化、固定紧凑 3 行以内的版本同步说明"""
        if not ver_info:
            return {
                "level": "info",
                "badge": "ℹ️",
                "headline": "请选择目标 UE 版本",
                "detail": "请在上方下拉框中选择 UE 渲染版本",
            }

        sequences = self._ensure_version_scanned(ver_info)
        if not sequences:
            return {
                "level": "warn",
                "badge": "⚠️",
                "headline": f"{ver_info['version']} 无有效 EXR 文件",
                "detail": "render 目录内暂未找到有效 EXR 序列",
            }

        f_s, f_e = ver_info["frame_range"]
        mode_txt = "多层拆分" if ver_info["is_multi"] else "单层"
        base_head = f"{ver_info['version']} · {mode_txt} · {ver_info['layer_count']}个序列 · {f_s}-{f_e}帧"

        if not current_state or not current_state.get("read_nodes"):
            return {
                "level": "ok",
                "badge": "✅",
                "headline": base_head,
                "detail": "将基于该版本序列构建 UE 合成网络",
            }

        diff = self._match_existing_reads_to_sequences(current_state["read_nodes"], sequences)
        if not diff["matches"]:
            return {
                "level": "warn",
                "badge": "⚠️",
                "headline": base_head,
                "detail": "未匹配到画布中同名 Read 层，不会改动节点",
            }

        extra_parts = []
        if diff["added_layers"]:
            added_preview = ",".join(diff["added_layers"][:2]) + (f"等{len(diff['added_layers'])}项" if len(diff["added_layers"]) > 2 else "")
            extra_parts.append(f"额外层:{added_preview}")
        if diff["missing_nodes"]:
            miss_preview = ",".join(diff["missing_nodes"][:2]) + (f"等{len(diff['missing_nodes'])}项" if len(diff["missing_nodes"]) > 2 else "")
            extra_parts.append(f"未匹配:{miss_preview}")

        if diff["mode_changed"]:
            if allow_auto_rebuild:
                return {
                    "level": "warn",
                    "badge": "⚠️",
                    "headline": base_head,
                    "detail": "单层/多层结构变化，确定后将自动重建\n画布原节点与参数将被新网络替换",
                }
            lines = [f"结构有差异，仅改匹配 {len(diff['matches'])} 个 Read 的 file 路径"]
            lines.append("；".join(extra_parts) if extra_parts else "画布上其他节点及参数均保持不变")
            return {
                "level": "info",
                "badge": "ℹ️",
                "headline": base_head,
                "detail": "\n".join(lines),
            }

        if extra_parts:
            lines = [f"仅更新匹配 {len(diff['matches'])} 个 Read 的 file 路径"]
            lines.append("；".join(extra_parts) + "（保持原样）")
            return {
                "level": "info",
                "badge": "ℹ️",
                "headline": base_head,
                "detail": "\n".join(lines),
            }

        return {
            "level": "ok",
            "badge": "✅",
            "headline": base_head,
            "detail": f"仅更新 {len(diff['matches'])} 个 Read(含ID层)的 file 路径\n画布上其他节点与参数均保持不变",
        }

    def _build_version_dialog_diff_summary(self, current_state, ver_info=None, allow_auto_rebuild=True):
        """生成弹窗中实时反馈的版本结构兼容性说明（纯文本汇总）"""
        info = self._analyze_version_dialog_diff(
            current_state,
            ver_info=ver_info,
            allow_auto_rebuild=allow_auto_rebuild
        )
        return f"{info['badge']} {info['headline']}\n{info['detail']}"

    @staticmethod
    def _wrap_text_for_nuke_knob(text, max_units=44, min_lines=1):
        """将文本按显示宽度折行，防止 Nuke PythonPanel Text_Knob 超宽截断或切换文本时高度不足被遮挡"""
        plain = re.sub(r"<[^>]+>", "", str(text or ""))
        out_lines = []
        for raw_line in plain.splitlines():
            if not raw_line.strip():
                continue
            buf = []
            units = 0
            for ch in raw_line:
                w = 2 if ord(ch) > 127 else 1
                if units + w > max_units and buf:
                    out_lines.append("".join(buf))
                    buf = [ch]
                    units = w
                else:
                    buf.append(ch)
                    units += w
            if buf:
                out_lines.append("".join(buf))
        while len(out_lines) < min_lines:
            out_lines.append(" ")
        return "\n".join(out_lines)

    @staticmethod
    def _import_qt_modules():
        """安全探测当前 Nuke GUI 环境的 PySide6 / PySide2 模块"""
        for pkg in ("PySide6", "PySide2"):
            try:
                qt_core = importlib.import_module(f"{pkg}.QtCore")
                qt_widgets = importlib.import_module(f"{pkg}.QtWidgets")
                return qt_core, qt_widgets
            except Exception:
                continue
        return None, None

    @staticmethod
    def _qt_enum(ns, group_name, attr_name, default=0):
        if hasattr(ns, attr_name):
            return getattr(ns, attr_name)
        grp = getattr(ns, group_name, None)
        if grp is not None and hasattr(grp, attr_name):
            return getattr(grp, attr_name)
        return default

    def _prompt_ue_version_qt(
        self,
        title,
        shot,
        current_state,
        valid_versions,
        show_rebuild_checkbox=False,
        default_rebuild=False,
        header_note="",
        allow_auto_rebuild=True
    ):
        """克制精致的暗色工业风 Qt 弹窗：无多余套框、版本演进指标栏、左侧高光竖条与自动高度适配"""
        QtCore, QtWidgets = self._import_qt_modules()
        if QtCore is None or QtWidgets is None:
            return None, False

        app = QtWidgets.QApplication.instance() if hasattr(QtWidgets, "QApplication") else None
        if app is None:
            return None, False

        ver_labels = []
        ver_by_label = {}
        for idx, v_info in enumerate(valid_versions):
            lbl = f"{v_info['version']}  ·  最新" if idx == 0 else v_info["version"]
            ver_labels.append(lbl)
            ver_by_label[lbl] = v_info

        cur_ver_disp = current_state.get("display_version", "未知") if current_state else "无"
        latest_ver_disp = valid_versions[0]["version"] if valid_versions else "无"
        has_net = bool(current_state and current_state.get("has_network"))

        parent = app.activeWindow() if hasattr(app, "activeWindow") else None
        dlg = QtWidgets.QDialog(parent)
        dlg.setWindowTitle(title)
        dlg.setMinimumWidth(470)
        dlg.setMaximumWidth(540)
        try:
            help_flag = self._qt_enum(QtCore.Qt, "WindowType", "WindowContextHelpButtonHint", None)
            if help_flag is not None:
                dlg.setWindowFlags(dlg.windowFlags() & ~help_flag)
        except Exception:
            pass

        dlg.setStyleSheet("""
            QDialog {
                background-color: #1e2024;
                color: #e5e7eb;
                font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
                font-size: 12px;
            }
            QFrame#llMetricsStrip {
                background-color: #25282e;
                border: 1px solid #30343d;
                border-radius: 8px;
            }
            QFrame#llVertSep {
                background-color: #343842;
                border: none;
                max-width: 1px;
                min-width: 1px;
            }
            QFrame#llPreviewCard {
                background-color: #23262c;
                border: 1px solid #2f333c;
                border-radius: 8px;
            }
            QLabel#llShotBadge {
                background-color: #28323e;
                color: #7dd3fc;
                border: 1px solid #364659;
                border-radius: 10px;
                padding: 2px 10px;
                font-size: 11px;
                font-weight: bold;
            }
            QComboBox {
                background-color: #2a2e36;
                color: #f8fafc;
                border: 1px solid #3e4451;
                border-radius: 7px;
                padding: 6px 12px;
                min-height: 24px;
                font-size: 13px;
                font-weight: bold;
            }
            QComboBox:hover, QComboBox:focus {
                border-color: #4ec9b0;
                background-color: #2f343d;
            }
            QComboBox QAbstractItemView {
                background-color: #262930;
                color: #f1f5f9;
                selection-background-color: #2b6cb0;
                selection-color: #ffffff;
                border: 1px solid #3e4451;
                outline: 0;
                padding: 4px;
            }
            QCheckBox {
                color: #cbd5e1;
                spacing: 8px;
            }
            QPushButton {
                background-color: #2b2f37;
                color: #cbd5e1;
                border: 1px solid #3a3f4a;
                border-radius: 7px;
                padding: 7px 18px;
                font-size: 12px;
                min-width: 78px;
            }
            QPushButton:hover {
                background-color: #343943;
                color: #f8fafc;
            }
            QPushButton#llPrimaryBtn {
                background-color: #2b6cb0;
                color: #ffffff;
                border: 1px solid #3b82f6;
                font-weight: bold;
                padding: 7px 22px;
            }
            QPushButton#llPrimaryBtn:hover {
                background-color: #357abd;
            }
        """)

        root_lay = QtWidgets.QVBoxLayout(dlg)
        root_lay.setContentsMargins(22, 20, 22, 18)
        root_lay.setSpacing(14)
        size_min = self._qt_enum(QtWidgets.QLayout, "SizeConstraint", "SetMinimumSize", None) if hasattr(QtWidgets, "QLayout") else None
        if size_min is not None and hasattr(root_lay, "setSizeConstraint"):
            try:
                root_lay.setSizeConstraint(size_min)
            except Exception:
                pass

        sp_expanding = self._qt_enum(QtWidgets.QSizePolicy, "Policy", "Expanding", None) if hasattr(QtWidgets, "QSizePolicy") else None
        sp_minimum = self._qt_enum(QtWidgets.QSizePolicy, "Policy", "Minimum", None) if hasattr(QtWidgets, "QSizePolicy") else None
        sp_fixed = self._qt_enum(QtWidgets.QSizePolicy, "Policy", "Fixed", None) if hasattr(QtWidgets, "QSizePolicy") else None

        def _setup_wrap_label(lbl_widget, min_w=390):
            lbl_widget.setWordWrap(True)
            lbl_widget.setMinimumWidth(min_w)
            if sp_expanding is not None and sp_minimum is not None:
                try:
                    lbl_widget.setSizePolicy(sp_expanding, sp_minimum)
                except Exception:
                    pass

        # 1. 顶部无框 Header（任务标题 + Shot 胶囊 + 精简副标）
        header_box = QtWidgets.QVBoxLayout()
        header_box.setContentsMargins(0, 0, 0, 2)
        header_box.setSpacing(5)

        title_row = QtWidgets.QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(10)

        head_title = "发现 UE 新渲染版本" if "发现" in str(title) else ("选择UE渲染版本" if "选择" in str(title) else "更新UE渲染版本")
        lbl_title = QtWidgets.QLabel(head_title, dlg)
        lbl_title.setStyleSheet("font-size: 16px; font-weight: bold; color: #f8fafc;")
        lbl_badge = QtWidgets.QLabel(f"Shot {shot}", dlg)
        lbl_badge.setObjectName("llShotBadge")
        if sp_fixed is not None and sp_minimum is not None:
            try:
                lbl_badge.setSizePolicy(sp_fixed, sp_fixed)
            except Exception:
                pass

        title_row.addWidget(lbl_title)
        title_row.addWidget(lbl_badge)
        title_row.addStretch(1)
        header_box.addLayout(title_row)

        sub_txt = re.sub(r"<[^>]+>", "", str(header_note or "")).strip() or "只更改对应 UE Read 节点的 file 路径，画布其他节点保持不变"
        lbl_sub = QtWidgets.QLabel(sub_txt, dlg)
        _setup_wrap_label(lbl_sub, min_w=410)
        lbl_sub.setStyleSheet("color: #8b94a3; font-size: 11.5px;")
        header_box.addWidget(lbl_sub)
        root_lay.addLayout(header_box)

        # 2. 横向版本对比条（当前 -> 目标）
        metrics_strip = QtWidgets.QFrame(dlg)
        metrics_strip.setObjectName("llMetricsStrip")
        metrics_lay = QtWidgets.QHBoxLayout(metrics_strip)
        metrics_lay.setContentsMargins(16, 11, 16, 11)
        metrics_lay.setSpacing(14)

        left_col = QtWidgets.QVBoxLayout()
        left_col.setSpacing(2)
        lbl_left_cap = QtWidgets.QLabel("当前工程版本" if has_net else "可用版本数", metrics_strip)
        lbl_left_cap.setStyleSheet("color: #7d8592; font-size: 11px;")
        lbl_left_val = QtWidgets.QLabel(cur_ver_disp if has_net else f"{len(valid_versions)} 个版本", metrics_strip)
        lbl_left_val.setStyleSheet("color: #e2e8f0; font-size: 15px; font-weight: bold;")
        left_col.addWidget(lbl_left_cap)
        left_col.addWidget(lbl_left_val)

        lbl_arrow = QtWidgets.QLabel("→", metrics_strip)
        lbl_arrow.setStyleSheet("color: #4ec9b0; font-size: 16px; font-weight: bold;")
        if sp_fixed is not None:
            try:
                lbl_arrow.setSizePolicy(sp_fixed, sp_fixed)
            except Exception:
                pass

        right_col = QtWidgets.QVBoxLayout()
        right_col.setSpacing(2)
        lbl_right_cap = QtWidgets.QLabel("将切换至版本" if has_net else "目标构建版本", metrics_strip)
        lbl_right_cap.setStyleSheet("color: #7d8592; font-size: 11px;")
        lbl_right_val = QtWidgets.QLabel(latest_ver_disp, metrics_strip)
        lbl_right_val.setStyleSheet("color: #4ec9b0; font-size: 15px; font-weight: bold;")
        right_col.addWidget(lbl_right_cap)
        right_col.addWidget(lbl_right_val)

        vert_sep = QtWidgets.QFrame(metrics_strip)
        vert_sep.setObjectName("llVertSep")
        if sp_fixed is not None and sp_expanding is not None:
            try:
                vert_sep.setSizePolicy(sp_fixed, sp_expanding)
            except Exception:
                pass
        latest_col = QtWidgets.QVBoxLayout()
        latest_col.setSpacing(2)
        lbl_lat_cap = QtWidgets.QLabel("最新有效", metrics_strip)
        lbl_lat_cap.setStyleSheet("color: #7d8592; font-size: 11px;")
        lbl_lat_val = QtWidgets.QLabel(latest_ver_disp, metrics_strip)
        lbl_lat_val.setStyleSheet("color: #cbd5e1; font-size: 14px; font-weight: bold;")
        latest_col.addWidget(lbl_lat_cap)
        latest_col.addWidget(lbl_lat_val)

        metrics_lay.addLayout(left_col, 1)
        metrics_lay.addWidget(lbl_arrow)
        metrics_lay.addLayout(right_col, 1)
        metrics_lay.addWidget(vert_sep)
        metrics_lay.addLayout(latest_col, 1)
        root_lay.addWidget(metrics_strip)

        # 3. 目标版本下拉选择区
        select_box = QtWidgets.QVBoxLayout()
        select_box.setContentsMargins(0, 0, 0, 0)
        select_box.setSpacing(7)

        lbl_sel = QtWidgets.QLabel("选择 UE 渲染版本", dlg)
        lbl_sel.setStyleSheet("color: #cbd5e1; font-size: 12px; font-weight: bold;")
        select_box.addWidget(lbl_sel)

        combo_ver = QtWidgets.QComboBox(dlg)
        for lbl in ver_labels:
            combo_ver.addItem(lbl)
        combo_ver.setCurrentIndex(0)
        select_box.addWidget(combo_ver)

        chk_rebuild = None
        if show_rebuild_checkbox:
            chk_rebuild = QtWidgets.QCheckBox("强制清空重连节点（不勾选则仅无损更新）", dlg)
            chk_rebuild.setChecked(bool(default_rebuild))
            select_box.addWidget(chk_rebuild)

        root_lay.addLayout(select_box)

        # 4. 左侧状态高光竖条的预览卡片
        preview_card = QtWidgets.QFrame(dlg)
        preview_card.setObjectName("llPreviewCard")
        preview_outer = QtWidgets.QHBoxLayout(preview_card)
        preview_outer.setContentsMargins(12, 11, 14, 11)
        preview_outer.setSpacing(12)

        accent_bar = QtWidgets.QFrame(preview_card)
        if hasattr(accent_bar, "setFixedWidth"):
            accent_bar.setFixedWidth(4)
        if sp_fixed is not None and sp_expanding is not None:
            try:
                accent_bar.setSizePolicy(sp_fixed, sp_expanding)
            except Exception:
                pass
        accent_bar.setStyleSheet("background-color: #34d399; border-radius: 2px;")

        preview_text_col = QtWidgets.QVBoxLayout()
        preview_text_col.setContentsMargins(0, 0, 0, 0)
        preview_text_col.setSpacing(4)

        lbl_diff_head = QtWidgets.QLabel(preview_card)
        _setup_wrap_label(lbl_diff_head, min_w=380)
        lbl_diff_head.setStyleSheet("font-size: 12.5px; font-weight: bold; color: #f1f5f9;")

        lbl_diff_body = QtWidgets.QLabel(preview_card)
        _setup_wrap_label(lbl_diff_body, min_w=380)
        lbl_diff_body.setStyleSheet("font-size: 11.5px; color: #9ca3af;")

        preview_text_col.addWidget(lbl_diff_head)
        preview_text_col.addWidget(lbl_diff_body)
        preview_outer.addWidget(accent_bar)
        preview_outer.addLayout(preview_text_col, 1)
        root_lay.addWidget(preview_card)

        # 5. 底部按钮行
        btn_row = QtWidgets.QHBoxLayout()
        btn_row.setContentsMargins(0, 4, 0, 0)
        btn_row.setSpacing(10)

        lbl_tip = QtWidgets.QLabel("支持 Ctrl+Z 撤销", dlg)
        lbl_tip.setStyleSheet("color: #6b7280; font-size: 11px;")
        btn_cancel = QtWidgets.QPushButton("取消", dlg)
        btn_ok = QtWidgets.QPushButton("确定更新", dlg)
        btn_ok.setObjectName("llPrimaryBtn")
        btn_ok.setDefault(True)

        btn_row.addWidget(lbl_tip)
        btn_row.addStretch(1)
        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(btn_ok)
        root_lay.addLayout(btn_row)

        accent_palette = {
            "ok": ("#34d399", "#22272a"),
            "info": ("#60a5fa", "#22262e"),
            "warn": ("#f59e0b", "#2a251f"),
        }

        def _refresh_preview(_idx=0):
            cur_lbl = ver_labels[_idx] if isinstance(_idx, int) and 0 <= _idx < len(ver_labels) else str(combo_ver.currentText())
            v_obj = ver_by_label.get(cur_lbl)
            if v_obj:
                lbl_right_val.setText(v_obj["version"])
            info = self._analyze_version_dialog_diff(
                current_state,
                v_obj,
                allow_auto_rebuild=allow_auto_rebuild
            )
            bar_col, card_bg = accent_palette.get(info["level"], ("#60a5fa", "#22262e"))
            accent_bar.setStyleSheet(f"background-color: {bar_col}; border-radius: 2px;")
            preview_card.setStyleSheet(
                f"QFrame#llPreviewCard {{ background-color: {card_bg}; border: 1px solid #30343d; border-radius: 8px; }}"
            )
            lbl_diff_head.setText(info["headline"])
            lbl_diff_body.setText(info["detail"])
            lbl_diff_head.adjustSize()
            lbl_diff_body.adjustSize()
            preview_card.adjustSize()
            dlg.adjustSize()

        combo_ver.currentIndexChanged.connect(_refresh_preview)
        btn_ok.clicked.connect(dlg.accept)
        btn_cancel.clicked.connect(dlg.reject)

        _refresh_preview(0)
        exec_fn = getattr(dlg, "exec", None) or getattr(dlg, "exec_", None)
        if exec_fn is None:
            return None, False

        if not exec_fn():
            return None, True

        chosen_lbl = str(combo_ver.currentText())
        force_rebuild = bool(chk_rebuild.isChecked()) if chk_rebuild is not None else bool(default_rebuild)
        return (force_rebuild, ver_by_label.get(chosen_lbl)), True

    def _prompt_ue_version_selection(
        self,
        title,
        shot,
        current_state,
        valid_versions,
        show_rebuild_checkbox=False,
        default_rebuild=False,
        header_note="",
        allow_auto_rebuild=True
    ):
        """
        单级直出 UE 版本选择窗：
        - 优先使用精致暗色工业风 Qt 原生弹窗（PySide6 / PySide2 自动适配）；
        - 无 Qt 环境或无 QApplication 时回退至紧凑三行 Nuke PythonPanel / nuke.Panel；
        - 返回: (force_rebuild_bool, selected_ver_info_or_None) 或 None (取消)
        """
        try:
            qt_res, handled = self._prompt_ue_version_qt(
                title=title,
                shot=shot,
                current_state=current_state,
                valid_versions=valid_versions,
                show_rebuild_checkbox=show_rebuild_checkbox,
                default_rebuild=default_rebuild,
                header_note=header_note,
                allow_auto_rebuild=allow_auto_rebuild,
            )
            if handled:
                return qt_res
        except Exception as qt_exc:
            print(f"[LiangLiangVFX] Qt 版本选择弹窗初始化失败，已降级至 PythonPanel: {qt_exc}")
        ver_labels = []
        ver_by_label = {}
        for idx, v_info in enumerate(valid_versions):
            lbl = f"{v_info['version']} (最新)" if idx == 0 else v_info["version"]
            ver_labels.append(lbl)
            ver_by_label[lbl] = v_info

        cur_ver_disp = current_state.get("display_version", "未知") if current_state else "无"
        latest_ver_disp = valid_versions[0]["version"] if valid_versions else "无"

        if nukescripts is not None and hasattr(nukescripts, "PythonPanel"):
            pipe_self = self
            has_net = bool(current_state and current_state.get("has_network"))
            if has_net:
                status_label = "当前版本"
                status_val = f"<b>{cur_ver_disp}</b>  |  最新可用: <b><font color='#4ec9b0'>{latest_ver_disp}</font></b>"
            else:
                status_label = "可用版本"
                status_val = f"最新: <b><font color='#4ec9b0'>{latest_ver_disp}</font></b> （共 {len(valid_versions)} 个版本）"

            class _UEVersionSelectPanel(nukescripts.PythonPanel):
                def __init__(self):
                    super(_UEVersionSelectPanel, self).__init__(title)
                    self._ready = False
                    try:
                        self.setMinimumSize(460, 195 if not show_rebuild_checkbox else 225)
                    except Exception:
                        pass

                    self.k_info = nuke.Text_Knob("ll_info", status_label, status_val)
                    self.k_ver = nuke.Enumeration_Knob("ll_ver", "UE渲染版本", ver_labels)
                    self.k_ver.setValue(ver_labels[0])

                    self.addKnob(self.k_info)
                    self.addKnob(self.k_ver)

                    self.k_rebuild = None
                    if show_rebuild_checkbox:
                        self.k_rebuild = nuke.Boolean_Knob("ll_rebuild", "强制清空重连节点（不勾选则无损更新）", bool(default_rebuild))
                        try:
                            self.k_rebuild.setFlag(nuke.STARTLINE)
                        except Exception:
                            pass
                        self.addKnob(self.k_rebuild)

                    raw_diff = pipe_self._build_version_dialog_diff_summary(
                        current_state,
                        valid_versions[0] if valid_versions else None,
                        allow_auto_rebuild=allow_auto_rebuild
                    )
                    init_diff = pipe_self._wrap_text_for_nuke_knob(raw_diff, max_units=44, min_lines=3)
                    self.k_diff = nuke.Text_Knob("ll_diff", "更新范围", init_diff)
                    self.addKnob(self.k_diff)
                    self._ready = True

                def knobChanged(self, knob):
                    if not getattr(self, "_ready", False):
                        return
                    if knob is self.k_ver:
                        v_obj = ver_by_label.get(str(self.k_ver.value()))
                        raw_diff = pipe_self._build_version_dialog_diff_summary(
                            current_state,
                            v_obj,
                            allow_auto_rebuild=allow_auto_rebuild
                        )
                        self.k_diff.setValue(pipe_self._wrap_text_for_nuke_knob(raw_diff, max_units=44, min_lines=3))

            panel = _UEVersionSelectPanel()
            if not panel.showModalDialog():
                return None

            chosen_ver_lbl = str(panel.k_ver.value())
            force_rebuild = bool(panel.k_rebuild.value()) if panel.k_rebuild is not None else bool(default_rebuild)
            return force_rebuild, ver_by_label.get(chosen_ver_lbl)

        # 兜底：无 nukescripts 时用最简 nuke.Panel
        fallback_items = [v_info["version"] + ("_(最新)" if idx == 0 else "") for idx, v_info in enumerate(valid_versions)]
        fb_map = dict(zip(fallback_items, valid_versions))
        p = nuke.Panel(title)
        p.setWidth(500)
        p.addEnumerationPulldown("UE渲染版本", " ".join(fallback_items))
        if show_rebuild_checkbox:
            p.addBooleanCheckBox("强制清空重建UE节点(否则保留调色无损更新)", bool(default_rebuild))
        if not p.show():
            return None
        chosen_fb = str(p.value("UE渲染版本")).strip()
        force_rebuild = bool(p.value("强制清空重建UE节点(否则保留调色无损更新)")) if show_rebuild_checkbox else bool(default_rebuild)
        return force_rebuild, fb_map.get(chosen_fb)

    def _build_right_id_network(self, default_render_dir, actor_seq, material_seq, shot, id_start_x=2060):
        actor_col_x = id_start_x + 80
        if actor_seq:
            p, d = actor_seq
            frames = sorted(d["frames"])
            seq_path = self._format_exr_seq_path(default_render_dir, p, d)
            r_actor = nuke.createNode("Read", inpanel=False)
            r_actor.setName("Read_Actor_ID")
            r_actor['file'].setValue(seq_path)
            r_actor['first'].setValue(frames[0]); r_actor['last'].setValue(frames[-1])
            r_actor['origfirst'].setValue(frames[0]); r_actor['origlast'].setValue(frames[-1])
            r_actor.setXYpos(actor_col_x, 0)

            t_actor = nuke.createNode("TimeOffset", inpanel=False)
            t_actor.setInput(0, r_actor)
            t_actor.setName("TimeOffset_Actor_ID")
            t_actor['time_offset'].setValue(1000)
            t_actor.setXYpos(actor_col_x, 90)
            self._create_cryptomatte_node(t_actor, "Cryptomatte_Actor", actor_col_x, 260)

        mat_col_x = id_start_x + 520
        if material_seq:
            p, d = material_seq
            frames = sorted(d["frames"])
            seq_path = self._format_exr_seq_path(default_render_dir, p, d)
            r_mat = nuke.createNode("Read", inpanel=False)
            r_mat.setName("Read_Material_ID")
            r_mat['file'].setValue(seq_path)
            r_mat['first'].setValue(frames[0]); r_mat['last'].setValue(frames[-1])
            r_mat['origfirst'].setValue(frames[0]); r_mat['origlast'].setValue(frames[-1])
            r_mat.setXYpos(mat_col_x, 0)

            t_mat = nuke.createNode("TimeOffset", inpanel=False)
            t_mat.setInput(0, r_mat)
            t_mat.setName("TimeOffset_Material_ID")
            t_mat['time_offset'].setValue(1000)
            t_mat.setXYpos(mat_col_x, 90)

            dot_mat = nuke.createNode("Dot", inpanel=False)
            dot_mat.setInput(0, t_mat)
            dot_mat.setName("Dot_Material_ID")
            dot_mat.setXYpos(mat_col_x + 34, 165)

            depth_layer = self._find_matching_layer(r_mat, "depth")
            normal_layer = self._find_matching_layer(r_mat, "normal")
            pos_layer = self._find_matching_layer(r_mat, "pos")

            # 拉开 4 个节点的横向间距至 160px，彻底避免长节点名重叠
            self._create_single_aov_shuffle(dot_mat, depth_layer, "FinalImageMovieRenderQueue_WorldDepth_Shuffel", mat_col_x - 240, 260)
            self._create_single_aov_shuffle(dot_mat, normal_layer, "FinalImageMovieRenderQueue_WorldNormal_Shuffel", mat_col_x - 80, 260)
            self._create_single_aov_shuffle(dot_mat, pos_layer, "FinalImageMovieRenderQueue_WorldPos_Shuffel", mat_col_x + 80, 260)
            self._create_cryptomatte_node(dot_mat, "Cryptomatte_Material", mat_col_x + 240, 260)

        bd_right = nuke.createNode("BackdropNode", inpanel=False)
        bd_right.setName("Backdrop_AOV_ID")
        bd_right['label'].setValue("<center><b><font size='4' color='#ffcc00'>分层 AOV 与 Cryptomatte (供合成提取)</font></b><br>ID / Material (WorldDepth, WorldPos, WorldNormal)</center>")
        bd_right['note_font_size'].setValue(14)
        bd_right['tile_color'].setValue(0x55440000)
        bd_right.setXYpos(id_start_x, -60)
        bd_right['bdwidth'].setValue(920)
        bd_right['bdheight'].setValue(660)
        if 'z_order' in bd_right.knobs():
            bd_right['z_order'].setValue(-1)

    # =========================================================================
    # 模块 3 (左三 X: 1340 ~ 1960)：UE 渲染分层自动预合成与 ID 拆层 (兼容单层与多层)
    # =========================================================================
    def _find_best_foreground_premult(self, shot, workarea_dir, fallback_x, fallback_y):
        """
        优先连接 AI 模块的 Premult_MatAnyone2；若未使用 AI 模块则连接 Premult_Plate
        """
        pm_ai = nuke.toNode("Premult_MatAnyone2")
        if pm_ai:
            return pm_ai
        pm_plate = nuke.toNode("Premult_Plate")
        if pm_plate:
            return pm_plate
        for n in nuke.allNodes("Premult"):
            if f"Premult_{shot}" in n.name():
                return n

        bg_png_dir = os.path.join(workarea_dir, "bg").replace('\\', '/')
        png_pattern = f"{bg_png_dir}/bg_{shot}_%04d.png"
        read_fg = nuke.createNode("Read", inpanel=False)
        read_fg.setName("Read_Exported_PNG")
        read_fg['file'].setValue(png_pattern)
        read_fg['first'].setValue(int(nuke.root()['first_frame'].value()))
        read_fg['last'].setValue(int(nuke.root()['last_frame'].value()))
        read_fg['origfirst'].setValue(int(nuke.root()['first_frame'].value()))
        read_fg['origlast'].setValue(int(nuke.root()['last_frame'].value()))
        read_fg.setXYpos(fallback_x, fallback_y)
        return read_fg

    def _attach_fg_comp_nodes(self, cur_comp_pipe, fg_pipe, trunk_x, over_y):
        """
        在前景连入 Merge_Comp_Over 前挂载非破坏式融合节点：
        fg_pipe -> Grade_FG_Match (带一键采样匹配 UE 背景按钮) -> LightWrap_FG -> Merge_Comp_Over
        两者均位于 Backdrop_UE_Comp 左侧列，可随时按 D 禁用或单独删除。
        """
        fg_col_x = trunk_x - 150
        if fg_pipe is not None and fg_pipe.name() == "Read_Exported_PNG":
            fg_pipe.setXYpos(fg_col_x, over_y - 210)

        grade_fg = nuke.createNode("Grade", inpanel=False)
        grade_fg.setName("Grade_FG_Match")
        if fg_pipe is not None:
            grade_fg.setInput(0, fg_pipe)
        grade_fg['unpremult'].setValue("rgba.alpha")
        grade_fg['white_clamp'].setValue(False)
        grade_fg['label'].setValue("前景调色匹配 (黑白场/色温)\n可进面板点「一键匹配 UE 色调」")
        grade_fg.setXYpos(fg_col_x, over_y - 105)

        grade_fg.addKnob(nuke.Tab_Knob("fg_match_tab", "一键匹配 UE 色调"))
        btn_auto = nuke.PyScript_Knob(
            "btn_auto_match_ue",
            "  ⚡ 一键按当前帧匹配 UE 背景色调  ",
            "import LiangLiangNukeWorkflow; LiangLiangNukeWorkflow.auto_match_fg_to_ue_bg(nuke.thisNode())"
        )
        btn_auto.setTooltip("自动采样当前帧前景与 UE 背景的暗部/平均色调，温和设置 lift / gain 并以 mix=0.45 混合")
        grade_fg.addKnob(btn_auto)

        btn_reset = nuke.PyScript_Knob(
            "btn_reset_fg_match",
            "  ↺ 重置为直通  ",
            "import LiangLiangNukeWorkflow; LiangLiangNukeWorkflow.reset_fg_match_grade(nuke.thisNode())"
        )
        btn_reset.setTooltip("将 Grade_FG_Match 的所有调色参数恢复为默认直通")
        grade_fg.addKnob(btn_reset)

        light_wrap = nuke.createNode("LightWrap", inpanel=False)
        light_wrap.setName("LightWrap_FG")
        light_wrap.setInput(0, grade_fg)       # Input 0 = A (前景)
        light_wrap.setInput(1, cur_comp_pipe)  # Input 1 = B (UE 背景)
        for k_name, k_val in (
            ("FGBlur", 3.0),
            ("Diffuse", 12.0),
            ("BGBlur", 10.0),
            ("Intensity", 3.0),
            ("LumaTolerance", 0.08),
            ("Saturation", 0.85),
        ):
            if k_name in light_wrap.knobs():
                light_wrap[k_name].setValue(k_val)
        light_wrap['label'].setValue("UE 环境溢光包裹\n可调 Intensity 或按 D 开关")
        light_wrap.setXYpos(fg_col_x, over_y)

        final_merge = nuke.createNode("Merge2", inpanel=False)
        final_merge['operation'].setValue("over")
        final_merge.setInput(0, cur_comp_pipe)
        final_merge.setInput(1, light_wrap)
        final_merge.setName("Merge_Comp_Over")
        final_merge.setXYpos(trunk_x, over_y)
        return final_merge

    def _apply_version_dialog_result(self, res, current_state, allow_auto_rebuild_on_mode_change=True):
        """统一执行单级版本弹窗结果：默认原地更新全部层（含 ID/Material），结构变化或勾选重建时重建"""
        if not res:
            return False
        force_rebuild, ver_info = res
        has_reads = bool(current_state and current_state.get("read_nodes"))
        if not ver_info:
            return False

        target_dir = ver_info["render_dir"]
        target_ver = ver_info["version"]
        sequences = self._ensure_version_scanned(ver_info)

        if not sequences:
            nuke.message(f"目标目录未找到有效的 EXR 序列文件：\n{target_dir}")
            return False

        need_rebuild = bool(force_rebuild) or (not has_reads)
        if not need_rebuild and allow_auto_rebuild_on_mode_change:
            diff = self._match_existing_reads_to_sequences(current_state["read_nodes"], sequences)
            if diff["mode_changed"]:
                need_rebuild = True

        if not need_rebuild:
            return self.update_ue_version_in_place(
                target_dir,
                target_version=target_ver,
                pre_scanned_sequences=sequences
            )

        self.build_unified_autocomp_network(
            target_version=target_ver,
            custom_render_dir=target_dir,
            skip_prompt=True,
            pre_scanned_sequences=sequences
        )
        return True

    def switch_ue_render_version(self):
        """菜单入口：弹出版本选择窗，仅更改画布中对应 UE Read 节点（含主层/灯光层、Actor ID、Material ID）的 file 路径"""
        _, shot, _, shot_root_dir, _ = self._parse_script_context_silent()
        cur_state = self._detect_current_ue_version_state()
        if not cur_state["read_nodes"]:
            nuke.message("⚠️ 当前画布未检测到可更新的 UE Read 素材节点。\n\n请先使用「UE渲染分层自动预合成与ID拆层」创建网络。")
            return

        publish_dir = self._resolve_publish_dir(shot_root_dir=shot_root_dir, current_state=cur_state)
        if not shot:
            shot = "当前镜头"
        valid_versions = self._scan_available_ue_versions(publish_dir) if publish_dir else []

        if not valid_versions:
            pub_hint = publish_dir or "（未能定位 ue/publish 目录）"
            nuke.message(
                f"⚠️ 未在 UE 发布目录检测到包含有效 EXR 的版本：\n{pub_hint}\n\n"
                f"请确认 UE 端已渲染输出 vXXX/render/*.exr 文件。"
            )
            return

        res = self._prompt_ue_version_selection(
            title=f"Shot {shot} - 更新UE渲染版本",
            shot=shot,
            current_state=cur_state,
            valid_versions=valid_versions,
            show_rebuild_checkbox=False,
            default_rebuild=False,
            header_note="仅更新对应 UE Read 节点（含主层/灯光层、Actor/Material ID）的 file 路径，不改动其他节点。",
            allow_auto_rebuild=False
        )
        self._apply_version_dialog_result(res, cur_state, allow_auto_rebuild_on_mode_change=False)

    def check_ue_version_on_script_load(self):
        """
        打开已有 .nk 工程时自动检测 UE 渲染版本：
        - 非 GUI 模式（批渲染/命令行）静默跳过；
        - 后台极速扫描磁盘避免阻塞 Nuke 启动；
        - 若当前已是最新有效版本则完全静默不打扰；
        - 若发现更新的有效版本，直接弹出单级版本选择窗（默认预选最新版）。
        """
        global _SCRIPT_LOAD_CHECK_SEQ
        if not getattr(nuke, "GUI", False):
            return

        _, shot, _, shot_root_dir, script_path = self._parse_script_context_silent()
        if not script_path:
            return
        shot = shot or "Shot"

        cur_state = self._detect_current_ue_version_state()
        if not cur_state["has_network"] or cur_state["min_ver_num"] <= 0:
            return

        publish_dir = self._resolve_publish_dir(shot_root_dir=shot_root_dir, current_state=cur_state)
        if not publish_dir or not os.path.isdir(publish_dir):
            return

        with _SCRIPT_LOAD_CHECK_LOCK:
            _SCRIPT_LOAD_CHECK_SEQ += 1
            my_seq = _SCRIPT_LOAD_CHECK_SEQ

        def _bg_scan_and_notify():
            time.sleep(0.35)
            with _SCRIPT_LOAD_CHECK_LOCK:
                if my_seq != _SCRIPT_LOAD_CHECK_SEQ:
                    return
            valid_versions = self._scan_available_ue_versions(publish_dir)
            if not valid_versions:
                return
            latest_v = valid_versions[0]
            # 只有当存在比当前工程引用版本更新的有效版本时才提醒，否则静默不打扰
            if latest_v["ver_num"] <= cur_state["min_ver_num"]:
                return
            # 后台预先完成最新版的序列扫描，主线程弹窗 0 等待秒开
            self._ensure_version_scanned(latest_v)

            def _ui_prompt():
                global _VERSION_DIALOG_OPEN
                with _SCRIPT_LOAD_CHECK_LOCK:
                    if my_seq != _SCRIPT_LOAD_CHECK_SEQ or _VERSION_DIALOG_OPEN:
                        return
                    _VERSION_DIALOG_OPEN = True
                try:
                    if not getattr(nuke, "GUI", False) or nuke.root().name() != script_path:
                        return
                    live_state = self._detect_current_ue_version_state()
                    if not live_state["has_network"] or not live_state["read_nodes"]:
                        return
                    res = self._prompt_ue_version_selection(
                        title=f"发现 UE 新渲染版本 ({latest_v['version']}) - Shot {shot}",
                        shot=shot,
                        current_state=live_state,
                        valid_versions=valid_versions,
                        show_rebuild_checkbox=False,
                        default_rebuild=False,
                        header_note=f"检测到 UE 端已输出更新版本 <b>{latest_v['version']}</b>，确认后仅更新对应 UE Read 节点的 file 路径：",
                        allow_auto_rebuild=False
                    )
                    self._apply_version_dialog_result(res, live_state, allow_auto_rebuild_on_mode_change=False)
                finally:
                    with _SCRIPT_LOAD_CHECK_LOCK:
                        _VERSION_DIALOG_OPEN = False

            nuke.executeInMainThread(_ui_prompt)

        th = threading.Thread(target=_bg_scan_and_notify, name="LL_UE_Version_Check", daemon=True)
        th.start()

    def build_unified_autocomp_network(
        self,
        target_version=None,
        custom_render_dir=None,
        skip_prompt=False,
        pre_scanned_sequences=None
    ):
        ep, shot, workarea_dir, shot_root_dir = self.get_current_pipeline_context()
        if not workarea_dir:
            return

        cur_state = self._detect_current_ue_version_state()
        publish_dir = self._resolve_publish_dir(shot_root_dir=shot_root_dir, current_state=cur_state)
        valid_versions = [] if (custom_render_dir or skip_prompt) else (self._scan_available_ue_versions(publish_dir) if publish_dir else [])

        default_render_dir = ""
        detected_version = "指定目录"
        cached_sequences = pre_scanned_sequences

        if custom_render_dir:
            default_render_dir = os.path.normpath(custom_render_dir).replace('\\', '/')
            if target_version:
                detected_version = target_version
            else:
                v_str, _, _ = self._extract_version_from_path(default_render_dir)
                detected_version = v_str or "指定目录"
        elif target_version:
            if not valid_versions and publish_dir:
                valid_versions = self._scan_available_ue_versions(publish_dir)
            for v_info in valid_versions:
                if v_info["version"].lower() == str(target_version).strip().lower():
                    default_render_dir = v_info["render_dir"]
                    detected_version = v_info["version"]
                    cached_sequences = self._ensure_version_scanned(v_info)
                    break
        elif not skip_prompt:
            if cur_state["has_network"] and valid_versions:
                has_reads = bool(cur_state["read_nodes"])
                res = self._prompt_ue_version_selection(
                    title=f"Shot {shot} - 更新UE渲染版本",
                    shot=shot,
                    current_state=cur_state,
                    valid_versions=valid_versions,
                    show_rebuild_checkbox=has_reads,
                    default_rebuild=not has_reads,
                    header_note="检测到画布已有 UE 预合成节点，默认将全部图层与 ID/Material 无损更新至所选版本："
                )
                self._apply_version_dialog_result(res, cur_state)
                return
            elif len(valid_versions) >= 2:
                res = self._prompt_ue_version_selection(
                    title=f"Shot {shot} - 选择UE渲染版本",
                    shot=shot,
                    current_state=cur_state,
                    valid_versions=valid_versions,
                    show_rebuild_checkbox=False,
                    default_rebuild=True,
                    header_note="检测到多个可用 UE 渲染版本，默认已预选最新有效版本："
                )
                if not res:
                    return
                _, ver_info = res
                if not ver_info:
                    return
                default_render_dir = ver_info["render_dir"]
                detected_version = ver_info["version"]
                cached_sequences = self._ensure_version_scanned(ver_info)
            elif len(valid_versions) == 1:
                default_render_dir = valid_versions[0]["render_dir"]
                detected_version = valid_versions[0]["version"]
                cached_sequences = self._ensure_version_scanned(valid_versions[0])

        if cur_state["has_network"]:
            if not skip_prompt and not valid_versions:
                if not nuke.ask("⚠️ 检测到当前工程已存在「UE 预合成」节点！\n\n是否清除旧节点并重新构建？"):
                    return
            for name in ["Read_UE_BG", "TimeOffset_UE_BG", "Grade_UE_BG", "ColorCorrect_UE_BG",
                         "Grade_FG_Match", "LightWrap_FG",
                         "Merge_Comp_Over", "HorizonWriteNode", "Read_Exported_PNG",
                         "Read_Actor_ID", "TimeOffset_Actor_ID", "Cryptomatte_Actor",
                         "Read_Material_ID", "TimeOffset_Material_ID", "Dot_Material_ID",
                         "FinalImageMovieRenderQueue_WorldDepth_Shuffel",
                         "FinalImageMovieRenderQueue_WorldNormal_Shuffel",
                         "FinalImageMovieRenderQueue_WorldPos_Shuffel",
                         "Cryptomatte_Material", "Backdrop_UE_Comp", "Backdrop_AOV_ID"]:
                n = nuke.toNode(name)
                if n:
                    nuke.delete(n)
            # 仅清理模块3和模块4区域节点，绝不误伤左侧 AI 模块与实拍模块
            ai_protected = {"Read_MatAnyone2_Alpha", "Read_AI_FG", "Shuffle_AI_Alpha", "Grade_AI_Hair",
                            "FilterErode_AI_Edge", "Blur_AI_Edge", "Dot_AI_MainB", "Switch_AI_FG",
                            "Despill_AI", "Copy_MatAnyone2_Alpha", "EdgeExtend_AI",
                            "Premult_MatAnyone2", "Read_AI_RVM_Plate", "Read_Plate", "Despill_Plate",
                            "Write_Final_PNG"}
            for n in nuke.allNodes():
                if n.name() not in ai_protected and n.xpos() >= 700:
                    if any(n.name().startswith(p) for p in ["Merge_Plus_", "Merge_Screen_", "Keyer_Fog_", "Grade_", "TimeOffset_", "Read_"]):
                        nuke.delete(n)
            for bd in nuke.allNodes("BackdropNode"):
                if any(kw in bd['label'].value() for kw in ["UE 预合成主干区", "分层 AOV 与 Cryptomatte"]):
                    nuke.delete(bd)

        if not default_render_dir or not os.path.exists(default_render_dir):
            chosen = nuke.getFilename("选择 UE 渲染输出的 render 文件夹", "", type="dir")
            if not chosen:
                return
            default_render_dir = os.path.normpath(chosen).replace('\\', '/')
            v_str, _, _ = self._extract_version_from_path(default_render_dir)
            if v_str:
                detected_version = v_str
            cached_sequences = None

        if os.path.isfile(default_render_dir):
            default_render_dir = os.path.dirname(default_render_dir).replace('\\', '/')
            cached_sequences = None

        sequences = cached_sequences if cached_sequences is not None else self._scan_exr_sequences(default_render_dir)
        if not sequences:
            nuke.message("render 目录下未找到任何 EXR 序列文件！\n" + default_render_dir)
            return

        self._setup_project_root_settings()
        for n in nuke.allNodes():
            n.setSelected(False)

        actor_seq, material_seq, content_layers, is_multi = self._classify_exr_sequences(sequences)

        # 模块 3 位于模块 2 (AI模块 X: 680~1240) 右侧，从 X=1340 开始
        bd_mid_x = 1340
        trunk_x = 1520
        branch_x = 1780
        id_module_x = 2060

        # 单层分支
        if not is_multi:
            prefix, data = list(content_layers.items())[0]
            frames = sorted(data["frames"])
            seq_path = self._format_exr_seq_path(default_render_dir, prefix, data)

            r_bg = nuke.createNode("Read", inpanel=False)
            r_bg.setName("Read_UE_BG")
            r_bg['file'].setValue(seq_path)
            r_bg['first'].setValue(frames[0]); r_bg['last'].setValue(frames[-1])
            r_bg['origfirst'].setValue(frames[0]); r_bg['origlast'].setValue(frames[-1])
            r_bg.setXYpos(trunk_x, 0)

            t_offset = nuke.createNode("TimeOffset", inpanel=False)
            t_offset.setInput(0, r_bg)
            t_offset.setName("TimeOffset_UE_BG")
            t_offset['time_offset'].setValue(1000)
            t_offset.setXYpos(trunk_x, 80)

            grade_node = nuke.createNode("Grade", inpanel=False)
            grade_node.setInput(0, t_offset)
            grade_node.setName("Grade_UE_BG")
            grade_node.setXYpos(trunk_x, 160)

            cc_node = nuke.createNode("ColorCorrect", inpanel=False)
            cc_node.setInput(0, grade_node)
            cc_node.setName("ColorCorrect_UE_BG")
            cc_node.setXYpos(trunk_x, 240)

            cur_comp_pipe = cc_node
            over_y = 330

            # 自动优先连接 Premult_MatAnyone2 (如果走了 AI 模块)
            fg_pipe = self._find_best_foreground_premult(shot, workarea_dir, trunk_x - 150, over_y - 210)
            final_merge = self._attach_fg_comp_nodes(cur_comp_pipe, fg_pipe, trunk_x, over_y)

            preview_dir = os.path.normpath(os.path.join(default_render_dir, "..", "preview")).replace('\\', '/')
            if not os.path.exists(preview_dir):
                try:
                    os.makedirs(preview_dir)
                except Exception:
                    pass
            nk_base = os.path.splitext(os.path.basename(nuke.root().name()))[0]
            mov_out_path = f"{preview_dir}/{nk_base}.mov"

            h_write = nuke.createNode("Write", inpanel=False)
            h_write.setInput(0, final_merge)
            h_write.setName("HorizonWriteNode")
            h_write['file'].setValue(mov_out_path)
            h_write['file_type'].setValue("mov")
            self._set_safe_write_colorspace(h_write, ["rec709", "Output - Rec.709", "default (rec709)", "default"])
            for k in [("mov64_format", "mov (QuickTime / MOV)"), ("mov64_codec", "appr"), ("mov_prores_codec_profile", "ProRes 4:2:2 HQ 10-bit")]:
                if k[0] in h_write.knobs():
                    try:
                        h_write[k[0]].setValue(k[1])
                    except Exception:
                        pass
            tab_horizon = nuke.Tab_Knob("horizon", "Horizon Studio Beta")
            h_write.addKnob(tab_horizon)
            fmt_preset = nuke.Enumeration_Knob("format_preset", "Format Preset", ["mov_444", "exr_raw", "exr_aces", "jpg_709", "mov_709", "mov_aces", "ngr_proxy", "ngr_fullres"])
            fmt_preset.setValue("mov_709")
            h_write.addKnob(fmt_preset)
            h_write.setXYpos(trunk_x, 420)

            bd_mid = nuke.createNode("BackdropNode", inpanel=False)
            bd_mid.setName("Backdrop_UE_Comp")
            bd_mid['label'].setValue(f"<center><b><font size='4'>Shot {shot} UE 预合成主干区</font></b></center>")
            bd_mid['note_font_size'].setValue(14)
            bd_mid['tile_color'].setValue(0x1b2d4400)
            bd_mid.setXYpos(bd_mid_x, -60)
            bd_mid['bdwidth'].setValue(620)
            bd_mid['bdheight'].setValue(660)
            if 'z_order' in bd_mid.knobs():
                bd_mid['z_order'].setValue(-1)

            self._build_right_id_network(default_render_dir, actor_seq, material_seq, shot, id_start_x=id_module_x)
            # HorizonWriteNode 后面直接接 Viewer1
            self._connect_viewer1(h_write, xpos=trunk_x, ypos=520)
            self._update_watermark_position()
            nuke.scriptSave()

            nuke.message(
                f"【✅ 单层预合成网络构建完成】\n\n"
                f"版本: [{detected_version}]\n"
                f"前景已自动连接: [{fg_pipe.name()}] -> [Grade_FG_Match] -> [LightWrap_FG]\n"
                f"HorizonWriteNode 后已自动挂载 Viewer1。"
            )

        # 多层分支
        else:
            def _get_layer_rank(p_name):
                p = p_name.lower()
                if "sky" in p: return 10
                if "env" in p: return 20
                if "key" in p: return 30
                if "fill" in p: return 40
                if "emi" in p or "emission" in p: return 50
                if "fog" in p: return 90
                return 60

            sorted_lights = sorted(content_layers.items(), key=lambda item: _get_layer_rank(item[0]))
            base_prefix, base_data = sorted_lights[0]
            base_frames = sorted(base_data["frames"])
            base_seq_path = self._format_exr_seq_path(default_render_dir, base_prefix, base_data)
            clean_base = self._clean_layer_name(base_prefix)

            r_base = nuke.createNode("Read", inpanel=False)
            r_base.setName(f"Read_{clean_base}")
            r_base['file'].setValue(base_seq_path)
            r_base['first'].setValue(base_frames[0]); r_base['last'].setValue(base_frames[-1])
            r_base['origfirst'].setValue(base_frames[0]); r_base['origlast'].setValue(base_frames[-1])
            r_base.setXYpos(trunk_x, 0)

            t_base = nuke.createNode("TimeOffset", inpanel=False)
            t_base.setInput(0, r_base)
            t_base.setName(f"TimeOffset_{clean_base}")
            t_base['time_offset'].setValue(1000)
            t_base.setXYpos(trunk_x, 70)

            g_base = nuke.createNode("Grade", inpanel=False)
            g_base.setInput(0, t_base)
            g_base.setName(f"Grade_{clean_base}")
            g_base.setXYpos(trunk_x, 140)

            cur_pipe_node = g_base
            cur_trunk_y = 140

            for prefix, data in sorted_lights[1:]:
                frames = sorted(data["frames"])
                seq_path = self._format_exr_seq_path(default_render_dir, prefix, data)
                clean_name = self._clean_layer_name(prefix)
                is_fog = "fog" in prefix.lower()

                if is_fog:
                    merge_y = cur_trunk_y + 240
                    r_fog = nuke.createNode("Read", inpanel=False)
                    r_fog.setName(f"Read_{clean_name}")
                    r_fog['file'].setValue(seq_path)
                    r_fog['first'].setValue(frames[0]); r_fog['last'].setValue(frames[-1])
                    r_fog['origfirst'].setValue(frames[0]); r_fog['origlast'].setValue(frames[-1])
                    r_fog.setXYpos(branch_x, merge_y - 180)

                    t_fog = nuke.createNode("TimeOffset", inpanel=False)
                    t_fog.setInput(0, r_fog)
                    t_fog.setName(f"TimeOffset_{clean_name}")
                    t_fog['time_offset'].setValue(1000)
                    t_fog.setXYpos(branch_x, merge_y - 120)

                    keyer_fog = nuke.createNode("Keyer", inpanel=False)
                    keyer_fog.setInput(0, t_fog)
                    keyer_fog.setName("Keyer_Fog_Alpha")
                    keyer_fog['operation'].setValue("luminance key")
                    try:
                        keyer_fog['range'].setValue([0.012, 0.33, 1.0, 1.0])
                    except Exception:
                        pass
                    keyer_fog.setXYpos(branch_x, merge_y - 60)

                    g_fog = nuke.createNode("Grade", inpanel=False)
                    g_fog.setInput(0, keyer_fog)
                    g_fog.setName(f"Grade_{clean_name}")
                    g_fog.setXYpos(branch_x, merge_y)

                    m_fog = nuke.createNode("Merge2", inpanel=False)
                    m_fog['operation'].setValue("screen")
                    m_fog['output'].setValue("rgb")
                    m_fog.setInput(0, cur_pipe_node)
                    m_fog.setInput(1, g_fog)
                    m_fog.setName(f"Merge_Screen_{clean_name}")
                    m_fog.setXYpos(trunk_x, merge_y)
                    cur_pipe_node = m_fog
                    cur_trunk_y = merge_y
                else:
                    merge_y = cur_trunk_y + 180
                    r_branch = nuke.createNode("Read", inpanel=False)
                    r_branch.setName(f"Read_{clean_name}")
                    r_branch['file'].setValue(seq_path)
                    r_branch['first'].setValue(frames[0]); r_branch['last'].setValue(frames[-1])
                    r_branch['origfirst'].setValue(frames[0]); r_branch['origlast'].setValue(frames[-1])
                    r_branch.setXYpos(branch_x, merge_y - 120)

                    t_branch = nuke.createNode("TimeOffset", inpanel=False)
                    t_branch.setInput(0, r_branch)
                    t_branch.setName(f"TimeOffset_{clean_name}")
                    t_branch['time_offset'].setValue(1000)
                    t_branch.setXYpos(branch_x, merge_y - 60)

                    g_branch = nuke.createNode("Grade", inpanel=False)
                    g_branch.setInput(0, t_branch)
                    g_branch.setName(f"Grade_{clean_name}")
                    g_branch.setXYpos(branch_x, merge_y)

                    m_node = nuke.createNode("Merge2", inpanel=False)
                    m_node['operation'].setValue("plus")
                    m_node['output'].setValue("rgb")
                    m_node.setInput(0, cur_pipe_node)
                    m_node.setInput(1, g_branch)
                    m_node.setName(f"Merge_Plus_{clean_name}")
                    m_node.setXYpos(trunk_x, merge_y)
                    cur_pipe_node = m_node
                    cur_trunk_y = merge_y

            over_y = cur_trunk_y + 160
            # 自动优先连接 Premult_MatAnyone2 (如果走了 AI 模块)
            fg_pipe = self._find_best_foreground_premult(shot, workarea_dir, trunk_x - 150, over_y - 210)
            final_merge = self._attach_fg_comp_nodes(cur_pipe_node, fg_pipe, trunk_x, over_y)

            preview_dir = os.path.normpath(os.path.join(default_render_dir, "..", "preview")).replace('\\', '/')
            if not os.path.exists(preview_dir):
                try:
                    os.makedirs(preview_dir)
                except Exception:
                    pass
            nk_base = os.path.splitext(os.path.basename(nuke.root().name()))[0]
            mov_out_path = f"{preview_dir}/{nk_base}.mov"

            h_write = nuke.createNode("Write", inpanel=False)
            h_write.setInput(0, final_merge)
            h_write.setName("HorizonWriteNode")
            h_write['file'].setValue(mov_out_path)
            h_write['file_type'].setValue("mov")
            self._set_safe_write_colorspace(h_write, ["rec709", "Output - Rec.709", "default (rec709)", "default"])
            for k in [("mov64_format", "mov (QuickTime / MOV)"), ("mov64_codec", "appr"), ("mov_prores_codec_profile", "ProRes 4:2:2 HQ 10-bit")]:
                if k[0] in h_write.knobs():
                    try:
                        h_write[k[0]].setValue(k[1])
                    except Exception:
                        pass
            tab_horizon = nuke.Tab_Knob("horizon", "Horizon Studio Beta")
            h_write.addKnob(tab_horizon)
            fmt_preset = nuke.Enumeration_Knob("format_preset", "Format Preset", ["mov_444", "exr_raw", "exr_aces", "jpg_709", "mov_709", "mov_aces", "ngr_proxy", "ngr_fullres"])
            fmt_preset.setValue("mov_709")
            h_write.addKnob(fmt_preset)
            h_write.setXYpos(trunk_x, over_y + 90)

            bd_mid = nuke.createNode("BackdropNode", inpanel=False)
            bd_mid.setName("Backdrop_UE_Comp")
            bd_mid['label'].setValue(f"<center><b><font size='4'>Shot {shot} UE 预合成主干区</font></b></center>")
            bd_mid['note_font_size'].setValue(14)
            bd_mid['tile_color'].setValue(0x1b2d4400)
            bd_mid.setXYpos(bd_mid_x, -60)
            bd_mid['bdwidth'].setValue(620)
            bd_mid['bdheight'].setValue(over_y + 280)
            if 'z_order' in bd_mid.knobs():
                bd_mid['z_order'].setValue(-1)

            self._build_right_id_network(default_render_dir, actor_seq, material_seq, shot, id_start_x=id_module_x)
            # HorizonWriteNode 后面直接接 Viewer1
            self._connect_viewer1(h_write, xpos=trunk_x, ypos=over_y + 180)
            self._update_watermark_position()
            nuke.scriptSave()

            nuke.message(
                f"【✅ 多层预合成网络构建完成】\n\n"
                f"版本: [{detected_version}]\n"
                f"前景已自动连接: [{fg_pipe.name()}] -> [Grade_FG_Match] -> [LightWrap_FG]\n"
                f"HorizonWriteNode 后已自动挂载 Viewer1。"
            )

    def _create_edge_extend_group(self, node_name="EdgeExtend_AI", input_node=None, xpos=0, ypos=0):
        """
        构建零依赖原生 Nuke EdgeExtend Group（置於 Copy Alpha 与 Premult 之间）：
        - 安全内核内缩 -> Premult -> Blur -> Unpremult 将纯前景色彩向半透明毛发外推
        - 默认 edge_extend_mix = 0.0 (全直通不改变原色彩)，推高时消除深蓝/黑边溢色残留
        - 不调用 setDefaultValue，确保 .nk 工程保存/重开参数完整保留
        """
        old_n = nuke.toNode(node_name)
        if old_n:
            nuke.delete(old_n)

        for n in nuke.selectedNodes():
            n.setSelected(False)

        grp = nuke.createNode("Group", inpanel=False)
        grp.setName(node_name)
        grp['tile_color'].setValue(0x3a6e7aff)
        grp['label'].setValue("纯色外扩修边 EdgeExtend\n默认 mix=0 直通 | 调大消除黑边")
        grp.setXYpos(xpos, ypos)

        grp.begin()
        in_n = nuke.nodes.Input(name="Input1")

        core_thresh = nuke.nodes.Grade(name="Grade_CoreThresh")
        core_thresh.setInput(0, in_n)
        core_thresh['channels'].setValue("alpha")
        core_thresh['blackpoint'].setValue(0.88)
        core_thresh['whitepoint'].setValue(0.98)
        if 'black_clamp' in core_thresh.knobs():
            core_thresh['black_clamp'].setValue(True)
        if 'white_clamp' in core_thresh.knobs():
            core_thresh['white_clamp'].setValue(True)

        erode_n = nuke.nodes.FilterErode(name="Erode_Core")
        erode_n.setInput(0, core_thresh)
        erode_n['channels'].setValue("alpha")
        if 'filter' in erode_n.knobs():
            erode_n['filter'].setValue("gaussian")
        erode_n['size'].setExpression("parent.erode_in")

        premult_core = nuke.nodes.Premult(name="Premult_Core")
        premult_core.setInput(0, erode_n)
        if 'channels' in premult_core.knobs():
            premult_core['channels'].setValue("rgb")

        blur_ext = nuke.nodes.Blur(name="Blur_Extend")
        blur_ext.setInput(0, premult_core)
        blur_ext['channels'].setValue("rgba")
        blur_ext['size'].setExpression("parent.extend_size")

        unpremult_ext = nuke.nodes.Unpremult(name="Unpremult_Extend")
        unpremult_ext.setInput(0, blur_ext)
        if 'channels' in unpremult_ext.knobs():
            unpremult_ext['channels'].setValue("rgb")

        merge_sharp = nuke.nodes.Merge2(name="Merge_KeepCore")
        merge_sharp['operation'].setValue("over")
        merge_sharp.setInput(0, unpremult_ext)
        merge_sharp.setInput(1, premult_core)

        weight_grade = nuke.nodes.Grade(name="Grade_ExtendWeight")
        weight_grade.setInput(0, blur_ext)
        weight_grade['channels'].setValue("alpha")
        weight_grade['multiply'].setValue(10.0)
        if 'white_clamp' in weight_grade.knobs():
            weight_grade['white_clamp'].setValue(True)

        keymix_n = nuke.nodes.Keymix(name="Keymix_Fallback")
        keymix_n.setInput(0, in_n)
        keymix_n.setInput(1, merge_sharp)
        keymix_n.setInput(2, weight_grade)
        keymix_n['channels'].setValue("rgb")
        if 'maskChannel' in keymix_n.knobs():
            keymix_n['maskChannel'].setValue("rgba.alpha")

        dissolve_n = nuke.nodes.Dissolve(name="Dissolve_EdgeExtend")
        dissolve_n.setInput(0, in_n)
        dissolve_n.setInput(1, keymix_n)
        if 'channels' in dissolve_n.knobs():
            dissolve_n['channels'].setValue("rgb")
        dissolve_n['which'].setExpression("parent.edge_extend_mix")

        out_n = nuke.nodes.Output(name="Output1")
        out_n.setInput(0, dissolve_n)
        grp.end()

        grp.addKnob(nuke.Tab_Knob("ll_edge_tab", "LiangLiang EdgeExtend"))

        k_mix = nuke.Double_Knob("edge_extend_mix", "边缘颜色延展强度 (Mix)")
        k_mix.setRange(0.0, 1.0)
        k_mix.setValue(0.0)
        k_mix.setTooltip("默认 0.0 (直通不改变原图)。当半透明毛发或暗边仍有底色残留时调大至 0.4~1.0。")
        grp.addKnob(k_mix)

        k_ext = nuke.Double_Knob("extend_size", "纯净前景外推半径 (px)")
        k_ext.setRange(0.0, 15.0)
        k_ext.setValue(3.0)
        grp.addKnob(k_ext)

        k_erode = nuke.Double_Knob("erode_in", "内核内缩隔离半径 (px)")
        k_erode.setRange(0.0, 8.0)
        k_erode.setValue(1.5)
        grp.addKnob(k_erode)

        if input_node:
            grp.setInput(0, input_node)
        return grp


# =========================================================================
# AI 多引擎调度核心 (模块 2 位于左二 X: 680 ~ 1240，正交无重叠)
# =========================================================================
class AIMattingDispatcher(object):
    def __init__(self):
        self.suite_root = self._locate_suite_root()

    def _locate_suite_root(self):
        # 1. 优先读取环境变量 LL_AI_SUITE_ROOT (由 AI_VFX_Pipeline_Suite 一键注册脚本写入)
        env_root = os.environ.get("LL_AI_SUITE_ROOT", "")

        # 2. 自动探测当前脚本所在仓库 (VFX_Pipeline_CamSync) 隔壁的同级目录
        curr_script_dir = os.path.dirname(os.path.abspath(__file__)).replace('\\', '/')
        sibling_root = os.path.abspath(os.path.join(curr_script_dir, "../../../AI_VFX_Pipeline_Suite")).replace('\\', '/')

        user_github_dir = os.path.expanduser("~/Documents/GitHub/AI_VFX_Pipeline_Suite").replace('\\', '/')

        cand_roots = [
            env_root,
            sibling_root,
            user_github_dir,
            "C:/Users/zhaoliang/Documents/GitHub/AI_VFX_Pipeline_Suite",
            "D:/GitHub/AI_VFX_Pipeline_Suite",
            "E:/GitHub/AI_VFX_Pipeline_Suite",
            "D:/AI_VFX_Pipeline_Suite",
            "E:/AI_VFX_Pipeline_Suite",
            "C:/AI_VFX_Pipeline_Suite",
            "X:/filmserver/pipeline/AI_VFX_Pipeline_Suite"
        ]
        for r in cand_roots:
            if not r:
                continue
            r_clean = r.strip().strip('"').replace('\\', '/')
            py_exe = os.path.join(r_clean, "python_embeded/python.exe").replace('\\', '/')
            if os.path.exists(py_exe):
                return r_clean
            py_exe_legacy = os.path.join(r_clean, "ComfyUI_windows_portable/python_embeded/python.exe").replace('\\', '/')
            if os.path.exists(py_exe_legacy):
                return r_clean
        return None

    def _get_python_exe(self):
        if not self.suite_root:
            return None
        p1 = os.path.join(self.suite_root, "python_embeded/python.exe").replace('\\', '/')
        if os.path.exists(p1):
            return p1
        return os.path.join(self.suite_root, "ComfyUI_windows_portable/python_embeded/python.exe").replace('\\', '/')

    def _get_clean_ai_env(self, py_exe):
        """清洗 Nuke 注入的环境变量，防止底层 DLL 冲突并强制开启 UTF-8 编码"""
        clean_env = os.environ.copy()
        for bad_key in [
            "PYTHONPATH", "PYTHONHOME", "NUKE_PATH", "NUKE_TEMP_DIR",
            "QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH", "OCIO"
        ]:
            clean_env.pop(bad_key, None)

        py_dir = os.path.normpath(os.path.dirname(py_exe))
        torch_lib = os.path.normpath(os.path.join(py_dir, "Lib", "site-packages", "torch", "lib"))
        scripts_dir = os.path.normpath(os.path.join(py_dir, "Scripts"))

        raw_paths = clean_env.get("PATH", "").split(os.pathsep)
        filtered_paths = [
            p for p in raw_paths
            if "nuke" not in p.lower() and "foundry" not in p.lower()
        ]
        priority_paths = [torch_lib, py_dir, scripts_dir]
        clean_env["PATH"] = os.pathsep.join(priority_paths + filtered_paths)
        clean_env["KMP_DUPLICATE_LIB_OK"] = "TRUE"
        clean_env["OPENCV_IO_ENABLE_OPENEXR"] = "1"
        clean_env["PYTHONNOUSERSITE"] = "1"
        clean_env["PYTHONIOENCODING"] = "utf-8"
        clean_env["PYTHONUTF8"] = "1"
        return clean_env

    def _detect_sequence_pattern(self, folder_path, prefix_filter="", ext=".png"):
        if not os.path.exists(folder_path):
            return None, None, None
        files = [
            f for f in os.listdir(folder_path)
            if f.lower().endswith(ext.lower()) and (not prefix_filter or f.lower().startswith(prefix_filter.lower()))
        ]
        if not files:
            return None, None, None
        files.sort()
        m_first = re.search(r'^(.*?)(\d+)' + re.escape(ext) + r'$', files[0], re.IGNORECASE)
        m_last = re.search(r'^(.*?)(\d+)' + re.escape(ext) + r'$', files[-1], re.IGNORECASE)
        if m_first and m_last:
            prefix = m_first.group(1)
            first_f, last_f = int(m_first.group(2)), int(m_last.group(2))
            pad_len = len(m_first.group(2))
            pattern = os.path.join(folder_path, f"{prefix}%0{pad_len}d{ext}").replace('\\', '/')
            return pattern, first_f, last_f
        return None, None, None

    # =========================================================================
    # 模块 2 (左二 X: 680 ~ 1240)：【AI 抠像与修补模块】发丝级
    # =========================================================================
    def _import_matanyone2_nodes(self, roto_dir, prefix_str, engine_title="MatAnyone 2 (CVPR 2026)",
                                 preview_guide_frame=None, guided_mask_file=""):
        """
        在「实拍预处理」右侧 (X: 680 ~ 1240) 构建纯净无 Roto 硬边的 AI 发丝级抠像模块：
        - 去掉 Roto 节点，保留 Read -> Shuffle -> Grade -> FilterErode -> Blur 柔边微调链
        - B 端通过正交拐点 Dot_AI_MainB 承接左侧实拍预处理的 Copy_Alpha，并经 Despill_AI 做蓝/绿幕去溢色
        - 自动把 Merge_Comp_Over (单/多层 UE 预合成) 前景连过来，并在 HorizonWriteNode 后接 Viewer1
        """
        alpha_pat, a_first, a_last = self._detect_sequence_pattern(roto_dir, prefix_filter=f"{prefix_str}_alpha_", ext=".png")
        if not alpha_pat:
            alpha_pat, a_first, a_last = self._detect_sequence_pattern(roto_dir, prefix_filter="matanyone2_alpha_", ext=".png")

        if not alpha_pat:
            nuke.message(f"在目录中未找到 {engine_title} Alpha 序列：\n{roto_dir}")
            return False

        fg_pat, fg_first, fg_last = self._detect_sequence_pattern(roto_dir, prefix_filter=f"{prefix_str}_fg_", ext=".exr")

        for n in nuke.allNodes():
            n.setSelected(False)

        # 1. 清理旧的 AI 节点与背板（包含之前残留的 Roto 修补节点）
        ai_node_names = (
            "Backdrop_MatAnyone2",
            "Read_MatAnyone2_Alpha",
            "Read_AI_FG",
            "Shuffle_AI_Alpha",
            "Roto_AI_Fix",
            "Roto_AI_Keep",
            "Merge_AI_Keep",
            "Roto_AI_Remove",
            "Merge_AI_Remove",
            "Grade_AI_Hair",
            "FilterErode_AI_Edge",
            "Blur_AI_Edge",
            "Switch_AI_FG",
            "Despill_AI",
            "Copy_MatAnyone2_Alpha",
            "EdgeExtend_AI",
            "Premult_MatAnyone2",
            "Dot_AI_MainB",
            "Read_MatAnyone2_RGBA",
            "Shuffle_MatAnyone2_Alpha"
        )
        for old_name in ai_node_names:
            old_n = nuke.toNode(old_name)
            if old_n:
                nuke.delete(old_n)

        # 2. 定位左侧「实拍预处理」的 Copy_Alpha 节点作为 B 端输入源
        b_stream_node = nuke.toNode("Copy_Alpha") or nuke.toNode("ColorMode_Switch") or nuke.toNode("Read_Plate")

        # 模块 2 固定在模块 1 右侧 (X: 680 ~ 1240, Y: -60 ~ 600)，与所有模块平齐且零重叠
        bd_x = 680
        bd_y = -60
        base_x = 760     # 模块 2 左侧 B 端主干列 X 坐标
        branch_x = 1000  # 模块 2 右侧 A 端 Alpha 精修列 X 坐标

        # =====================================================================
        # 3. 构建 A 端：AI Alpha 读取 + 纯净柔边修饰链 (无生硬 Roto 节点)
        # =====================================================================
        # (1) 读取 AI Alpha 序列
        ra = nuke.createNode("Read", inpanel=False)
        ra.setName("Read_MatAnyone2_Alpha")
        ra['file'].setValue(alpha_pat)
        ra['first'].setValue(a_first); ra['last'].setValue(a_last)
        ra['origfirst'].setValue(a_first); ra['origlast'].setValue(a_last)
        if 'raw' in ra.knobs():
            ra['raw'].setValue(True)
        ra['label'].setValue(f"{engine_title} 发丝Alpha")
        if 'reload' in ra.knobs():
            try:
                ra['reload'].execute()
            except Exception:
                pass
        ra.setXYpos(branch_x, 0)

        # (2) Shuffle：将单通道灰度图 (Red) 转为标准 Alpha 通道
        shuf = nuke.createNode("Shuffle", inpanel=False)
        shuf.setName("Shuffle_AI_Alpha")
        shuf.setInput(0, ra)
        if 'alpha' in shuf.knobs():
            shuf['alpha'].setValue('red')
        shuf['label'].setValue("Red -> Alpha")
        shuf.setXYpos(branch_x, 95)

        # (3) Grade：提亮/压实发丝灰阶 (默认直通)
        grade_hair = nuke.createNode("Grade", inpanel=False)
        grade_hair.setName("Grade_AI_Hair")
        grade_hair.setInput(0, shuf)
        grade_hair['channels'].setValue("alpha")
        if 'white_clamp' in grade_hair.knobs():
            grade_hair['white_clamp'].setValue(True)
        grade_hair['label'].setValue("提亮发丝灰阶 (默认1.0)\n调高 white/gamma 增强发丝")
        grade_hair.setXYpos(branch_x, 170)

        # (4) FilterErode：缩边/扩边 (默认 size=0)
        erode_edge = nuke.createNode("FilterErode", inpanel=False)
        erode_edge.setName("FilterErode_AI_Edge")
        erode_edge.setInput(0, grade_hair)
        erode_edge['channels'].setValue("alpha")
        erode_edge['size'].setValue(0.0)
        if 'filter' in erode_edge.knobs():
            erode_edge['filter'].setValue("gaussian")
        erode_edge['label'].setValue("缩边/扩边 (默认0)\n正数内缩 / 负数外扩")
        erode_edge.setXYpos(branch_x, 245)

        # (5) Blur：边缘柔化 (默认 size=0)
        blur_edge = nuke.createNode("Blur", inpanel=False)
        blur_edge.setName("Blur_AI_Edge")
        blur_edge.setInput(0, erode_edge)
        blur_edge['channels'].setValue("alpha")
        blur_edge['size'].setValue(0.0)
        blur_edge['label'].setValue("边缘柔化 (默认0)")
        blur_edge.setXYpos(branch_x, 320)

        # =====================================================================
        # 4. 构建 B 端主干汇合点：Dot_AI_MainB -> Switch_AI_FG -> Despill_AI -> Copy -> EdgeExtend_AI -> Premult
        # =====================================================================
        pipe_helper = LiangLiangNukePipeline()

        dot_b = nuke.createNode("Dot", inpanel=False)
        dot_b.setName("Dot_AI_MainB")
        if b_stream_node:
            dot_b.setInput(0, b_stream_node)
        dot_b.setXYpos(base_x + 34, 224)  # 与左侧 Copy_Alpha (Y=220) 水平正交对齐

        read_fg = None
        if fg_pat:
            read_fg = nuke.createNode("Read", inpanel=False)
            read_fg.setName("Read_AI_FG")
            read_fg['file'].setValue(fg_pat)
            read_fg['first'].setValue(fg_first); read_fg['last'].setValue(fg_last)
            read_fg['origfirst'].setValue(fg_first); read_fg['origlast'].setValue(fg_last)
            read_fg['label'].setValue(f"{engine_title} 解混前景\n(Linear EXR)")
            read_fg.setXYpos(875, 115)

        switch_fg = nuke.createNode("Switch", inpanel=False)
        switch_fg.setName("Switch_AI_FG")
        switch_fg.setInput(0, dot_b)
        if read_fg:
            switch_fg.setInput(1, read_fg)
            switch_fg['which'].setValue(1)
        else:
            switch_fg['which'].setValue(0)
        switch_fg['label'].setValue("前景RGB源\n0=原实拍 / 1=AI解混FG")
        switch_fg.setXYpos(base_x, 250)

        despill_ai = pipe_helper._create_despill_group(
            "Despill_AI", input_node=switch_fg, xpos=base_x, ypos=305, default_screen="blue"
        )

        cp = nuke.createNode("Copy", inpanel=False)
        cp.setName("Copy_MatAnyone2_Alpha")
        cp.setInput(0, despill_ai)  # B 端：先切换前景RGB并去溢色，再拷入 AI Alpha
        cp.setInput(1, blur_edge)   # A 端：连入精修后的 AI Alpha
        cp['from0'].setValue("rgba.alpha")
        cp['to0'].setValue("rgba.alpha")
        cp['label'].setValue(f"拷入 {engine_title} Alpha")
        cp.setXYpos(base_x, 365)

        edge_ext = pipe_helper._create_edge_extend_group(
            "EdgeExtend_AI", input_node=cp, xpos=base_x, ypos=420
        )

        pm = nuke.createNode("Premult", inpanel=False)
        pm.setName("Premult_MatAnyone2")
        pm.setInput(0, edge_ext)
        pm['label'].setValue("AI 发丝抠像最终预乘输出")
        pm.setXYpos(base_x, 475)

        # =====================================================================
        # 5. 创建 Backdrop_MatAnyone2 背板（排在模块 1 右侧、模块 3 左侧）
        # =====================================================================
        bd = nuke.createNode("BackdropNode", inpanel=False)
        bd.setName("Backdrop_MatAnyone2")
        fg_tip = " | 已挂载 [Read_AI_FG 解混前景]" if read_fg else ""
        bd['label'].setValue(
            f"<center><b><font size='4' color='#58a6ff'>【AI 抠像与修补模块】{engine_title}</font></b></center>\n"
            f"• <b>B 端主干</b>：[Switch_AI_FG] -> [Despill_AI] (蓝/绿去溢色) -> [EdgeExtend_AI] (默认mix=0){fg_tip}\n"
            "• <b>A 端精修</b>：Grade (提亮发丝) -> FilterErode (正数内缩/负数外扩) -> Blur (柔化)，不调即原样直通"
        )
        bd['note_font_size'].setValue(13)
        bd['tile_color'].setValue(0x1b3b4dff)
        bd.setXYpos(bd_x, bd_y)
        bd['bdwidth'].setValue(560)
        bd['bdheight'].setValue(660)
        if 'z_order' in bd.knobs():
            bd['z_order'].setValue(-1)

        # =====================================================================
        # 6. 挂载 Write_Final_PNG + 联动右侧 UE 预合成 Merge_Comp_Over + 连接 Viewer1
        # =====================================================================
        write_final = nuke.toNode("Write_Final_PNG")
        if write_final:
            write_final.setInput(0, pm)
            write_final.setXYpos(base_x, 535)

        # 如果右侧已经构建了「UE 预合成主干区」(单层或多层)，优先接入 Grade_FG_Match（保留匹配调色与 LightWrap），否则直接接 Merge_Comp_Over
        grade_fg = nuke.toNode("Grade_FG_Match")
        lw_fg = nuke.toNode("LightWrap_FG")
        merge_comp = nuke.toNode("Merge_Comp_Over")
        if grade_fg:
            grade_fg.setInput(0, pm)
            old_exported = nuke.toNode("Read_Exported_PNG")
            if old_exported:
                nuke.delete(old_exported)
        elif lw_fg:
            lw_fg.setInput(0, pm)
            old_exported = nuke.toNode("Read_Exported_PNG")
            if old_exported:
                nuke.delete(old_exported)
        elif merge_comp:
            merge_comp.setInput(1, pm)
            old_exported = nuke.toNode("Read_Exported_PNG")
            if old_exported:
                nuke.delete(old_exported)

        # 如果存在 HorizonWriteNode，把 Viewer1 接在 HorizonWriteNode 后面；否则接在 Premult_MatAnyone2 后面
        h_write = nuke.toNode("HorizonWriteNode")
        if h_write:
            pipe_helper._connect_viewer1(h_write, xpos=int(h_write.xpos()), ypos=int(h_write.ypos() + 90))
        else:
            pipe_helper._connect_viewer1(pm, xpos=base_x, ypos=620)

        # 更新底部水印位置，确保在所有模块下方且不重叠
        pipe_helper._update_watermark_position()

        for n in nuke.allNodes():
            n.setSelected(False)

        if preview_guide_frame is not None:
            try:
                nuke.frame(int(preview_guide_frame))
            except Exception:
                pass
            guide_path_tip = guided_mask_file or roto_dir
            nuke.message(
                f"【✅ {engine_title} 引导帧 Mask (2秒极速预览) 已就绪！】\n\n"
                f"• 当前引导帧号：第 {int(preview_guide_frame)} 帧（时间线已自动跳转到该帧，请在 Viewer1 核对主体）\n"
                f"• 引导 Mask 路径：\n  {guide_path_tip}\n\n"
                f"• 下一步操作：\n"
                f"  1) 若该引导帧主体准确：再点本工具，填同一引导帧号并取消勾选「仅预览该引导帧Mask」，保持「双向全片传播」即可跑完完整全片；\n"
                f"  2) 若该帧多扣/漏人：在 Holdout_Roto_KEEP / Garbage_Roto_REMOVE 画圈并选 2~5 组合模式再 2 秒预览；\n"
                f"  3) 也可把上方引导 Mask 图丢进 PS 修好后，选「6_加载外部或PS修好的首帧Mask图」精确跟随。"
            )
            return True

        if grade_fg or lw_fg or merge_comp:
            comp_status = "已自动连入右侧 [Grade_FG_Match -> LightWrap_FG -> Merge_Comp_Over] 前景端，且 [HorizonWriteNode] 已挂载 [Viewer1]"
        else:
            comp_status = "已将 [Write_Final_PNG] 与 [Viewer1] 挂载至 [Premult_MatAnyone2] 下"
        nuke.message(
            f"【✅ {engine_title} 发丝级抠像模块已就绪！】\n\n"
            f"• 模块位置：排布于「实拍预处理」右侧，四大模块从左到右整齐对齐\n"
            f"• 节点链路：Alpha 链 (Read -> Shuffle -> Grade -> FilterErode -> Blur) + 主干去溢色 (Despill_AI -> Copy -> Premult)\n"
            f"• 合成联动：{comp_status}"
        )
        return True

    def _run_with_live_console(self, window_title, cmd_list, isolated_env, work_cwd, out_dir, on_success_cb):
        """
        弹出实时进度终端窗口执行 AI 任务：
        自动清洗 window_title 中的 '|', '&', '(', ')' 等批处理敏感字符，彻底杜绝 DOS 管道符语法报错！
        """
        os.makedirs(out_dir, exist_ok=True)
        runner_bat = os.path.join(out_dir, "_run_ai_progress.bat")
        cmd_str = subprocess.list2cmdline(cmd_list)

        # 【关键修复】将窗口标题中的 '|', '(', ')' 等特殊符号替换为安全字符，防止被 cmd.exe 当成管道命令导致闪退
        safe_title = re.sub(r'[|&<>^()]', ' ', str(window_title))
        safe_title = re.sub(r'\s+', ' ', safe_title).strip()

        bat_content = (
            "@echo off\n"
            "chcp 65001 >nul\n"
            f"title {safe_title}\n"
            f"cd /d \"{work_cwd}\"\n"
            f"{cmd_str}\n"
            "if errorlevel 1 (\n"
            "    echo.\n"
            "    echo [运行出现异常] 请查看上方报错信息，按任意键关闭窗口...\n"
            "    pause >nul\n"
            "    exit /b 1\n"
            ")\n"
            "exit /b 0\n"
        )
        with open(runner_bat, "w", encoding="utf-8") as f:
            f.write(bat_content)

        def _worker():
            creation_flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
            proc = subprocess.Popen(
                ["cmd.exe", "/c", os.path.normpath(runner_bat)],
                env=isolated_env,
                cwd=work_cwd,
                creationflags=creation_flags
            )
            proc.wait()
            try:
                if os.path.exists(runner_bat):
                    os.remove(runner_bat)
            except Exception:
                pass

            if proc.returncode == 0:
                nuke.executeInMainThread(on_success_cb)
            else:
                nuke.executeInMainThread(
                    nuke.message,
                    args=(f"{safe_title} 运行未完成或发生中断，请检查进度窗口提示。",)
                )

        th = threading.Thread(target=_worker, name="AI_Console_Thread")
        th.daemon = True
        th.start()

    def _open_folder_safe(self, folder_path):
        """优先调用系统轻量 Shell 激活目录，避免反复拉起独立 explorer.exe 驻留导致电脑卡顿"""
        if not folder_path or not os.path.exists(folder_path):
            return
        try:
            norm_path = os.path.normpath(folder_path)
            if os.name == "nt":
                os.startfile(norm_path)
            else:
                subprocess.Popen(["open" if os.path.exists("/System/Library") else "xdg-open", norm_path])
        except Exception:
            pass

    # =========================================================================
    # 公共预处理：电影灰片 LogC 零导出直解 / MOV 与非 Alexa Log 统一单缓存代理
    # =========================================================================
    def _is_alexa_logc_curve(self, cs_in_val: str) -> bool:
        val = str(cs_in_val or "").strip().lower()
        return (not val) or ("alexav3logc" in val) or (val in ("logc", "arri_logc", "alexa_logc"))

    def _prepare_ai_input_spec(self, workarea_dir, read_plate, shot, first_f=None, last_f=None, prefer_linear_exr=False, force_refresh=False, ignore_logc=False, force_nuke_bake=False):
        """
        为 AI 后端解析输入目录及色彩模式，返回: (input_dir, f_start, f_end, is_linear_exr, input_colorspace)
        1) 图像序列 (EXR/DPX/TIF/PNG/JPG) 且非 Nuke 强制烘焙：
           - 开启 LogC 时，对 ARRI AlexaV3LogC 序列 0 转码直读，直接交由 AI 后端在内存中精确解码为 Linear/sRGB（0 等待/0 磁盘冗余）
           - 非灰片 / 跳过 LogC 时直接 0 转码直读原图
        2) MOV/MP4/MXF 视频或 SLog3/ACES 等自定义曲线：
           仅首轮由 Nuke 烘焙至统一的 _ai_proxy_linear/*.exr 并写 _proxy_meta.json，全 4 引擎共用同一份缓存绝不重复导出
        """
        if not read_plate or not read_plate['file'].value():
            return "", None, None, False, "auto"

        f_start = int(first_f) if first_f is not None else int(
            read_plate['first'].value() if 'first' in read_plate.knobs() else nuke.root()['first_frame'].value()
        )
        f_end = int(last_f) if last_f is not None else int(
            read_plate['last'].value() if 'last' in read_plate.knobs() else nuke.root()['last_frame'].value()
        )
        if f_end < f_start:
            f_end = f_start

        src_file = read_plate['file'].value().replace('\\', '/')
        src_dir = os.path.dirname(src_file)
        src_base = os.path.basename(src_file)
        src_ext = os.path.splitext(src_file)[1].lower()

        cm_switch = nuke.toNode("ColorMode_Switch")
        is_logc_mode = (not ignore_logc) and bool(cm_switch and 'which' in cm_switch.knobs() and int(round(cm_switch['which'].value())) == 1)
        src_cs = "" if ignore_logc else (str(read_plate['colorspace'].value()).lower() if 'colorspace' in read_plate.knobs() else "")
        col_conv = nuke.toNode("Colorspace_LogC_to_Linear")
        cs_in = str(col_conv['colorspace_in'].value()) if (col_conv and 'colorspace_in' in col_conv.knobs()) else ""
        cs_out = str(col_conv['colorspace_out'].value()) if (col_conv and 'colorspace_out' in col_conv.knobs()) else ""

        direct_img_exts = (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp", ".exr", ".sxr", ".dpx", ".cin")
        can_python_logc = is_logc_mode and self._is_alexa_logc_curve(cs_in) and ("aces" not in src_cs)
        is_direct_passthrough = (
            (not force_nuke_bake)
            and (src_ext in direct_img_exts)
            and ((not is_logc_mode and "log" not in src_cs and "aces" not in src_cs) or can_python_logc)
        )

        if is_direct_passthrough and os.path.exists(src_dir):
            m_stem = re.match(r'^(.*?)(?:%0\d+d|#+|\d+)' + re.escape(src_ext) + r'$', src_base, re.IGNORECASE)
            src_stem = m_stem.group(1) if m_stem else ""
            dir_imgs = [f for f in os.listdir(src_dir) if os.path.isfile(os.path.join(src_dir, f)) and os.path.splitext(f)[1].lower() in direct_img_exts]
            if src_stem:
                stem_re = re.compile(r'^' + re.escape(src_stem) + r'\d+' + re.escape(src_ext) + r'$', re.IGNORECASE)
                matched = [f for f in dir_imgs if stem_re.match(f)] or [
                    f for f in dir_imgs if f.lower().startswith(src_stem.lower()) and f.lower().endswith(src_ext)
                ]
            else:
                matched = [f for f in dir_imgs if f.lower().endswith(src_ext)]
            if matched:
                eff_cs = "logc" if is_logc_mode else "auto"
                eff_linear = bool((src_ext in (".exr", ".sxr")) or eff_cs == "logc")
                return src_dir, f_start, f_end, eff_linear, eff_cs

        # 需要 Nuke 烘焙的唯一场景：MOV/MP4/MXF 视频 或 非 Alexa Log / 手动强制烘焙，统一输出至 _ai_proxy_linear 共享缓存
        sample_path = re.sub(r'%0(\d+)d', lambda m: f"{f_start:0{int(m.group(1))}d}", src_file)
        sample_path = re.sub(r'#+', lambda m: f"{f_start:0{len(m.group(0))}d}", sample_path)
        sample_mtime, sample_size = 0.0, 0
        probe_p = sample_path if os.path.exists(sample_path) else (src_file if os.path.exists(src_file) else "")
        if probe_p:
            try:
                st = os.stat(probe_p)
                sample_mtime = round(float(st.st_mtime), 3)
                sample_size = int(st.st_size)
            except Exception:
                pass

        def _check_proxy_cache(c_dir, c_ext, exp_linear):
            meta_p = os.path.join(c_dir, "_proxy_meta.json")
            if not os.path.exists(meta_p):
                return False
            try:
                with open(meta_p, "r", encoding="utf-8") as mf:
                    saved = json.load(mf)
            except Exception:
                return False
            expected = {
                "src_file": src_file,
                "sample_mtime": sample_mtime,
                "sample_size": sample_size,
                "f_start": f_start,
                "f_end": f_end,
                "color_mode": 1 if is_logc_mode else 0,
                "cs_in": cs_in,
                "cs_out": cs_out,
                "use_linear": bool(exp_linear),
                "out_ext": c_ext,
            }
            if saved != expected:
                return False
            for fn in range(f_start, f_end + 1):
                fp = os.path.join(c_dir, f"{shot}_plate_{fn:04d}{c_ext}")
                if not os.path.exists(fp) or os.path.getsize(fp) <= 0:
                    return False
            return True

        src_node = (cm_switch or read_plate) if not ignore_logc else read_plate
        use_linear = bool(is_logc_mode or prefer_linear_exr or (src_ext in (".exr", ".sxr", ".dpx", ".cin", ".mov", ".mxf")) or ("log" in src_cs) or ("linear" in src_cs))
        sub_name = "_ai_proxy_linear" if use_linear else "_ai_proxy_srgb"
        out_ext = ".exr" if use_linear else ".tif"
        proxy_dir = os.path.join(workarea_dir, "roto", sub_name, f"shot_{shot}").replace('\\', '/')

        if (not force_refresh) and _check_proxy_cache(proxy_dir, out_ext, use_linear):
            print(f"[AI 代理复用] 直接复用已缓存共享序列 ({f_start}-{f_end}): {proxy_dir}")
            return proxy_dir, f_start, f_end, use_linear, "auto"

        os.makedirs(proxy_dir, exist_ok=True)
        for old_f in os.listdir(proxy_dir):
            if old_f.lower().endswith((".png", ".tif", ".tiff", ".exr")) or old_f == "_proxy_meta.json":
                try:
                    os.remove(os.path.join(proxy_dir, old_f))
                except Exception:
                    pass

        for n in nuke.selectedNodes():
            n.setSelected(False)

        w_proxy = nuke.createNode("Write", inpanel=False)
        try:
            w_proxy.setInput(0, src_node)
            w_proxy['channels'].setValue("rgb")
            if use_linear:
                w_proxy['file_type'].setValue("exr")
                if 'datatype' in w_proxy.knobs():
                    w_proxy['datatype'].setValue("16 bit half")
                if 'compression' in w_proxy.knobs():
                    w_proxy['compression'].setValue("none")
            else:
                w_proxy['file_type'].setValue("tiff")
                if 'datatype' in w_proxy.knobs():
                    w_proxy['datatype'].setValue("8 bit")
                if 'compression' in w_proxy.knobs():
                    w_proxy['compression'].setValue("none")
            out_pat = os.path.join(proxy_dir, f"{shot}_plate_%04d{out_ext}").replace('\\', '/')
            w_proxy['file'].setValue(out_pat)
            nuke.execute(w_proxy, f_start, f_end)
        finally:
            try:
                nuke.delete(w_proxy)
            except Exception:
                pass
            for n in nuke.selectedNodes():
                n.setSelected(False)

        meta_obj = {
            "src_file": src_file,
            "sample_mtime": sample_mtime,
            "sample_size": sample_size,
            "f_start": f_start,
            "f_end": f_end,
            "color_mode": 1 if is_logc_mode else 0,
            "cs_in": cs_in,
            "cs_out": cs_out,
            "use_linear": bool(use_linear),
            "out_ext": out_ext,
        }
        with open(os.path.join(proxy_dir, "_proxy_meta.json"), "w", encoding="utf-8") as mf:
            json.dump(meta_obj, mf, ensure_ascii=False, indent=2)

        return proxy_dir, f_start, f_end, use_linear, "auto"

    def _prepare_ai_input_sequence(self, workarea_dir, read_plate, shot, first_f=None, last_f=None, prefer_linear_exr=False, force_refresh=False, ignore_logc=False):
        in_dir, fs, fe, is_lin, _ = self._prepare_ai_input_spec(
            workarea_dir, read_plate, shot, first_f=first_f, last_f=last_f,
            prefer_linear_exr=prefer_linear_exr, force_refresh=force_refresh, ignore_logc=ignore_logc
        )
        return in_dir, fs, fe, is_lin

    def _parse_extra_frame_list(self, text_val, first_f, last_f, guide_frame):
        if not text_val:
            return []
        tokens = re.split(r'[,\s;，；]+', str(text_val).strip())
        frames = []
        seen = {int(guide_frame)}
        for tok in tokens:
            if not tok:
                continue
            try:
                f_num = int(tok)
            except Exception:
                continue
            if f_num in seen:
                continue
            if first_f is not None and f_num < int(first_f):
                continue
            if last_f is not None and f_num > int(last_f):
                continue
            seen.add(f_num)
            frames.append(f_num)
        return sorted(frames)

    def _roto_has_shapes(self, roto_node):
        """检查 Roto/RotoPaint 节点是否至少包含一条形状或笔刷，避免空节点导致全黑或白板遮罩"""
        if not roto_node or roto_node.Class() not in ("Roto", "RotoPaint"):
            return True
        try:
            root_layer = roto_node['curves'].rootLayer

            def _walk(layer_obj):
                for item in layer_obj:
                    if item.__class__.__name__ == "Layer":
                        if _walk(item):
                            return True
                    else:
                        return True
                return False

            return _walk(root_layer)
        except Exception:
            return True

    def _resolve_roto_source_node(self, sel_nodes, mask_mode, choice):
        if sel_nodes:
            return sel_nodes[0]
        if mask_mode == "subtract":
            roto_node = nuke.toNode("Garbage_Roto_REMOVE") or nuke.toNode("Holdout_Roto_KEEP")
        else:
            roto_node = nuke.toNode("Holdout_Roto_KEEP")
        if not roto_node:
            nuke.message(
                f"你选择了【{choice}】\n\n"
                f"未找到 Holdout_Roto_KEEP 或 Garbage_Roto_REMOVE 节点，请先在画布中创建并选中一个 Roto 节点！"
            )
            return None
        return roto_node

    def _resolve_guide_masks(self, sel_nodes, read_plate, roto_dir, guide_frame, extra_frames, mask_mode, choice, prefix_tag):
        """统一解析并导出首帧及额外关键帧引导 Mask；支持 Roto 节点与外部/PS 修好单张图"""
        if mask_mode in ("auto", "none"):
            return True, "", ""

        if mask_mode == "exact_replace":
            if sel_nodes:
                first_mask, extra_json = self._export_roto_masks_json(
                    sel_nodes[0], read_plate, roto_dir, guide_frame, extra_frames, prefix_tag=prefix_tag
                )
                if not first_mask:
                    return False, "", ""
                return True, first_mask, extra_json

            chosen_mask = nuke.getFilename(
                f"【选择第 {guide_frame} 帧外部/PS修好的首帧 Mask 或 Alpha 图 (PNG/TIF/EXR)】",
                "*.png *.tif *.tiff *.exr *.jpg *.jpeg"
            )
            if not chosen_mask or not os.path.exists(chosen_mask):
                return False, "", ""
            return True, chosen_mask.replace('\\', '/'), ""

        roto_node = self._resolve_roto_source_node(sel_nodes, mask_mode, choice)
        if not roto_node:
            return False, "", ""
        first_mask, extra_json = self._export_roto_masks_json(
            roto_node, read_plate, roto_dir, guide_frame, extra_frames, prefix_tag=prefix_tag
        )
        if not first_mask:
            return False, "", ""
        return True, first_mask, extra_json

    def _add_anchor_guide_knobs(self, panel, default_first_f, default_last_f):
        """添加默认首帧(片头无人可填人出现帧)输入、可选当前时间线帧快捷开关及双向全片传播开关"""
        anchor_lbl = "引导帧号(默认第1帧_片头无人可填人出现帧)"
        panel.addSingleLineInput(anchor_lbl, str(default_first_f))
        cur_f = int(nuke.frame())
        cur_chk_lbl = ""
        if int(default_first_f) < cur_f <= int(default_last_f):
            cur_chk_lbl = f"改用当前时间线第{cur_f}帧当引导(片头无人快捷选)"
            panel.addBooleanCheckBox(cur_chk_lbl, False)
        extra_lbl = "额外修复关键帧(逗号分隔如1025,1050 可选)"
        guide_only_lbl = "仅预览该引导帧Mask(2秒速看_先不跑全片)"
        bidir_lbl = "从引导帧双向全片传播(补齐前方帧_取消则仅重算之后)"
        open_dir_lbl = "完成后打开输出目录"
        panel.addSingleLineInput(extra_lbl, "")
        panel.addBooleanCheckBox(guide_only_lbl, False)
        panel.addBooleanCheckBox(bidir_lbl, True)
        panel.addBooleanCheckBox(open_dir_lbl, False)
        return {
            "anchor_lbl": anchor_lbl,
            "cur_chk_lbl": cur_chk_lbl,
            "cur_f": cur_f,
            "extra_lbl": extra_lbl,
            "guide_only_lbl": guide_only_lbl,
            "bidir_lbl": bidir_lbl,
            "open_dir_lbl": open_dir_lbl,
        }

    def _parse_anchor_guide_knobs(self, panel, cfg, default_first_f):
        """解析引导帧与传播参数；未勾选快捷开关且未修改输入框时严格保持 default_first_f 默认值"""
        use_cur = bool(cfg["cur_chk_lbl"] and panel.value(cfg["cur_chk_lbl"]))
        if use_cur:
            guide_frame = int(cfg["cur_f"])
        else:
            raw_anchor = str(panel.value(cfg["anchor_lbl"])).strip()
            try:
                guide_frame = int(raw_anchor)
            except Exception:
                guide_frame = int(default_first_f)
        return (
            guide_frame,
            str(panel.value(cfg["extra_lbl"])).strip(),
            bool(panel.value(cfg["guide_only_lbl"])),
            bool(panel.value(cfg["bidir_lbl"])),
            bool(panel.value(cfg["open_dir_lbl"])),
        )

    def _validate_guide_frame_range(self, guide_frame, first_f, last_f):
        """当引导帧超出素材实际帧范围时给予明确提醒，避免误把相对帧当 Nuke 绝对帧填入"""
        if first_f is None or last_f is None:
            return True
        if int(first_f) <= int(guide_frame) <= int(last_f):
            return True
        suggest_f = int(first_f) + int(guide_frame) - 1 if (1 <= int(guide_frame) < int(first_f)) else int(first_f)
        nuke.message(
            f"引导帧号【{guide_frame}】不在当前素材帧范围 ({first_f} ~ {last_f}) 内！\n\n"
            f"• 请填写 Nuke 时间轴上的真实帧号（例如想在第 {guide_frame} 张人出现时抠像，本镜头应填【{suggest_f}】）；\n"
            f"• 或者先把 Viewer 时间线拖到人物出现那一帧，打开本面板直接勾选「改用当前时间线第...帧」。"
        )
        return False

    def _export_roto_masks_json(self, roto_node, read_plate, roto_dir, guide_frame, extra_frames, prefix_tag):
        """导出引导帧及额外关键帧 Alpha，自动剥离上游实拍自带的实心 Alpha 污染并兼容灰度 Read 节点"""
        if roto_node and roto_node.Class() in ("Roto", "RotoPaint") and not self._roto_has_shapes(roto_node):
            nuke.message(
                f"你在【{roto_node.name()}】中没有绘制任何曲线或笔刷！\n\n"
                f"请先双击打开【{roto_node.name()}】，在第 {guide_frame} 帧画好区域后再运行，或改用「1_全自动抠主体」。"
            )
            return None, None

        os.makedirs(roto_dir, exist_ok=True)
        for old_f in os.listdir(roto_dir):
            if old_f.startswith(f"_nuke_{prefix_tag}_"):
                try:
                    os.remove(os.path.join(roto_dir, old_f))
                except Exception:
                    pass

        for n in nuke.selectedNodes():
            n.setSelected(False)

        first_mask_path = os.path.join(roto_dir, f"_nuke_{prefix_tag}_frame_{guide_frame}.png").replace('\\', '/')
        extra_map = {}

        # 若 Roto 上游直接连着实拍(Read_Plate / ColorMode_Switch)，实拍自带的 alpha=1.0 会导致未开 replace 的 Roto 整张变全白
        temp_strip_alpha = None
        orig_roto_in0 = None
        if roto_node.Class() in ("Roto", "RotoPaint"):
            in0 = roto_node.input(0)
            if in0 and in0.Class() not in ("Roto", "RotoPaint", "Merge2", "ChannelMerge"):
                orig_roto_in0 = in0
                temp_strip_alpha = nuke.nodes.Remove(operation="keep", channels="rgb")
                temp_strip_alpha.setInput(0, orig_roto_in0)
                roto_node.setInput(0, temp_strip_alpha)

        src_node = roto_node
        reformat = None
        temp_expr = None
        w_temp = nuke.nodes.Write(channels="rgb", file_type="png")
        if 'raw' in w_temp.knobs():
            w_temp['raw'].setValue(True)
        try:
            if read_plate and (roto_node.width() != read_plate.width() or roto_node.height() != read_plate.height()):
                reformat = nuke.nodes.Reformat(
                    type="to box",
                    box_width=int(read_plate.width()),
                    box_height=int(read_plate.height()),
                    resize="distort",
                    center=True,
                )
                reformat.setInput(0, roto_node)
                src_node = reformat

            chans = src_node.channels()
            has_alpha = any(c == "rgba.alpha" or c.endswith(".alpha") for c in chans)
            if has_alpha and roto_node.Class() == "Read":
                try:
                    rw, rh = max(2, src_node.width()), max(2, src_node.height())
                    pts = [(1, 1), (rw - 2, 1), (1, rh - 2), (rw - 2, rh - 2), (rw // 2, rh // 2)]
                    a_vals = [float(src_node.sample("alpha", px, py, 1, 1, int(guide_frame))) for px, py in pts]
                    r_vals = [float(src_node.sample("red", px, py, 1, 1, int(guide_frame))) for px, py in pts]
                    if (max(a_vals) - min(a_vals) < 1e-4) and (max(r_vals) - min(r_vals) > 1e-2):
                        has_alpha = False
                except Exception:
                    pass

            # 使用 Expression 将 Alpha (或无 Alpha 灰度图的最大亮度) 广播至 RGB，杜绝 Write(channels='alpha') 错写出实拍红通道
            mask_expr = "a" if has_alpha else "max(r,g,b)"
            temp_expr = nuke.nodes.Expression()
            temp_expr.setInput(0, src_node)
            for expr_knob in ("expr0", "expr1", "expr2", "expr3"):
                temp_expr[expr_knob].setValue(mask_expr)

            w_temp.setInput(0, temp_expr)
            w_temp['file'].setValue(first_mask_path)
            nuke.execute(w_temp, int(guide_frame), int(guide_frame))

            for f_num in (extra_frames or []):
                ex_path = os.path.join(roto_dir, f"_nuke_{prefix_tag}_extra_{f_num}.png").replace('\\', '/')
                w_temp['file'].setValue(ex_path)
                nuke.execute(w_temp, int(f_num), int(f_num))
                extra_map[str(int(f_num))] = ex_path
        finally:
            if temp_strip_alpha is not None:
                try:
                    roto_node.setInput(0, orig_roto_in0)
                except Exception:
                    pass
                try:
                    nuke.delete(temp_strip_alpha)
                except Exception:
                    pass
            for tmp_n in (w_temp, temp_expr, reformat):
                if tmp_n is not None:
                    try:
                        nuke.delete(tmp_n)
                    except Exception:
                        pass
            for n in nuke.selectedNodes():
                n.setSelected(False)

        extra_json_path = ""
        if extra_map:
            extra_json_path = os.path.join(roto_dir, f"_nuke_{prefix_tag}_extra_masks.json").replace('\\', '/')
            with open(extra_json_path, "w", encoding="utf-8") as jf:
                json.dump(extra_map, jf, ensure_ascii=False, indent=2)

        return first_mask_path, extra_json_path

    def _check_sam3_ckpt_available(self):
        if not self.suite_root:
            return False
        sam3_ckpt = os.path.join(self.suite_root, "sam2matting/checkpoints/SAM2Matting-SAM3.pt").replace('\\', '/')
        return os.path.exists(sam3_ckpt)

    # =========================================================================
    # 引擎 1A: RVM 全自动快速抠像
    # =========================================================================
    def execute_rvm_auto(self):
        pipe = LiangLiangNukePipeline()
        ep, shot, workarea_dir, _ = pipe.get_current_pipeline_context()
        if not workarea_dir:
            return

        py_exe = self._get_python_exe()
        if not py_exe or not os.path.exists(py_exe):
            nuke.message("未检测到 [AI_VFX_Pipeline_Suite/python_embeded] 便携沙盒！")
            return

        input_folder = ""
        read_plate = nuke.toNode("Read_Plate")
        if read_plate and read_plate['file'].value():
            input_folder, _, _, _ = self._prepare_ai_input_sequence(workarea_dir, read_plate, shot, prefer_linear_exr=False)
        if not input_folder or not os.path.exists(input_folder):
            chosen = nuke.getFilename(f"【选择 Shot {shot} 需抠像的实拍序列任一张】", "*.exr *.dpx *.png *.jpg")
            if not chosen:
                return
            input_folder = os.path.dirname(chosen).replace('\\', '/')

        out_dir = os.path.join(workarea_dir, "bg", "ai_rvm_matte").replace('\\', '/')
        cli_py = os.path.join(self.suite_root, "rvm/run_rvm_cli.py").replace('\\', '/')
        model_pth = os.path.join(self.suite_root, "rvm/models/rvm_resnet50.pth").replace('\\', '/')

        cmd = [
            os.path.normpath(py_exe),
            os.path.normpath(cli_py),
            "--input", os.path.normpath(input_folder),
            "--output", os.path.normpath(out_dir),
            "--model", os.path.normpath(model_pth),
            "--downsample", "0.5"
        ]

        isolated_env = self._get_clean_ai_env(py_exe)
        work_cwd = os.path.normpath(os.path.dirname(py_exe))

        def _on_finished():
            pattern, first_f, last_f = self._detect_sequence_pattern(out_dir, ext=".png")
            if not pattern:
                nuke.message(f"RVM 运算完毕，但在目标目录未找到序列：\n{out_dir}")
                return
            for n in nuke.allNodes():
                n.setSelected(False)
            old_n = nuke.toNode("Read_AI_RVM_Plate")
            if old_n:
                nuke.delete(old_n)
            r = nuke.createNode("Read", inpanel=False)
            r.setName("Read_AI_RVM_Plate")
            r['file'].setValue(pattern)
            r['first'].setValue(first_f); r['last'].setValue(last_f)
            r['origfirst'].setValue(first_f); r['origlast'].setValue(last_f)
            r.setXYpos(760, 0)
            pipe._connect_viewer1(r, xpos=760, ypos=110)
            nuke.message(f"【RVM 发丝级底板提取完成】\n\n已载入节点: [Read_AI_RVM_Plate]\n帧范围: {first_f} - {last_f}")

        self._run_with_live_console(
            window_title=f"Shot {shot} - RVM 全自动发丝抠像进度",
            cmd_list=cmd,
            isolated_env=isolated_env,
            work_cwd=work_cwd,
            out_dir=out_dir,
            on_success_cb=_on_finished
        )

    def _is_logc_active(self):
        cm_switch = nuke.toNode("ColorMode_Switch")
        return bool(cm_switch and 'which' in cm_switch.knobs() and int(round(cm_switch['which'].value())) == 1)

    def _add_color_bypass_knob(self, panel, is_logc):
        if is_logc:
            panel.addEnumerationPulldown(
                "素材色彩处理",
                "1_直读原素材(后台自动转正LogC_不导出图_推荐) "
                "2_纯原图直入AI(不做任何色彩转换_不导出图) "
                "3_强制经Nuke节点烘焙代理(仅SLog3或MOV视频选用)"
            )
            return "素材色彩处理"
        return ""

    def _parse_color_panel_choice(self, panel, color_knob):
        val = str(panel.value(color_knob)).strip() if color_knob else ""
        ignore_logc = val.startswith("2_")
        force_nuke_bake = val.startswith("3_")
        return ignore_logc, force_nuke_bake

    def _build_seq_filter_flags(self, read_plate, input_folder, f_s, f_e, input_colorspace="auto"):
        flags = []
        rp_file = read_plate['file'].value().replace('\\', '/') if (read_plate and 'file' in read_plate.knobs()) else ""
        rp_dir = os.path.dirname(rp_file) if rp_file else ""
        if rp_file and rp_dir and os.path.normcase(os.path.normpath(input_folder)) == os.path.normcase(os.path.normpath(rp_dir)):
            flags.extend(["--seq_pattern", os.path.basename(rp_file)])
        if f_s is not None and f_e is not None and f_s > 0 and f_e >= f_s:
            flags.extend(["--first_frame", str(int(f_s)), "--last_frame", str(int(f_e))])
        if input_colorspace and input_colorspace != "auto":
            flags.extend(["--input_colorspace", str(input_colorspace)])
        return flags

    # =========================================================================
    # 引擎 1B: BiRefNet 全自动高清万物/发丝抠像 (HR-matting + Dynamic-matting)
    # =========================================================================
    def execute_birefnet_auto(self):
        pipe = LiangLiangNukePipeline()
        ep, shot, workarea_dir, _ = pipe.get_current_pipeline_context()
        if not workarea_dir:
            return

        py_exe = self._get_python_exe()
        if not py_exe or not os.path.exists(py_exe):
            nuke.message("未检测到 [AI_VFX_Pipeline_Suite/python_embeded] 便携沙盒！")
            return

        roto_dir = os.path.join(workarea_dir, "roto", "birefnet").replace('\\', '/')
        os.makedirs(roto_dir, exist_ok=True)
        prefix_str = f"biref_{shot}"
        is_logc = self._is_logc_active()

        p = nuke.Panel(f"Shot {shot} - BiRefNet 全自动高清万物抠像")
        p.setWidth(560)
        p.addEnumerationPulldown(
            "运行模式与精度",
            "1_Dynamic原比例模式_2048px(宽屏人物最完整不压扁_推荐) "
            "2_Dynamic原比例模式_1536px(速度快显存低) "
            "3_HR方形精抠模式_2048px(仅1:1近景特写可选) "
            "4_HR标准模式_1024px(1:1快速预览) "
            "5_直接导回已生成的序列(自动挂好Write与Viewer1)"
        )
        color_knob = self._add_color_bypass_knob(p, is_logc)
        p.addSingleLineInput("起始运算帧(填帧号可从中途重算 留空=全片)", "")
        p.addBooleanCheckBox("完成后打开输出目录", False)
        if not p.show():
            return

        choice = str(p.value("运行模式与精度")).strip()
        start_at_str = str(p.value("起始运算帧(填帧号可从中途重算 留空=全片)")).strip()
        open_dir_flag = bool(p.value("完成后打开输出目录"))
        ignore_logc, force_nuke_bake = self._parse_color_panel_choice(p, color_knob)
        if choice.startswith("5_"):
            if open_dir_flag:
                self._open_folder_safe(roto_dir)
            self._import_matanyone2_nodes(roto_dir, prefix_str, engine_title="BiRefNet (2K高清万物)")
            return

        if choice.startswith("4_"):
            model_type, res_val = "hr", "1024"
        elif choice.startswith("3_"):
            model_type, res_val = "hr", "2048"
        elif choice.startswith("2_"):
            model_type, res_val = "dynamic", "1536"
        else:
            model_type, res_val = "dynamic", "2048"

        input_folder = ""
        f_s, f_e, input_cs = None, None, "auto"
        read_plate = nuke.toNode("Read_Plate")
        if read_plate and read_plate['file'].value():
            input_folder, f_s, f_e, _, input_cs = self._prepare_ai_input_spec(
                workarea_dir, read_plate, shot, prefer_linear_exr=False, ignore_logc=ignore_logc, force_nuke_bake=force_nuke_bake
            )
        if not input_folder or not os.path.exists(input_folder):
            chosen = nuke.getFilename(f"【选择 Shot {shot} 实拍拆帧图片序列任一张】", "*.png *.jpg *.jpeg *.tif *.tiff *.exr *.dpx")
            if not chosen:
                return
            input_folder = os.path.dirname(chosen).replace('\\', '/')
            if is_logc and not ignore_logc:
                input_cs = "logc"

        cli_py = os.path.join(self.suite_root, "birefnet/run_birefnet_cli.py").replace('\\', '/')
        cmd = [
            os.path.normpath(py_exe),
            os.path.normpath(cli_py),
            "--input", os.path.normpath(input_folder),
            "--output", os.path.normpath(roto_dir),
            "--prefix", prefix_str,
            "--model_type", model_type,
            "--res", res_val
        ]
        cmd.extend(self._build_seq_filter_flags(read_plate, input_folder, f_s, f_e, input_colorspace=input_cs))
        if start_at_str:
            try:
                cmd.extend(["--start_at", str(int(start_at_str))])
            except Exception:
                pass
        if not open_dir_flag:
            cmd.append("--no_open")

        isolated_env = self._get_clean_ai_env(py_exe)
        work_cwd = os.path.normpath(os.path.dirname(cli_py))

        def _on_finished():
            self._import_matanyone2_nodes(roto_dir, prefix_str, engine_title="BiRefNet (2K高清万物)")

        self._run_with_live_console(
            window_title=f"Shot {shot} - BiRefNet {model_type} 全自动抠像进度 - {res_val}px",
            cmd_list=cmd,
            isolated_env=isolated_env,
            work_cwd=work_cwd,
            out_dir=roto_dir,
            on_success_cb=_on_finished
        )

   # =========================================================================
    # 引擎 2: MatAnyone 2 (CVPR 2026) 发丝级目标锁定视频抠像
    # =========================================================================
    def execute_sam2_tracking(self):
        pipe = LiangLiangNukePipeline()
        ep, shot, workarea_dir, _ = pipe.get_current_pipeline_context()
        if not workarea_dir:
            return

        py_exe = self._get_python_exe()
        if not py_exe or not os.path.exists(py_exe):
            nuke.message("未检测到 [AI_VFX_Pipeline_Suite/python_embeded] 便携沙盒！")
            return

        roto_dir = os.path.join(workarea_dir, "roto", "matanyone2").replace('\\', '/')
        os.makedirs(roto_dir, exist_ok=True)
        prefix_str = f"mat2_{shot}"

        read_plate = nuke.toNode("Read_Plate")
        default_first_f = int(nuke.root()['first_frame'].value())
        default_last_f = int(nuke.root()['last_frame'].value())
        if read_plate and 'first' in read_plate.knobs():
            default_first_f = int(read_plate['first'].value())
        if read_plate and 'last' in read_plate.knobs():
            default_last_f = int(read_plate['last'].value())

        sel_nodes = [n for n in nuke.selectedNodes() if n.Class() in ("Roto", "RotoPaint", "Read", "Merge2", "ChannelMerge")]

        is_logc = self._is_logc_active()
        p = nuke.Panel(f"Shot {shot} - MatAnyone 2 (CVPR 2026) 发丝级目标抠像")
        p.setWidth(600)
        p.addEnumerationPulldown(
            "运行与首帧模式",
            "1_全自动抠主体(无需画Roto) "
            "2_只保留Roto圈内的主体(在Holdout_Roto_KEEP画圈) "
            "3_从主体上挖掉Roto区域(在Garbage_Roto_REMOVE画圈) "
            "4_主体加上Roto模块区域(在Holdout_Roto_KEEP画道具) "
            "5_完全按Roto区域抠像(在Holdout_Roto_KEEP画任意物体) "
            "6_加载外部或PS修好的首帧Mask图(选单张图或选中Read节点_精确跟随) "
            "7_直接导回已生成的序列(自动挂好Write与Viewer1)"
        )
        color_knob = self._add_color_bypass_knob(p, is_logc)
        anchor_cfg = self._add_anchor_guide_knobs(p, default_first_f, default_last_f)
        p.addSingleLineInput("首帧发丝精修迭代(Warmup)", "10")
        p.addSingleLineInput("边缘软化半径(Erode/Dilate)", "10")
        if not p.show():
            return

        choice = str(p.value("运行与首帧模式")).strip()
        ignore_logc, force_nuke_bake = self._parse_color_panel_choice(p, color_knob)
        guide_frame, extra_f_str, guide_only_flag, bidir_flag, open_dir_flag = self._parse_anchor_guide_knobs(
            p, anchor_cfg, default_first_f
        )
        warmup_val = str(p.value("首帧发丝精修迭代(Warmup)")).strip() or "10"
        kernel_val = str(p.value("边缘软化半径(Erode/Dilate)")).strip() or "10"

        if choice.startswith("7_"):
            if open_dir_flag:
                self._open_folder_safe(roto_dir)
            self._import_matanyone2_nodes(roto_dir, prefix_str, engine_title="MatAnyone 2 (CVPR 2026)")
            return

        mode_map = {
            "1_": "auto",
            "2_": "intersect",
            "3_": "subtract",
            "4_": "union",
            "5_": "replace",
            "6_": "exact_replace",
        }
        mask_mode = mode_map.get(choice[:2], "auto")

        input_folder = ""
        f_s, f_e, input_cs = None, None, "auto"
        if read_plate and read_plate['file'].value():
            input_folder, f_s, f_e, _, input_cs = self._prepare_ai_input_spec(
                workarea_dir, read_plate, shot, prefer_linear_exr=False, ignore_logc=ignore_logc, force_nuke_bake=force_nuke_bake
            )
            if f_s is not None:
                default_first_f, default_last_f = f_s, f_e
        if not input_folder or not os.path.exists(input_folder):
            chosen = nuke.getFilename(f"【选择 Shot {shot} 实拍拆帧图片序列任一张】", "*.png *.jpg *.jpeg *.tif *.tiff *.exr *.dpx")
            if not chosen:
                return
            input_folder = os.path.dirname(chosen).replace('\\', '/')
            if is_logc and not ignore_logc:
                input_cs = "logc"

        if not self._validate_guide_frame_range(guide_frame, f_s, f_e):
            return

        extra_frames = self._parse_extra_frame_list(extra_f_str, default_first_f, default_last_f, guide_frame)

        ok_guide, first_mask_path, extra_json_path = self._resolve_guide_masks(
            sel_nodes, read_plate, roto_dir, guide_frame, extra_frames, mask_mode, choice, prefix_tag="mat2_roto"
        )
        if not ok_guide:
            return

        cli_py = os.path.join(self.suite_root, "matanyone2/run_matanyone2_cli.py").replace('\\', '/')
        cmd = [
            os.path.normpath(py_exe),
            os.path.normpath(cli_py),
            "--input", os.path.normpath(input_folder),
            "--output", os.path.normpath(roto_dir),
            "--mask_mode", mask_mode,
            "--guide_engine", "birefnet",
            "--guide_res", "2048",
            "--prefix", prefix_str,
            "--warmup", warmup_val,
            "--erode_kernel", kernel_val,
            "--dilate_kernel", kernel_val,
            "--start_at", str(guide_frame)
        ]
        cmd.extend(self._build_seq_filter_flags(read_plate, input_folder, f_s, f_e, input_colorspace=input_cs))
        if bidir_flag:
            cmd.append("--bidirectional")
        if guide_only_flag:
            cmd.append("--guide_only")
        if not open_dir_flag:
            cmd.append("--no_open")
        if first_mask_path and os.path.exists(first_mask_path):
            cmd.extend(["--mask", os.path.normpath(first_mask_path)])
        if extra_json_path and os.path.exists(extra_json_path):
            cmd.extend(["--extra_masks", os.path.normpath(extra_json_path)])

        isolated_env = self._get_clean_ai_env(py_exe)
        work_cwd = os.path.normpath(os.path.dirname(cli_py))
        guided_preview_file = os.path.join(roto_dir, f"_guided_frame_{guide_frame}_mask.png").replace('\\', '/')

        def _on_finished():
            self._import_matanyone2_nodes(
                roto_dir,
                prefix_str,
                engine_title="MatAnyone 2 (CVPR 2026)",
                preview_guide_frame=(guide_frame if guide_only_flag else None),
                guided_mask_file=guided_preview_file,
            )

        title_suffix = " - 首帧2秒预览" if guide_only_flag else ""
        self._run_with_live_console(
            window_title=f"Shot {shot} - MatAnyone 2 实时抠像进度{title_suffix}",
            cmd_list=cmd,
            isolated_env=isolated_env,
            work_cwd=work_cwd,
            out_dir=roto_dir,
            on_success_cb=_on_finished
        )

    # =========================================================================
    # 引擎 3: SAM2Matting (ECCV 2026) 万物发丝级目标锁定视频抠像
    # =========================================================================
    def execute_sam2matting_tracking(self):
        pipe = LiangLiangNukePipeline()
        ep, shot, workarea_dir, _ = pipe.get_current_pipeline_context()
        if not workarea_dir:
            return

        py_exe = self._get_python_exe()
        if not py_exe or not os.path.exists(py_exe):
            nuke.message("未检测到 [AI_VFX_Pipeline_Suite/python_embeded] 便携沙盒！")
            return

        roto_dir = os.path.join(workarea_dir, "roto", "sam2matting").replace('\\', '/')
        os.makedirs(roto_dir, exist_ok=True)
        prefix_str = f"sam2mat_{shot}"

        read_plate = nuke.toNode("Read_Plate")
        default_first_f = int(nuke.root()['first_frame'].value())
        default_last_f = int(nuke.root()['last_frame'].value())
        if read_plate and 'first' in read_plate.knobs():
            default_first_f = int(read_plate['first'].value())
        if read_plate and 'last' in read_plate.knobs():
            default_last_f = int(read_plate['last'].value())

        sel_nodes = [n for n in nuke.selectedNodes() if n.Class() in ("Roto", "RotoPaint", "Read", "Merge2", "ChannelMerge")]

        has_sam3 = self._check_sam3_ckpt_available()
        variant_opts = (
            "1_SAM2.1_Base+(高精度发丝细节_30FPS_推荐) "
            "2_SAM2.1_Tiny(极速预览_40FPS_超低显存)"
        )
        if has_sam3:
            variant_opts += " 3_SAM3_升级权重(已检测到SAM3)"

        is_logc = self._is_logc_active()
        p = nuke.Panel(f"Shot {shot} - SAM2Matting (ECCV 2026) 万物发丝级跟踪抠像")
        p.setWidth(600)
        p.addEnumerationPulldown(
            "运行与首帧模式",
            "1_全自动抠主体(无需画Roto) "
            "2_只保留Roto圈内的主体(在Holdout_Roto_KEEP画圈) "
            "3_从主体上挖掉Roto区域(在Garbage_Roto_REMOVE画圈) "
            "4_主体加上Roto模块区域(在Holdout_Roto_KEEP画道具) "
            "5_原生框选锁定任意物体(在Holdout_Roto_KEEP随手画圈即自动贴合边缘) "
            "6_加载外部或PS修好的首帧Mask图(选单张图或选中Read节点_精确跟随) "
            "7_直接导回已生成的序列(自动挂好Write与Viewer1)"
        )
        p.addEnumerationPulldown("SAM2Matting模型规格", variant_opts)
        color_knob = self._add_color_bypass_knob(p, is_logc)
        anchor_cfg = self._add_anchor_guide_knobs(p, default_first_f, default_last_f)
        if not p.show():
            return

        choice = str(p.value("运行与首帧模式")).strip()
        variant_choice = str(p.value("SAM2Matting模型规格")).strip()
        ignore_logc, force_nuke_bake = self._parse_color_panel_choice(p, color_knob)
        guide_frame, extra_f_str, guide_only_flag, bidir_flag, open_dir_flag = self._parse_anchor_guide_knobs(
            p, anchor_cfg, default_first_f
        )

        if variant_choice.startswith("3_"):
            variant_val = "sam3"
        elif variant_choice.startswith("2_"):
            variant_val = "tiny"
        else:
            variant_val = "base_plus"

        if choice.startswith("7_"):
            if open_dir_flag:
                self._open_folder_safe(roto_dir)
            self._import_matanyone2_nodes(roto_dir, prefix_str, engine_title="SAM2Matting (ECCV 2026)")
            return

        mode_map = {
            "1_": "auto",
            "2_": "intersect",
            "3_": "subtract",
            "4_": "union",
            "5_": "replace",
            "6_": "exact_replace",
        }
        mask_mode = mode_map.get(choice[:2], "auto")

        input_folder = ""
        f_s, f_e, input_cs = None, None, "auto"
        if read_plate and read_plate['file'].value():
            input_folder, f_s, f_e, _, input_cs = self._prepare_ai_input_spec(
                workarea_dir, read_plate, shot, prefer_linear_exr=False, ignore_logc=ignore_logc, force_nuke_bake=force_nuke_bake
            )
            if f_s is not None:
                default_first_f, default_last_f = f_s, f_e
        if not input_folder or not os.path.exists(input_folder):
            chosen = nuke.getFilename(f"【选择 Shot {shot} 实拍拆帧图片序列任一张】", "*.png *.jpg *.jpeg *.tif *.tiff *.exr *.dpx")
            if not chosen:
                return
            input_folder = os.path.dirname(chosen).replace('\\', '/')
            if is_logc and not ignore_logc:
                input_cs = "logc"

        if not self._validate_guide_frame_range(guide_frame, f_s, f_e):
            return

        extra_frames = self._parse_extra_frame_list(extra_f_str, default_first_f, default_last_f, guide_frame)

        ok_guide, first_mask_path, extra_json_path = self._resolve_guide_masks(
            sel_nodes, read_plate, roto_dir, guide_frame, extra_frames, mask_mode, choice, prefix_tag="sam2mat_roto"
        )
        if not ok_guide:
            return

        cli_py = os.path.join(self.suite_root, "sam2matting/run_sam2matting_cli.py").replace('\\', '/')
        cmd = [
            os.path.normpath(py_exe),
            os.path.normpath(cli_py),
            "--input", os.path.normpath(input_folder),
            "--output", os.path.normpath(roto_dir),
            "--mask_mode", mask_mode,
            "--guide_engine", "birefnet",
            "--guide_res", "2048",
            "--variant", variant_val,
            "--prefix", prefix_str,
            "--start_at", str(guide_frame)
        ]
        cmd.extend(self._build_seq_filter_flags(read_plate, input_folder, f_s, f_e, input_colorspace=input_cs))
        if bidir_flag:
            cmd.append("--bidirectional")
        if guide_only_flag:
            cmd.append("--guide_only")
        if not open_dir_flag:
            cmd.append("--no_open")
        if first_mask_path and os.path.exists(first_mask_path):
            cmd.extend(["--mask", os.path.normpath(first_mask_path)])
        if extra_json_path and os.path.exists(extra_json_path):
            cmd.extend(["--extra_masks", os.path.normpath(extra_json_path)])

        isolated_env = self._get_clean_ai_env(py_exe)
        work_cwd = os.path.normpath(os.path.dirname(cli_py))
        guided_preview_file = os.path.join(roto_dir, f"_guided_frame_{guide_frame}_mask.png").replace('\\', '/')

        def _on_finished():
            self._import_matanyone2_nodes(
                roto_dir,
                prefix_str,
                engine_title="SAM2Matting (ECCV 2026)",
                preview_guide_frame=(guide_frame if guide_only_flag else None),
                guided_mask_file=guided_preview_file,
            )

        title_suffix = " - 首帧2秒预览" if guide_only_flag else ""
        self._run_with_live_console(
            window_title=f"Shot {shot} - SAM2Matting 实时抠像进度 - {variant_val}{title_suffix}",
            cmd_list=cmd,
            isolated_env=isolated_env,
            work_cwd=work_cwd,
            out_dir=roto_dir,
            on_success_cb=_on_finished
        )

    # =========================================================================
    # 引擎 4: CorridorKey 2.0 蓝/绿幕神经解混抠像 (Linear FG + 16-bit Alpha)
    # =========================================================================
    def execute_corridorkey_keying(self):
        pipe = LiangLiangNukePipeline()
        ep, shot, workarea_dir, _ = pipe.get_current_pipeline_context()
        if not workarea_dir:
            return

        py_exe = self._get_python_exe()
        if not py_exe or not os.path.exists(py_exe):
            nuke.message("未检测到 [AI_VFX_Pipeline_Suite/python_embeded] 便携沙盒！")
            return

        ck_root = os.path.join(self.suite_root, "corridorkey").replace('\\', '/')
        req_weights = [
            os.path.join(ck_root, "weights/corridorkey_v2.safetensors"),
            os.path.join(ck_root, "weights/foundation_stats.safetensors"),
            os.path.join(ck_root, "vfms/cradio/C-RADIOv4-SO400M/model.safetensors"),
            os.path.join(ck_root, "vfms/moge/model.pt"),
            os.path.join(ck_root, "vfms/rvm/pretrain_rvm_small16_256_204031069.npz"),
        ]
        missing = [os.path.normpath(w) for w in req_weights if not os.path.exists(w)]
        if missing:
            nuke.message(
                "未检测到完整的 CorridorKey 2.0 本地模型权重，缺失文件：\n"
                + "\n".join(missing[:5])
                + f"\n\n请先运行：\n{os.path.normpath(ck_root)}\\scripts\\download_weights.py"
            )
            return

        roto_dir = os.path.join(workarea_dir, "roto", "corridorkey").replace('\\', '/')
        os.makedirs(roto_dir, exist_ok=True)
        prefix_str = f"ck2_{shot}"

        read_plate = nuke.toNode("Read_Plate")
        default_first_f = int(nuke.root()['first_frame'].value())
        default_last_f = int(nuke.root()['last_frame'].value())
        if read_plate and 'first' in read_plate.knobs():
            default_first_f = int(read_plate['first'].value())
        if read_plate and 'last' in read_plate.knobs():
            default_last_f = int(read_plate['last'].value())

        sel_nodes = [n for n in nuke.selectedNodes() if n.Class() in ("Roto", "RotoPaint", "Read", "Merge2", "ChannelMerge")]

        is_logc = self._is_logc_active()
        p = nuke.Panel(f"Shot {shot} - CorridorKey 2.0 蓝绿幕神经解混抠像")
        p.setWidth(620)
        p.addEnumerationPulldown(
            "运行与引导模式",
            "1_原生蓝绿幕自动解混(No-Hint推荐_极速不漏人) "
            "2_BiRefNet原比例首帧引导+解混(背景有大量非幕布杂物选用) "
            "3_全帧BiRefNet原比例防穿帮+解混(动态强干扰背景选用) "
            "4_只保留Roto圈内主体(Holdout_Roto_KEEP) "
            "5_从主体挖掉Roto穿帮区(Garbage_Roto_REMOVE) "
            "6_主体加上Roto道具(Holdout_Roto_KEEP) "
            "7_完全按Roto区域抠像(Holdout_Roto_KEEP) "
            "8_直接导回已生成的序列(Alpha+解混Linear_FG)"
        )
        color_knob = self._add_color_bypass_knob(p, is_logc)
        p.addSingleLineInput("起始运算帧(填帧号可从中途补救重算)", str(default_first_f))
        p.addSingleLineInput("额外关键帧(逗号分隔如1025,1050 可选)", "")
        p.addBooleanCheckBox("低显存分块模式(2K以上长镜头或同时开UE5建议勾选)", True)
        p.addBooleanCheckBox("完成后打开输出目录", False)
        if not p.show():
            return

        choice = str(p.value("运行与引导模式")).strip()
        ignore_logc, force_nuke_bake = self._parse_color_panel_choice(p, color_knob)
        start_f_str = str(p.value("起始运算帧(填帧号可从中途补救重算)")).strip()
        extra_f_str = str(p.value("额外关键帧(逗号分隔如1025,1050 可选)")).strip()
        low_vram = bool(p.value("低显存分块模式(2K以上长镜头或同时开UE5建议勾选)"))
        open_dir_flag = bool(p.value("完成后打开输出目录"))

        try:
            guide_frame = int(start_f_str)
        except Exception:
            guide_frame = default_first_f

        if choice.startswith("8_"):
            if open_dir_flag:
                self._open_folder_safe(roto_dir)
            self._import_matanyone2_nodes(roto_dir, prefix_str, engine_title="CorridorKey 2.0 (蓝绿幕解混)")
            return

        cfg_map = {
            "1_": ("none", "none"),
            "2_": ("auto", "first"),
            "3_": ("auto", "full"),
            "4_": ("intersect", "full"),
            "5_": ("subtract", "full"),
            "6_": ("union", "full"),
            "7_": ("replace", "full"),
        }
        mask_mode, hint_seq_mode = cfg_map.get(choice[:2], ("none", "none"))

        input_folder = ""
        f_s, f_e, input_cs = None, None, "auto"
        is_linear_exr = False
        if read_plate and read_plate['file'].value():
            input_folder, f_s, f_e, is_linear_exr, input_cs = self._prepare_ai_input_spec(
                workarea_dir, read_plate, shot, prefer_linear_exr=True, ignore_logc=ignore_logc, force_nuke_bake=force_nuke_bake
            )
            if f_s is not None:
                default_first_f, default_last_f = f_s, f_e
        if not input_folder or not os.path.exists(input_folder):
            chosen = nuke.getFilename(f"【选择 Shot {shot} 实拍序列任一张】", "*.exr *.png *.jpg *.jpeg *.tif *.tiff *.dpx")
            if not chosen:
                return
            input_folder = os.path.dirname(chosen).replace('\\', '/')
            if is_logc and not ignore_logc:
                input_cs = "logc"
                is_linear_exr = True
            elif os.path.splitext(chosen)[1].lower() in (".exr", ".sxr"):
                is_linear_exr = True

        extra_frames = self._parse_extra_frame_list(extra_f_str, default_first_f, default_last_f, guide_frame)

        ok_guide, first_mask_path, extra_json_path = self._resolve_guide_masks(
            sel_nodes, read_plate, roto_dir, guide_frame, extra_frames,
            mask_mode if mask_mode in ("intersect", "subtract", "union", "replace") else "none",
            choice, prefix_tag="ck2_roto"
        )
        if not ok_guide:
            return

        cli_py = os.path.join(self.suite_root, "corridorkey/run_corridorkey_cli.py").replace('\\', '/')
        cmd = [
            os.path.normpath(py_exe),
            os.path.normpath(cli_py),
            "--input", os.path.normpath(input_folder),
            "--output", os.path.normpath(roto_dir),
            "--mask_mode", mask_mode,
            "--hint_seq_mode", hint_seq_mode,
            "--guide_engine", "birefnet",
            "--guide_res", "1536",
            "--prefix", prefix_str,
            "--start_at", str(guide_frame)
        ]
        cmd.extend(self._build_seq_filter_flags(read_plate, input_folder, f_s, f_e, input_colorspace=input_cs))
        if is_linear_exr:
            cmd.append("--frame_dir_linear")
        if low_vram:
            cmd.append("--low_vram")
        if not open_dir_flag:
            cmd.append("--no_open")
        if first_mask_path and os.path.exists(first_mask_path):
            cmd.extend(["--mask", os.path.normpath(first_mask_path)])
        if extra_json_path and os.path.exists(extra_json_path):
            cmd.extend(["--extra_masks", os.path.normpath(extra_json_path)])

        isolated_env = self._get_clean_ai_env(py_exe)
        work_cwd = os.path.normpath(os.path.dirname(cli_py))

        def _on_finished():
            self._import_matanyone2_nodes(roto_dir, prefix_str, engine_title="CorridorKey 2.0 (蓝/绿幕解混)")

        self._run_with_live_console(
            window_title=f"Shot {shot} - CorridorKey 2.0 解混抠像进度 - {hint_seq_mode}",
            cmd_list=cmd,
            isolated_env=isolated_env,
            work_cwd=work_cwd,
            out_dir=roto_dir,
            on_success_cb=_on_finished
        )


# =========================================================================
# 前景匹配调色辅助函数（供 Grade_FG_Match 面板按钮直调）
# =========================================================================
def reset_fg_match_grade(grade_node=None):
    """将 Grade_FG_Match 恢复为默认直通参数"""
    g = grade_node or nuke.toNode("Grade_FG_Match")
    if not g:
        return False
    g['blackpoint'].setValue([0.0, 0.0, 0.0, 0.0])
    g['whitepoint'].setValue([1.0, 1.0, 1.0, 1.0])
    g['black'].setValue([0.0, 0.0, 0.0, 0.0])
    g['white'].setValue([1.0, 1.0, 1.0, 1.0])
    g['multiply'].setValue([1.0, 1.0, 1.0, 1.0])
    g['add'].setValue([0.0, 0.0, 0.0, 0.0])
    g['gamma'].setValue([1.0, 1.0, 1.0, 1.0])
    g['mix'].setValue(1.0)
    return True


def auto_match_fg_to_ue_bg(grade_node=None, show_dialog=True):
    """
    采样当前帧前景 (alpha > 0.5 去预乘) 与 UE 背景的暗部/中间调色彩分布，
    自动计算温和、安全的黑白场与色温偏移 (lift / gain, 默认 mix=0.45)
    """
    g = grade_node or nuke.toNode("Grade_FG_Match")
    if not g:
        if show_dialog:
            nuke.message("未找到 [Grade_FG_Match] 节点。")
        return False

    fg_src = g.input(0)
    lw_node = nuke.toNode("LightWrap_FG")
    merge_node = nuke.toNode("Merge_Comp_Over")
    bg_src = None
    if lw_node and lw_node.input(1):
        bg_src = lw_node.input(1)
    elif merge_node and merge_node.input(0):
        bg_src = merge_node.input(0)

    if not fg_src or not bg_src:
        if show_dialog:
            nuke.message("⚠️ 未检测到完整的前景或 UE 背景输入，请先确认连线正常。")
        return False

    w = max(1, int(fg_src.width() or nuke.root().width() or 2048))
    h = max(1, int(fg_src.height() or nuke.root().height() or 1152))
    bg_w = max(1, int(bg_src.width() or w))
    bg_h = max(1, int(bg_src.height() or h))

    cols, rows = 20, 12
    dx_fg = max(1.0, (w / float(cols + 1)) * 0.4)
    dy_fg = max(1.0, (h / float(rows + 1)) * 0.4)
    dx_bg = max(1.0, (bg_w / float(cols + 1)) * 0.4)
    dy_bg = max(1.0, (bg_h / float(rows + 1)) * 0.4)

    fg_samples = []
    bg_samples = []
    for r_i in range(1, rows + 1):
        fy = min(h - 1.0, max(0.0, h * r_i / float(rows + 1)))
        by = min(bg_h - 1.0, max(0.0, bg_h * r_i / float(rows + 1)))
        for c_i in range(1, cols + 1):
            fx = min(w - 1.0, max(0.0, w * c_i / float(cols + 1)))
            bx = min(bg_w - 1.0, max(0.0, bg_w * c_i / float(cols + 1)))
            try:
                bg_r = max(0.0, float(bg_src.sample("red", bx, by, dx_bg, dy_bg)))
                bg_g = max(0.0, float(bg_src.sample("green", bx, by, dx_bg, dy_bg)))
                bg_b = max(0.0, float(bg_src.sample("blue", bx, by, dx_bg, dy_bg)))
                bg_samples.append((bg_r, bg_g, bg_b))
            except Exception:
                pass
            try:
                fg_a = float(fg_src.sample("alpha", fx, fy, dx_fg, dy_fg))
                if fg_a > 0.5:
                    fg_r = max(0.0, float(fg_src.sample("red", fx, fy, dx_fg, dy_fg)) / fg_a)
                    fg_g = max(0.0, float(fg_src.sample("green", fx, fy, dx_fg, dy_fg)) / fg_a)
                    fg_b = max(0.0, float(fg_src.sample("blue", fx, fy, dx_fg, dy_fg)) / fg_a)
                    fg_samples.append((fg_r, fg_g, fg_b))
            except Exception:
                pass

    if len(fg_samples) < 3 or len(bg_samples) < 3:
        if show_dialog:
            nuke.message(
                "⚠️ 当前帧有效前景像素（Alpha > 0.5）或 UE 背景采样不足。\n\n"
                "请切到人物清晰可见的帧，或先确认素材与 Alpha 序列已就绪后再试。"
            )
        return False

    def _channel_stats(samples):
        n = len(samples)
        shadows = []
        mids = []
        lo = int(0.20 * n)
        hi = max(lo + 1, int(0.80 * n))
        for ch_idx in range(3):
            vals = sorted(s[ch_idx] for s in samples)
            shadows.append(vals[int(0.12 * (n - 1))])
            trimmed = vals[lo:hi]
            mids.append(sum(trimmed) / float(len(trimmed)))
        return shadows, mids

    fg_shadow, fg_mid = _channel_stats(fg_samples)
    bg_shadow, bg_mid = _channel_stats(bg_samples)

    lift_rgb = [
        round(max(-0.03, min(0.05, bg_shadow[i] - fg_shadow[i])), 4)
        for i in range(3)
    ]

    fg_luma = max(0.005, 0.2126 * fg_mid[0] + 0.7152 * fg_mid[1] + 0.0722 * fg_mid[2])
    bg_luma = max(0.005, 0.2126 * bg_mid[0] + 0.7152 * bg_mid[1] + 0.0722 * bg_mid[2])
    luma_ratio = max(0.60, min(1.45, (bg_luma / fg_luma) ** 0.45))

    gain_rgb = []
    for i in range(3):
        fg_norm = max(0.15, fg_mid[i] / fg_luma)
        bg_norm = max(0.15, bg_mid[i] / bg_luma)
        tint_ratio = max(0.72, min(1.35, bg_norm / fg_norm))
        gain_rgb.append(round(max(0.50, min(1.65, luma_ratio * tint_ratio)), 4))

    g['blackpoint'].setValue([0.0, 0.0, 0.0, 0.0])
    g['whitepoint'].setValue([1.0, 1.0, 1.0, 1.0])
    g['black'].setValue([lift_rgb[0], lift_rgb[1], lift_rgb[2], 0.0])
    g['white'].setValue([gain_rgb[0], gain_rgb[1], gain_rgb[2], 1.0])
    g['multiply'].setValue([1.0, 1.0, 1.0, 1.0])
    g['add'].setValue([0.0, 0.0, 0.0, 0.0])
    g['gamma'].setValue([1.0, 1.0, 1.0, 1.0])
    g['mix'].setValue(0.45)

    if show_dialog:
        nuke.message(
            f"【⚡ 已按第 {int(nuke.frame())} 帧自动匹配 UE 背景色调】\n\n"
            f"• 暗部对齐 (lift): {lift_rgb}\n"
            f"• 亮度/色温 (gain): {gain_rgb}\n"
            f"• 当前混合强度 (mix): 0.45（可直接在节点上拖动 mix 0~1 控制融入程度）"
        )
    return True


# =========================================================================
# 菜单统一接口定义
# =========================================================================
def show_prep_menu():
    pipe = LiangLiangNukePipeline()
    pipe.build_plate_prep_network()

def show_autocomp_menu():
    pipe = LiangLiangNukePipeline()
    pipe.build_unified_autocomp_network()

def show_switch_ue_version_menu():
    pipe = LiangLiangNukePipeline()
    pipe.switch_ue_render_version()

def on_script_load_check_ue_version():
    pipe = LiangLiangNukePipeline()
    pipe.check_ue_version_on_script_load()

def show_ai_rvm_menu():
    dispatcher = AIMattingDispatcher()
    dispatcher.execute_rvm_auto()

def show_ai_birefnet_menu():
    dispatcher = AIMattingDispatcher()
    dispatcher.execute_birefnet_auto()

def show_ai_sam2_menu():
    dispatcher = AIMattingDispatcher()
    dispatcher.execute_sam2_tracking()

def show_ai_sam2matting_menu():
    dispatcher = AIMattingDispatcher()
    dispatcher.execute_sam2matting_tracking()

def show_ai_corridorkey_menu():
    dispatcher = AIMattingDispatcher()
    dispatcher.execute_corridorkey_keying()