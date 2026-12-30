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

## Windows 免安装版

在 WSL 安装 Make、curl 和 MinGW-w64 x86_64 工具链，用 `bash packaging/build_windows_native.sh` 准备独立的 FFmpeg 采集程序。然后在 Windows 用 Python 3.10+ 运行 `build_windows.bat`。使用 `powershell -ExecutionPolicy Bypass -File build_windows.ps1 -WithCalibration` 可带上当前固定组件的标定参数。打包后执行 `.venv-build\Scripts\python.exe packaging\smoke_windows.py` 验证采集样本、标定和导出。

## 单设备双目相机

维特 WIT Stereo Camera V1.2 等左右拼接相机在 Windows 中显示为一个视频设备。在 WSL 或 Windows 免安装版中，选择「单设备双目（左右拼接）」和对应的 PC Camera。建议先用 MJPEG、30 fps、单目 1280 × 720。此时实际采集 2560 × 720，程序从中央拆成左右两幅原图，检测、保存和导出的尺寸均按单目计算。界面上的时间差为同一合帧的接收时间差，无法据此测量两颗传感器的曝光时差。

点击「应用设置并连接」后，样本和结果按设备路径与单目分辨率保存在 `data/sbs/<设备标识>/<单目尺寸>/` 下。更换 USB 口可能改变设备路径。两台独立相机仍使用原来的样本和结果目录。新相机需重新采集棋盘格并标定。完成后导出完整 JSON、断开标定页，在成像页选择相同的采集方式与设备，再导入 JSON。

## 使用步骤

1. 在标定页左侧选择采集方式、相机设备和分辨率，填写棋盘格**内角点**行列数与实际方格边长。10×7 个方格对应 9×6 个内角点。
2. 点击“应用设置并连接”，等待两侧画面出现并检测到棋盘格。
3. 手持棋盘格在左右画面中呈现不同位置、距离（近/远）和倾角（左右倾、上下倾、旋转），点击“采集图像”或开启“自动采集”。建议采集 10~15 对以上。
4. 点击“开始标定”，查看单目/双目 RMS、基线、逐对误差与警告；可删除大误差样本后重新标定。
5. 在“立体校正预览”中选择样本、拖动 alpha 检查极线和视差。
6. 导出完整结果 JSON、OpenCV YAML，或供 stereo_vision 使用的 ZIP。

## 导出给 stereo_vision

独立的成像页面位于 stereo_vision 仓库的 `web_ui/`。优先用「导出 JSON」保存标定结果，再在成像页导入。重新标定后要再次导入。也可从成像仓库的 `web_ui` 目录运行 `.venv/bin/python run.py --calibration ../../stereo_calibration/data/results/calibration_latest.json`，启动时读取最新标定。两边保持标定时的相机顺序，正负视差由成像端处理。同一对相机在切换应用前先断开。

若要在命令行使用正视差的标定，点击“导出 stereo_vision ZIP”或访问 `/api/calibration/export?format=stereo_vision`。解压后将两份 JSON 放在同一目录。输入与标定分辨率、左右顺序一致的未校正图像。

```bash
stereo_cli left.png right.png stereo_config.json --out-dir results --no-cloud
```

- `stereo.json` 使用 OpenCV FileStorage 矩阵，包含 M1、D1、M2、D2、R、T 及校正矩阵，长度单位为米。C++ 可调用 `pipeline.set_calibration_files("stereo.json")`。
- 普通 JSON 和 YAML 保留本工具的原始字段与毫米单位。

## 预览帧率与采集分辨率

- **采集帧率**表示每路相机被工作台接收的帧率。**预览帧率**按最近一秒服务端生成的不同预览帧计算。浏览器解码和绘制也会影响看到的流畅度。
- 标定页按需读取每路最新帧，预览图最长边为 960 像素。多个浏览器共用同一帧的编码结果。隐藏标签页时，该页面会暂停标定预览。
- 左右棋盘格检测在后台并行运行，每秒最多处理 10 组。移动棋盘时，过期或与当前画面不符的角点标记会暂时隐藏。采集前请保持棋盘静止，等两侧都识别到完整棋盘。
- 页面显示的分辨率是相机原图分辨率。手动和自动采集都保存通过检测和时间差检查的原始图像，预览缩放不会改变样本尺寸。

## 低照度预览

实时预览下方的“ISP 增强”默认开启，左右共用参数，松开滑块后自动保存并生效。暗部提亮使用 Gamma 曲线，1.0 为原亮度，默认 2.0。局部对比度控制 CLAHE 混合比例，默认 25%。降噪在提亮之前对亮度做双边滤波，对色度做高斯滤波。

预览 ISP 影响实时预览、样本缩略图和大图。关闭开关即可对比原始亮度。保存的 PNG、棋盘格检测与标定始终使用原始帧。若原图中棋盘格已无法辨认，建议增加照明。

## WSL 下的 Windows 直连双相机

在左右设备下拉框中选择两台不同的 Windows 相机。页面会查询两台设备共同报告的采集格式、分辨率和帧率。默认使用 MJPEG 和自动驱动帧率。调整左右顺序或采集模式后，点击“应用设置并连接”。更改分辨率后请重新核对标定和视场。

程序从 WSL 的 PATH 查找 `ffmpeg.exe`，也可在数据目录的 `windows_ffmpeg.txt` 写入可执行文件的绝对路径（例如 `/mnt/d/ffmpeg/bin/ffmpeg.exe`）。驱动帧率用于向 DirectShow 请求设备输出帧率，接收上限用于软件抽帧，时间差取自软件接收时间。实际帧率见预览。切换 YUY2 后程序会等待两路出帧，若 5 秒内未就绪，会提示失败并尝试恢复原有的 MJPEG 连接。

Windows 免安装版和 WSL 直连在 MJPEG 解码时会丢弃检测到的截断、解码异常和尺寸不符的帧。这些帧不会送入预览或标定。相机设置区会分别显示左右坏帧累计数，手动重连后清零。计数不包含按接收上限跳过的帧，也无法统计驱动未交付的帧或解码器无法识别的损坏。若计数持续增长，建议把两路接到不同的 USB 根端口，交换线材和端口检查异常跟随哪一路。

### 调节相机硬件参数

等待两路相机就绪，点击相机卡片上方的“硬件参数”。程序通过 Windows PowerShell 和 DirectShow 查询当前采集使用的设备路径，按左右相机的实际能力显示可调项。调整相机硬件会影响后续采集的原图与角点检测，已经保存的图像不会改变。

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
  static/               标定 Web UI（index.html / style.css / app.js / driver.js）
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
- Windows 免安装版的验收脚本检查标定与导出。macOS 环境尚未验证。
