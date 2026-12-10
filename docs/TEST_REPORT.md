# TEST_REPORT.md — ImageConv 测试报告
| 项目 | 内容 |
| --- | --- |
| 文档版本 | v1.0 |
| 作者 | QA |
| 依据 | PRD v1.3 第 8 节 / ARCHITECTURE.md v1.4 第 8 节 / TEST_PLAN.md v1.0 / TASKS.md v1.4 |
| 状态 | 每里程碑回归后持续维护;顶部版本记录表为唯一版本索引 |

## 版本记录
| 版本 | 日期 | 里程碑 | 被测 commit | 结论 | 说明 |
| --- | --- | --- | --- | --- | --- |
| v1.0 | 2026-12-10 | M3(进行中;T-015 已交付,T-016~T-018 未开始) | c5fba12 | **有条件通过**(AC-11 blocked) | 全量回归:M1/M2 全部 AC + M3 已交付门禁项;285 用例全过、failed=0、覆盖率 99%;AC-11 因无 Actions 运行证据记 blocked(Issue #1) |

## 1. 报告头
| 项目 | 内容 |
| --- | --- |
| 里程碑 | M3(进行中):T-001~T-015 已交付;本次为 T-015 节点全量回归,验证 M1/M2 全部验收标准与 M3 已交付门禁项(覆盖率、ci_local.py) |
| 被测 commit | c5fba12(c5fba1292b500a0a8dcad59375fe4235196e4d36,main) |
| 工作区 | 回归执行前 git status:tracked 文件干净(仅存在与本报告无关的未跟踪辅助文件);pip install -e ".[dev]" 完成;执行过程未改动 tests/(lint 探针临时文件已删除,见 §7) |
| 操作系统 | Windows 11(build 10.0.26300;platform.platform() = Windows-10-10.0.26300-SP0) |
| Python | 3.11.18(conda env py311) |
| Pillow | 11.3.0(约束区间 >=10.2,<12.0 内) |
| 测试工具 | pytest 9.2.0、pytest-cov 7.1.0、ruff 0.17.6、black 26.12.0 |
| 回归命令 | pytest -v --cov=imgconv --cov-report=term-missing(结果见 §3/§5);slow 门禁自测补跑 IMGCONV_TEST_CI_LOCAL=1 pytest tests/test_ci_local.py -v |

## 2. 结论
**有条件通过**

判定依据(判定规则:P0 用例全过且 failed=0 才算通过):
- 全部 285 个 pytest 用例通过(默认运行 283 passed + 2 skipped;2 个 skipped 为设计性 slow 标记,已补跑通过,见 §7),failed = 0;
- P0 范围用例(AC-01/02/03/04/07/08/09,及 GIF 红线 AC-10)全部通过;
- 覆盖率 99% >= 85% 门禁,python ci_local.py 四阶段全绿(退出码 0);
- 但 AC-11(GitHub Actions 三平台 × 3 Python 共 9 矩阵)对被测 commit 无运行证据(本地 main 领先 origin/main 7 个提交未推送,被测 commit 从未触发 Actions),记 blocked,已建 Issue #1。

转"通过"条件:Dev 推送 main(或开 PR)触发 Actions,9 矩阵 + build smoke 全绿后,QA 将运行链接补入本报告并升版,AC-11 由 blocked 转通过。M3 其余任务(T-016~T-018)不在本次回归范围。

## 3. AC 覆盖矩阵(AC-01 ~ AC-12)
| AC | 用例数 | 通过 | 失败 | blocked | 状态 | 关联 Issue |
| --- | --- | --- | --- | --- | --- | --- |
| AC-01 | 1(TC-AC01-01) | 1 | 0 | 0 | 通过 | — |
| AC-02 | 2(TC-AC02-01/02) | 2 | 0 | 0 | 通过 | — |
| AC-03 | 1(TC-AC03-01) | 1 | 0 | 0 | 通过 | — |
| AC-04 | 2(TC-AC04-01/02) | 2 | 0 | 0 | 通过 | — |
| AC-05 | 1(TC-AC05-01) | 1 | 0 | 0 | 通过 | — |
| AC-06 | 3(TC-AC06-01/02/03) | 3 | 0 | 0 | 通过 | — |
| AC-07 | 2(TC-AC07-01/02) | 2 | 0 | 0 | 通过(残余风险 R-2) | — |
| AC-08 | 1(TC-AC08-01) | 1 | 0 | 0 | 通过 | — |
| AC-09 | 2(TC-AC09-01/02) | 2 | 0 | 0 | 通过(残余风险 R-3) | — |
| AC-10 | 1(TC-AC10-01) | 1 | 0 | 0 | 通过 | — |
| AC-11 | 1(TC-AC11-01) | 0 | 0 | 1 | **blocked**(无 Actions 运行证据) | **#1** |
| AC-12 | 2(TC-AC12-01/02) | 2 | 0 | 0 | 通过 | — |
| 合计 | 19 | 18 | 0 | 1 | 有条件通过 | #1 |

补充用例(RB-01~RB-10,不计入验收门禁、计入覆盖率):10 个场景全部通过;RB-03(解压炸弹)为组合覆盖(loader 单测 + 批量错误隔离用例),无批量端到端专用用例,见残余风险 R-5。

## 4. 逐用例结果(按 TEST_PLAN §6/§7 核对,均取自本次执行记录)
| 用例 | 状态 | 实际执行证据(测试节点) |
| --- | --- | --- |
| TC-AC01-01 | passed | tests/test_matrix.py::test_matrix_all_36_combinations_produce_valid_targets 36 参数化全部 PASSED;双保险:tests/test_core_converter.py::test_convert_one_36_combinations_succeed 36 参数化全部 PASSED |
| TC-AC02-01 | passed | tests/test_convert_units.py::test_transparent_png_to_jpg_flattens_onto_default_white PASSED(辅助:test_core_converter / test_core_preprocess 同场景用例 PASSED) |
| TC-AC02-02 | passed | tests/test_convert_units.py::test_transparent_png_to_jpg_flattens_onto_custom_red_bg PASSED(辅助:test_cli.py::test_bg_option_reaches_flattening 3 参数化 PASSED) |
| TC-AC03-01 | passed | tests/test_convert_units.py::test_quality_30_output_strictly_smaller_than_quality_90 PASSED(辅助:test_core_saver / test_core_converter / test_cli 同断言用例 PASSED) |
| TC-AC04-01 | passed | tests/test_batch.py::test_run_batch_recursive_preserves_structure_ac04 PASSED(计数 7/2/1/4;子目录结构保持;skipped 无输出) |
| TC-AC04-02 | passed | tests/test_batch.py::test_run_batch_without_recursive_only_top_level_ac04_02 PASSED |
| TC-AC05-01 | passed | tests/test_metadata.py::test_batch_exif_orientation6_files_all_corrected PASSED(3 文件宽高互换 16×8→8×16、像素定位校正;单元层:test_core_converter / test_core_preprocess 同断言 PASSED) |
| TC-AC06-01 | passed | tests/test_error_isolation.py::test_run_batch_never_raises_and_corrupt_file_is_failed PASSED(批量不抛异常、failed 含路径与原因、其余文件 success;另 5 个隔离用例 PASSED,含非预期异常隔离 ADR-02) |
| TC-AC06-02 | passed | tests/test_cli_exit_codes.py::test_batch_with_corrupt_file_exits_1_and_reason_is_available PASSED(exit 1 + stdout summary 含失败文件);--report JSON 半部:tests/test_report.py::test_cli_report_file_is_utf8_json_matching_batch_report PASSED(JSON 含失败路径与原因) |
| TC-AC06-03 | passed | tests/test_cli_exit_codes.py::test_batch_all_corrupt_exits_3 PASSED |
| TC-AC07-01 | passed | tests/test_cli.py::test_help_documents_every_parameter PASSED(注意:用例 token 清单未含 -r/--recursive、-h/--help 两行,实现帮助文本已含——经核对 build_parser 全参数均带 help 文案;见 R-2) |
| TC-AC07-02 | passed | tests/test_cli.py::test_invalid_format_exits_2_and_names_parameter 等 7 个用例(含 -q/--bg 非法值参数化)全部 PASSED |
| TC-AC08-01 | passed | tests/test_gif.py::test_gif_to_png_outputs_single_frame_with_first_frame_size PASSED(单帧、尺寸=首帧、像素=第 1 帧颜色) |
| TC-AC09-01 | passed | tests/test_gif.py::test_jpg_to_gif_format_frames_and_palette PASSED(合法 GIF、单帧、调色板 <=256;仅 JPEG 源专测,见 R-3) |
| TC-AC09-02 | passed | tests/test_gif.py::test_transparent_png_to_gif_has_transparency_info PASSED(透明索引按 ADR-09 从 info["transparency"] 相对回读,未写死 255) |
| TC-AC10-01 | passed | tests/test_gif.py::test_gif_to_gif_preserves_all_frames PASSED(输出 n_frames=4 与源一致,逐帧像素比对;NFR-07 红线) |
| TC-AC11-01 | **blocked** | 无本地可执行用例(映射 = CI 本身 + test_ci_local.py 可选)。被测 commit c5fba12 无 Actions 运行记录;仓库唯一一次运行(head d38a6b1,即 T-008,2026-12-10,run id 48488808124)9 矩阵 + build smoke 全 success,仅可作工作流本身正确性的旁证,不能作为被测 commit 的验收证据 → Issue #1 |
| TC-AC12-01 | passed | tests/test_ci_local.py::test_ci_local_runs_all_four_stages_green 补跑 PASSED(42.16s);QA 直接执行 python ci_local.py:四阶段全绿、退出码 0(见 §6) |
| TC-AC12-02 | passed | tests/test_ci_local.py::test_ci_local_fails_on_lint_probe 补跑 PASSED(--fast 模式);QA 以默认模式手工复现(注入 F401 探针):阶段①失败、②③④ 继续执行、退出码 1、汇总表 3/4 阶段通过 + 失败详情(见 §6) |
| RB-01 | passed | tests/test_convert_units.py::test_cmyk_jpg_to_png_keeps_colour_appearance |
| RB-02 | passed | tests/test_convert_units.py::test_sixteen_bit_gray_png_to_jpg_converts |
| RB-03 | passed(组合覆盖) | tests/test_core_loader.py::test_decompression_bomb_raises_decode_error(DecodeError 含路径/原因)+ tests/test_error_isolation.py 批量隔离用例(DecodeError 计 failed 入报告);无批量端到端专用用例,见 R-5 |
| RB-04 | passed | tests/test_batch.py::test_run_batch_existing_output_without_overwrite_gets_suffix + test_resolve_conflict_* 3 用例 + CLI 层同场景用例 |
| RB-05 | passed | tests/test_batch.py::test_run_batch_with_overwrite_replaces_existing_output + tests/test_cli.py::test_batch_overwrite_flag_replaces_existing_outputs |
| RB-06 | passed | test_core_converter.py / test_core_saver.py / test_cli.py 的 --lossless WEBP 用例(像素级无损比对) |
| RB-07 | passed | tests/test_core_saver.py::test_save_creates_missing_parent_directories 等用例(parents 自动创建) |
| RB-08 | passed | tests/test_batch.py::test_run_batch_empty_directory_yields_empty_report + tests/test_cli_exit_codes.py::test_batch_empty_input_directory_exits_0(退出码 0) |
| RB-09 | passed | tests/test_metadata.py::test_icc_profile_survives_conversion_to_supported_targets 4 参数化 + tests/test_core_saver.py ICC 用例(字节级一致) |
| RB-10 | passed | tests/test_batch.py::test_sanitize_* 4 用例 + test_sanitized_names_cannot_escape_output_directory + test_build_output_path_sanitises_hostile_components |

## 5. 覆盖率(对照 >=85% 门禁)
执行命令:pytest -v --cov=imgconv --cov-report=term-missing
汇总:283 passed, 2 skipped(默认运行,3.78s);slow 门禁自测补跑 2 passed(42.16s)。failed=0。

| 模块 | Stmts | Miss | Cover |
| --- | --- | --- | --- |
| src/imgconv/__init__.py | 1 | 0 | 100% |
| src/imgconv/cli/__init__.py | 0 | 0 | 100% |
| src/imgconv/cli/main.py | 114 | 0 | 100% |
| src/imgconv/core/batch.py | 66 | 0 | 100% |
| src/imgconv/core/converter.py | 80 | 0 | 100% |
| src/imgconv/core/errors.py | 19 | 0 | 100% |
| src/imgconv/core/gifops.py | 75 | 0 | 100% |
| src/imgconv/core/loader.py | 37 | 2 | 95%(缺 33、71) |
| src/imgconv/core/preprocess.py | 25 | 0 | 100% |
| src/imgconv/core/report.py | 29 | 0 | 100% |
| src/imgconv/core/saver.py | 34 | 0 | 100% |
| **TOTAL** | **480** | **2** | **99%** |

门禁对照:
- 总覆盖率 99% >= 85%(ci_local.py 阶段③ --cov-fail-under=85 实际通过)——**达标**;
- TEST_PLAN §8 内部目标:core >= 90%(实际最低 loader.py 95%)、cli >= 80%(实际 100%)——均达标。

未覆盖分支说明(TEST_PLAN §8 要求):
- loader.py:33 —— detect_format 中 Image.open 成功但 format 为空时的防御性返回 None;Pillow 可打开且无格式的罕见边界,难以稳定构造;
- loader.py:71 —— load_image 的 ValueError 到 DecodeError 防御分支;属异常兜底映射,现有 UnidentifiedImageError / OSError 路径已覆盖同语义场景。
两行均为防御性代码,不影响门禁与验收。

## 6. python ci_local.py 四阶段结果(ADR-07:与 GitHub Actions 同源)
| 阶段 | 命令 | 结果 | 耗时 |
| --- | --- | --- | --- |
| ① lint-ruff | ruff check src tests | ✅ | 0.1s |
| ② lint-black | black --check src tests | ✅ | 0.4s |
| ③ test | pytest --cov=imgconv --cov-fail-under=85 | ✅(覆盖率 99%) | 4.4s |
| ④ build 冒烟 | wheel 构建 + 临时 venv 安装 + imgconv --version | ✅ | 39.4s |
| **汇总** | | **全部通过,退出码 0** | |

TC-AC12-02 默认模式手工复现(注入 F401 探针后执行 python ci_local.py,探针已删除):

| 阶段 | 结果 | 耗时 |
| --- | --- | --- |
| ① ruff check src tests | ❌(F401,失败详情含规则与文件位置) | 0.2s |
| ② black --check src tests | ✅(继续执行) | 1.2s |
| ③ pytest --cov | ✅(继续执行) | 4.5s |
| ④ build 冒烟 | ✅(继续执行) | 36.6s |
| **汇总** | 3/4 阶段通过,存在失败;**退出码 1(非 0)** | |

即:lint 阶段失败被标记 ❌,其余阶段不中断,汇总表可见失败阶段与详情——与 AC-12 预期一致。

## 7. 被跳过用例说明
| 用例 | 默认状态 | 原因 | 本次处置 |
| --- | --- | --- | --- |
| tests/test_ci_local.py::test_ci_local_runs_all_four_stages_green | SKIPPED | TEST_PLAN §3 设计:门禁自测 shell 出 python ci_local.py 属 slow,默认跳过避免套娃(嵌套 pytest 递归) | 以 IMGCONV_TEST_CI_LOCAL=1 补跑:PASSED |
| tests/test_ci_local.py::test_ci_local_fails_on_lint_probe | SKIPPED | 同上 | 同上补跑:PASSED |

回归执行期间临时创建的 lint 探针 tests/_qa_lint_probe.py 已删除,git status 确认 tests/ 无残留变更;本轮未修改任何测试断言(无失败用例,无需 xfail 标记)。

## 8. 缺陷清单
| Issue | 对应 AC | 严重级别 | 状态 | 摘要 |
| --- | --- | --- | --- | --- |
| [#1](https://github.com/tandge/ImageConv/issues/1) | AC-11 | S2 | open | 被测 commit c5fba12 无 GitHub Actions 三平台矩阵运行证据(main 领先 origin 7 提交未推送;仓库唯一 Actions 运行对应 T-008 d38a6b1,非被测代码) |

Issue #1 详情:
- 复现步骤:git log origin/main..HEAD 显示 7 个未推送提交(T-009~T-015);查询仓库 Actions 运行记录仅 1 次(head d38a6b1);c5fba12 无运行记录。
- 期望(AC-11):Actions 9 矩阵(ubuntu/windows/macos × Python 3.10/3.11/3.12)pytest 全绿、覆盖率 >=85%,QA 引用运行链接作为证据。
- 实际:被测 commit 无任何 Actions 运行;本地 ci_local.py(同源)四阶段全绿仅覆盖 Windows / Python 3.11 一个组合。
- 处置:由 Primary Dev 定界、PM 仲裁;建议 Dev 推送 main 或开 PR 触发运行,全绿后 QA 补录链接、AC-11 转通过。

无其他缺陷:本轮回归 failed=0,未发现实现与验收标准不符的其他事项;因此无失败用例需要 xfail(strict=True)标记,主干 CI 可绿。

## 9. 残余风险
| 编号 | 风险 | 说明与处置建议 |
| --- | --- | --- |
| R-1 | AC-11 平台矩阵证据缺失 | 见 Issue #1;9 个平台组合中本地仅覆盖 Windows / Python 3.11,其余 8 个组合待 Actions 运行验证 |
| R-2 | TC-AC07-01 断言面偏窄 | 用例 token 清单未覆盖 PRD 4.2 的 -r/--recursive、-h/--help 两行(实现帮助文本已含,QA 已人工核对 build_parser 全参数均有文案);建议 T-015 协同任务补强断言,本次不扩大范围 |
| R-3 | TC-AC09-01 覆盖广度 | "各静态格式转 GIF"的单帧 + 调色板 <=256 专测仅 JPEG 源(PNG 源经 TC-AC09-02 与 frames-parity 用例间接覆盖;36 矩阵仅断言可打开 + 格式正确);建议 T-015 协同任务参数化扩展 |
| R-4 | TC-AC12-02 用例未直接断言其余阶段继续执行 | 现有用例以 --fast 运行(首败即停);QA 已以默认模式手工复现补证(§6);建议后续将用例改为默认模式断言 |
| R-5 | RB-03 无批量端到端专用用例 | 解压炸弹仅组合覆盖(loader 单测 + 批量错误隔离);建议 T-015 协同补一个"批量目录含炸弹图"端到端用例 |
| R-6 | loader.py 2 行防御分支未覆盖 | L33/L71,理由见 §5;不阻塞门禁 |
| R-7 | NFR-01 性能未做精确基准 | TEST_PLAN §2 明示 Out of Scope,仅以全量回归冒烟(单轮 3.78s)佐证不卡死;里程碑节点人工抽查 |
