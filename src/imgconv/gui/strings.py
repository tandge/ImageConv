"""All user-visible UI strings (ARCHITECTURE.md §11.7, single source).

Keys mirror the §11.7 table verbatim; every widget constructs its labels and
messages from :data:`STRINGS` / :func:`get` instead of hardcoding text.

Primary Dev ruling §2.1 (T-GUI-01) reconciles the status-bar OCR segment
with the UI-Spec v1.2 line frame: ``status.ocr.lang`` is the template
``OCR: {lang}`` while ``status.ocr.lang.ch`` / ``status.ocr.lang.en`` hold
the language labels (visible status text stays ``OCR: 中文(ch)``).  The old
§11.7 rows for those two keys (and the removed ``status.unselected``) are
superseded; Primary Dev will sync the table separately.

GUI OCR languages are multi-select (Issue #69): when more than one language
is selected, their labels are joined with ``status.ocr.lang.joiner`` inside
the same ``OCR: {lang}`` template.
"""

from __future__ import annotations

from collections.abc import Sequence

STRINGS: dict[str, str] = {
    # application / window
    "app.name": "冰宁扫描助手",
    "window.title": "冰宁扫描助手",
    # toolbar
    "toolbar.import": "导入图片",
    "toolbar.convert": "格式转换",
    "toolbar.ocr_pdf": "双层PDF",
    "toolbar.process": "图像处理",
    "toolbar.restore": "恢复原图",
    "toolbar.about": "关于",
    "toolbar.about.tooltip": "关于冰宁扫描助手",
    "toolbar.close": "关闭",
    "toolbar.close.tooltip": "关闭应用",
    # import menu
    "menu.import.file": "导入文件…",
    "menu.import.dir": "导入目录…",
    # convert menu
    "menu.convert.bmp": "BMP…",
    "menu.convert.png": "PNG…",
    "menu.convert.jpg": "JPG…",
    "menu.convert.webp": "WEBP…",
    "menu.convert.tiff": "TIFF…",
    "menu.convert.gif": "GIF…",
    "menu.convert.svg": "SVG…",
    "menu.convert.pdf": "PDF",
    "menu.convert.pdf_single": "每张图片单独 PDF…",
    "menu.convert.pdf_merge": "合并为单个 PDF…",
    # double-layer OCR PDF menu
    "menu.ocr.merge": "合并为单个 PDF…",
    "menu.ocr.single": "每张图片单独 PDF…",
    "menu.ocr.word": "导出为可编辑 Word…",
    "menu.ocr.word_merge": "合并为单个 Word 文档…",
    "menu.ocr.word_single": "每张图片单独 Word…",
    "menu.ocr.lang.ch": "OCR 语种:中文(ch)",
    "menu.ocr.lang.en": "OCR 语种:English(en)",
    "menu.ocr.model_dir": "指定模型目录…",
    "menu.ocr.model_reset": "恢复默认模型缓存",
    # process / restore menus
    "menu.process.settings": "打开处理面板…",
    "menu.restore.selected": "恢复选中图片原图",
    "menu.restore.all": "恢复全部图片原图",
    # grid context menu (FR-28, strings only in T-GUI-01)
    "menu.context.remove_selected": "移除选中图片",
    "menu.context.clear_list": "清空列表",
    # image process dialog
    "dialog.process.title": "图像处理",
    "dialog.process.scope.selected": "作用于:选中的 {n} 张图片",
    "dialog.process.scope.all": "作用于:全部 {n} 张图片",
    "dialog.process.opt.perspective": "透视纠正",
    "dialog.process.opt.rotate": "旋转",
    "dialog.process.opt.rotate.auto": "自动检测",
    "dialog.process.opt.rotate.90": "90°",
    "dialog.process.opt.rotate.180": "180°",
    "dialog.process.opt.rotate.270": "270°",
    "dialog.process.opt.deskew": "小角度纠偏(±20°)",
    "dialog.process.opt.trim": "去黑边",
    "dialog.process.opt.brightness": "调整亮度",
    "dialog.process.opt.contrast": "调整对比度",
    "dialog.process.opt.auto": "自动",
    "dialog.process.opt.manual": "手动",
    "dialog.process.opt.grayscale": "灰度",
    "dialog.process.opt.bw": "黑白",
    "dialog.process.opt.bw_hint": "灰度与黑白同选时以黑白为准",
    "dialog.process.opt.phone": "手机照片优化",
    "dialog.process.opt.dpi": "指定 DPI",
    "dialog.process.opt.dpi_hint": "1-2400,常用:100/150/200/300/600",
    "dialog.process.opt.dpi_common": "常用档:",
    "dialog.process.execute": "执行处理",
    "dialog.process.executing": "处理中…",
    "dialog.process.close": "取消",
    "dialog.process.no_op_hint": "请至少勾选一项处理操作",
    "dialog.process.progress": "正在处理 {done}/{total}…",
    "dialog.process.summary": "成功 {success} 张,降级 {degraded} 张,失败 {failed} 张",
    "dialog.process.degraded_detail": "第 {index} 张 {name}:{detail}",
    "dialog.process.failed_detail": "第 {index} 张 {name}:{reason}",
    "dialog.process.error.dpi": "DPI 必须为 1-2400 的整数",
    "dialog.process.error.brightness": "亮度必须在 -100 到 100 之间",
    "dialog.process.error.contrast": "对比度必须在 -100 到 100 之间",
    # grid / empty state / badges
    "grid.empty.title": "列表为空",
    "grid.empty.hint": "点击左上角『导入图片』开始整理扫描件",
    "grid.index": "#{index}",
    "grid.badge.original": "原图",
    "grid.badge.processed": "已处理",
    "grid.badge.degraded": "已降级",
    "grid.badge.failed": "失败",
    "grid.badge.running": "处理中",
    "grid.tooltip.degraded": "降级步骤:{steps}",
    "grid.tooltip.failed": "处理失败:{reason}",
    "grid.tooltip.render_failed": "栅格化失败:{reason}",
    "grid.name.pdf_page": "{name} · 第 {page} 页",
    # status bar (§2.1 ruling: template + language labels)
    "status.total": "共 {total} 张",
    "status.selected": "选中 {selected}",
    "status.zoom": "缩略图 {width} px",
    "status.ocr.lang": "OCR: {lang}",
    "status.ocr.lang.ch": "中文(ch)",
    "status.ocr.lang.en": "English(en)",
    "status.ocr.lang.joiner": " + ",
    "status.ocr.cache": "模型: 默认缓存",
    "status.ocr.custom": "模型: 自定义目录",
    "status.ocr.env": "模型: 环境变量",
    "status.progress.import": "正在导入 {done}/{total}…",
    "status.progress.process": "正在处理 {done}/{total}…",
    "status.progress.export": "正在导出 {done}/{total}…",
    "status.progress.ocr_pdf": "正在生成双层 PDF {done}/{total}…",
    # notice bar / import
    "notice.close": "关闭",
    "notice.more_failures": "…另有 {n} 张失败",
    "import.done": (
        "导入完成:新增 {added} 张,重复跳过 {duplicate} 张,"
        "不支持跳过 {unsupported} 张,失败 {failed} 张"
    ),
    "import.none": "未导入任何图片",
    "import.empty_dir": "所选目录中没有可导入的文件",
    "import.failed_line": "失败:{name}:{reason}",
    "import.duplicate_line": "重复跳过:{name}",
    # export
    "export.done": "导出完成:成功 {success} 张,失败 {failed} 张 → {output_dir}",
    "export.pdf_merge_done": "导出完成:合并为 {path},共 {pages} 页",
    "export.ocr_single_done": "双层 PDF 导出完成:成功 {success} 张,失败 {failed} 张 → {output_dir}",
    "export.ocr_merge_done": "双层 PDF 导出完成:合并为 {path},共 {pages} 页",
    "export.word_single_done": "Word 导出完成:成功 {success} 张,失败 {failed} 张 → {output_dir}",
    "export.word_merge_done": "Word 导出完成:合并为 {path},共 {pages} 页",
    "word.table_fallback": "表格识别失败,已降级为普通文本段落",
    "export.failed_line": "失败:{name}:{reason}",
    "export.failed_global": "导出失败:{reason}",
    # restore / remove / clear
    "restore.selected_done": "已恢复 {n} 张图片为原图",
    "restore.all_done": "已恢复全部图片为原图",
    "restore.none": "所选图片均为原图,无需恢复",
    "remove.done": "已移除 {n} 张图片",
    "clear.done": "已清空列表",
    # about dialog (strings only in T-GUI-01; UI lands in T-GUI-13)
    "dialog.about.title": "关于",
    "dialog.about.version": "版本 {version} · ImageConv 桌面端",
    "dialog.about.desc": (
        "面向扫描件整理的本地桌面工具:批量导入、图像预处理、格式转换与双层 OCR PDF 导出。"
        "全部处理在本机完成,不修改磁盘源文件。"
    ),
    "dialog.about.copyright_title": "版权声明",
    "dialog.about.close": "关闭",
    # dialogs
    "dialog.file.title": "选择图片文件",
    "dialog.dir.title": "选择图片目录",
    "dialog.output.title": "选择输出目录",
    "dialog.model_dir.title": "选择 OCR 模型目录",
    "dialog.file.filter": (
        "图片文件 (*.bmp *.png *.jpg *.jpeg *.webp *.tif *.tiff *.gif *.heic *.heif *.svg "
        "*.pdf);;所有文件 (*)"
    ),
}


def get(key: str, **kwargs: object) -> str:
    """Return the string for *key*, formatting ``{placeholders}`` if given."""
    template = STRINGS[key]
    return template.format(**kwargs) if kwargs else template


def ocr_lang_status(lang: str | Sequence[str]) -> str:
    """Return the status-bar OCR segment for one or more language codes.

    A single code (``"ch"`` / ``"en"``) keeps the historical output; a
    sequence joins the selected labels in the given order (Issue #69).
    Unknown codes raise ``KeyError`` through the ``STRINGS`` lookup.
    """
    langs = (lang,) if isinstance(lang, str) else tuple(lang)
    joiner = STRINGS["status.ocr.lang.joiner"]
    labels = [STRINGS[f"status.ocr.lang.{item}"] for item in langs]
    return get("status.ocr.lang", lang=joiner.join(labels))


__all__ = ["STRINGS", "get", "ocr_lang_status"]
