# 双目相机标定工作台

基于 OpenCV 的双目相机标定工具，配套 Web UI 上位机。支持连接左右 USB 相机（V4L2 / DirectShow / AVFoundation）、实时预览与棋盘格亚像素角点检测、左右同步采集样本、单目与双目标定、逐对误差展示、立体校正预览与极线检查，以及 JSON / OpenCV YAML 参数导出。

内置“虚拟相机”，无需硬件即可演示和测试完整流程。

## 功能

- **相机连接**：自动枚举本机 USB 相机（Linux 下读取 `/dev/video*`，Windows 下 VideoCapture 索引 0~5），可分别选择左右设备、分辨率与帧率；独立采集线程、掉线自动重连、设备占用/打开失败原因上报、实际分辨率与请求不一致时提示。
- **实时预览与检测**：两路 MJPEG 实时流叠加角点、网格连线、起点标记与状态面板；同步显示角点数量、检测耗时、帧率、左右帧时间差。角点使用 `findChessboardCorners` + `cornerSubPix`（失败时回退 `findChessboardCornersSB` 亚像素检测），大分辨率图像先缩放检测再映射回原图坐标。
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

仓库提供 PyInstaller 配置 [stereo_calibration.spec](./stereo_calibration.spec)，已构建好的成品为 `release/StereoCalibration-Windows-x64.zip`（约 80 MB），解压后双击 `StereoCalibration.exe` 即可运行：程序自带 Python 运行时与全部依赖，默认监听 `127.0.0.1:8000`（被占用时自动换用 8001~8009 中的空闲端口），自动打开浏览器；数据保存在 exe 同级 `data` 目录（不可写时退回 `%LOCALAPPDATA%\StereoCalibration\data`）。关闭黑色命令行窗口即停止服务。包内附 `使用说明.txt`。

在 Windows 上重新打包（需本机已安装 Python 3.10+）：

```powershell
# 仓库根目录执行，或直接双击 build_windows.bat
powershell -ExecutionPolicy Bypass -File build_windows.ps1
```

脚本会创建 `.venv-build`、安装 `requirements-build.txt`、运行 PyInstaller，并调用 `packaging/post_build.py` 复制使用说明、生成 `dist/StereoCalibration-Windows-x64.zip`。打包版新增参数：`--no-browser`、`--open-browser`、`--list-devices`、`--demo`。

## 使用步骤

1. 在左侧选择左/右相机设备、分辨率与棋盘格参数（**内角点**行列数，不是方格数；例如 10×7 方格对应 9×6 内角点），方格边长必须与实际打印尺寸一致。
2. 点击“应用设置并连接”，等待两侧画面出现并检测到棋盘格。
3. 手持棋盘格在左右画面中呈现不同位置、距离（近/远）和倾角（左右倾、上下倾、旋转），点击“采集图像”或开启“自动采集”。建议采集 10~15 对以上。
4. 点击“开始标定”，查看单目/双目 RMS、基线、逐对误差与警告；可删除大误差样本后重新标定。
5. 在“立体校正预览”中选择样本、拖动 alpha 检查极线和视差。
6. 导出 JSON 或 OpenCV YAML 参数文件。

## 平台说明：Windows 与 WSL

后端必须运行在**能直接访问相机的那台系统**上：

- **Windows**：直接运行 `python run.py`，采集使用 DirectShow 后端。设备下拉列表固定列出 `Camera 0`~`Camera 5` 六个候选索引（DirectShow 按索引打开，OpenCV 不提供设备名枚举）；通过 PnP 读取到的相机真实名称（如 `icspring camera`）仅显示在设备区域提示和 `diagnostics.pnp_cameras` 中，顺序与索引不保证一致。请分别选择左右设备并**以实时预览画面为准**确认哪一个索引对应左/右相机，不要因为没有显示出相机名称就认为设备未被识别。
- **WSL2（已支持 USB/IP 转发）**：WSL 内没有 `/dev/video*` 与 USB 总线，默认不能直接打开 Windows 主机上的 USB 相机；本程序通过 [usbipd-win](https://github.com/dorssel/usbipd-win) 把相机转发进 WSL：
  1. 在 Windows 上以管理员 PowerShell 安装（一次即可）：`winget install --interactive --exact dorssel.usbipd-win`，然后重启 WSL。
  2. WSL 内需有 `usbip` 客户端（如 `sudo apt install linux-tools-generic`，已在环境自动尝试 `sudo modprobe vhci-hcd` 加载 `vhci-hcd` 模块；若失败会提示手动执行）。
  3. 启动服务后，WSL 下的设备下拉会自动列出 Windows 主机上的相机类设备（`icspring camera (2-1，USB 转发)` 等）；选择左右两个并点击“应用设置并连接”，程序自动执行 `usbipd bind`（首次需管理员权限，会弹出 UAC 请点“是”）和 `usbipd attach --wsl`，再等待 `/dev/video*` 节点出现并建立 busid 到节点、VID:PID 的映射（保存于数据目录 `usb_forward.json`）。
  4. 左侧“WSL USB 转发”面板可查看所有 Windows USB 设备、手动“转发到 WSL / 归还 Windows”（默认只列出相机类设备，可勾选显示全部）。停止服务或关闭程序时，会自动把本次会话转发进来的设备归还 Windows；`usbipd bind` 的共享状态会保留，出于安全考虑只在程序内 `detach`，不会取消 bind。
  5. 仅在 WSL 中生效；Windows 原生与 Linux 原生不走转发。绑定/附加/等待节点失败会以中文提示原因（缺少 usbipd、UAC 被取消、设备被占用、无权限等）。
  6. 通过 USB/IP 传输带宽有限，实测 640×480 双路约 15 fps（UVC MJPG），标定采集静态棋盘格足够；高分辨率高帧率会受限。
- **Linux 原生**：相机需出现在 `/dev/video*` 中（`lsusb`、`v4l2-ctl --list-devices` 可检查），当前用户需属于 `video` 组，内核需加载 `uvcvideo`。

排查设备时可直接运行（不启动服务）：

```bash
python run.py --list-devices
```

输出包含 `devices`（可选项）与 `diagnostics`（`platform`、`is_wsl`、`camera_count`、`host_cameras`、`windows_usb_devices`、`hint`）。WSL 下会通过 usbipd-win 列出 Windows 主机上的 USB 设备，其中相机类设备会作为 `usbip:<BUSID>` 候选出现在 `devices` 中。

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

- **WSL USB 转发已在真机验证**：通过 usbipd-win 5.3 将两台 icspring USB 相机（BUSID 2-1、2-2）转发进 WSL，验证了设备枚举、`usbipd bind`（UAC 提权）/`attach`、VID:PID 与 `/dev/videoN` 映射、双路同时取流（640×480 各约 15 fps）、服务停止时自动 `detach` 归还。未验证：UVC 相机以外的设备、USB/IP 长时间运行稳定性、以及 WSL 内真机上的完整标定采集流程（当前采集环境无合适标定板）。
- Windows 下相机索引与 PnP 名称的顺序可能不完全一致，请分别选择左右设备并确认预览画面。
- 左右相机为软件时间戳配对（非硬件触发同步）。静态棋盘格下帧时间差阈值（默认 80 ms）足够；运动较快时请提高帧率、降低分辨率或保持棋盘格静止，避免左右帧姿态不一致导致重投影误差变大。
- 未实现自动删除最差样本（给出提示，由用户手动删除）；未实现焦距/畸变先验约束。
- UI 未在真实 USB 相机 + Windows/macOS 浏览器环境下回归，仅在 Linux + Chromium 无头浏览器对虚拟相机流程做了端到端检查。
