# Luckfox Pico Max 双目匹配

本程序在 RV1106 的单核 Cortex-A7 上运行。只需同步、极线校正、正视差顺序的灰度图。相机同步、校正、RGB 映射、网页和点云传输在程序之外。板端测试没有修改系统配置或启动项。

## 在板端试跑

将包解压到可执行目录，切到含 `pico_stereo` 的目录，执行以下命令。示例使用合成图，最后一个参数 `-` 表示只打印计时。

```sh
./pico_stereo compact inputs/test-L.png inputs/test-R.png 160 14.721167 3 -
./pico_stereo joint inputs/test-L.png inputs/test-R.png 160 14.721167 1 test.f32 inputs/test-L2.png inputs/test-R2.png
```

- `compact` 是低功耗版本。对 640×360 输入，四路径半全局匹配在 160×90 上进行，以 Census 和局部对比度构造代价，从同一代价体计算正反向最优解。再用 640×360 原图的 8×8 块做小范围搜索、亚像素拟合、邻域支持和光度校验，按轮廓恢复 640×360 浮点视差。匹配支撑点间距为 4 px，细小物体、遮挡边界和弱纹理面可能丢失。
- `joint` 是桌面精度档的单帧 C++ 实现，串行计算 Stereo 参考视差和双向 SGBM，之后做平面拟合、亚像素细化和置信度过滤。可追加同视场、同像素中心约定的双倍尺寸校正图用于密集采样。未传入时仅使用第一对图。无时域融合。
- 两个文件模式都按顺序传入左右图、视差数、`fx × B`、重复次数、输出路径。图像宽度为 640，高度为 120 至 480，轻量版高度须为 4 的倍数。视差数为 16 至 256 的 16 倍数，以 640 宽的像素为单位。焦距取校正后输出图的像素焦距，基线单位为米。示例数值来自本次标定，更换相机、校正或分辨率后重新计算。正值启用 0.10–1.00 m 过滤，填 0 关闭距离过滤。
- 每次运行输出一行 JSON。文件读取单独计时，`compute_ms` 含匹配、检查和有效点统计，`rss_kib` 为进程峰值常驻内存。输出文件只写最后一次结果，按行存储小端 float32 视差，无文件头。无效点为 0。有效点的深度换算为 `Z = fx × B / disparity`，单位为米。

## 连续帧输入

```sh
./pico_stereo stream 360 160 14.721167 < pairs.y8 > disparities.f32
```

`stream` 使用轻量版，参数依次为高度、视差数和 `fx × B`。每帧先写完整左图再写完整右图，两张都是无行填充的 8 位亮度平面。每对 640×360 输入共 460800 字节，输出 921600 字节。标准输出只含逐帧二进制视差，统计写到标准错误，遇到半帧会报错。应用可直接调用 `compact.hpp` 的 `pico::compact`，传入两个 `CV_8UC1` 矩阵。对 NV12 相机请取 Y 平面并使用实际行跨度。

## 编译和复核

在工作台仓库根目录执行。主机需要 OpenCV 开发包和同级 `stereo_vision` 源码。交叉编译使用已有 RV1106 ARMv7 hard-float、uClibc、NEON 工具链和 ARM OpenCV。脚本默认查找同级仓库的 Conan generators，若有多个构建目录可用 `PICO_GENERATORS` 指定，其他路径见 `tools/build_pico.sh --help`。

```bash
tools/build_pico.sh host
tools/build_pico.sh arm
.venv/bin/python -m pytest -q tests/test_pico.py
.venv/bin/python tools/evaluate_pico.py --dataset board --prepare --mode compact
.venv/bin/python tools/evaluate_pico.py --dataset ir --prepare --mode compact
.venv/bin/python tools/evaluate_pico.py --dataset board --mode joint
.venv/bin/python tools/evaluate_pico.py --dataset ir --mode joint
```

主机程序位于 `build/speed/pico/pico_stereo`，ARM 程序位于 `build/speed/pico_stereo`。导出棋盘格需先构建工作台原生库并提供当前 16∶9 标定和原图。IR 评测默认使用同级仓库中的实物场景，可用 `--data` 指定目录。脚本默认运行主机程序。板端输出可用下面的方式单独评分，输入与标定必须和准备缓存时一致。

```bash
.venv/bin/python tools/evaluate_pico.py --mode compact --sample s0001 --file s0001.f32
```

## 实测结果

本次测试为 640×360。棋盘格使用当前两颗彩色相机的 17 组标定样本，视差数 160，校正后 `fx × B` 约 14.721167 px·m。六组实物使用 D405 记录的双路 IR 和同步深度，视差数 64，`fx × B` 约 5.819106 px·m。

| 板端项目 | 完整版 joint | 轻量版 compact |
| --- | ---: | ---: |
| 同一组 s0001 计算时间 | 35,344 ms（单次） | 80.3 ms（三次中位数） |
| 六组 IR 计算时间中位数 | 11,008 ms | 69.3 ms |
| 六组 IR 有效覆盖率 | 87.4% | 83.1% |
| 有效点与参考深度之差的绝对值 P95 | 3.31 mm | 4.32 mm |
| 全部参考像素中有效且相差不超过 5 mm | 85.3% | 79.6% |

`compact` 在 17 组棋盘格上每组运行三次，计算时间中位数 79.9 ms，P95 为 81.0 ms。把 17 组 Y8 图像循环六轮送入板上管道，102 帧总用时 8.278 秒，均摊计算 78.94 ms，含管道输入和输出至 `/dev/null` 的吞吐为 12.32 帧/秒，峰值常驻内存 6740 KiB。此测试没有计入采集、校正、网络或点云显示。所有 23 对轻量版结果均与主机端同一实现逐字节相同。

棋盘格每组 157 条相邻边，共 2669 条。板端轻量版有效 2503 条，间距中位数 6.003 mm，相对 6 mm 的绝对偏差 P95 为 0.244 mm，其中 16 条偏差大于 0.5 mm。主机端单帧完整版有效 2513 条，间距中位数 6.001 mm，绝对偏差 P95 为 0.156 mm。格距反映局部尺度，无法据此推断绝对测距误差。

| 实物场景 | 完整版 P95 | 轻量版 P95 | 轻量版覆盖率 |
| --- | ---: | ---: | ---: |
| 裸搪瓷托盘 | 4.19 mm | 6.35 mm | 68.6% |
| 白纸 | 4.36 mm | 6.26 mm | 77.2% |
| 平铺铝箔 | 3.72 mm | 4.46 mm | 84.7% |
| 平铺烘焙纸 | 2.68 mm | 3.80 mm | 89.7% |
| 揉皱铝箔 | 2.48 mm | 2.39 mm | 87.0% |
| 揉皱烘焙纸 | 2.53 mm | 3.03 mm | 89.1% |

实物数据的分母是参考深度在 70–500 mm 的像素，缺测计入覆盖率和 5 mm 内比例的分母。P95 只统计有效点。这些图像用于调参和复核，同步深度本身有误差。两颗彩色相机在 10–70 cm 的绝对精度仍需以独立实物和已知距离验证。
