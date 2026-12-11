# ImageConv

基于 Python Pillow 的命令行图片格式转换工具:实现 BMP / PNG / JPG / WEBP / TIFF / GIF 六种格式的互相转换,支持单文件与批量目录处理、质量参数可配置,全流程由 GitHub Actions 质量门禁 + 本地对等流水线保障。

- 目标用户:需要批量处理图片的开发者、设计师、内容运营人员
- 运行环境:Python >= 3.10,< 3.13(示例实测于 Python 3.11;Pillow >= 10.2, < 12.0 随安装自动带上)
- 当前版本:0.1.0

## 1. 格式支持矩阵

六个源格式 × 六个目标格式 = 36 个有向组合全部支持(含同格式"重压缩/规范化"):

| 源 \ 目标 | bmp | png | jpg | webp | tiff | gif |
| --- | --- | --- | --- | --- | --- | --- |
| BMP | ✓* | ✓ | ✓ | ✓ | ✓ | ✓ |
| PNG | ✓ | ✓* | ✓ | ✓ | ✓ | ✓ |
| JPG | ✓ | ✓ | ✓* | ✓ | ✓ | ✓ |
| WEBP | ✓ | ✓ | ✓ | ✓* | ✓ | ✓ |
| TIFF | ✓ | ✓ | ✓ | ✓ | ✓* | ✓ |
| GIF | ✓ | ✓ | ✓ | ✓ | ✓ | ✓* |

\* 同格式 = 重压缩/规范化:默认跳过,加 `--force` 才执行。

各格式能力:

| 格式 | 透明支持 | 压缩方式 | 多帧输入 | 备注 |
| --- | --- | --- | --- | --- |
| BMP | 不支持(丢弃) | 无损 | 否 | 透明源自动合成背景色 |
| GIF | 1-bit | LZW 调色板(≤256 色) | 是(动画) | 输出为单帧;透明按阈值 128 二值化 |
| JPEG | 不支持(合成背景色) | 有损(`-q` 1-100,默认 85) | 否 | — |
| PNG | 支持 | 无损(默认压缩级别 6) | 否 | — |
| TIFF | 支持 | 默认无压缩 | 是(多页) | 输入默认取第一页 |
| WEBP | 支持 | 有损(`-q`)/无损(`--lossless`) | 否 | — |

## 2. 安装

不发布 PyPI,请从源码或 GitHub Release 安装(以下命令均已实测)。

**方式一:源码安装(开发模式,含 pytest/ruff/black/build 等 dev 依赖)**

```bash
git clone https://github.com/tandge/ImageConv.git
cd ImageConv
pip install -e ".[dev]"
```

**方式二:从 GitHub Release 下载 wheel 安装**

```bash
pip install imgconv-0.1.0-py3-none-any.whl
```

**方式三:从 GitHub Release 下载源码包(sdist)安装**

```bash
pip install imgconv-0.1.0.tar.gz
```

安装后验证:

```bash
imgconv --version
# 0.1.0
```

> Windows 提示:若 pip 警告 `The script imgconv.exe is installed in ... which is not on PATH`,请把该 Scripts 目录加入 PATH,或改用 `python -m imgconv...` 所在环境直接运行 `imgconv`。

## 3. 快速上手与常用示例

输出文件名规则:`<源文件名>.<目标格式>`,写入 `-o/--output` 指定的输出目录(目录不存在会自动创建)。单文件成功时输出一行 `已转换:<源> -> <目标>(N 字节)`。

### 3.1 单文件转换

```bash
imgconv -i photo.png -o output -f jpg
# 已转换:photo.png -> output/photo.jpg(693 字节)
```

### 3.2 透明图转 JPG(背景合成)

目标不含 alpha(JPG/BMP)时,透明区域自动合成背景色:默认白色,`--bg` 可指定 6 位十六进制颜色。

```bash
imgconv -i alpha.png -o output -f jpg                 # 透明区域 -> 白色(实测像素 255,255,255)
imgconv -i alpha.png -o output_red -f jpg --bg FF0000 # 透明区域 -> 红色(实测像素 254,0,0)
```

### 3.3 质量(仅 JPG/WEBP 有损编码)与 WEBP 无损

```bash
imgconv -i photo.png -o out_q30 -f jpg -q 30
imgconv -i photo.png -o out_q90 -f jpg -q 90
imgconv -i photo.png -o out_lossless -f webp --lossless  # 无损模式,忽略 -q
```

### 3.4 同格式重编码与覆盖守卫

```bash
imgconv -i photo.png -o out_same -f png
# 错误:photo.png 已是 PNG 格式;同格式重编码需加 --force   (退出码 2)

imgconv -i photo.png -o out_same -f png --force           # 同格式强制重编码
imgconv -i photo.png -o output -f jpg                     # 输出已存在时:
# 错误:输出文件 output/photo.jpg 已存在;覆盖写入需加 --overwrite (退出码 2)
imgconv -i photo.png -o output -f jpg --overwrite
```

GIF → GIF 重编码(需 `--force`)保留全部帧,不静默丢帧(实测 3 帧 → 3 帧,loop=0)。

```bash
imgconv -i anim.gif -o out_gif2gif -f gif --force
```

### 3.5 目录批量转换

输入为目录时进入批量模式:递归扫描、输出保持子目录结构;非图片文件与不支持格式计入"跳过"。控制台汇总行格式:`批量完成:成功 S / 失败 F / 跳过 K(共 N 个文件)`。

```bash
imgconv -i images -o converted -f webp
# 批量完成:成功 2 / 失败 0 / 跳过 1(共 3 个文件)
```

上述命令实际产出(实测):`images/a.png -> converted/a.webp`;`images/sub/b.jpg -> converted/sub/b.webp`(子目录结构保持);`images/notes.txt` 跳过、无输出文件。

```bash
imgconv -i images -o converted_top -f jpg --no-recursive  # 仅处理第一层
```

### 3.6 JSON 报告(--report)

```bash
imgconv -i images -o converted_r -f jpg --report report.json
```

`report.json` 为 UTF-8 JSON(缩进 2),包含 `total / success_count / failed_count / skipped_count / records`,每条 record 含 `src / dst / status / duration_ms / out_size / reason`。单文件转换同样可用 `--report`(产出单记录报告);报告写出失败按致命错误处理(退出码 3)。

### 3.7 多帧输入(见第 5 节 --frames)

```bash
imgconv -i anim.gif -o frames -f png --frames all
# anim.gif(3 帧)-> frames/anim_frame001.png、anim_frame002.png、anim_frame003.png
imgconv -i multipage.tiff -o tiff_frames -f jpg --frames all
# multipage.tiff(2 页)-> tiff_frames/multipage_frame001.jpg、multipage_frame002.jpg
```

## 4. CLI 参数完整表

以下为 `imgconv --help` 在 v0.1.0 的实际输出(以此为准):

```text
usage: imgconv [-h] [--version] [-i INPUT] [-o OUTPUT]
               [-f {bmp,png,jpg,webp,tiff,gif}] [-q 1-100] [--lossless]
               [--bg HEX] [--force] [--overwrite] [--report PATH]
               [--frames {first,all}] [-r | --recursive | --no-recursive]

ImageConv: image format converter (bmp/jpg/png/webp/tiff/gif).

options:
  -h, --help            show this help message and exit
  --version             show version and exit
  -i INPUT, --input INPUT
                        输入图片文件或目录(必填;目录走批量模式)
  -o OUTPUT, --output OUTPUT
                        输出目录(必填;输出文件名为 <源文件名>.<格式>)
  -f {bmp,png,jpg,webp,tiff,gif}, --format {bmp,png,jpg,webp,tiff,gif}
                        目标格式(必填): bmp/png/jpg/webp/tiff/gif
  -q 1-100, --quality 1-100
                        JPG/WEBP 有损压缩质量,默认 85
  --lossless            WEBP 无损模式(启用后忽略 --quality)
  --bg HEX              透明合成背景色,6 位十六进制如 FFFFFF,默认 FFFFFF
  --force               同格式也强制重编码
  --overwrite           覆盖已存在的输出文件
  --report PATH         将批量报告(JSON)写入指定路径;未指定时仅输出控制台汇总
  --frames {first,all}  多帧输入处理:first=仅首帧;all=逐帧导出为 <原名>_frameNNN.<ext>
  -r, --recursive, --no-recursive
                        递归处理子目录(默认开启);--no-recursive 仅处理第一层(批量模式)
```

## 5. --frames:first / all 行为差异

多帧输入指 GIF 动图与多页 TIFF。

| 模式 | 行为 | 输出 |
| --- | --- | --- |
| `--frames first`(默认) | 仅取第一帧(页) | 单个文件:`<原名>.<格式>`,如 `anim.gif -> anim.png` |
| `--frames all` | 逐帧(页)导出 | 每帧一个文件:`<原名>_frameNNN.<ext>`,NNN 为三位序号从 001 起,如 `anim_frame001.png` |

要点:

- 静态图片在两种模式下输出完全一致(单文件、无 `_frameNNN` 后缀)。
- `--frames all` 时记录的"目标文件"指向 `_frame001`;多帧源的原始目标名(不带后缀序号)不会被写入。
- GIF → GIF:默认模式保留全部帧重编码(不丢帧);`--frames all` 则把每帧导出为独立的单帧 GIF 文件。
- GIF 输出固定为单帧 P 模式 ≤256 色(自适应调色板量化);透明源按阈值 128 映射到透明索引(从输出的 `info["transparency"]` 回读)。

## 6. 退出码

| 退出码 | 条件 |
| --- | --- |
| 0 | 全部成功;或全部 skipped;或空扫描计划(failed = 0) |
| 1 | 部分失败(0 < failed < total;skipped 是"未尝试"而非"失败") |
| 2 | 参数错误(缺必填参数、`-f` 非法枚举、`-q` 超出 1-100、`--bg` 非 6 位十六进制等) |
| 3 | 全部失败(failed = total > 0);输入路径不存在;`--report` 写出失败等致命错误;单文件转换失败 |

批量失败时控制台逐行输出 `失败:<文件>: <原因>`,原因同时写入 JSON 报告的 `reason` 字段。

示例(均已实测):

```bash
imgconv -i mixed -o mixed_out -f png      # 1 个损坏文件 + 1 个正常文件 -> 退出码 1
# 批量完成:成功 0 / 失败 1 / 跳过 1(共 2 个文件)
# 失败:mixed/broken.jpg: cannot identify image content: ...

imgconv -i ghost.png -o ghost_out -f png  # 输入不存在 -> 退出码 3
imgconv -i only_txt -o txt_out -f png     # 仅非图片文件 -> 全部跳过 -> 退出码 0
```

## 7. 其他行为说明

- **EXIF 方向**:JPG 输入带 Orientation 标签时自动旋转校正(手机照片方向正确)。
- **ICC Profile**:源含 ICC 时透传到 PNG / JPG / WEBP / TIFF;BMP / GIF 丢弃。
- **EXIF 其余字段不强制保留**;动画元数据(帧率、循环)跨格式转换不保留。
- 输出目录不存在时自动创建(含多级父目录)。

## 8. 不支持的功能(与 PRD Out of Scope 一致)

- AVIF、HEIC、RAW 等其他格式
- 动画格式间互转(GIF 动画 → 动态 WEBP、多页 TIFF ↔ GIF 动画)
- APNG / 动态 WebP 的动画保留(输入时仅取首帧)
- 从 PyPI 发布安装

## 9. 本地 CI 用法

仓库内置与 GitHub Actions 同源的一键门禁(ADR-07:命令表唯一来源 `ci_local.py`,工作流仅调用它):

```bash
python ci_local.py              # 四阶段全跑:① ruff ② black ③ pytest+覆盖率(≥85%) ④ build 冒烟
python ci_local.py --fast       # 首个失败阶段后立即停止,后续不再执行
python ci_local.py --skip-build # 跳过阶段④(CI 矩阵 job 用于提速;build 冒烟由独立 job 承担)
```

行为:默认跑完全部阶段不中断;逐阶段输出 ✅/❌ 与失败详情;结束打印汇总表;任一阶段失败则退出码非 0。阶段④为构建冒烟:`python -m build --wheel` → 安装至临时 venv → `imgconv --version`。

`tag v*` 推送会额外触发 Release 工作流:先跑完整四阶段门禁,全绿后构建 wheel + sdist 并挂到对应 GitHub Release 附件(不发布 PyPI)。

---

本文档对应 v0.1.0;示例命令在 Windows 11 + Python 3.11(Pillow 11.3.0)实测通过,样例图为运行时临时生成。
