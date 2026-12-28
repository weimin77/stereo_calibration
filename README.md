# 双目相机标定工作台

基于 OpenCV 的双目相机标定工具，配套 Web UI 上位机。支持连接左右 USB 相机（V4L2 / DirectShow / AVFoundation）、实时预览与棋盘格亚像素角点检测、左右同步采集样本、单目与双目标定、逐对误差展示、立体校正预览与极线检查，以及 JSON / OpenCV YAML 参数导出。

内置“虚拟相机”，无需硬件即可演示和测试完整流程。

## 功能

- **相机连接**：自动枚举本机 USB 相机（Linux 下读取 `/dev/video*`，Windows 免安装版通过 DirectShow 按设备路径识别），可分别选择左右设备、分辨率与帧率；独立采集线程、掉线自动重连、设备占用/打开失败原因上报、实际分辨率与请求不一致时提示。
- **实时预览与检测**。左右 MJPEG 预览独立更新，画面下方分别显示采集帧率、预览帧率、角点数量和检测耗时。检测使用 `findChessboardCorners` 和 `cornerSubPix`，失败时回退到 `findChessboardCornersSB`。大图先缩小定位，再回到原始分辨率精修角点。
- **采集**：仅在左右均检测到完整棋盘格、分辨率一致且左右帧时间差不超过阈值（默认 80 ms）时允许采集；支持手动采集与自动采集（间隔 + 姿态变化阈值去重）；样本以无损 PNG 成对保存，可浏览、放大、删除、清空。
- **标定**：
  - 左右分别调用 `calibrateCamera` 完成单目标定（默认 4 参数畸变 k1,k2,p1,p2，可切换 5 参数含 k3）；
  - 自动对齐左右角点顺序（利用跨样本基础矩阵在 4 种棋盘格对称变换中选择 Sampson 距离最小的对应关系，解决左右检测的 180° 顺序歧义）；
  - 调用 `stereoCalibrate` 求外参，默认 `CALIB_FIX_INTRINSIC` 固定单目内参（推荐），也可关闭后联合优化内参；
  - 输出单目 RMS、双目 RMS（单位 px）、基线长度（mm）、平移向量 T、逐对重投影误差、被跳过样本及原因；
  - 样本不足（<3 对报错）、样本偏少、姿态/距离变化小、覆盖率低、异常样本、T 方向异常等给出中文提示；
  - 自动化计算 `stereoRectify`（默认 alpha=0，可调），展示校正前后的极线误差和平均视差。
- **结果持久化与导出**：标定结果保存在数据目录，重启后自动加载；样本或棋盘格配置变化后提示“结果已过期”。可导出 JSON（完整结果）与 OpenCV YAML（`K_left/K_right/D_left/D_right/R/T/E/F/R1/R2/P1/P2/Q` 及配置信息，可直接 `cv2.FileStorage` 读取）。
- **立体校正预览**：选择样本并拖动 alpha 实时查看左右校正图（带水平极线与 ROI 框），显示校正后极线误差（平均/最大 |Δy|）、平均视差、角点对齐方式。

## 安装

要求 Python 3.10+。

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

运行测试另需：

```bash
pip install -r requirements-dev.txt
```

Linux 真实 USB 相机依赖 OpenCV 的 V4L2 后端（`opencv-python-headless` 已包含）。

## 启动

```bash
# 真实相机
python run.py --host 0.0.0.0 --port 8000

# 演示模式：启动后自动连接虚拟双目相机（无硬件也可体验完整流程）
python run.py --port 8000 --demo
```

浏览器打开 `http://localhost:8000`。

数据（配置、样本图像、标定结果）默认保存在项目下 `data/`，可用 `--data-dir <目录>` 或环境变量 `STEREO_CALIB_DATA` 指定。

## 打包为 Windows 免安装程序

将 `release/StereoCalibration-Windows-x64.zip` 发给使用者。对方在 Windows 10/11 x64 上完整解压，接好两台 USB 相机，双击 `StereoCalibration.exe` 即可。程序默认仅在本机监听，会选择空闲端口并打开浏览器。首次启动会尝试自动连接唯一一对同型号 USB 相机，后续按已保存的左右设备路径连接。用遮挡镜头的方法确认左右顺序。设备不确定时可在页面中手动选择。使用 `--no-connect` 可跳过自动连接。

发行版包含标定、六种传统匹配算法、深度图、点云与导出功能。不分发 FFS、推理环境、USB 设备标识或相机照片。带有内置标定的发行版会直接打开双目成像页，使用原组件标定时的采集分辨率。启动时会用画面特征检查两路与标定时的顺序，特征不足时请按侧栏提示核对左右。更换相机组件、重新安装镜头或改变采集分辨率后需要重新标定。本机新完成的标定优先。程序将数据保存在 exe 同级 `data` 目录，目录不可写时使用 `%LOCALAPPDATA%\StereoCalibration\data`。更多说明见 [使用说明](./packaging/使用说明.txt)。

### 固定双目组件的标定

当前随包标定来自同一套 1920×1080 双目相机的 17 对样本，内角点为 11×8，格距 6 mm。原始标定供普通匹配使用。Census 和多尺度精度优先开启优化校正时，使用打包前在原始样本上验证过的参数。两套参数都在 `_internal/app/rig.json` 中，使用时无需原图。原始采集顺序与物理左右相反，工作台仍按原标定自动调整匹配顺序。

同时运行多个工作台时，先在旧窗口点击“断开”，仅关闭浏览器标签页不会释放摄像头。

### 重新构建发行包

1. 在 Linux 或 WSL 中准备 CMake、Ninja、Make、curl、MinGW-w64 x86_64 POSIX 线程工具链，使用 OpenCV 4.10.0 源码及含 `sv_rgb_near.cpp` 的 stereo_vision 源码。以下脚本编译静态链接的成像 DLL 及仅启用 DirectShow 采集的 FFmpeg，输出到 `build/win64/runtime`。首次运行会下载并验证 FFmpeg 源码归档。

   ```bash
   OPENCV_SOURCE=/path/to/opencv-4.10.0 \
   STEREO_VISION_DIR=../stereo_vision-precision \
   bash packaging/build_windows_native.sh
   ```

2. 使用 Windows x64 Python 3.12，在同一项目根目录中执行以下命令。若在不同电脑上构建，先将完整的 `build/win64/runtime` 一并复制到项目对应位置。

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File .\build_windows.ps1
   .\.venv-build\Scripts\python.exe .\packaging\smoke_windows.py
   ```

3. 上面的命令默认生成不含标定的通用包。若要内置当前有效标定，在构建命令后加 `-WithCalibration`。若标定样本与打包机分开，先在标定仓库运行 `python packaging/prepare_rig.py`，只复制生成的 `build/win64/rig.json` 到 Windows 构建仓库的对应位置。运行 PyInstaller 后执行 `.\.venv-build\Scripts\python.exe packaging\post_build.py --with-calibration`。请核对标定对应的相机和分辨率。

4. 验收脚本会解压到含中文及空格的临时目录，关闭自动连接，用合成数据验证六种算法、浮点点云、标定和导出。验收通过后分发 `dist/StereoCalibration-Windows-x64.zip`。仅转发原始压缩包，运行后的 `data` 目录含本机数据。

## 使用步骤

1. 在左侧选择左/右相机设备、分辨率与棋盘格参数（**内角点**行列数，不是方格数；例如 10×7 方格对应 9×6 内角点），方格边长必须与实际打印尺寸一致。
2. 点击“应用设置并连接”，等待两侧画面出现并检测到棋盘格。
3. 手持棋盘格在左右画面中呈现不同位置、距离（近/远）和倾角（左右倾、上下倾、旋转），点击“采集图像”或开启“自动采集”。建议采集 10~15 对以上。
4. 点击“开始标定”，查看单目/双目 RMS、基线、逐对误差与警告；可删除大误差样本后重新标定。
5. 在“立体校正预览”中选择样本、拖动 alpha 检查极线和视差。
6. 导出完整结果 JSON、OpenCV YAML，或供 stereo_vision 使用的 ZIP。

## 导出给 stereo_vision

点击“导出 stereo_vision ZIP”或访问 `/api/calibration/export?format=stereo_vision`。解压后将两份 JSON 放在同一目录。输入与标定分辨率、左右顺序一致的未校正图像。

```bash
stereo_cli left.png right.png stereo_config.json --out-dir results --no-cloud
```

- `stereo.json` 使用 OpenCV FileStorage 矩阵，包含 M1、D1、M2、D2、R、T 及校正矩阵，长度单位为米。C++ 可调用 `pipeline.set_calibration_files("stereo.json")`。
- `stereo_config.json` 是 CLI 的基础运行配置，未指定匹配后端时使用 stereo_vision 默认的 SGBM。导出文件不包含成像页的 accuracy 预设或匹配前 ISP。已有配置可将 `calibration.stereo_yml` 指向 `stereo.json`，原始双目输入需开启 `rectify.enabled`。CLI 会相对配置文件解析路径。
- 默认从零视差开始搜索，范围取图像宽度的一半并受补边尺寸限制，向下取整到 16 的倍数。若改用 `working_depth_m` 自动推算搜索范围，请将 `num_disparities` 设为 0，并根据实际工作距离设置近远界限。
- 普通 JSON 和 YAML 保留本工具的原始字段与毫米单位。

## 双目成像

第一次接触双目测距，可以先读《从左右图到三维点云》。[离线交互版](./docs/stereo-matching-guide.html) 可用浏览器打开，拖动基线和距离、手算匹配代价，并在同一像素上比较六种算法。[PDF 版](./docs/stereo-matching-guide.pdf) 适合打印，第 15–16 页是同一组合成图的实测对照。

在本仓库根目录构建成像库。需要 CMake 3.16 或更高版本、支持 C++17 的编译器、OpenCV 4 开发包（Ubuntu 可安装 `libopencv-dev`）及同级目录的 `stereo_vision` 源码。单独使用标定页无需编译此库。

```bash
cmake -S native -B build/imaging -DCMAKE_BUILD_TYPE=Release
cmake --build build/imaging --config Release -j 6
```

若源码在其他位置，给第一条命令追加 `-DSTEREO_VISION_DIR=/path/to/stereo_vision`。服务默认从 `build/imaging` 加载共享库，Windows 也查找其 `Release` 子目录。源码版可用环境变量 `STEREO_IMAGING_LIB` 指定库的绝对路径，免安装版固定使用自带的 `_internal/stereo_imaging.dll`。更新算子后请重新编译并重启服务。

1. 完成双目标定并关闭自动采集，打开 [双目成像](http://localhost:8000/#imaging)。页面直接使用当前有效的标定结果，样本或棋盘格参数变化后需重新标定。
2. 保持相机安装位置、左右顺序和输入分辨率与标定时一致，点击“应用设置并连接”。也可在“图像来源”中选择已有样本离线查看。实时场景无需棋盘格，左右相机按软件时间戳配对。
3. 默认使用 Stereo · accuracy、320 px 输出。可切换到 SGBM · 实时优先提高刷新率，或选择 SGBM · 细节优先（HH）观察细小结构。源码版配置好模型后也能选择 FFS。各档均支持 320 和 640 px，共用 stereo_vision 的极线校正、深度计算和点云生成。点云默认显示为浅灰色。勾选点云上方的“映射 RGB 颜色”后，点云使用同帧校正后的参考彩色图着色，跟随预览 ISP 设置。暂停时也能切换，导出的 PLY 始终保留 RGB 颜色。
4. 深度图中指针所在位置显示沿光轴的 Z 值。黑色表示无有效匹配或超出显示范围。深度色标、点云显示和 PLY 导出的默认距离范围为 0.10～1.00 m。手动调整后，切换匹配算法会保留当前范围。实际可用范围取决于焦距、基线、视差搜索范围及纹理。
5. 左键拖动旋转点云，右键拖动或按住 Shift 左键拖动平移，滚轮围绕指针缩放。双击可见点设定旋转中心。“适应窗口”（点云获得焦点后按 Z）保留当前角度并显示全部有效点，“重置视角”恢复初始方向和比例。使用“点大小”滑块、Ctrl 加滚轮或点云获得焦点后的 + / − 键调整显示大小（1–12 px），浏览器会记住设置。点大小和视角不影响 PLY。“暂停”冻结画面，仍保持相机连接。导出的二进制 PLY 保存范围内的有效点，坐标以校正后的参考相机为原点，X 向右、Y 向下、Z 向前，单位为米，颜色为 8 位 RGB。

默认以标定中的左相机为参考。若水平双目的标定顺序导致负视差，成像页会同时调换匹配输入和两路内参、畸变系数，反向变换外参并重算校正矩阵。此时彩色图和点云以标定中的右相机为参考，页面显示“已自动换序并校正”。实时画面和已保存样本均适用。请保持设备与标定时顺序一致。原始标定、相机设置和导出顺序保持不变。外部 stereo_vision ZIP 仍要求原顺序产生水平正视差。

默认参数保存在 `app/static/d405_oven3.json`，来自 stereo_vision 提交 `91bcd5c` 的 `workspace/d405_oven3_6scenes/eval/stereo_config_adapted.json`。通过 `sv::config_load` 合并基础参数和 accuracy 覆盖项。工作距离 0.10–1.00 m，深度保留范围 0.10–6.50 m。页面色标自动跟随最近和最远距离，所有匹配档位均使用这一规则。当前相机仍使用自身标定和极线校正，由 `sv::config_resolve_window` 根据校正焦距与基线计算搜索窗口。匹配内存上限设为 256 MiB 以支持较大基线。

### Census · 五路径

在「双目成像 → 立体匹配」中选择此档。它在 CPU 上独立实现五路径 Census、亚像素细化、左右检查与光度校验，使用当前相机的标定。默认将视差量化到 1/32 px，点云保持浮点坐标。算法参数和匹配前 ISP 可单独重置。此档以 D405 原生深度为对照，无法复现闭源 D4 芯片的完整算法。原 Stereo · accuracy 默认档保持不变。

见 [实现说明与逐场景实测](./docs/census-d405.md)。重新编译成像库并重启后，`/api/status` 中 `census5_available` 为真时显示这个选项。API 使用 `matcher=census5`。

对比 D405、Stereo · accuracy 与 Census 的六组同帧结果，可打开 [旋转点云与深度对比网页](./docs/census-6scenes/report_visual.html)、[八页 PDF](./docs/census-6scenes/report.pdf) 或 [评测方法与数据下载](./docs/census-6scenes/REPORT.md)。网页使用同目录的 `assets` 和 `eval`，离线分享请复制整个 `docs/census-6scenes` 目录。

### Stereo + SGBM · 多尺度精度优先

在「双目成像 → 立体匹配」中选择此档。固定相机和物体后，建议先用 640 px 观察边缘和测量细节，预览时可切换到 320 px。页面未手动选过宽度时，切换到此档会选用 640 px。计算在 CPU 上完成，沿用工作台内的原生库，无需模型。更新后按上文重编译并重启，服务的 `stereo_precision_available` 为真时显示此选项。

- 「优化极线校正」首次使用会读取当前标定采用的原始图像，重新检测角点，尝试约束切向畸变并拟合三阶径向畸变。仅当基线、内参、镜头模型通过检查，且棋盘误差与棋盘外特征的垂直偏差均改善时，才在该档使用新参数。原图不足或缺少可靠的背景特征时使用原标定。首帧可能多等几秒，之后复用结果。
- 状态栏显示实际基线，以及采用优化校正时背景特征的垂直偏差中位数，统一折算到 640 px 宽。校正后的视场、坐标系和有效基线估计可能变化。当前档的 XYZ、RGB 和 PLY 使用同一套校正，磁盘标定和标定页导出保持原值。需要与原始标定对照时关闭「优化极线校正」。
- 原生 Stereo 以 accuracy 参数计算参考视差，另一路 SGBM 在最高 1.5 倍宽的网格上做双向匹配。匹配前 ISP 只为 SGBM 启用 CLAHE。匹配块、P1、P2 和唯一性控制 SGBM 分支。自动搜索保留远背景参与竞争，再按工作距离筛选结果。手动视差范围以输出图的像素为单位。
- 局部平面拟合和亚像素细化使用同一投影下的密集采样。左右一致性、局部相关性、邻近视差的区分度和两种算法的一致性决定是否保留深度。提高「联合得分下限」会减少可疑匹配，也可能丢失弱纹理细节。若独立的小物体被过滤，可减小「孤立区域」面积，设为 0 可关闭这一步。时域融合仅作用于检测到左右画面均稳定且当前帧与上帧深度一致的像素，当前帧无效时不沿用旧深度。
- API 使用 `matcher=stereo_precision`。实时请求传入前一帧的 `X-Frame` 作为 `previous`。响应头 `X-Geometry-Refined`、`X-Baseline-Mm` 和 `X-Temporal` 分别表示是否采用优化校正、有效基线和是否使用历史帧。重新标定、切换算法、改变参数或中断序列后，重新开始融合。

640 px 档的桌面加速使用独立工作目录 `../stereo_vision-precision`，本地分支为 `experiment/precision-avx2`。在已有该目录和改动的机器上直接重新编译即可。

```bash
cmake -S native -B build/imaging -DCMAKE_BUILD_TYPE=Release -DSTEREO_VISION_DIR="$PWD/../stereo_vision-precision"
cmake --build build/imaging --parallel 5
.venv/bin/python tools/benchmark_precision.py --samples 0 --runs 1 > build/imaging/bench.json
```

在新环境中，先用下面两行创建独立目录并应用随本仓库保存的补丁。若需要一并保留 RGB 近距档，可将基准提交换成含该档的 `2b6d5e0`。已有优化目录时跳过这两行。

```bash
git -C ../stereo_vision worktree add --detach ../stereo_vision-precision 91bcd5c
git -C ../stereo_vision-precision apply "$PWD/native/precision_avx2.patch"
```

原生 Stereo 在 CPU 和参数满足条件时使用 AVX2。Linux x86-64 上用 OpenCV 4.6 构建原生库、Python OpenCV 为 5.1 时，反向 3WAY 匹配可与正向并行。缺少相应能力时沿用普通实现。可给计时脚本加 `--compare 旧版结果.json`，在相同标定、样本与宽度下逐帧比较 XYZ 和 RGB。第一次校正与预热单独计时。

Luckfox Pico Max 的单帧和连续帧程序、交叉编译、使用方式和实测数据见 [板端说明](native/pico/README.md)。轻量版在板端单独运行，网页精度档继续使用完整算法。

可离线复核两档，命令输出 CSV。间距评测使用当前标定样本的已知格距。实物评测需已解压的 Middlebury trainingH 数据，使用共同的 0–159 px 搜索区间，以非遮挡真值比较视差。前者是标定内复核，后者是外部图片测试，均不能代替在实际工作距离测量已知位置的物体。

```bash
.venv/bin/python tools/evaluate_spacing.py --width 640
.venv/bin/python tools/evaluate_stereo.py --data /path/to/trainingH
```

### 调整算法参数

在「成像设置」中选择「立体匹配」，展开「算法参数」。选择选项或修改数值后按 Enter、Tab 或移开焦点，工作台会用新参数重算。建议先选一个已保存样本，固定输入后观察深度和有效点数。暂停实时画面时，参数会在继续成像后生效。

每种算法独立保留当前标签页内的改动。点击「默认参数」恢复当前算法的参数和匹配前 ISP，保留相机、标定、输出宽度、显示距离及其他算法的设置。刷新页面后各档回到预设。匹配距离决定自动搜索范围，深度过滤用于生成点云前的深度裁剪，最近和最远显示距离仅控制色标、显示及导出。

- Stereo · accuracy 使用精度评测时的参数，包含 5 条聚合路径、5×5 窗口、P1 为 32、P2 为 512。匹配前 ISP 默认关闭。复核原评测时选用 640 px 输出宽度和已校正的原始红外图。
- SGBM 的两档各自使用下表的预设，面板中的 P1、P2 是系数，实际惩罚值按匹配块边长的平方换算。近距 RGB 支持调整视差范围、深度过滤及实时融合。原精度评测仅使用 Stereo，其他算法分别使用各自的预设。
- `GET /api/imaging/parameters` 返回各档的分组、字段范围和默认值。请求 `/api/imaging/frame` 时可通过 `params` 查询参数传入 URL 编码的 JSON 对象，例如 `{"p1":24,"p2":320}`。每次请求从当前算法的预设应用差异值，省略 `params` 即恢复预设。调整参数不修改磁盘配置。

近距 RGB 和两档 SGBM 的“匹配前 ISP”默认开启。图像经过极线校正后，匹配器单独取左右灰度副本，在有效区域估计亮度，限制高光的影响，对左右增益做相反方向的小幅调整。两侧使用相同的双边滤波和自适应 Gamma 曲线。Stereo、近距 RGB 和 SGBM 细节档会做轻度局部对比度增强。SGBM 实时档沿用自身的 CLAHE。这个开关不影响保存的样本、标定、参考彩色图和点云颜色来源。相同输入在不同场景下的有效点数可能增加或减少，点数增加也不代表测距更准。

选择 Stereo · accuracy 并关闭“匹配前 ISP”可沿用六场景评测的匹配输入处理方式。API 对应 `/api/imaging/frame?matcher=stereo&match_isp=false`，响应头 `X-Match-ISP` 返回 `on` 或 `off`。原评测用已校正的红外图，当前相机用自身标定校正彩色图，实际视差窗口会随基线、焦距和输出尺寸变化。

点云从原生库到浏览器和 PLY 导出均保留以米为单位的 Float32 坐标。深度图悬停读数显示到小数点后四位，显示位数不代表测量精度。升级后需重新编译成像库、重启服务并刷新页面。

如需自行解析 `/api/imaging/frame`，请检查响应头 `X-XYZ-Format` 为 `float32-le-m`。令 N 为 `X-Width` 与 `X-Height` 的乘积。响应的前 12N 字节为逐像素的小端 Float32 XYZ 三元组，无效点为 (0, 0, 0)。其余 3N 字节为同序的 8 位 RGB 三元组。旧版整毫米格式的客户端需要更新读取类型、单位和 RGB 偏移量。

编译后运行 `python -m pytest tests/test_imaging.py` 可用已知视差的合成平面验证深度、亚毫米坐标保留和 RGB 对齐。未编译时，依赖原生库的测试会跳过。

### FFS（Fast-FoundationStereo，仅源码版可选）

在「双目成像 → 立体匹配」选择 FFS。支持实时双相机与已保存样本。工作台先按当前标定校正、必要时自动交换左右目，再把校正后的两张 RGB 图传入模型。视差恢复到输出尺寸的像素单位后，剔除落在重叠区外的匹配，再按同一份校正几何计算米制 XYZ。全程使用内存传输，点云颜色和 PLY 导出沿用原有流程。

- 预设采用 [NVlabs 官方示例](https://github.com/NVlabs/Fast-FoundationStereo) 的 `23-36-37` 检查点，8 次迭代，最大视差 192 px，推理比例 1。匹配前 ISP 默认关闭，开启后会改用增强灰度图。深度过滤默认为 0.10–6.50 m。点击「默认参数」可恢复。
- 首帧加载模型，之后复用同一个推理进程。成像设置右上角显示实际使用的 CUDA 或 CPU。混合精度只在 CUDA 上启用。显存不足时可开启低内存模式，或调低输出宽度、推理比例和最大视差。
- 最大视差以模型输入尺寸为准。推理比例设为 0.5 时，模型输入宽度减半，等效的全尺寸视差范围扩大一倍。CPU 上可先试 320 px、0.5 倍推理、3 次迭代、最大视差 96 px，再提高分辨率查看细节。稠密模型也可能推断出错误的深度，测量前请用已知尺寸与距离验证。
- 本次接入的源码和研究权重仅供研究评估。使用范围见 [上游许可第 3.3 节](https://github.com/NVlabs/Fast-FoundationStereo/blob/476f4249561f7c79ca707326954f9255643412a6/LICENSE.txt) 与 [模型说明](https://github.com/NVlabs/Fast-FoundationStereo/blob/476f4249561f7c79ca707326954f9255643412a6/model_card.md)。本项目不分发上游源码和模型。

#### 独立推理环境

先按本节开头的命令重新编译原生成像库。准备可信的官方仓库和对应的 `weights/23-36-37/model_best_bp2_serialize.pth`，本机验证的源码版本为 `476f4249561f7c79ca707326954f9255643412a6`。该权重是序列化模型，工作进程加载前会核对 SHA256，只接受已验证的文件。下面以 Linux / WSL、Python 3.12、支持 CUDA 12.8 的 NVIDIA 驱动为例，在工作台仓库根目录执行。

```bash
uv venv --python 3.12 build/ffs-venv
uv pip install --python build/ffs-venv/bin/python --index https://download.pytorch.org/whl/cu128 --default-index https://pypi.org/simple -r requirements-ffs.txt
export FFS_ROOT=/path/to/Fast-FoundationStereo
export FFS_WEIGHTS="$FFS_ROOT/weights/23-36-37/model_best_bp2_serialize.pth"
.venv/bin/python run.py --port 8000
```

已有环境时可用 `FFS_PYTHON` 指定独立解释器的绝对路径，若已设置 `build/ffs-active` 目录链接，工作台会优先使用它指向的环境，否则使用 `build/ffs-venv`。仅需 CPU 时可在独立环境安装 PyTorch 2.6.0 和 torchvision 0.21.0 的 CPU 版，其余依赖版本沿用 `requirements-ffs.txt`。设备由 `FFS_DEVICE=auto` 自动选择，也可以指定 `cpu` 或 `cuda`。变更环境变量后重启服务并刷新页面。未配置模型时其他算法可独立使用。

未指定源码和权重路径时，工作台会查找同级目录下的 `MiddEval3-SDK-1.6/MiddEval3/alg-FastFoundationStereo/upstream` 与 `fastfoundationstereo/models/23-36-37/model_best_bp2_serialize.pth`，也支持上述评测目录下的 `model/23-36-37/`。可检查 `/api/status` 的 `fastfoundationstereo_available`，请求示例为 `/api/imaging/frame?matcher=fastfoundationstereo&sample_id=s0001&width=640`。响应头 `X-Inference-Device` 表示实际设备。缺少依赖、推理失败或显存不足会返回 503。配置完成后运行 `python -m pytest tests/test_imaging.py -k ffs` 可验证真实模型在不同推理比例下的深度尺度。

### SGBM 细节优先（HH）

`stereo_vision` 的 SGBM 预设有 `minimal`、`fast`、`balanced` 和 `detail`。`accuracy` 属于自研 Stereo 后端。双目成像页提供两个 SGBM 选项。

| 选项 | API 的 matcher | 聚合方式 | 匹配块 | P1 / P2 | 视差搜索 |
|---|---|---|---|---|---|
| 实时优先 | `sgbm` | 3WAY | 5×5 | 200 / 6400 | 从 0 开始，按图像尺寸确定范围 |
| 细节优先 | `sgbm_detail` | 八方向 HH | 3×3 | 72 / 576 | 用标定和 0.10–1.00 m 工作区间自动计算 |

`app/static/sgbm_detail.json` 取自 `stereo_vision` 提交 `91bcd5c` 的 `test_package/resources/sgbm_config.json`，选用 `profiles.detail` 并将工作区间适配到当前项目。相机参数始终来自当前标定。该档保留原配置的左右一致性检查和斑点过滤，匹配器内部不开 CLAHE。关闭“匹配前 ISP”可使用原始校正图作为输入。HH 计算耗时和内存占用较高，精度和覆盖率随场景变化。

按本节开头的命令重新编译 native 模块并重启服务后，`/api/status` 中的 `sgbm_detail_available` 应为 `true`。旧成像库会隐藏这个选项，直接请求该档返回 503。原版和近距实验分支都支持该档。

### 近距 RGB

该选项针对约 41 mm 基线的两颗彩色相机，适合固定机位与静止目标。算法位于 `stereo_vision` 的本地分支 `experiment/rgb41-near`。已有独立工作目录 `../stereo_vision-rgb41` 时，在本仓库根目录执行以下命令。

```bash
cmake -S native -B build/imaging -DCMAKE_BUILD_TYPE=Release -DSTEREO_VISION_DIR="$PWD/../stereo_vision-rgb41"
cmake --build build/imaging --config Release --parallel 5
.venv/bin/python run.py --port 8000
```

在“双目成像 → 立体匹配”中选择“近距 RGB”。建议先用 640 px 检查细节，再用 320 px 查看较高帧率。默认选项仍为 Stereo · accuracy。将上面的目录改为 `$PWD/../stereo_vision` 重新构建并重启即可恢复原版库，界面会自动隐藏此选项。

近距 RGB 在校正后进行局部对比度归一化、双向匹配、局部视差平面拟合与光度校验。局部平面拟合能补齐部分空洞，剩余空洞只有在半分辨率匹配一致且附近没有冲突时才会补点。遮挡边缘、反光和细小结构可能出现错配。实时模式下会融合连续帧的相近视差，左右画面局部稳定时，遇到缺测或视差突变时，已连续确认的点最多保留两帧。单张样本独立计算。API 使用 `matcher=rgb_near`，实时请求应传入前一帧的 `X-Frame` 作为 `previous`。响应头 `X-Temporal` 表示是否启用历史帧，`X-Matcher` 返回算法名称。

## 预览帧率与采集分辨率

- **采集帧率**表示每路相机被工作台接收的帧率。**预览帧率**按最近一秒服务端生成的不同预览帧计算。浏览器解码和绘制也会影响看到的流畅度。
- 标定页按需读取每路最新帧，预览图最长边为 960 像素。多个浏览器共用同一帧的编码结果。切到双目成像页或隐藏标签页时，该页面会暂停标定预览。
- 左右棋盘格检测在后台并行运行，每秒最多处理 10 组。移动棋盘时，过期或与当前画面不符的角点标记会暂时隐藏。采集前请保持棋盘静止，等两侧都识别到完整棋盘。
- 页面显示的分辨率是相机原图分辨率。手动和自动采集都保存通过检测和时间差检查的原始图像，预览缩放不会改变样本尺寸。

## 低照度预览

实时预览下方的“ISP 增强”默认开启，左右共用参数，松开滑块后自动保存并生效。暗部提亮使用 Gamma 曲线，1.0 为原亮度，默认 2.0。局部对比度控制 CLAHE 混合比例，默认 25%。降噪在提亮之前对亮度做双边滤波，对色度做高斯滤波。

预览 ISP 影响实时预览、样本缩略图和大图，以及双目成像页的左目彩色图与点云着色。关闭开关即可对比原始亮度。保存的 PNG、棋盘格检测与标定始终使用原始帧。若原图中棋盘格已无法辨认，建议增加照明。

## WSL 下的 Windows 直连双相机

在左右设备下拉框中选择两台不同的 Windows 相机。页面会查询两台设备共同报告的采集格式、分辨率和帧率。默认使用 MJPEG 和自动驱动帧率。调整左右顺序或采集模式后，点击“应用设置并连接”。更改分辨率后请重新核对标定和视场。

程序从 WSL 的 PATH 查找 `ffmpeg.exe`，也可在数据目录的 `windows_ffmpeg.txt` 写入可执行文件的绝对路径（例如 `/mnt/d/ffmpeg/bin/ffmpeg.exe`）。驱动帧率用于向 DirectShow 请求设备输出帧率，接收上限用于软件抽帧，时间差取自软件接收时间。实际帧率见预览。切换 YUY2 后程序会等待两路出帧，若 5 秒内未就绪，会提示失败并尝试恢复原有的 MJPEG 连接。

### 调节相机硬件参数

在双目标定或双目成像页，等待两路相机就绪，点击相机卡片上方的“硬件参数”。程序通过 Windows PowerShell 和 DirectShow 查询当前采集使用的设备路径，按左右相机的实际能力显示可调项。调整相机硬件会影响后续采集的原图、角点检测和实时测深，已经保存的图像不会改变。

- 默认勾选“左右联调”。修改一侧时，另一侧相同规格的参数会跟随。取消勾选可单独调整。联调只同步设置，自动曝光和自动白平衡仍由两台相机分别控制。需要固定值时，请取消对应的“自动”。
- 可以拖动滑块或输入数值。“应用到相机”只写入改动项并回读实际值，无需重连。“撤销修改”放弃尚未写入的改动。“载入默认值”将两侧手动项填为驱动给出的默认数值，保留自动模式，点击应用后才写入。
- “重新读取”可以核对当前驱动值。相机拔插或重连后会重新读取，程序不会自动覆盖新连接上的驱动设置。若调节对焦、变焦或相机姿态，请重新标定。

## 平台说明：Windows 与 WSL

后端必须运行在**能直接访问相机的那台系统**上：

- **Windows 免安装版**使用自带的 DirectShow 采集组件，可区分同名相机，读取共同采集模式并调节驱动参数。
- **Windows 源码版**直接运行 `python run.py`，采集使用 DirectShow 后端。设备下拉列表固定列出 `Camera 0`~`Camera 5` 六个候选索引（DirectShow 按索引打开，OpenCV 不提供设备名枚举）；通过 PnP 读取到的相机真实名称（如 `icspring camera`）仅显示在设备区域提示和 `diagnostics.pnp_cameras` 中，顺序与索引不保证一致。请分别选择左右设备并**以实时预览画面为准**确认哪一个索引对应左/右相机，不要因为没有显示出相机名称就认为设备未被识别。
- **WSL2** 使用 Windows 端的 DirectShow 相机。设备下拉框只列出 Windows 端枚举到的相机。虚拟双目演示可通过启动参数 `--demo` 使用。
- **Linux 原生**：相机需出现在 `/dev/video*` 中（`lsusb`、`v4l2-ctl --list-devices` 可检查），当前用户需属于 `video` 组，内核需加载 `uvcvideo`。

排查设备时可直接运行（不启动服务）：

```bash
python run.py --list-devices
```

输出包含可用相机列表 `devices` 和环境诊断信息 `diagnostics`。

## 标定模型与误差说明

- 坐标系：棋盘格坐标系原点在左上角第一个内角点，Z=0 平面，单位为 mm（方格边长）。
- 单目误差：`calibrateCamera` 返回的重投影 RMS（像素）；逐对单目误差由该相机标定位姿重投影计算。
- 双目误差：`stereoCalibrate` 返回的双目重投影 RMS（像素，左右目合并统计）；逐对双目误差优先使用 `stereoCalibrate` 的 `perViewErrors`，值为左右目合并的每视角 RMS。
- 外参约定：`R`、`T` 将左相机坐标系下的点变换到右相机坐标系（`X_right = R·X_left + T`）；`T` 的模长为基线长度。常规摆放（左相机在左、右相机在右）时 `T` 的 X 分量为负；若为正会给出警告，提示检查左右相机顺序。
- 极线检查：校正前用最终基础矩阵 F 计算 Sampson 距离（像素）；校正后用 `undistortPoints` + `stereoRectify` 的 `R1/R2/P1/P2` 计算对应角点的 |Δy|（像素）。一般 <0.5 px 可认为对齐良好（alpha=0 时仍有少量残余畸变/标定误差属正常）。
- 降级提示：有效样本 <3 对报错；3~9 对提示样本偏少；距离变化 <12%、倾角变化 <8°、5×4 网格覆盖率 <40% 提示姿态单一；逐对双目误差 > max(1.0, 2×中位数) 提示异常样本；左右角点对应 Sampson 距离中位数 >3 px 提示对应关系可疑。

## 目录结构

```
run.py                  启动入口
app/
  server.py             FastAPI 路由、MJPEG 流与静态资源
  session.py            会话管理：相机连接、实时检测线程、采集、标定任务、结果状态
  windows_devices.py    Windows 设备枚举与平台检测
  windows_camera.py     DirectShow 双目取流
  camera.py             USB 相机采集线程、设备枚举、虚拟双目帧源
  checkerboard.py       棋盘格检测、亚像素细化、角点重排、可视化
  calibration.py        单目/双目标定、角点顺序对齐、误差分析、立体校正、导出
  samples.py            样本（配对图像）持久化与缩略图
  config.py             配置校验与持久化
  synthetic.py          合成棋盘格渲染与虚拟双目真值模型
  static/               Web UI（index.html / style.css / app.js）
tests/                  pytest 测试（合成数据 + API + 会话流程）
```

## 测试

```bash
python -m pytest
```

测试全部基于合成棋盘格图像（15 对带噪声的虚拟双目样本）、FastAPI TestClient 与会话流程：
角点检测精度、角点顺序对齐（人为打乱 180°/翻转）、固定内参与联合优化标定的精度和真值对比、样本跳过与异常样本告警、立体校正极线与视差、JSON/YAML 导出与 OpenCV 回读、配置校验、相机连接/断开/失败、自动采集、标定过期状态、所有 REST 接口与 MJPEG 流。

## 未验证事项 / 使用限制

- Windows 源码版下相机索引与 PnP 名称的顺序可能不完全一致，请分别选择左右设备并确认预览画面。
- 左右相机为软件时间戳配对（非硬件触发同步）。静态棋盘格下帧时间差阈值（默认 80 ms）足够；运动较快时请提高帧率、降低分辨率或保持棋盘格静止，避免左右帧姿态不一致导致重投影误差变大。
- 未实现自动删除最差样本（给出提示，由用户手动删除）；未实现焦距/畸变先验约束。
- Windows 免安装版已实测两台 USB 相机的自动连接、Chrome 双路预览、硬件参数读取，并用合成图验证标定及六种算法的深度与点云输出。macOS 环境尚未验证。
