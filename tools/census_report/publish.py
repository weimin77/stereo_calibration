"""Build both reading formats from one evaluation. All numerical comparisons use unrounded arrays."""

from pathlib import Path

HERE = Path(__file__).parent
TITLE = "六种托盘背景下的双目深度对比"
LABELS = ("Stereo · accuracy", "Census · 五路径")
HIT = "within5_of_near_ref"
MAE = "near_mae"
COV = "coverage_near"
P95 = "near_p95"
SPEED = "frame_ms"


def pair(r):
    return r["stereo"], r["census5"]


def name(r):
    return r["scene"][:2] + " " + r["name"] if r["scene"] != "TOTAL" else "合并"


def findings(data):
    a, b = pair(data["pooled"])
    c = data["pooled"]["common"]
    count = sum(r["census5"][HIT] > r["stereo"][HIT] for r in data["scenes"])
    return [
        (
            f"六种背景中，Census 在 {count} 种背景上提高了 5 mm 内命中率。"
            f"共新增 {c['gained5']:,} 个命中像素，失去 {c['lost5']:,} 个，净增 {b['near_within5'] - a['near_within5']:,} 个。"
        ),
        (
            f"只看两种算法都测到的 {c['common']:,} 个近距像素，平均绝对差从 {c['stereo_mae']:.3f} mm 降至 "
            f"{c['census5_mae']:.3f} mm。六种背景在这组共同像素上均有改善。"
        ),
        (
            f"近距漏测从 {a['near_missing']:,} 个减少到 {b['near_missing']:,} 个。"
            f"与 D405 相差超过 10 mm 的点从 {a['near_over10']:,} 个减少到 {b['near_over10']:,} 个。"
        ),
        (
            f"本机成像耗时中位数从 {a[SPEED]:.1f} ms 降至 {b[SPEED]:.1f} ms，同一工作台路径下约快 "
            f"{a[SPEED] / b[SPEED]:.2f} 倍。耗时包含校正、匹配、深度、点云和数据打包，不含采集、磁盘、网络和显示。"
        ),
    ]


def observations(r):
    a, b = pair(r)
    c = r["common"]
    return {
        "01": f"原有 {a['near_over100']} 个超过 100 mm 的偏差点。Census 在其中 {c['old_over100_dropped']} 个位置未输出深度，"
        f"仅 {c['old_over100_hit5']} 个进入 5 mm 内。RMSE 降低，但 P95 增大。",
        "02": f"唯一出现命中率下降的背景。Census 多漏测 {b['near_missing'] - a['near_missing']:,} 个近距像素，"
        f"5 mm 内命中数净减 {a['near_within5'] - b['near_within5']:,} 个。共同有效区域的平均绝对差仍有所下降。",
        "03": f"偏差超过 10 mm 的点从 {a['near_over10']:,} 个降至 {b['near_over10']:,} 个。"
        f"在覆盖率提高的同时，P95 也下降了 {a[P95] - b[P95]:.3f} mm。",
        "04": f"六组中覆盖率和 5 mm 内命中率最高。{b['ref_near']:,} 个近距参考点中有 {b['near_within5']:,} 个命中，"
        f"仍有 {b['near_missing']:,} 个位置缺失深度。",
        "05": f"命中率提高了 {b[HIT] - a[HIT]:.2f} 个百分点，P95 却上升了 {b[P95] - a[P95]:.3f} mm。"
        f"偏差超过 20 mm 的点从 {a['near_over20']} 个减少到 {b['near_over20']} 个。",
        "06": f"六组中平均绝对差和 P95 最低。Census 的平均绝对差为 {b[MAE]:.3f} mm，"
        f"比平滑烘焙纸更小，覆盖率则略低。",
    }[r["scene"][:2]]


def protocol(d):
    b = d["pooled"]["census5"]
    p = d["settings"]["census5"]
    return [
        (
            "输入与参考",
            (
                f"固定机位和食材摆放，每种背景各一对已校正的 640 × 360 灰度图。"
                f"D405 原生深度只用于评分，单位 0.1 mm，排除 0 和 65535。参考深度中间 90% 在 "
                f"{b['ref_p05_mm']:.1f}–{b['ref_p95_mm']:.1f} mm，中位数 {b['ref_p50_mm']:.1f} mm。"
            ),
        ),
        (
            "标定与参数",
            (
                f"两档共用原报告 stereo.yml 的焦距 {d['intrinsics'][0][0]:.4f} px 和基线 {d['baseline_mm']:.4f} mm。"
                f"工作范围 0.10–1.00 m，搜索 0–63 px，关闭匹配前 ISP 和时域融合。Census 采用 {p['census']}×{p['census']} 描述、"
                f"{p['box']}×{p['box']} 聚合、五路径和 1/32 px 视差量化。"
            ),
        ),
        (
            "统计方法",
            (
                f"覆盖率和 5 mm 内命中率的分母均为 70–500 mm 的全部参考像素，共 {b['ref_near']:,} 个。"
                "漏测计为未命中。MAE、RMSE、P95 和偏差只计双方有效点。全量 MAE 另包含 70–500 mm 之外的共同有效点。合并统计按像素重新计算。"
            ),
        ),
        (
            "指标含义",
            (
                "MAE 是平均绝对差，RMSE 是均方根差，对少量大偏差更敏感。P95 表示至少 95% 的有效点绝对差不超过这个数，"
                "取从小到大排序后第 ⌈0.95 × N⌉ 项。偏差为算法深度减参考深度的平均值，负值代表整体偏近。"
            ),
        ),
        (
            "显示与点云",
            (
                "误差图使用取整前的浮点深度，深度色标 150–250 mm，绝对差色标 0–20 mm。范围外的值显示为端点颜色。"
                "黑色表示无有效数据。三列点云统一由各自深度反投影，按相同外参和畸变模型映射 RGB，仅显示 Z 在 0.10–0.50 m 的点。"
            ),
        ),
        (
            "耗时与复核",
            (
                f"在 {d['host']} CPU 上，每组每档预热一次，再交替计算 {d['runs']} 次，取工作台单帧耗时中位数。"
                "各次浮点深度均一致，原算法六张整毫米深度图与原报告逐像素一致。此处未测 Pico Max 的运行速度。"
            ),
        ),
        (
            "适用边界",
            (
                "01、04、05 用于首轮调参，后续检查过全部六组。D405 提供同帧对照，缺少独立尺寸真值。"
                "单帧结果不能验证实际绝对误差、跨帧稳定性或 70 cm 远端性能。"
            ),
        ),
    ]


def metrics(r, key):
    p = r[key]
    return [
        f"{p[COV]:.2f}%",
        f"{p[HIT]:.2f}%",
        f"{p[MAE]:.3f}",
        f"{p['near_rmse']:.3f}",
        f"{p[P95]:.3f}",
        f"{p['near_bias']:+.3f}",
        f"{p['all_mae']:.3f}",
        f"{p[SPEED]:.1f}",
    ]


COLS = ["覆盖率", "5 mm 内", "MAE", "RMSE", "P95", "偏差", "全量 MAE", "耗时 ms"]
TAIL = ["场景", "漏测", "参考无效处有输出", ">10 mm", ">20 mm", ">50 mm", ">100 mm", "最大差 mm"]


def tail(r):
    b = r["census5"]
    return (
        [name(r)]
        + [
            f"{b[k]:,}"
            for k in (
                "near_missing",
                "pred_valid_on_ref_invalid",
                "near_over10",
                "near_over20",
                "near_over50",
                "near_over100",
            )
        ]
        + [f"{b['near_max_err']:.1f}"]
    )


def md_table(head, rows):
    lines = [head, ["---"] + ["---:"] * (len(head) - 1), *rows]
    return "\n".join("| " + " | ".join(row) + " |" for row in lines)


def markdown(d):
    rows = [*d["scenes"], d["pooled"]]
    sections = [
        f"# {TITLE}",
        f"{d['date']}　·　D405 原生深度 / Stereo · accuracy / Census · 五路径",
        "[可视化报告](report_visual.html)　·　[CSV 表格](eval/metrics.csv)　·　[完整指标与参数](eval/metrics.json)",
        "## 1. 主要发现",
        *findings(d),
        "## 2. 同帧结果",
        "除比例和耗时外，数值单位均为 mm。两档均用工作台默认配置重新运行。",
    ]
    for mode, label in zip(("census5", "stereo"), reversed(LABELS)):
        sections.extend(
            [
                f"### {label}",
                md_table(
                    ["场景", "D405 有效率", *COLS],
                    [
                        [name(r), f"{100 * r[mode]['ref_valid'] / r[mode]['pixels']:.2f}%", *metrics(r, mode)]
                        for r in rows
                    ],
                ),
            ]
        )
    sections += [
        "## 3. Census 大偏差与漏测",
        md_table(TAIL, [tail(r) for r in rows]),
        "参考无效处有输出的点无法判定偏差。其余列按近距参考像素统计。各偏差阈值的计数互相包含。",
        "## 4. 深度、绝对差与 RGB 点云",
        "![六组深度图](assets/depth_overview.png)",
    ]
    for r in d["scenes"]:
        tag = r["scene"]
        sections.extend(
            [
                f"### {name(r)}",
                observations(r),
                f"![{r['name']}深度对照](assets/depth_{tag}.png)",
                f"![{r['name']}点云旋转](assets/pointcloud_{tag}_rotation.gif)",
                (
                    f"[Census 彩色点云](eval/depth_out/{tag}_cloud_rgb.ply)　·　"
                    f"[Census 0.1 mm 深度图](eval/depth_out/{tag}_census5_z16.png)　·　"
                    f"[三组深度数组](eval/depth_out/{tag}.npz)"
                ),
            ]
        )
    sections.extend(
        [
            "## 5. 评测条件",
            *[f"**{k}**　{v}" for k, v in protocol(d)],
            "## 6. 复现与数据格式",
            (
                "在 stereo_calibration 根目录运行。需要已构建的成像库、Pillow、中文字体以及同级 stereo_vision 仓库的原评测目录 "
                "`workspace/d405_oven3_6scenes` 和标定文件 `test_package/resources/D405/stereo.yml`。"
            ),
            "```bash\n.venv/bin/python -m tools.census_report\n```",
            (
                "NPZ 中的 stereo 和 census5 按米保存 float32，reference_z16 为 D405 原始 uint16。"
                "输出 PNG 采用 0.1 mm 单位，0 表示未测到。PLY 保存所有有效预测点，XYZ 为校正左目坐标下的 float32 米制坐标，RGB 为 8 位颜色。"
                "网页版动图使用 60 帧，每帧旋转 6°，每圈 7.2 秒。静态版使用同一初始角度。"
            ),
        ]
    )
    return "\n\n".join(sections) + "\n"


def table(head, rows):
    def line(row, tag):
        return "<tr>" + "".join(f"<{tag}>{val}</{tag}>" for val in row) + "</tr>"

    return (
        '<div class="grid"><table><thead>'
        + line(head, "th")
        + "</thead><tbody>"
        + "".join(line(r, "td") for r in rows)
        + "</tbody></table></div>"
    )


def change(value):
    return f'<strong class="{"up" if value >= 0 else "down"}">{value:+.2f}</strong>'


def intro(d):
    a, b = pair(d["pooled"])
    cards = ""
    for field, title, spec, units in [
        (HIT, "5 mm 内命中率", ".2f", "%"),
        (COV, "有效覆盖率", ".2f", "%"),
        (MAE, "平均绝对差", ".3f", "mm"),
        (P95, "绝对差 P95", ".3f", "mm"),
    ]:
        cards += (
            f"<div>{title}<b>{b[field]:{spec}}<small>{units}</small></b>Stereo　{a[field]:{spec}} {units}</div>"
        )
    rows = []
    for r in [*d["scenes"], d["pooled"]]:
        old, new = pair(r)
        x, y = (old[HIT] - 75) * 4, (new[HIT] - 75) * 4
        mark = (
            f'<div class="axis"><i style="left:{min(x, y):.2f}%;width:{abs(x - y):.2f}%"></i>'
            f'<span style="left:{x:.2f}%"></span><em style="left:{y:.2f}%"></em></div>'
        )
        label = f'<a href="#scene{r["scene"][:2]}">{name(r)}</a>' if r["scene"] != "TOTAL" else "合并"
        rows.append(
            [
                label,
                mark,
                f"{old[HIT]:.2f}%",
                f"{new[HIT]:.2f}%",
                change(new[HIT] - old[HIT]),
                f"{new[MAE]:.3f}",
                f"{new[P95]:.3f}",
            ]
        )
    results = table(["背景", "75%　　　　100%", "Stereo", "Census", "变化 / 百分点", "MAE", "P95"], rows)
    notes = "".join(f"<p>{v}</p>" for v in findings(d))
    return f"""
    <h1>{TITLE}</h1>
    <p class="lead">固定机位，同一对左右图。以 D405 原生深度为参考，比较 Stereo · accuracy 与五路径 Census。</p>
    <h3>Census 六组合并结果<small>近距参考 {b["ref_near"]:,} 像素</small></h3>
    <div class="metrics">{cards}</div>
    <h3>各背景的 5 mm 内命中率<span class="legend"><b>●</b> Stereo　<strong>◆</strong> Census</span></h3>
    {results}
    <p class="muted">命中率计入漏测。末两列为 Census 的绝对差，单位 mm。变化量按取整前的命中率计算。</p>
    <h3>结果解读</h3><div class="notes">{notes}</div>
    <p class="caution">每种背景只有一帧。数值衡量与 D405 的一致性，无法据此保证实物绝对测距精度。</p>
    <div class="files"><a href="assets/depth_overview.png">深度总览</a><a href="eval/metrics.csv">CSV 表格</a>
    <a href="eval/metrics.json">JSON 参数与指标</a><a href="REPORT.md">Markdown 报告</a></div>"""


def breakdown(row):
    bars = []
    for label, m in zip(("Stereo", "Census"), pair(row)):
        miss, large = 100 - m[COV], m[COV] - m[HIT]
        bars.append(
            f'<div class="breakdown"><b>{label}</b><div><i style="width:{m[HIT]}%"></i>'
            f'<em style="width:{large}%"></em></div>'
            f"<span>命中 {m[HIT]:.2f}%</span><span>超过 5 mm {large:.2f}%</span>"
            f"<span>漏测 {miss:.2f}%</span></div>"
        )
    return "".join(bars)


def scene(r):
    tag, c = r["scene"], r["common"]
    a, b = pair(r)
    grid = table(["匹配算法", *COLS], [[LABELS[i], *metrics(r, m)] for i, m in enumerate(("stereo", "census5"))])
    base = f"assets/pointcloud_{tag}_rotation"
    return f"""
    <h2><span>{tag[:2]}</span>{r["name"]}<small>命中率 {change(b[HIT] - a[HIT])} 个百分点</small></h2>
    <p class="lead">{observations(r)}</p>{grid}
    <p class="muted">深度单位 mm　·　共同有效 {c["common"]:,} 点　·　共同区域 MAE 从 {c["stereo_mae"]:.3f} 降至 {c["census5_mae"]:.3f} mm</p>
    <h3>同帧深度与绝对差<small>黑色为无效或无法比较的区域</small></h3>
    <a href="assets/depth_{tag}.png" target="_blank" rel="noopener"><img class="depth" src="assets/depth_{tag}.png" width="1960" height="948" alt="{r["name"]}深度和误差热图"></a>
    <h3>RGB 点云<small>Z 0.10–0.50 m</small><button type="button" aria-pressed="false">静态视角</button></h3>
    <div class="cloud"><img class="poster" src="{base}.png" width="1372" height="400" alt="{r["name"]}三组点云">
    <img loading="lazy" class="spin" src="{base}.gif" width="1372" height="400" alt="{r["name"]}三组点云同步旋转"></div>
    <h3>近距参考像素的去向<small>D405 全图有效率 {100 * b["ref_valid"] / b["pixels"]:.2f}%　·　近距 {b["ref_near"]:,} 点</small></h3>
    {breakdown(r)}
    <div class="files"><a href="{base}.gif" target="_blank" rel="noopener">旋转动图</a>
    <a href="eval/depth_out/{tag}_cloud_rgb.ply" download>Census 彩色 PLY</a>
    <a href="eval/depth_out/{tag}_census5_z16.png" download>Census 深度 PNG</a>
    <a href="eval/depth_out/{tag}.npz" download>三组深度 NPZ</a></div>"""


def methods(d):
    rows = [*d["scenes"], d["pooled"]]
    notes = "".join(f"<p><b>{k}</b>　{v}</p>" for k, v in protocol(d))
    return f"""<h2>大偏差与漏测</h2>
    <p class="lead">Census 的大偏差集中在黑色烤漆托盘。超过 50 mm 的 {rows[-1]["census5"]["near_over50"]} 个点均来自这里。</p>
    {table(TAIL, [tail(r) for r in rows])}
    <p class="muted">“参考无效处有输出”按全图统计，其他列按近距统计。各偏差阈值的计数互相包含。</p>
    <h3>测试条件与统计方法</h3><div class="method">{notes}</div>"""


def publish(out, d):
    (out / "REPORT.md").write_text(markdown(d), encoding="utf-8")
    sections = [("summary", "结果总览", intro(d))]
    sections += [("scene" + r["scene"][:2], name(r), scene(r)) for r in d["scenes"]]
    sections.append(("method", "评测方法", methods(d)))
    nav = "".join(f'<a href="#{sid}">{label}</a>' for sid, label, _ in sections)
    body = "".join(
        f'<section id="{sid}"><header>STEREO VISION　/　D405　·　{d["date"]}'
        f"<span>640 × 360　　{n:02d} / 08</span></header>{content}</section>"
        for n, (sid, _, content) in enumerate(sections, 1)
    )
    css = (HERE / "report.css").read_text(encoding="utf-8")
    js = (HERE / "report.js").read_text(encoding="utf-8")
    html = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{TITLE} | Census 与 Stereo · accuracy</title><style>{css}</style></head>
    <body><nav aria-label="报告目录">{nav}</nav><main>{body}</main><script>{js}</script></body></html>"""
    (out / "report_visual.html").write_text(html, encoding="utf-8")
