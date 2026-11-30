# -*- coding: utf-8 -*-
"""
分层渲染产物缺帧审计与区间压缩引擎 (ll_pipeline.layer_audit)
- 纯标准库 + 磁盘只读 I/O（零 UE UObject 依赖，可在后台线程安全运行，不卡顿主线程）
- 精准按序列全名匹配每一层产出的图片帧号，防止 cam218/cam2180 与 fog/heightfog 串层
- 识别漏帧与 0 字节/过小坏帧，自动压缩为 [start, end] 补渲区间供 MRQ 定向补渲
"""

import os
import re

RENDER_IMG_EXTENSIONS = (".exr", ".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff")
DEFAULT_MIN_VALID_IMAGE_BYTES = 64
_FRAME_TAIL_RE = re.compile(r"[._](\d+)$")


def _is_valid_render_image_file(file_path, file_size, min_valid_bytes=DEFAULT_MIN_VALID_IMAGE_BYTES):
    """校验渲染图片非空且非半截坏头（兼顾全零块与截断 EXR Header）"""
    if int(file_size) < int(min_valid_bytes):
        return False
    try:
        with open(file_path, "rb") as f:
            head = f.read(8)
        if not head or len(head) < min(8, int(file_size)):
            return False
        if head == b"\x00" * len(head):
            return False
        if str(file_path).lower().endswith(".exr") and head[:4] == b"\x76\x2f\x31\x01" and int(file_size) < 256:
            return False
    except Exception:
        pass
    return True


def compress_frames_to_segments(frames):
    """将无序或离散整数帧集合压缩为连续闭区间列表 [(start, end), ...]"""
    if not frames:
        return []
    ordered = sorted({int(f) for f in frames})
    segments = []
    seg_s = ordered[0]
    seg_e = ordered[0]
    for f in ordered[1:]:
        if f == seg_e + 1:
            seg_e = f
        else:
            segments.append((seg_s, seg_e))
            seg_s = f
            seg_e = f
    segments.append((seg_s, seg_e))
    return segments


def format_frame_ranges(frames_or_segments, max_segments=8):
    """将帧列表或已压缩区间列表格式化为可读区间串，如 '1001-1005, 1012'"""
    if not frames_or_segments:
        return ""
    first_item = next(iter(frames_or_segments))
    if isinstance(first_item, (tuple, list)) and len(first_item) == 2:
        segments = [(int(s), int(e)) for s, e in frames_or_segments]
    else:
        segments = compress_frames_to_segments(frames_or_segments)

    parts = [f"{s}" if s == e else f"{s}-{e}" for s, e in segments]
    if max_segments and len(parts) > max_segments:
        head = ", ".join(parts[:max_segments])
        return f"{head}, ... (共 {len(parts)} 段)"
    return ", ".join(parts)


def match_render_image_to_layer(file_name, sorted_seq_names, image_exts=RENDER_IMG_EXTENSIONS):
    """
    将渲染输出文件名精确归属到对应层序列名并解析帧号。
    匹配顺序：
    1. 后缀须为合法渲染图片扩展名，且去扩展名后的尾部带 .XXXX 或 _XXXX 帧号；
    2. 优先进行序列全名精确相等匹配（避免 cam2180 与 cam2180_env 混淆）；
    3. 其次按长度降序匹配多通道变体前缀（seq_name + '.' 或 '_'）。
    返回: (matched_seq_name_or_None, frame_int_or_None, file_prefix_str)
    """
    low_name = str(file_name or "").strip()
    if not low_name:
        return None, None, ""
    lower_fn = low_name.lower()
    matched_ext = ""
    for ext in image_exts:
        if lower_fn.endswith(ext):
            matched_ext = ext
            break
    if not matched_ext:
        return None, None, ""

    stem = low_name[:-len(matched_ext)]
    m_tail = _FRAME_TAIL_RE.search(stem)
    if not m_tail:
        return None, None, stem

    try:
        frame_num = int(m_tail.group(1))
    except Exception:
        return None, None, stem

    prefix = stem[:m_tail.start()]
    prefix_low = prefix.lower()

    # 1. 精确全名匹配
    for seq_n in sorted_seq_names:
        if prefix_low == seq_n.lower():
            return seq_n, frame_num, prefix

    # 2. 通道后缀变体匹配（sorted_seq_names 已按长度降序排列）
    for seq_n in sorted_seq_names:
        seq_low = seq_n.lower()
        if prefix_low.startswith(seq_low + ".") or prefix_low.startswith(seq_low + "_"):
            return seq_n, frame_num, prefix

    return None, frame_num, prefix


def _normalize_expected_layer_specs(expected_layers):
    specs = []
    seen_names = set()
    for item in (expected_layers or []):
        if isinstance(item, dict):
            seq_n = str(item.get("seq_name", "")).strip()
            l_key = str(item.get("layer_key", seq_n)).strip()
            exists_ue = bool(item.get("exists_in_ue", True))
            seq_p = str(item.get("seq_path", "")).strip()
        else:
            l_key = str(item[0]).strip()
            seq_n = str(item[1]).strip() if len(item) > 1 else l_key
            exists_ue = bool(item[2]) if len(item) > 2 else True
            seq_p = str(item[3]).strip() if len(item) > 3 else ""
        if not seq_n or seq_n.lower() in seen_names:
            continue
        seen_names.add(seq_n.lower())
        specs.append({
            "layer_key": l_key or seq_n,
            "seq_name": seq_n,
            "exists_in_ue": exists_ue,
            "seq_path": seq_p,
        })
    return specs


def audit_shot_version_layers(
    render_dir,
    expected_layers,
    start_frame=None,
    end_frame_inc=None,
    min_valid_bytes=DEFAULT_MIN_VALID_IMAGE_BYTES,
):
    """
    针对单个镜头某版本的 render 输出目录执行逐层缺帧、坏帧与漏层体检。
    """
    norm_render = os.path.normpath(str(render_dir or "")).replace("\\", "/") if render_dir else ""
    specs = _normalize_expected_layer_specs(expected_layers)
    sorted_seq_names = sorted([s["seq_name"] for s in specs], key=lambda x: len(x), reverse=True)

    good_by_seq = {s["seq_name"]: set() for s in specs}
    bad_by_seq = {s["seq_name"]: set() for s in specs}
    seen_all_frames = set()
    unmatched_counts = {}
    dir_exists = bool(norm_render and os.path.isdir(norm_render))
    total_files_scanned = 0

    if dir_exists:
        def _collect_image_entries(root_d, depth=0):
            try:
                with os.scandir(root_d) as it:
                    for entry in it:
                        if entry.is_file():
                            yield entry
                        elif depth < 1 and entry.is_dir():
                            yield from _collect_image_entries(entry.path, depth=depth + 1)
            except Exception:
                return

        for entry in _collect_image_entries(norm_render):
            total_files_scanned += 1
            matched_seq, f_num, prefix = match_render_image_to_layer(entry.name, sorted_seq_names)
            if f_num is None:
                continue
            try:
                f_size = int(entry.stat().st_size)
            except Exception:
                f_size = 0

            is_good = _is_valid_render_image_file(entry.path, f_size, min_valid_bytes=min_valid_bytes)
            if matched_seq is not None:
                seen_all_frames.add(f_num)
                if is_good:
                    good_by_seq[matched_seq].add(f_num)
                else:
                    bad_by_seq[matched_seq].add(f_num)
            else:
                if prefix:
                    unmatched_counts[prefix] = unmatched_counts.get(prefix, 0) + 1

    has_explicit_range = (
        start_frame is not None
        and end_frame_inc is not None
        and int(end_frame_inc) >= int(start_frame)
    )
    range_inferred = False
    if has_explicit_range:
        exp_start = int(start_frame)
        exp_end = int(end_frame_inc)
        expected_set = set(range(exp_start, exp_end + 1))
    elif seen_all_frames:
        exp_start = min(seen_all_frames)
        exp_end = max(seen_all_frames)
        expected_set = set(range(exp_start, exp_end + 1))
        range_inferred = True
    else:
        exp_start = None
        exp_end = None
        expected_set = set()

    expected_count = len(expected_set)
    layer_reports = []
    abnormal_layers = []
    total_missing = 0
    total_corrupt = 0
    total_valid_images = 0
    complete_layers = 0

    for spec in specs:
        seq_n = spec["seq_name"]
        bad_set = bad_by_seq.get(seq_n, set())
        raw_good = good_by_seq.get(seq_n, set())
        valid_set = raw_good - bad_set

        if expected_set:
            valid_in_range = valid_set & expected_set
            extra_frames = sorted(valid_set - expected_set)
            missing_set = expected_set - raw_good - bad_set
            corrupt_in_range = bad_set & expected_set
            patch_set = (expected_set - valid_in_range) | corrupt_in_range
        else:
            valid_in_range = valid_set
            extra_frames = []
            missing_set = set()
            corrupt_in_range = set(bad_set)
            patch_set = set(bad_set)

        valid_cnt = len(valid_in_range)
        corrupt_cnt = len(corrupt_in_range)
        missing_cnt = len(missing_set)
        patch_frames = sorted(patch_set)
        patch_segments = compress_frames_to_segments(patch_frames)
        missing_segments = compress_frames_to_segments(missing_set)
        corrupt_segments = compress_frames_to_segments(corrupt_in_range)

        if not spec["exists_in_ue"] and valid_cnt == 0 and corrupt_cnt == 0:
            status = "no_sequence"
            status_label = "未生成序列"
        elif valid_cnt == 0 and corrupt_cnt == 0:
            status = "missing"
            status_label = "整层未渲"
        elif corrupt_cnt > 0 and missing_cnt == 0:
            status = "corrupt"
            status_label = f"含 {corrupt_cnt} 坏帧"
        elif missing_cnt > 0 or corrupt_cnt > 0:
            status = "incomplete"
            status_label = f"缺 {missing_cnt} 帧" + (f" / 坏 {corrupt_cnt}" if corrupt_cnt > 0 else "")
        elif expected_count > 0:
            status = "complete"
            status_label = "完整"
        else:
            status = "complete"
            status_label = f"已渲 {valid_cnt} 帧"

        need_patch = status in ("missing", "incomplete", "corrupt")
        if status == "complete":
            complete_layers += 1

        total_missing += missing_cnt
        total_corrupt += corrupt_cnt
        total_valid_images += valid_cnt

        rep = {
            "layer_key": spec["layer_key"],
            "seq_name": seq_n,
            "seq_path": spec["seq_path"],
            "exists_in_ue": spec["exists_in_ue"],
            "expected_count": expected_count,
            "valid_count": valid_cnt,
            "missing_count": missing_cnt,
            "corrupt_count": corrupt_cnt,
            "patch_count": len(patch_frames),
            "missing_frames": sorted(missing_set),
            "corrupt_frames": sorted(corrupt_in_range),
            "patch_frames": patch_frames,
            "missing_segments": missing_segments,
            "corrupt_segments": corrupt_segments,
            "patch_segments": patch_segments,
            "patch_range_text": format_frame_ranges(patch_segments, max_segments=6),
            "rendered_range_text": format_frame_ranges(valid_in_range, max_segments=4),
            "extra_frames": extra_frames,
            "status": status,
            "status_label": status_label,
            "need_patch": need_patch,
        }
        layer_reports.append(rep)
        if need_patch:
            abnormal_layers.append(rep)

    active_ue_layers = [r for r in layer_reports if r["exists_in_ue"]]
    overall_ok = (
        dir_exists
        and len(active_ue_layers) > 0
        and all(r["status"] == "complete" for r in active_ue_layers)
        and total_valid_images > 0
    )

    return {
        "render_dir": norm_render,
        "dir_exists": dir_exists,
        "start_frame": exp_start,
        "end_frame_inc": exp_end,
        "expected_count": expected_count,
        "range_inferred": range_inferred,
        "total_layers": len(layer_reports),
        "active_ue_layers": len(active_ue_layers),
        "complete_layers": complete_layers,
        "abnormal_count": len(abnormal_layers),
        "total_missing_frames": total_missing,
        "total_corrupt_frames": total_corrupt,
        "total_valid_images": total_valid_images,
        "total_files_scanned": total_files_scanned,
        "overall_ok": overall_ok,
        "layers": layer_reports,
        "abnormal_layers": abnormal_layers,
        "unmatched_prefixes": unmatched_counts,
    }
