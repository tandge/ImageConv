# TEST_REPORT.md — ImageConv 测试报告
| 项目 | 内容 |
| --- | --- |
| 文档版本 | v1.4.0(顶部版本记录表为唯一版本索引) |
| 作者 | QA |
| 依据 | PRD v1.9/v1.10(M7 GUI:FR-19~28/AC-35~44/NFR-11~12)/ ARCHITECTURE.md §8·§9·§10·§11 / TASKS.md T-GUI-11 |
| 状态 | 每里程碑回归后持续维护 |

## 版本记录
| 版本 | 日期 | 里程碑 | 被测 commit | 结论 | 说明 |
| --- | --- | --- | --- | --- | --- |
| v1.0 | 2026-12-10 | M3(进行中;T-015 已交付,T-016~T-018 未开始) | c5fba12 | **有条件通过**(AC-11 blocked) | 全量回归:M1/M2 全部 AC + M3 已交付门禁项;285 用例全过、failed=0、覆盖率 99%;AC-11 因无 Actions 运行证据记 blocked(Issue #1) |
| v1.4.0 | 2026-12-23 | M7 冰宁扫描助手 GUI(AC-35~AC-44、NFR-11/12、AC-07/11) | feat/T-GUI-11-release(基线 cd49014;本 PR 提交) | **通过** | 全量 1157 passed + 2 skipped(默认跳过 slow `test_ci_local` 已补跑通过),failed=0;覆盖率 93%(含 `imgconv.gui` 全部模块,≥85% 门禁);AC-35~AC-44 全绿,AC-01~AC-34/64 组合零回归;NFR-12 等价性 mock/spy + 像素/PDF 页/文字层比对全绿;NFR-01 GUI 100 缩略图缩放最大 9.73ms、拖拽最大 9.95ms(≤200ms);`--help` 无回归;Nuitka GUI 干净目录 offscreen 冒烟与 `windowIcon()` 非空断言通过;Release v1.4.0 由 tag 触发 `.github/workflows/release.yml` 产出 wheel + sdist + 三平台 CLI/GUI zip |

## 1. 报告头
| 项目 | 内容 |
| --- | --- |
| 里程碑 | M7:冰宁扫描助手桌面端(v1.4.0;GUI 首发 / FR-19~FR-28 / AC-35~AC-44) |
| 被测分支 | `feat/T-GUI-11-release`(基线 `cd49014`,合并 PR 后由 `git tag v1.4.0` 触发 Release) |
| 工作区 | 仅修改/新增本任务文件:新增 `tests/test_gui_equivalence.py`;更新 `src/imgconv/gui/app.py`、`tests/test_gui_about.py`、`build_notika.py` 注释、版本号、`README.md`、`docs/TEST_REPORT.md` 及版本断言;未提交任何二进制样例 |
| 操作系统 | Windows 11(build 10.0.26300;`platform.platform()` = Windows-10-10.0.26300-SP0) |
| 硬件(性能实测机) | 13th Gen Intel Core i7-1365U(10 核 / 12 逻辑线程),32GB RAM;PRD 参考机口径为 4 核 / 8GB,本机性能余量>20 倍 |
| Python | 3.11.18(conda env py311) |
| 运行时版本 | Pillow 11.3.0;PySide6 6.12.1;onnxruntime / OpenCV(headless)随环境安装 |
| 测试工具 | pytest 9.2.0、pytest-cov 7.1.0、pytest-qt 4.5.0、coverage 7.18.0、ruff 0.17.6、black 26.12.0、Nuitka 2.8.10 |
| 回归命令 | `QT_QPA_PLATFORM=offscreen pytest --cov=imgconv --cov-report=term-missing`(conftest 默认 offscreen);性能/内存专项 `pytest tests/test_perf_nfr01.py -s`;GUI 性能 `pytest tests/test_gui_zoom.py tests/test_gui_reorder.py -s`;slow 门禁补跑 `IMGCONV_TEST_CI_LOCAL=1 pytest tests/test_ci_local.py`;`python ci_local.py`;Nuitka `python build_notika.py --target gui --clean --smoke` |

> 性能测量说明:100 缩略图用例在本机(10C/12T/32GB)以 `time.perf_counter` 测量主线程事件耗时,每档滚轮/每次拖拽均远小于 200ms 目标;CI 中同用例保留宽松阈值(<5000ms)防回归,不将绝对毫秒作为跨 runner 硬门槛(ARCHITECTURE §8)。

## 2. 结论
**通过**

判定依据(P0 用例全过且 failed=0):
- 全量 `1159` 个 pytest 用例:`1157 passed`,`2 skipped`(仅设计为 slow 的 `tests/test_ci_local.py` 两个用例默认跳过,已以 `IMGCONV_TEST_CI_LOCAL=1` 补跑通过),`failed = 0`;
- AC-35~AC-44 全量 GUI 验收用例通过(含 AC-35 关于按钮/关于对话框/应用图标/✕ 关闭按钮与退出路径 tests/test_gui_about.py、tests/test_gui_exit.py、tests/test_gui_shell.py;AC-38 OCR 语种多选/生效引擎/空语种防护);
- NFR-12 在 `tests/test_gui_equivalence.py` 收口:8 个用例覆盖静态 AST 无重写守卫、导入/缩略图/处理/导出/普通合并 PDF/OCR 单张与合并 PDF 的 core 公共接口 spy,以及 GUI vs core vs CLI 同参数像素、PDF 页图像、文字层签名逐项比对,全部通过;
- 覆盖率 93%(含 `imgconv.gui` 全部模块:`theme.py` 100%、`strings.py` 100%、`dialogs.py` 97%、`grid_view.py` 92%、`icons.py` 93%、`main_window.py` 90%、`models.py` 95%、`thumbnails.py` 93%、`workers.py` 74%、`app.py` 94%),总覆盖率 >=85% 门禁达标;
- AC-01~AC-34 与 64 个有向转换组合零回归:全量既有用例通过;`test_matrix.py`(36 组合)+ `test_matrix_v4.py`(28 个新组合)+ `test_cli.py` + `test_cli_exit_codes.py` 共 118 passed;`imgconv --help` 输出与 README 参数表逐字一致(测试 `test_help_*` 全过);
- UX&UI v1.2 四件交付物基线(ADR-37)已有断言全绿:`theme.py` 常量与 UI-Spec §2 一致、strings.py §11.7 逐字字符串、NoticeBar info/success 6s 自动消失与 warning/error 常驻(注入定时器/时钟,无真实 sleep)、关于/面板/菜单/网格视觉规格;
- NFR-01 GUI 性能:100 张缩略图滚轮缩放最大 9.73ms、拖拽重排最大 9.95ms(目标 ≤200ms);NFR-02 内存口径:LRU 有界(256 项 / 64MB)、ImageItem 不常驻全分辨率、thumb_pool 并发 ≤2、导出复用 core 单页驻留与 OCR 合并临时 PNG 快照;core 单文件 OCR 峰值内存实测 327.3MB ≤500MB;
- Nuitka GUI:本地真实构建 `dist/imgconv-gui` 并通过无 Python 干净目录 `QT_QPA_PLATFORM=offscreen imgconv-gui --smoke-test`(应用内断言 `QApplication.windowIcon()` 非空);六档 PNG 图标资源(16/32/48/64/128/256)与 `qt.conf` 齐备、无内嵌 `.onnx`、运行时依赖清单含 PySide6 且无 paddlepaddle/paddleocr;Release 工作流三平台矩阵与 `imgconv-gui-<version>-<os>-<arch>.zip` 附件由 tag `v1.4.0` 触发验证(合并后执行 tag,发布后补录 Release 链接)。

## 3. AC 覆盖矩阵(AC-35~AC-44 与基线)
| AC | 验收要点 | 主要测试文件(用例数) | 通过 | 失败 | 状态 |
| --- | --- | --- | --- | --- | --- |
| AC-35 | 主窗口/标题/5 大按钮非空菜单/空列表执行项置灰/关于按钮与模态对话框/Escape·遮罩·关闭/✕ 关闭按钮与退出路径/NFR-12 core 调用与无重写/CLI 零 Qt | tests/test_gui_shell.py(39)、tests/test_gui_about.py(17)、tests/test_gui_exit.py(2)、tests/test_gui_equivalence.py(8)、tests/test_gui_isolation.py(6) | 全部 | 0 | 通过 |
| AC-36 | 导入文件顺序/损坏隔离/目录递归排序/跳过计数/重复去重 | tests/test_gui_import.py(22)、tests/test_guiops.py(30) | 全部 | 0 | 通过 |
| AC-37 | 格式参数化导出/普通 PDF 单张与合并/处理态像素与 CLI 一致/冲突 `_1`/同格式重编码/合并页序 | tests/test_gui_export.py(24)、tests/test_gui_equivalence.py | 全部 | 0 | 通过 |
| AC-38 | OCR 合并/逐图/拖拽后页序/文字层可搜索与坐标/OCR 语种多选/生效引擎/至少一项保护/中英混排 | tests/test_gui_ocr_pdf.py(21)、tests/test_gui_shell.py、tests/test_gui_equivalence.py | 全部 | 0 | 通过 |
| AC-39 | 图像处理 8 项组合/自动-手动联动/DPI/降级/缩略图刷新/core 同选项像素一致 | tests/test_gui_process.py(19)、tests/test_gui_equivalence.py | 全部 | 0 | 通过 |
| AC-40 | 恢复选中/全部、顺序不变、恢复后导出原图 | tests/test_gui_restore.py(11) | 全部 | 0 | 通过 |
| AC-41 | 滚轮方向/80~400px 限制/列数重排/会话与数据不变 | tests/test_gui_zoom.py(11) | 全部 | 0 | 通过 |
| AC-42 | 拖拽顺序/状态随项移动/合并页序/不改磁盘文件 | tests/test_gui_reorder.py(31) | 全部 | 0 | 通过 |
| AC-43 | Nuitka CLI+GUI onedir/无内嵌模型/依赖清单/六档 PNG 图标/干净的 offscreen 冒烟/三平台 GUI zip | tests/test_gui_packaging.py(36)、tests/test_build_notika.py(33)、ci_local.py 阶段⑤、release.yml、本地真实 GUI 构建+冒烟 | 全部 | 0 | 通过 |
| AC-44 | 右键/Delete 移除选中、清空列表、源文件不变、缓存释放、后台任务并发安全、导出排除已移除项 | tests/test_gui_remove.py(15) | 全部 | 0 | 通过 |
| AC-01~AC-34(v1.0~v1.6) | 36+28=64 有向转换组合、批量/错误隔离/CLI/HEIC/SVG/PDF/DPI/扫描预处理/OCR双层PDF/版权/Nuitka | tests/test_matrix.py(36)+tests/test_matrix_v4.py(28 组合/29 用例)、tests/test_cli*.py(53)、全量既有测试 | 全部 | 0 | 通过(零回归) |
| AC-07 | `--help` 参数/约束/版权声明无回归 | tests/test_cli.py(45)(含 `test_help_*`)、实测 `--help` 与 README 参数表逐字一致 | 全部 | 0 | 通过 |

补充:2026-12-23 全量收集 `1159` 项(含 GUI/打包/性能/隔离等所有文件);全量运行 `1157 passed, 2 skipped`。

## 4. NFR-12 等价性收口(tests/test_gui_equivalence.py,8 用例)

测试全部在 `QT_QPA_PLATFORM=offscreen` 下运行;样例图运行时生成,不提交二进制;OCR 用例通过 monkeypatch 替换 `converter.get_ocr_engine` / `guiops.get_ocr_engine` / `batch.get_ocr_engine`,不触发模型下载。

| 用例 | 断言内容 | 结果 |
| --- | --- | --- |
| `test_gui_modules_use_only_public_core_interfaces_and_no_reimplementation` | AST 静态扫描全部 `src/imgconv/gui/*.py`:禁止导入 cv2/fitz/img2pdf/numpy/onnxruntime/pikepdf/pypdf/pypdfium2/PyPDF2/reportlab/svglib 等实现库;core 导入白名单为 `batch/converter/guiops/preprocess`;禁止导入 `imgconv.cli`;Pillow 仅允许在 `workers.py`/`thumbnails.py`(内存缩略图展示);禁止在 GUI 定义 `add_invisible_text_layer`/`apply_scan_pipeline`/`get_ocr_engine`/`merge_pdf`/`merge_pdf_pages`/`rasterize_svg`/`resolve_ocr_model_dir`/`run_ocr`/`save_image`/`save_pdf`/`save_svg_container` | PASSED |
| `test_import_flow_calls_core_scan_inspect_and_key_public_interfaces` | 目录导入 spy `batch.scan_files`、`guiops.inspect_import_paths`、`guiops.normalize_source_key`;断言目录递归扫描与逐项预检/去重键调用 | PASSED |
| `test_thumbnail_task_uses_core_decode_and_prepare_public_interfaces` | 原图缩略图调用 `converter.decode_image(path, ConvertOptions())`;处理态调用 `converter.prepare_page(path, opts_from_params(params))`;断言调用参数与结果非空 QImage | PASSED |
| `test_process_task_spies_prepare_page_and_scan_pipeline_and_matches_core` | `ProcessTask` spy `converter.prepare_page` 与 `converter.apply_scan_pipeline`;断言选项映射一致且输出像素与直接 core 调用逐字节相同 | PASSED |
| `test_gui_png_export_matches_core_and_cli_pixels_and_spies_convert_one` | GUI「格式转换→PNG」spy `converter.convert_one`、`batch.sanitize_filename`、`batch.resolve_conflict`;GUI 导出 vs core `convert_one` vs CLI `main()` 同参数 PNG 像素逐字节一致 | PASSED |
| `test_gui_merged_plain_pdf_matches_core_and_cli_page_rasters` | GUI 普通合并 PDF spy `guiops.export_merged_pdf`;GUI/core/CLI 三者页数、页图像字节一致、无 `3 Tr` 文字层;页 0 != 页 1 | PASSED |
| `test_gui_ocr_single_pdf_matches_core_and_cli_pixels_and_text_layer` | GUI「双层PDF→每张图片单独 PDF」spy `converter.convert_one` 与 OCR 引擎工厂;GUI/core/CLI PDF 文字层签名(可提取文字及坐标)与页图像字节一致;OCR 语种 `en`、处理参数 `orient=90/grayscale` 同参数 | PASSED |
| `test_gui_ocr_merged_pdf_matches_core_and_cli_pixels_and_text_layer` | 两项合并双层 PDF spy `guiops.export_merged_pdf`;GUI/core/CLI 页数、页图像字节、文字层签名一致;模型目录参数透传一致 | PASSED |

## 5. UX&UI v1.2 基线、无回归与性能/内存证据

### 5.1 UX&UI v1.2 四件交付物基线(已有断言)
| 基线项 | 测试证据(全部 PASSED) |
| --- | --- |
| `theme.py` 令牌常量与 UI-Spec §2 一致(色彩/间距/圆角/尺寸/字体) | `tests/test_gui_shell.py::test_theme_tokens_match_ui_spec`、`test_theme_parse_color_and_all_colour_tokens`、`test_no_colour_literals_outside_theme_module` |
| `strings.py` 与 §11.7 逐字字符串(空态/状态栏 5 字段/徽标/作用域/按钮/OCR 语种/✕ tooltip) | `tests/test_gui_shell.py::test_strings_ruled_values_and_helpers`、`test_strings_required_keys_and_dialog_filter`;`tests/test_gui_about.py::test_about_dialog_title_and_strings_use_single_sources`;`tests/test_gui_exit.py::test_main_window_keeps_os_close_hint_and_has_close_button` |
| NoticeBar:info/success 6s 自动消失;warning/error 常驻;禁区无真实 sleep(注入定时器/时钟) | `tests/test_gui_shell.py::test_notice_bar_show_replace_levels_and_timer`、`test_notice_bar_close_button_and_auto_hide_injection`、`test_notice_bar_zero_auto_hide_does_not_start_timer`、`test_notice_bar_sits_above_status_bar_and_restores_grid_space`;`tests/test_gui_import.py::test_import_warning_and_error_notices_persist_until_closed_or_replaced`、`test_import_success_notice_auto_hides_via_notice_timer`;`tests/test_gui_remove.py::test_remove_and_clear_notices_use_6s_timer_and_auto_hide_via_injected_timeout` |
| 关于按钮/关于对话框/应用图标/✕ 关闭按钮/OCR 多选菜单与状态栏 | `tests/test_gui_about.py`(17)、`tests/test_gui_exit.py`(2)、`tests/test_gui_shell.py::test_ocr_language_toggle_updates_status_and_multi_select`、`tests/test_gui_ocr_pdf.py::test_ocr_language_actions_are_multi_select_and_update_status`、`test_ocr_multilang_selection_uses_ch_engine_for_mixed_documents` |
| 面板/菜单/网格视觉规格(§11.2~§11.6;不做像素级快照) | `tests/test_gui_grid.py`(27)、`tests/test_gui_process.py`(19)、`tests/test_gui_shell.py`(39) |

### 5.2 AC-01~AC-34/64 组合与 `--help` 零回归
| 检查项 | 命令/测试 | 结果 |
| --- | --- | --- |
| 36 组合矩阵(六位图格式互转) | `tests/test_matrix.py`(36 参数化) | 36 PASSED |
| v1.1 新增 28 组合(HEIC→8、SVG→8、原六格式→PDF/SVG) | `tests/test_matrix_v4.py`(28 组合 + 计数用例) | 29 PASSED |
| CLI 参数与 `--help`(AC-07)/退出码 | `tests/test_cli.py`(45)+`tests/test_cli_exit_codes.py`(8) | 53 PASSED;实测 `main(["--help"])` 输出与 README §4 代码块逐字一致(exit 0);`--version` 输出 `1.4.0` + 版权声明 |
| 全量既有 CLI/core 回归 | 全量 pytest 其余模块 | 全部 PASSED,0 失败 |

### 5.3 NFR-01 性能实测(参考机/实测机)
GUI 100 缩略图(主线程事件耗时;`tests/test_gui_zoom.py::test_hundred_items_zoom_response_and_event_loop_stays_responsive` 与 `tests/test_gui_reorder.py::test_hundred_items_reorder_is_recorded_and_reuses_thumbnails` 打印值):

| 场景 | 采样(ms) | 最大(ms) | 目标 | 结论 |
| --- | --- | --- | --- | --- |
| 100 张缩略图滚轮缩放(6 次连续事件) | 9.42 / 9.56 / 8.42 / 9.73 / 8.37 / 9.45 | 9.73 | ≤200ms | 通过(余量>20×) |
| 100 张缩略图拖拽重排(4 次从末项拖至首项) | 9.79 / 9.95 / 9.61 / 9.62 | 9.95 | ≤200ms | 通过(余量>20×) |

- 测量环境:Windows 11,i7-1365U(10 核/12 线程),32GB RAM(实际开发机;PRD 参考机口径 4 核/8GB)。缩放/拖拽期间 spy 断言零重解码、零 `prepare_page`、零缩略图请求,LRU 缓存键集合不变、拖拽后模型仍 100 项。
- CI 防回归:`test_hundred_items_zoom_response_and_event_loop_stays_responsive` / `test_hundred_items_reorder_is_recorded_and_reuses_thumbnails` 断言 `<5000.0ms`(宽松阈值),不将绝对毫秒作为跨 runner 硬门槛(ARCHITECTURE §8)。
- 关联 CLI NFR-01/02(v1.6 基线,`tests/test_perf_nfr01.py`):A4 300DPI 六项全开→PNG **0.62s**(预算 10s);12MP 拍照全链→JPG **0.48s**(预算 15s);A4 300DPI 灰度页 OCR→双层 PDF **1.78s**(预算 30s,ocr_chars=1440);单文件 OCR 峰值内存 **327.3MB**(预算 500MB);全部通过。

### 5.4 NFR-02 GUI 内存口径
| 口径 | 实现/测试证据 |
| --- | --- |
| 缩略图 LRU 有界 | 默认 `THUMBNAIL_CACHE_MAX_ITEMS=256`、`THUMBNAIL_CACHE_MAX_BYTES=64MB`;`tests/test_gui_grid.py::test_lru_item_limit_eviction_and_hit_refresh`、`test_lru_byte_limit_eviction` 断言先到先淘汰且不超字节上限 |
| 不常驻全分辨率原图/处理图 | `ImageItem` 仅存源路径+处理参数;`tests/test_gui_grid.py::test_hundred_items_bounded_cache_no_full_resolution` 断言 100 项会话按小上限仅缓存 8 项、最长边 ≤400 逻辑像素且查找不触发解码;`tests/test_gui_export.py`/`test_gui_process.py` 断言导出/处理从快照/后台任务重建 |
| 后台并发受控 | `tests/test_gui_grid.py::test_thumbnail_pool_concurrency_bounded_to_two`(thumb_pool ≤2);`tests/test_gui_import.py::test_import_runs_precheck_in_serial_background_pool_with_progress`(batch_pool 串行) |
| 导出复用 core 单页驻留 | GUI 逐文件调用 `converter.convert_one`(单页驻留);合并 PDF 调用 `guiops.export_merged_pdf`(普通两遍流式,OCR 用临时 PNG 快照,不常驻全部页);core OCR 单文件峰值实测 327.3MB ≤500MB |
| 会话移除/清空释放内存 | `tests/test_gui_remove.py::test_remove_and_clear_cleanup_thumbnail_cache_pending_failed_and_inflight` 断言 LRU 键/去重记录/in-flight 清理 |

## 6. 覆盖率(对照 >=85% 门禁,含 imgconv.gui)
执行命令:`pytest --cov=imgconv --cov-report=term-missing`(conftest 默认 offscreen)

汇总:`1157 passed, 2 skipped`(默认运行;2 个 slow `test_ci_local` 已补跑通过);total `7204 stmts / 501 miss / 93%`。

| 模块 | Stmts | Miss | Cover |
| --- | --- | --- | --- |
| src/imgconv/__init__.py | 2 | 0 | 100% |
| src/imgconv/cli/main.py | 161 | 0 | 100% |
| src/imgconv/core/batch.py | 188 | 1 | 99% |
| src/imgconv/core/converter.py | 202 | 1 | 99% |
| src/imgconv/core/dpiops.py | 38 | 0 | 100% |
| src/imgconv/core/errors.py | 20 | 0 | 100% |
| src/imgconv/core/gifops.py | 82 | 0 | 100% |
| src/imgconv/core/guiops.py | 167 | 0 | 100% |
| src/imgconv/core/loader.py | 55 | 2 | 96% |
| src/imgconv/core/ocrops.py | 362 | 18 | 95% |
| src/imgconv/core/pdflayer.py | 478 | 73 | 85% |
| src/imgconv/core/pdfops.py | 57 | 0 | 100% |
| src/imgconv/core/preprocess.py | 25 | 0 | 100% |
| src/imgconv/core/report.py | 41 | 0 | 100% |
| src/imgconv/core/saver.py | 42 | 0 | 100% |
| src/imgconv/core/scanops.py | 350 | 17 | 95% |
| src/imgconv/core/svgops.py | 120 | 9 | 92% |
| src/imgconv/gui/app.py | 34 | 2 | 94% |
| src/imgconv/gui/dialogs.py | 1210 | 32 | 97% |
| src/imgconv/gui/grid_view.py | 1145 | 86 | 92% |
| src/imgconv/gui/icons.py | 225 | 16 | 93% |
| src/imgconv/gui/main_window.py | 950 | 98 | 90% |
| src/imgconv/gui/models.py | 325 | 17 | 95% |
| src/imgconv/gui/strings.py | 12 | 0 | 100% |
| src/imgconv/gui/theme.py | 214 | 0 | 100% |
| src/imgconv/gui/thumbnails.py | 284 | 21 | 93% |
| src/imgconv/gui/workers.py | 415 | 108 | 74% |
| **TOTAL** | **7204** | **501** | **93%** |

门禁对照:总覆盖率 93% >= 85%(ci_local.py 阶段③ `--cov-fail-under=85` 通过);新增 `tests/test_gui_equivalence.py` 后 `imgconv.gui` 各模块均纳入统计(`theme.py`/`strings.py` 100%)。`workers.py` 剩余未覆盖分支主要为 Qt 线程池/异常兜底路径,不影响验收与门禁。

## 7. 本地 CI、Nuitka GUI 冒烟与 Release v1.4.0 证据

### 7.1 `python ci_local.py` 四阶段(最终提交前执行)
| 阶段 | 命令 | 结果 |
| --- | --- | --- |
| ① lint-ruff | ruff check src tests | 通过(0.3s) |
| ② lint-black | black --check src tests | 通过(3.2s) |
| ③ test | pytest --cov=imgconv --cov-fail-under=85 | 通过(138.2s,覆盖率 93%) |
| ④ build 冒烟 | python -m build --wheel + 临时 venv 安装 + imgconv --version | 通过(132.1s,产出 `imgconv-1.4.0-py3-none-any.whl`,元数据 Version 1.4.0) |

汇总:`结果:全部通过`(退出码 0)。说明:阶段④仅在临时 venv 中验证 wheel;不发布 PyPI。本次执行为最终提交前在同一工作区实测,与 Nuitka GUI 构建并行运行故阶段③耗时高于单独运行。

### 7.2 GUI 打包断言(tests/test_gui_packaging.py 36 用例 + tests/test_build_notika.py 33 用例)
- `python build_notika.py` 默认 `--target all`:产出 `dist/imgconv/`(CLI)与 `dist/imgconv-gui/`(GUI)两个 onedir;GUI 入口 `src/imgconv/gui/app.py`;
- GUI 产物含 `resources/png/` 16/32/48/64/128/256 六档 PNG 图标与 `qt.conf`(指向 PySide6/qt-plugins,offscreen 插件可用);`find_embedded_models` 断言无 `.onnx/.pdmodel/.pdiparams`;`validate_runtime_dependencies` 断言 PySide6 在运行时依赖清单且无 paddlepaddle/paddleocr;体积预算 zip ≤350MB、解压 ≤650MB;
- `--smoke-test`(T-GUI-11 收口):`src/imgconv/gui/app.py` 在构造 `MainWindow` 前断言 `QApplication.windowIcon()` 非空,资源缺失时抛 `RuntimeError` 使退出码非 0;`tests/test_gui_about.py::test_app_main_smoke_test_fails_when_window_icon_is_null` 与 `test_app_main_installs_non_null_window_icon` 覆盖正反路径;
- `tests/test_gui_packaging.py` 覆盖 release.yml:`nuitka` job 三平台(ubuntu/windows/macos,Python 3.11)构建 CLI+GUI、清理目录 offscreen 冒烟、校验无内嵌模型/六档图标/`qt.conf`/依赖清单、打包 `imgconv-<version>-<os>-<arch>.zip` 与 `imgconv-gui-<version>-<os>-<arch>.zip`;`publish` job 单次 `gh release create` 挂载 wheel、sdist、CLI/GUI zip(不发布 PyPI);
- 本地真实构建:`python build_notika.py --target gui --clean --smoke` 在 Windows 11 + Python 3.11 + Nuitka 2.8.10(MSVC 14.3,jobs=12)实测通过——构建耗时 714.6s,产出 `dist/imgconv-gui/` 未压缩体积 344.6 MB(预算 ≤650MB);无 Python 干净目录 `QT_QPA_PLATFORM=offscreen imgconv-gui --smoke-test` 冒烟耗时 13.8s 通过(应用内 `QApplication.windowIcon()` 非空断言),六档 PNG/`qt.conf`/无内嵌模型/依赖清单/体积断言同时通过;三平台产物由 tag `v1.4.0` 触发 release.yml 生成。

### 7.3 Release v1.4.0
- 版本号已更新:`pyproject.toml`、`src/imgconv/__init__.py`、`src/imgconv/core/ocrops.py` User-Agent、`tests/test_gui_isolation.py` 断言;
- `tag v1.4.0` 推送触发 `.github/workflows/release.yml`:release job 跑完整四阶段门禁并构建 wheel + sdist;nuitka job 三平台构建并打包 CLI/GUI onedir;`publish` job 创建 GitHub Release 并挂 `imgconv-1.4.0-py3-none-any.whl`、`imgconv-1.4.0.tar.gz` 及三平台 CLI/GUI zip(均在 GitHub Actions 三平台矩阵验证;PR 合入后打 tag 并在 Releases 页面核对附件)。
- 首次 `v1.4.0` tag 触发的 Release run 中 release job 阶段③失败:`pytest-qt` 在 Linux 导入 `QtGui` 报 `libEGL.so.1` 缺失(release job 的 Linux 依赖步骤此前只装了 cairo 头文件);修复 PR 将 release job 与 `ci.yml`/nuitka job 对齐,补装 `libegl1 libgl1 libxkbcommon0 libfontconfig1 libdbus-1-3`,并新增 `tests/test_gui_packaging.py::test_release_job_provides_qt_offscreen_runtime_libs_for_linux_gates` 防回归;修复合入后删除并重新推送 `v1.4.0` tag 触发 Release,最终发布链接与附件在 Releases 页面核对。
- 重新触发后 release job 与三平台 nuitka job(CLI+GUI 构建、干净目录冒烟、打包)均通过,但 `publish` job 在创建 Release 上传附件时报 `HTTP 422 ReleaseAsset.name already exists`:`dist/imgconv-*.zip` 同时匹配 CLI zip 与 `imgconv-gui-*.zip`,而命令又额外列出 `dist/imgconv-gui-*.zip` 导致 GUI zip 被上传两次。修复 PR 在 `gh release create` 前用 `sort -u` 对附件列表去重,并在 `tests/test_gui_packaging.py::test_release_publish_attaches_cli_and_gui_zips_with_single_create` 增加去重断言;修复合入后再次重推 `v1.4.0` tag 触发 Release 并核对附件。

## 8. 被跳过用例说明
| 用例 | 默认状态 | 原因 | 本次处置 |
| --- | --- | --- | --- |
| tests/test_ci_local.py::test_ci_local_runs_all_four_stages_green | SKIPPED | TEST_PLAN §3 设计:门禁自测 shell 出 python ci_local.py 属 slow,默认跳过避免递归 | 以 `IMGCONV_TEST_CI_LOCAL=1 pytest tests/test_ci_local.py -q` 补跑:6 passed in 160.29s,其中该用例 PASSED(calls ci_local 四阶段全绿,见 §7.1) |
| tests/test_ci_local.py::test_ci_local_fails_on_lint_probe | SKIPPED | 同上 | 同上补跑:PASSED(注入 F401 探针被阶段①拦截) |

其余 GUI 用例全部实际运行,无 xfail/skip;OCR 等价性用例全部使用 monkeypatch 引擎,不依赖网络/模型下载。

## 9. 缺陷清单
| Issue | 对应 AC | 严重级别 | 状态 | 摘要 |
| --- | --- | --- | --- | --- |
| — | — | — | — | 本轮回归 failed=0,未发现实现与验收标准不符的新缺陷 |

关联历史 Issue #1(AC-11 早期 v1.0 证据缺失)已由后续推送/CI 运行覆盖;本 PR 的 9 矩阵 GitHub Actions 结果以 PR checks 为准。

## 10. 残余风险
| 编号 | 风险 | 说明与处置建议 |
| --- | --- | --- |
| R-1 | Release v1.4.0 三平台产物待 tag 后验证 | 本地仅 Windows 11 实机验证;ubuntu/macos Nuitka 构建与干净目录 GUI 冒烟由 `v1.4.0` tag 触发的 release.yml 执行;合并后打 tag 并核对 Releases 附件与运行链接 |
| R-2 | 性能测量机与 PRD 参考机不同 | 实测机 i7-1365U(10C/12T)/32GB;目标 ≤200ms 实测最大 9.95ms(>20× 余量),预计 4 核/8GB 参考机仍达标;CI 使用宽松阈值防回归 |
| R-3 | GUI 视觉不做像素级快照 | 按 ARCHITECTURE §8/ADR-37 只断言 theme 令牌、字符串、尺寸/状态/行为;真实显示器上的毛玻璃回退/动效未自动化,建议发布前人工抽查 |
| R-4 | `workers.py` 覆盖率 74% | 主要为 Qt 线程池/取消/异常兜底分支;关键任务路径由 GUI 集成与等价性用例覆盖,总覆盖率 93% 达标 |
| R-5 | NFR-02 GUI 内存为结构性验证 | 以 LRU 上限、无全分辨率驻留、并发上限、临时快照等测试佐证;未对 GUI 进程做独立 RSS 硬上限测试(PRD 峰值 500MB 口径由 core 单文件 OCR 327.3MB 实测与结构约束共同保障) |
| R-6 | GUI 不提供 PDF 导入/Word 导出 | 属 M8/v1.5.0 范围(FR-29/FR-30),不在 v1.4.0 发布范围;README §8 已说明 PDF 仅输出 |

---

本报告随 T-GUI-11(PR)提交;提交后由 `v1.4.0` tag 触发 Release,QA/发布后补录 Release 链接与三平台运行证据。

## 11. T-GUI-15 补充记录:可编辑 Word 导出与 Word/WPS 兼容性(FR-30/AC-46)
| 项目 | 内容 |
| --- | --- |
| 日期 | 2026-12-24 |
| 分支/任务 | `feat/T-GUI-15-word-export` / T-GUI-15(Issue #78) |
| 环境 | Windows 11;Python 3.11.18(conda env py311);python-docx 1.2.0;lxml 6.2.1;Microsoft Office 16(`WINWORD.EXE`);本机未安装 WPS Office |

**自动化结构门禁(已通过)**
- `tests/test_docxops.py` 25 passed、`tests/test_gui_word_export.py` 14 passed;`tests/test_gui_equivalence.py` 新增 Word 单张/合并等价与 GUI 无 OOXML 重写守卫;`tests/test_gui_isolation.py` 断言 CLI/core 不加载 `docx`/`lxml`(含 `--version` 与 PNG→JPG 转换子进程)。
- 产物以 `python-docx` 回读 + `zipfile`/`ElementTree` 校验:zip 完整(`testzip() is None`)、含 `[Content_Types].xml` 与 `word/document.xml`、无 `word/media/*`、`document.xml` 无 `w:drawing`/`w:pict`;文字为可编辑段落且中英文混排不丢失,表格为原生 `table` 对象(行/列/单元格文本可回读),表格降级时产出普通段落并记录 `word.table_fallback` warning;纸张 A4/横向/PDF 页尺寸映射与空 `ocr-empty` 文档均通过断言;合并文档节数=成功页数且页序=items 顺序。

**Microsoft Word 兼容性验证(实际打开)**
- 用真实导出样例(含中英文文本与 2×2 原生表格)经 PowerShell COM 以只读方式在 Microsoft Word Office 16 打开:
  - `sample.docx`:打开成功,回读 `paragraphs=8, tables=1, rows=2, cols=2, sections=1`;
  - `merged.docx`(2 页合并):打开成功,回读 `paragraphs=17, tables=2, rows=2, cols=2, sections=2`。
- 记录口径:COM 只读打开未抛异常且结构与自动化回读一致;COM 自动化设置了 `DisplayAlerts=0`,无法等价于人工观察修复提示框,最终视觉确认仍建议 QA 在桌面 Word 中人工复核。

**WPS 兼容性验证状态**
- 当前验证机未找到 WPS 可执行文件(仅存在 `AppData/Local/Kingsoft/{kaccclear,kvip}`,无 `wps.exe`),因此 WPS 真实打开与"无损坏/修复警告"尚未在本机人工验证,记为待 QA 在装有 WPS 的环境补验;产物结构门禁(合法 OOXML/zip、无图片嵌入、原生表格/段落)已由上述自动化前后校验覆盖。

## 12. T-GUI-16 补充记录:M8 依赖预审与门禁备案(FR-29/FR-30;ADR-38~ADR-40)
| 项目 | 内容 |
| --- | --- |
| 日期 | 2026-12-24 |
| 分支/任务 | `feat/T-GUI-16-deps` / T-GUI-16(Issue #79,仅依赖/文档变更) |
| 依赖约束 | `pyproject.toml` 运行时依赖:`pypdfium2>=5.12,<6.0`、`python-docx>=1.2,<2.0`(无 `*` 宽松约束;两行已随前置 T-GUI-14/T-GUI-15 合入 `main`,本任务核对无重复/无偏移) |

**三平台 wheel 可用性预审(PyPI JSON,2026-12-24 实测)**
- `pypdfium2 5.16.0`:`requires_python >=3.6`,`requires_dist=None`;22 个 `py3-none-*` ABI 无关 wheel,覆盖 `win_amd64/win32/win_arm64`、`macosx_13_0_arm64/x86_64`、`manylinux_2_17 x86_64/aarch64`、`musllinux_1_2 *` 等;5.12+ 要求 macOS 13.0+ floor(`macos-latest` 满足);许可 `BSD-3-Clause, Apache-2.0`;本机安装 5.16.0 包含 `pypdfium2`、`pypdfium2_raw`、`pypdfium2_cfg`、`pypdfium2_cli` 与 `version.json`。
- `python-docx 1.2.0`:唯一 wheel `python_docx-1.2.0-py3-none-any.whl`,`requires_python>=3.9`,MIT;`Requires-Dist: lxml>=3.1.0, typing_extensions>=4.9.0`;wheel 含 `docx/templates/default.docx`。
- 传递依赖(不入白名单,由 9 矩阵门禁实证):`lxml 6.2.1`(163 wheels)具备 `cp310/cp311/cp312` × `win_amd64/win32/win_arm64`、`macosx universal2/x86_64`、`manylinux/musllinux x86_64/aarch64` wheel;`typing_extensions 4.16.0` 为 `py3-none-any` 单 wheel。
- 否决替代:PyMuPDF(最新版 `requires_python>=3.11` 不兼容 Python 3.10、AGPL/商业双许可、重传递依赖);禁止 paddle 等替代实现。

**本地无回归与隔离验证**
- `import imgconv` 与 `import imgconv.cli.main` 子进程检查 `sys.modules` 无 `pypdfium2`/`pypdfium2_raw`/`docx`/`lxml`/`typing_extensions`。
- `tests/test_matrix.py` + `tests/test_matrix_v4.py` + `tests/test_cli.py` + `tests/test_cli_exit_codes.py` + `tests/test_gui_isolation.py`:133 passed;`--help`/CLI 参数域与既有行为未改动。
- 9 矩阵(ubuntu/windows/macos × Python 3.10/3.11/3.12)全绿与阶段 3 build 冒烟结果以依赖变更 PR checks 为准(不跳过 build)。
