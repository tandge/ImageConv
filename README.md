# ImageConv

基于 Python Pillow 的命令行图片格式转换工具:BMP / PNG / JPG / WEBP / TIFF / GIF 六种位图格式互相转换,并支持 HEIC / SVG 输入(解码 / 栅格化)与 SVG / PDF 输出(位图嵌入容器 / 单页文档);支持单文件与批量目录处理、质量参数可配置、多图合并 PDF,全流程由 GitHub Actions 质量门禁 + 本地对等流水线保障。

- 目标用户:需要批量处理图片的开发者、设计师、内容运营人员
- 运行环境:Python >= 3.10,< 3.13(示例实测于 Python 3.11;Pillow >= 10.2, < 12.0 随安装自动带上)
- 当前版本:1.1.0

## 1. 格式支持矩阵

8 种输入格式 × 8 种输出格式 = 64 个有向组合全部支持(v1.0 的 36 组 + v1.1 新增 28 组:HEIC→8、SVG→8、原六格式→PDF/SVG;含同格式"重压缩/规范化"):

| 源 \ 目标 | bmp | png | jpg | webp | tiff | gif | svg | pdf |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| BMP | ✓* | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| PNG | ✓ | ✓* | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| JPG | ✓ | ✓ | ✓* | ✓ | ✓ | ✓ | ✓ | ✓ |
| WEBP | ✓ | ✓ | ✓ | ✓* | ✓ | ✓ | ✓ | ✓ |
| TIFF | ✓ | ✓ | ✓ | ✓ | ✓* | ✓ | ✓ | ✓ |
| GIF | ✓ | ✓ | ✓ | ✓ | ✓ | ✓* | ✓ | ✓ |
| HEIC | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| SVG | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓** | ✓ |

\* 同格式 = 重压缩/规范化:默认跳过,加 `--force` 才执行。
\** SVG→SVG 加 `--force` 执行**字节级透传**:输出与源文件逐字节一致,不做栅格化重打包。

HEIC 仅作输入(解码主图),PDF 仅作输出;SVG 输入(栅格化)与输出(容器)双向可用。

各格式能力:

| 格式 | 透明支持 | 压缩方式 | 多帧输入 | 备注 |
| --- | --- | --- | --- | --- |
| BMP | 不支持(丢弃) | 无损 | 否 | 透明源自动合成背景色 |
| GIF | 1-bit | LZW 调色板(≤256 色) | 是(动画) | 输出为单帧;透明按阈值 128 二值化 |
| JPEG | 不支持(合成背景色) | 有损(`-q` 1-100,默认 85) | 否 | — |
| PNG | 支持 | 无损(默认压缩级别 6) | 否 | — |
| TIFF | 支持 | 默认无压缩 | 是(多页) | 输入默认取第一页 |
| WEBP | 支持 | 有损(`-q`)/无损(`--lossless`) | 否 | — |
| HEIC(仅输入) | 支持 | 有损(HEVC) | 仅取主图 | 多图容器取主图;`--frames` 对 HEIC 无效 |
| SVG(输入) | 支持(渲染保留) | 矢量,栅格化成位图 | 否 | 按固有尺寸 1:1 栅格化(`--svg-scale` 缩放);无固有尺寸按宽 1024;含脚本/外部引用直接拒绝 |
| SVG(输出) | 支持(内嵌 PNG 8-bit alpha) | 无损(内嵌 PNG,级别 6) | 否 | 合法 SVG 容器,base64 内嵌位图;`-q`/`--lossless` 无效 |
| PDF(仅输出) | 不支持(合成背景色) | 有损(DCT/JPEG) | — | 每图一页,页面尺寸 = 图像像素(72dpi);`-q`/`--lossless` 无效 |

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
pip install imgconv-1.1.0-py3-none-any.whl
```

**方式三:从 GitHub Release 下载源码包(sdist)安装**

```bash
pip install imgconv-1.1.0.tar.gz
```

安装后验证:

```bash
imgconv --version
# 1.1.0
```

> Windows 提示:若 pip 警告 `The script imgconv.exe is installed in ... which is not on PATH`,请把该 Scripts 目录加入 PATH,或改用 `python -m imgconv...` 所在环境直接运行 `imgconv`。

**运行时依赖说明**(v1.1.0 起):Pillow、pillow-heif(HEIC 解码)、svglib + reportlab(SVG 栅格化)。

- Windows / macOS:全部依赖均有预编译 wheel,`pip install` 直接完成。
- Linux:svglib 的传递依赖 pycairo 无预编译 wheel(需源码编译),安装前先装系统 Cairo 开发库——Ubuntu/Debian:`sudo apt-get install -y libcairo2-dev pkg-config`(本项目 CI 即此配置);装好后 `pip install` 一次编译,之后运行不再依赖编译环境。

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

### 3.8 HEIC / SVG 输入与 PDF / SVG 输出(v1.1.0)

```bash
imgconv -i photo.heic -o output -f jpg       # HEIC(苹果实况/实况图)→ JPG,取主图
imgconv -i drawing.svg -o output -f png      # SVG → PNG,按固有尺寸 1:1 栅格化
imgconv -i drawing.svg -o output -f png --svg-scale 2        # 2 倍栅格化(仅对 SVG 输入生效)
imgconv -i photo.png -o output -f svg        # 位图 → SVG 容器(内嵌无损 PNG,保留透明)
imgconv -i drawing.svg -o output -f svg --force              # SVG→SVG:字节级透传
imgconv -i photo.png -o output -f pdf        # 位图 → 单页 PDF(页面尺寸 = 图像像素)
imgconv -i images -o output -f pdf --pdf-merge               # 批量:全部成功图合并为单个多页 PDF
```

要点:

- SVG 输入栅格化为 RGBA(透明保留);无固有尺寸的 SVG 按宽 1024 渲染(viewBox 保纵横比);`--svg-scale` 仅对 SVG 输入生效,其余输入接受但无效。
- 含 `<script>` 或外部资源引用(`http(s)://`、文件路径等)的 SVG 直接拒绝、计为失败(安全红线,不会渲染)。
- SVG 输出是合法 SVG 文档:base64 内嵌无损 PNG(压缩级别 6),8-bit 透明完整保留;`-q`/`--lossless` 对 SVG 输出无效(接受但不报错)。
- SVG→SVG 需 `--force`:字节级透传,输出与源文件逐字节一致(哈希相同),不重新栅格化打包。
- PDF 每图一页、页面尺寸 = 图像像素(72dpi);RGB 页由 Pillow 内置编码器写成 JPEG(DCT 有损,无质量旋钮,`-q` 对 PDF 无效)。
- `--pdf-merge` 仅在 `-f pdf` 时有效(否则参数错误,退出码 2):合并产物为单个多页 PDF,命名 `<输入目录名>.pdf`(单文件输入为 `<文件名>.pdf`),逐文件 PDF 输出被抑制;页序 = 文件名排序;包含全部成功图片(含 `--frames all` 展开的帧);验证通过后逐页惰性合并,合并中途失败按致命错误处理(退出码 3)。

## 4. CLI 参数完整表

以下为 `imgconv --help` 在 v1.1.0 的实际输出(以此为准):

```text
usage: imgconv [-h] [--version] [-i INPUT] [-o OUTPUT]
               [-f {bmp,png,jpg,webp,tiff,gif,svg,pdf}] [-q 1-100]
               [--lossless] [--bg HEX] [--force] [--overwrite] [--report PATH]
               [--frames {first,all}] [--svg-scale FLOAT] [--pdf-merge]
               [-r | --recursive | --no-recursive]

ImageConv: image format converter (bmp/jpg/png/webp/tiff/gif/svg/pdf).

options:
  -h, --help            show this help message and exit
  --version             show version and exit
  -i INPUT, --input INPUT
                        输入图片文件或目录(必填;目录走批量模式)
  -o OUTPUT, --output OUTPUT
                        输出目录(必填;输出文件名为 <源文件名>.<格式>)
  -f {bmp,png,jpg,webp,tiff,gif,svg,pdf}, --format {bmp,png,jpg,webp,tiff,gif,svg,pdf}
                        目标格式(必填): bmp/png/jpg/webp/tiff/gif/svg/pdf
  -q 1-100, --quality 1-100
                        JPG/WEBP 有损压缩质量,默认 85
  --lossless            WEBP 无损模式(启用后忽略 --quality)
  --bg HEX              透明合成背景色,6 位十六进制如 FFFFFF,默认 FFFFFF
  --force               同格式也强制重编码
  --overwrite           覆盖已存在的输出文件
  --report PATH         将批量报告(JSON)写入指定路径;未指定时仅输出控制台汇总
  --frames {first,all}  多帧输入处理:first=仅首帧;all=逐帧导出为 <原名>_frameNNN.<ext>
  --svg-scale FLOAT     SVG 栅格化缩放倍数(仅对 SVG 输入生效),正数,默认 1.0
  --pdf-merge           将本次任务全部成功图片按文件名排序合并为单个多页 PDF(仅 -f pdf 时有效)
  -r, --recursive, --no-recursive
                        递归处理子目录(默认开启);--no-recursive 仅处理第一层(批量模式)
```

## 5. --frames:first / all 行为差异

多帧输入指 GIF 动图与多页 TIFF。HEIC 多图容器不属于多帧输入(仅取主图,`--frames` 对 HEIC 无效)。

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
| 2 | 参数错误(缺必填参数、`-f` 非法枚举、`-q` 超出 1-100、`--bg` 非 6 位十六进制、`--svg-scale` 非正数、`--pdf-merge` 误用(未配 `-f pdf`)等) |
| 3 | 全部失败(failed = total > 0);输入路径不存在;`--report` 写出失败;`--pdf-merge` 合并中途失败(交付物未落地)等致命错误;单文件转换失败 |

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
- **ICC Profile**:源含 ICC 时透传到 PNG / JPG / WEBP / TIFF;BMP / GIF / PDF / SVG 输出丢弃。
- **HEIC 输入**解码主图(pillow-heif);EXIF Orientation 由解码器烘焙进像素。
- **EXIF 其余字段不强制保留**;动画元数据(帧率、循环)跨格式转换不保留。
- 输出目录不存在时自动创建(含多级父目录)。

## 8. 不支持的功能(与 PRD Out of Scope 一致)

- AVIF、RAW 等其他格式(HEIC 输入已于 v1.1.0 支持)
- HEIC / PDF 的反向组合:HEIC 仅输入(无 HEIC 输出)、PDF 仅输出(无 PDF 输入)
- PDF 位图无损嵌入(Pillow 内置编码器仅 DCT 有损;见 §3.8)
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

本文档对应 v1.1.0;示例命令在 Windows 11 + Python 3.11(Pillow 11.3.0)实测通过,样例图为运行时临时生成。
