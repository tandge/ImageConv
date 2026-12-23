# ImageConv

基于 Python Pillow 的命令行图片格式转换工具:BMP / PNG / JPG / WEBP / TIFF / GIF 六种位图格式互相转换,并支持 HEIC / SVG 输入(解码 / 栅格化)与 SVG / PDF 输出(位图嵌入容器 / 单页文档);支持单文件与批量目录处理、质量参数可配置、多图合并 PDF、DPI 输出控制、扫描图片预处理(透视 / 方向 / 纠偏 / 裁边 / 色调 / 灰度黑白)与 OCR 双层可搜索 PDF;同时提供基于 PySide6 的桌面端「冰宁扫描助手」(`imgconv-gui`,v1.4.0):批量导入、格式转换、普通/双层 OCR PDF 导出、图像处理、恢复原图、滚轮缩放与拖拽排序;提供统一版权声明与 Nuitka onedir 免 Python 分发,全流程由 GitHub Actions 质量门禁 + 本地对等流水线保障。

- 目标用户:需要批量处理图片的开发者、设计师、内容运营人员,以及需要整理扫描件的桌面用户
- 运行环境:Python >= 3.10,< 3.13(示例实测于 Python 3.11;Pillow >= 10.2, < 12.0 随安装自动带上)
- 当前版本:1.4.0(桌面 GUI 首发;CLI 能力与 64 个有向转换组合保持兼容)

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
| PDF(仅输出) | 不支持(合成背景色) | 有损(DCT/JPEG) | — | 每图一页,页面尺寸 = 图像像素(72dpi;`--dpi` 指定目标 DPI 时为 像素 ÷ DPI);`-q`/`--lossless` 无效;`--ocr` 叠加不可见可搜索文字层(v1.3.0) |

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
pip install imgconv-1.4.0-py3-none-any.whl
```

**方式三:从 GitHub Release 下载源码包(sdist)安装**

```bash
pip install imgconv-1.4.0.tar.gz
```

**方式四:从 GitHub Release 下载 Nuitka onedir 压缩包(免 Python 环境,v1.4.0)**

Release 附件提供三平台(Python 3.11 构建)的独立可执行目录压缩包,CLI 与桌面端分别命名:

- CLI:`imgconv-<version>-<os>-<arch>.zip`(如 `imgconv-1.4.0-windows-x64.zip`、`imgconv-1.4.0-linux-x64.zip`、`imgconv-1.4.0-macos-x64.zip`)
- 桌面端「冰宁扫描助手」:`imgconv-gui-<version>-<os>-<arch>.zip`(如 `imgconv-gui-1.4.0-windows-x64.zip`、`imgconv-gui-1.4.0-linux-x64.zip`、`imgconv-gui-1.4.0-macos-x64.zip`)

```bash
unzip imgconv-1.4.0-windows-x64.zip
imgconv/imgconv.exe --version    # Linux/macOS: imgconv/imgconv --version

unzip imgconv-gui-1.4.0-windows-x64.zip
imgconv-gui/imgconv-gui.exe      # Linux/macOS: imgconv-gui/imgconv-gui
```

- onedir 默认内置 OCR 推理库(onnxruntime / OpenCV),解压即用,**绝不内嵌任何 OCR 模型文件**(`.onnx` / `.pdmodel` / `.pdiparams`),也不包含 Python 运行时与虚拟环境。
- GUI onedir 另含 PySide6 运行时与 `resources/png/` 六档(16/32/48/64/128/256)应用图标资源;`--smoke-test` 可在无显示器环境(`QT_QPA_PLATFORM=offscreen`)自检启动并断言 `QApplication.windowIcon()` 非空。
- 首次使用 `--ocr` 时自动下载锁定版本的 PP-OCRv4 mobile 模型到用户缓存目录(逐文件大小 + SHA-256 校验;Windows `%LOCALAPPDATA%\imgconv\models\ocr`、macOS `~/Library/Caches/imgconv/models/ocr`、Linux `$XDG_CACHE_HOME/imgconv/models/ocr`,缺省 `~/.cache/imgconv/models/ocr`);
- 离线环境可用 `--ocr-model-dir <目录>` 指定本地模型目录(需含非空 `det.onnx` / `cls.onnx` / `rec.onnx` / `dict.txt`),不走网络。

安装后验证:

```bash
imgconv --version
# 1.4.0
# Copyright (c) 2026 冰宁科技（北京）有限责任公司, Bingning Technology (Beijing) Co., Ltd. All Rights Reserved.

imgconv-gui          # 启动桌面端「冰宁扫描助手」
```

> Windows 提示:若 pip 警告 `The script imgconv.exe is installed in ... which is not on PATH`,请把该 Scripts 目录加入 PATH,或改用 `python -m imgconv...` 所在环境直接运行 `imgconv`。

**运行时依赖说明**:Pillow、pillow-heif(HEIC 解码,v1.1.0 起)、svglib + reportlab(SVG 栅格化,v1.1.0 起)、opencv-python-headless(扫描预处理,v1.2.0 起)、onnxruntime(OCR 推理,v1.3.0 起)、PySide6(桌面端 GUI,v1.4.0 起)。

- Windows / macOS:全部依赖均有预编译 wheel,`pip install` 直接完成。
- Linux:svglib 的传递依赖 pycairo 无预编译 wheel(需源码编译),安装前先装系统 Cairo 开发库——Ubuntu/Debian:`sudo apt-get install -y libcairo2-dev pkg-config`(本项目 CI 即此配置);装好后 `pip install` 一次编译,之后运行不再依赖编译环境。opencv-python-headless 各平台均有预编译 wheel,无额外系统依赖(headless 版不带 GUI 组件,服务器环境友好);无头服务器运行 GUI 冒烟时还需 Qt offscreen 最小运行时库(libegl1/libgl1/libxkbcommon0/libfontconfig1/libdbus-1-3)。
- PySide6 仅在 `imgconv-gui` 进程导入;CLI(`imgconv`)与 core 不加载任何 Qt 模块(子进程 `sys.modules` 守卫)。

> 说明:不启用任何扫描预处理开关时,opencv 相关代码完全不被加载(延迟导入);同理不启用 `--ocr` 时 onnxruntime / numpy 也不加载,只用基础转换时无需关心这些依赖的加载开销。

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

`report.json` 为 UTF-8 JSON(缩进 2),包含 `total / success_count / failed_count / skipped_count / records`,每条 record 含 `src / dst / status / duration_ms / out_size / reason / steps / src_dpi_default / ocr_status / ocr_chars`(v1.2.0 新增:`steps` 为六步预处理记录,仅启用任一扫描开关时非空;`src_dpi_default` 仅在实际用到平台兜底 DPI 时非空,见 §3.9;v1.3.0 新增:`ocr_status` / `ocr_chars` 记录 OCR 结果,见 §3.11)。单文件转换同样可用 `--report`(产出单记录报告);报告写出失败按致命错误处理(退出码 3);报告 JSON 与 stdout 汇总不含版权声明。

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

### 3.9 DPI 控制(--dpi / --src-dpi,v1.2.0)

```bash
imgconv -i scan300.png -o output -f png --dpi 150     # 300DPI 源 -> 1500x1200,打印尺寸不变
imgconv -i nometa.png -o output -f png --src-dpi 300 --dpi 600   # 无元数据:按 300 计,放大 2 倍
imgconv -i photo.png -o output -f pdf --dpi 300       # PDF 页物理尺寸 = 像素 ÷ 300
imgconv -i photos -o output -f png --dpi 200 --report r.json     # 批量 + 兜底值入报告
```

要点:

- **目标像素 = 源像素 × (目标 DPI ÷ 源 DPI)**,宽高独立取整,LANCZOS 重采样;重采样位于流水线最后一步插值(GIF 调色板量化之前,量化取自最终像素)。
- **源 DPI 三级判定**:`--src-dpi`(强制覆盖)> 源文件元数据(0 < DPI ≤ 2400 视为有效)> 平台兜底。
- **平台兜底差异(有意设计)**:源无 DPI 元数据且未指定 `--src-dpi` 时,Windows/Linux 按 96、macOS 按 72 计——各平台历史屏幕默认值,工具链通用假设。
- **兜底可追溯(`src_dpi_default` 语义)**:只要实际用到了平台兜底,JSON 报告对应记录的 `src_dpi_default` 字段会写明所用兜底值(96 或 72),绝不静默假定;未用到兜底(显式指定或元数据有效)时该字段为 `null`。
- **元数据写入**:PNG/JPG/TIFF 按格式写入 DPI 元数据;PDF 页面分辨率 = 目标 DPI(物理尺寸 = 像素 ÷ DPI,`--pdf-merge` 各页按各自像素独立定尺寸);SVG 输出经内嵌 PNG 的 `pHYs` 携带。**BMP/GIF 容器无 DPI 字段**(WEBP 容器同样无法落盘):仅做像素重采样,不视为失败;输出 DPI 元数据以能落盘的格式为准。
- **同格式例外**:指定 `--dpi` 后,同格式转换不再默认跳过(视作输出参数差异,无需 `--force`);`--frames all` 逐帧重采样;SVG→SVG 字节透传对 `--dpi` 接受并忽略(字节拷贝无法重采样)。
- **取值域**:`--dpi` / `--src-dpi` 均为 1-2400 正整数,超界为参数错误(退出码 2)。

### 3.10 扫描预处理(六项独立开关,v1.2.0)

面向扫描件 / 拍照文档的矫正流水线,六项独立开关、固定顺序、可自由组合:

```bash
imgconv -i scan.png -o output -f png --deskew --trim          # 纠偏 + 裁黑边
imgconv -i photo_doc.jpg -o output -f png --perspective --orient auto
imgconv -i dark_scan.png -o output -f png --brightness          # 自动亮度(偏暗才校正)
imgconv -i page.png -o output -f png --brightness 20 --contrast 10   # 手动值覆盖自动模式
imgconv -i page.png -o output -f png --grayscale                # 8-bit 灰度
imgconv -i page.png -o output -f png --bw                       # 1-bit 黑白(Otsu;与 --grayscale 同用时优先)
```

要点:

- **固定管线顺序**:透视校正 → 方向(`--orient auto` 自动检测或固定 90/180/270)→ 倾斜纠偏(±20 度内)→ 裁除四周暗边 → 色调(亮度/对比度)→ 灰度/黑白。顺序与开关多少无关,结果可预期。
- **优雅降级**:检测失败不报错——透视找不到页面四角、倾斜超限、无明显暗边时,该步骤跳过或直通,转换继续(报告 `steps` 标注各步状态)。
- **色调取值**:`--brightness`/`--contrast` 带 `auto`(裸开关即 auto)或 -100..100 整数;`auto` 对正常图像为 no-op(逐像素一致),检测到偏暗/偏亮/低对比才保守校正;手动值直接覆盖;`0` = 确认不调整。
- **steps 入报告**:`--report` JSON 每条记录含 `steps`(六步的 name/status/detail,仅启用任一开关时出现;未启用为 `null`),与 `src_dpi_default` 同为 v1.2.0 新增字段。
- 全部开关对 SVG 字节透传接受并忽略;`--frames all` / `--pdf-merge` 逐帧 / 逐页应用;重采样(若同时指定 `--dpi`)位于全部预处理之后。

### 3.11 OCR 双层可搜索 PDF(`--ocr` / `--ocr-lang` / `--ocr-model-dir`,v1.3.0)

将扫描件 / 文字图片转换为"原图 + 不可见可搜索文字层"的双层 PDF:原图像素与现有 PDF 链路完全一致,识别出的文字以渲染模式 3(`3 Tr`,不可见但可选中 / 搜索 / 复制)叠加在同一页,坐标与最终栅格 1:1 对齐。

```bash
imgconv -i doc.png -o output -f pdf --ocr                       # 中文+英文(默认 ch)
imgconv -i doc_en.png -o output -f pdf --ocr --ocr-lang en      # 英文
imgconv -i doc.png -o output -f pdf --ocr --ocr-model-dir D:/models/ppocrv4_mobile_ch  # 离线模型
imgconv -i pages -o output -f pdf --ocr --pdf-merge             # 批量合并为单个可搜索多页 PDF
```

要点:

- **仅 `-f pdf` 有效**:`--ocr` 配其他目标格式为参数错误(退出码 2);未加 `--ocr` 时 `--ocr-lang` / `--ocr-model-dir` 接受但不生效(零开销,输出与不指定时逐字节一致)。
- **语言**:`--ocr-lang ch`(默认,中英文混合)或 `en`(英文);其他值退出码 2。
- **模型与缓存**:PP-OCRv4 mobile ONNX 模型(det / cls / rec + dict)不随 wheel 或 onedir 内嵌;缺省从 HuggingFace → ModelScope 下载锁定版本到用户缓存并校验大小 + SHA-256;`--ocr-model-dir` 为严格离线模式(缺文件直接失败,不联网下载)。
- **引擎与延迟导入**:进程内按 `(语言, 模型目录)` 单例缓存;onnxruntime / numpy / cv2 延迟导入,未用 `--ocr` 的基础转换不加载。
- **与预处理 / DPI 正交**:OCR 始终作用于流水线的**最终栅格**(扫描预处理 → 透明合成 → DPI 重采样之后),文字坐标按最终像素映射到 PDF 页面点;`--pdf-merge` 两遍流程逐页 OCR 并各自叠加文字层,不重复推理。
- **结果映射**:识别为空写合法空文字层并报 `ocr-empty`(不算失败);模型 / 推理异常按单文件失败隔离并报 `failed`(批量不中断)。
- **报告字段**:`--report` JSON 每条记录新增 `ocr_status`(`applied` / `ocr-empty` / `failed`,未启用为 `null`)与 `ocr_chars`(识别字符数,未启用为 0)。

### 3.12 统一版权声明(v1.3.0)

- `imgconv --version`:stdout 输出两行——版本号 + 版权声明。
- `imgconv --help`:版权声明作为 epilog 原样位于帮助末尾(stdout)。
- 任意转换运行(单文件 / 批量、成功 / 部分失败 / 失败):stderr 恰好输出一行版权声明;参数错误(退出码 2)不输出;stdout 与 `--report` JSON 保持机器可读、不含声明。
- 常量唯一来源:`imgconv.COPYRIGHT_NOTICE`;CLI 与构建脚本只引用该常量,不重复硬编码。

## 4. CLI 参数完整表

以下为 `imgconv --help` 在 v1.4.0 的实际输出(与 v1.3.0 的 CLI 参数/帮助文案一致,以此为准):

```text
usage: imgconv [-h] [--version] [-i INPUT] [-o OUTPUT]
               [-f {bmp,png,jpg,webp,tiff,gif,svg,pdf}] [-q 1-100]
               [--lossless] [--bg HEX] [--force] [--overwrite] [--report PATH]
               [--frames {first,all}] [--svg-scale FLOAT] [--pdf-merge]
               [--ocr] [--ocr-lang {ch,en}] [--ocr-model-dir PATH]
               [--dpi 1-2400] [--src-dpi 1-2400] [--perspective]
               [--orient MODE] [--deskew] [--trim]
               [--brightness [auto|-100..100]] [--contrast [auto|-100..100]]
               [--grayscale] [--bw] [-r | --recursive | --no-recursive]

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
  --ocr                 输出原图+不可见可搜索文字层的双层 PDF(仅 -f pdf 时有效,FR-16)
  --ocr-lang {ch,en}    OCR 识别语言:ch=中英文(默认),en=英文;未加 --ocr 时接受但不生效
  --ocr-model-dir PATH  本地离线 OCR
                        模型目录(det.onnx/cls.onnx/rec.onnx/dict.txt);缺省用用户缓存
  --dpi 1-2400          输出 DPI(1-2400):目标像素=源×目标÷源(LANCZOS 重采样)并按格式写入 DPI
                        元数据;指定后同格式不再默认跳过
  --src-dpi 1-2400      源 DPI 覆盖(1-2400);未指定时取源元数据,无元数据按平台兜底(Win/Linux
                        96、macOS 72)
  --perspective         扫描矫正:透视校正(检测文档四角并拉正;检测失败则跳过该项)
  --orient MODE         扫描矫正:方向自动检测(auto)或固定旋转 90/180/270 度
  --deskew              扫描矫正:倾斜纠偏(检测倾斜角并回正,限 ±20 度,超限跳过该项)
  --trim                扫描矫正:裁除四周暗边(按暗像素占比逐行/列裁剪)
  --brightness [auto|-100..100]
                        扫描矫正:亮度,auto=检测到偏暗/偏亮才保守校正,或手动 -100..100(0=不调整)
  --contrast [auto|-100..100]
                        扫描矫正:对比度,auto=检测到低对比才保守校正,或手动 -100..100(0=不调整)
  --grayscale           扫描矫正:输出 8-bit 灰度图
  --bw                  扫描矫正:输出 1-bit 黑白图(Otsu 阈值;与 --grayscale 同用时优先)
  -r, --recursive, --no-recursive
                        递归处理子目录(默认开启);--no-recursive 仅处理第一层(批量模式)

Copyright (c) 2026 冰宁科技（北京）有限责任公司, Bingning Technology (Beijing) Co., Ltd. All Rights Reserved.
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
| 2 | 参数错误(缺必填参数、`-f` 非法枚举、`-q` 超出 1-100、`--bg` 非 6 位十六进制、`--svg-scale` 非正数、`--pdf-merge` 误用(未配 `-f pdf`)、`--ocr` 误用(未配 `-f pdf`)、`--ocr-lang` 非 `ch`/`en`、`--dpi`/`--src-dpi` 超出 1-2400、`--brightness`/`--contrast` 非 auto 且超出 -100..100、`--orient` 非法枚举等) |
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

## 9. 冰宁扫描助手桌面端(`imgconv-gui`,v1.4.0)

「冰宁扫描助手」是 ImageConv 的本地桌面界面(基于 PySide6,入口 `imgconv-gui`),与 CLI 共用同一套 core 能力:同输入、同选项的导出结果与 CLI/core 像素一致、PDF 页序与文字层一致(NFR-12)。

### 9.1 启动

```bash
imgconv-gui                                  # 源码安装 / wheel 安装后直接启动
QT_QPA_PLATFORM=offscreen imgconv-gui --smoke-test   # 无显示器冒烟:断言启动成功且应用图标非空,退出码 0
```

- 从 Release 的 GUI onedir zip 启动:Windows 运行 `imgconv-gui/imgconv-gui.exe`,Linux/macOS 运行 `imgconv-gui/imgconv-gui`。产物包含 `resources/png/` 六档运行时图标资源(窗口/任务栏图标与「关于」对话框使用),**不内嵌 OCR 模型**;`--smoke-test` 断言 `QApplication.windowIcon()` 非空。
- GUI 进程才导入 PySide6;CLI(`imgconv`)不加载 Qt,CPU/内存开销与既有行为不变。

### 9.2 界面与操作

主窗口顶部为 NAPS2 风格 5 个业务大按钮(图标+文字,点击展开下拉菜单),右侧另有常驻「关于」按钮(打开模态关于对话框:应用图标、产品名称、版本号与版权声明;Escape/遮罩/「关闭」均可关闭)和「✕」关闭按钮(tooltip「关闭应用」,与系统标题栏关闭按钮一样走标准关闭路径并取消在途任务)。主体为行列网格缩略图列表,空列表时显示空态提示,4 个执行类大按钮的执行项置灰不可用,仅「导入图片」与 OCR 配置项可用。

**导入图片**

- 「导入文件…」:多选支持格式图片(`bmp/png/jpg/jpeg/webp/tif/tiff/gif/heic/heif/svg`),保留选择顺序;损坏文件跳过并提示,GUI 不崩溃。
- 「导入目录…」:递归扫描子目录,按路径字符串排序追加到列表末尾;非图片/不支持格式跳过并计数;重复导入同一路径(含等价路径)不重复入列。
- 列表仅保存源路径与处理参数,不常驻全分辨率原图;缩略图异步生成,LRU 缓存有界(默认最多 256 项或约 64MB,先到为准),后台缩略图并发 ≤2。

**格式转换**(输出目录经目录选择器确认,GUI 固定选项与 CLI 等价:质量为 85、白底、首帧、同格式强制重编码)

- 单格式导出:`BMP…/PNG…/JPG…/WEBP…/TIFF…/GIF…/SVG…`,每个选中项(无选中则为全部)在输出目录生成 `<源文件名>.<目标格式>`;同名冲突自动追加 `_1`/`_2`,绝不覆盖已有文件;源文件从不被修改。
- 普通 PDF:`每张图片单独 PDF…`(单页 PDF,不含文字层)与 `合并为单个 PDF…`(按当前列表顺序合并为 `合并文档.pdf`,页序与列表一致,不含文字层)。
- 已执行图像处理的项按「当前处理结果」导出,与同参数 CLI/core 输出像素一致。

**双层 PDF(OCR)**(仅导出 PDF)

- `合并为单个 PDF…` 与 `每张图片单独 PDF…`:每页为原图图像层 + 不可见可搜索文字层(`3 Tr`),文字层坐标与最终栅格对齐;空识别计成功,模型/推理异常按单文件失败隔离。
- OCR 语种为独立复选项:「OCR 语种:中文(ch)」(默认)与「OCR 语种:English(en)」;至少保持一项选中(取消最后一项自动回选);同时勾选时状态栏显示 `OCR: 中文(ch) + English(en)` 并由中文模型覆盖中英混排,仅勾选英文时生效引擎为 `en`。CLI `--ocr-lang` 仍为单语种口径。
- 模型目录:「指定模型目录…」/「恢复默认模型缓存」会话级切换;未指定时优先 `IMGCONV_OCR_MODEL_DIR` 环境变量,否则使用锁定的 PP-OCRv4 mobile 缓存(首次按需下载并校验 SHA-256)。模型文件不随安装包内嵌。

**图像处理**(非模态面板,作用于选中项或全部)

- 支持透视纠正、旋转(自动检测或 90/180/270)、小角度纠偏(±20°)、去黑边、亮度/对比度(自动或手动 -100..100)、灰度/黑白(同选时以黑白为准)、指定 DPI(1-2400,常用 100/150/200/300/600);DPI 重采样位于管线最后,与 CLI/core 同选项输出像素一致。
- 长任务在后台串行执行并显示进度,主界面保持响应;检测类步骤失败按规则降级(skip/直通并在徽标与 tooltip 提示),单文件失败不影响其余项。
- 执行完成后对应网格缩略图立即刷新为处理结果(含尺寸/方向/灰度变化),徽标显示「原图/已处理/已降级/失败/处理中」。

**恢复原图**

- 「恢复选中图片原图」/「恢复全部图片原图」:仅清空处理参数并回到源图,缩略图与后续导出恢复为源图像素;列表顺序与未选中项状态不变,不触碰磁盘源文件。

**缩放、排序、移除与清空**

- 网格区域滚轮整体缩放缩略图:向上放大、向下缩小,列数按窗口宽度重排,单元格宽度限制在 80~400px(默认 160px);缩放不重新解码、不改变数据/处理状态/顺序/导出结果。
- 拖拽重排:拖动项到指定位置,顺序/缩略图/处理状态随项移动,不修改磁盘源文件名与位置;合并 PDF 页序跟随当前列表顺序。
- 右键菜单或 Delete 键(网格有焦点且存在选中时)可「移除选中图片」;右键空白处「清空列表」。二者仅移除会话列表项并释放对应缩略图缓存,不删除或修改磁盘源文件;移除/清空后空列表进入禁用执行项状态,再次导入可正常继续使用。

### 9.3 发布附件(v1.4.0)

`tag v1.4.0` 触发 Release 工作流:release job 跑完整四阶段门禁并构建 wheel + sdist;nuitka job 在 ubuntu / windows / macos 三平台(Python 3.11)构建 CLI 与 GUI 两个 onedir,校验无内嵌 OCR 模型、GUI 含 `resources/png/` 六档 PNG 与 `qt.conf`、运行时依赖清单含 PySide6 且无 paddlepaddle/paddleocr,随后在无 Python 干净目录以 `QT_QPA_PLATFORM=offscreen` 执行 `imgconv-gui --smoke-test`;通过后分别打包为 `imgconv-<version>-<os>-<arch>.zip` 与 `imgconv-gui-<version>-<os>-<arch>.zip`(GUI 预算:zip ≤350MB、解压 ≤650MB)。publish job 汇总 wheel、sdist 与三平台 CLI/GUI zip 后一次性创建 GitHub Release(不发布 PyPI)。

## 10. 本地 CI 用法

仓库内置与 GitHub Actions 同源的一键门禁(ADR-07:命令表唯一来源 `ci_local.py`,工作流仅调用它):

```bash
python ci_local.py                  # 四阶段全跑:① ruff ② black ③ pytest+覆盖率(≥85%) ④ build 冒烟
python ci_local.py --fast           # 首个失败阶段后立即停止,后续不再执行
python ci_local.py --skip-build     # 跳过阶段④(CI 矩阵 job 用于提速;build 冒烟由独立 job 承担)
python ci_local.py --with-nuitka    # 追加阶段⑤:Nuitka onedir 构建(CLI+GUI)+ 无 Python 干净目录冒烟
```

行为:默认跑完全部阶段不中断;逐阶段输出 ✅/❌ 与失败详情;结束打印汇总表;任一阶段失败则退出码非 0。阶段④为构建冒烟:`python -m build --wheel` → 安装至临时 venv → `imgconv --version`。阶段⑤(`--with-nuitka`,可选)执行 `python build_notika.py --clean --smoke`(默认 `--target all`):先构建 `dist/imgconv/`(CLI)并冒烟,再构建 `dist/imgconv-gui/`(GUI,含 `resources/png/` 六档图标与 `qt.conf`)并以 `QT_QPA_PLATFORM=offscreen` 运行 `imgconv-gui --smoke-test`,最后断言 GUI 产物无内嵌模型、六档图标齐备、运行时依赖清单合规与体积预算;冒烟自动查找本地 OCR 模型(`--model-dir` > `IMGCONV_OCR_MODEL_DIR` > `build/ocr_models/ch|en` > 用户缓存)。pytest 覆盖率门禁包含 `imgconv.gui`(含 `theme.py` 等)且总覆盖率 ≥85%。

---

本文档对应 v1.4.0;示例命令在 Windows 11 + Python 3.11(Pillow 11.3.0)实测通过,样例图为运行时临时生成。
