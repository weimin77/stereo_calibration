/* 双目成像：一次只请求一对最新帧，深度、颜色、点云共用像素索引。 */
(() => {
  "use strict";
  const el = name => document.getElementById("im-" + name);
  const source = el("source"), depth = el("depth"), color = el("color"), cloud = el("cloud");
  const depthCtx = depth.getContext("2d"), colorCtx = color.getContext("2d");
  const cloudView = createCloudView(cloud);
  const matchIsp = el("match-isp");
  const matcher = el("matcher"), width = el("width");
  const supportsRefinement = () => ["stereo_precision", "census5"].includes(matcher.value);
  let autoWidth = width.selectedIndex === 0;
  const colors = ["#fa5141", "#ffad35", "#ffe978", "#4ae39a", "#31caef", "#436fe1", "#423890"];
  const ramp = document.createElement("canvas");
  ramp.width = 256;
  ramp.height = 1;
  const ctx = ramp.getContext("2d");
  const gradient = ctx.createLinearGradient(0, 0, 256, 0);
  colors.forEach((c, i) => gradient.addColorStop(i / (colors.length - 1), c));
  ctx.fillStyle = gradient;
  ctx.fillRect(0, 0, 256, 1);
  const palette = ctx.getImageData(0, 0, 256, 1).data;
  document.querySelector(".im-scale i").style.background = "linear-gradient(90deg," + colors.join(",") + ")";

  let active = false, paused = false, status, frame, timer, pending;
  let near = Number(el("near").defaultValue), far = Number(el("far").defaultValue);
  let probe = null, lastTime = 0, interval = 0, token = "";
  const tuning = createMatcherPanel(el, () => {
    token = "";
    if (paused) {
      tuning.notice("已更新参数，点击「继续」后生效");
    } else {
      start(false);
    }
  });
  function message(title, detail, kind = "") {
    el("status").textContent = title;
    el("status").className = "chip " + kind;
    el("message").textContent = detail;
    el("message").classList.toggle("error", kind === "warn");
  }

  function clear() {
    frame = null;
    token = "";
    lastTime = interval = 0;
    for (const key of ["size", "time", "fps", "count", "sync"]) el(key).textContent = "—";
    cloudView.update(null);
    for (const c of [depth, color]) c.getContext("2d").clearRect(0, 0, c.width, c.height);
    el("save").disabled = true;
    el("color-title").textContent = "参考彩色图";
    el("order").textContent = "";
    el("probe").textContent = "移入查看距离";
  }

  function stop() {
    clearTimeout(timer);
    if (pending) pending.abort();
    pending = null;
  }

  function start(reset = true) {
    stop();
    paused = false;
    matchIsp.disabled = !tuning.ready;
    el("pause").textContent = "暂停";
    el("pause").hidden = !!source.value;
    el("pause").disabled = !status?.both_connected || !status.calibration.summary || status.calibration.stale;
    if (reset) clear();
    if (!active || document.hidden || !status || !tuning.ready) return;
    if (!status.calibration.summary || status.calibration.stale) {
      message("等待标定", "请在双目标定页完成标定，再返回成像页。", "warn");
      return;
    }
    if (!source.value && !status.both_connected) {
      const error = status.cameras.left.error || status.cameras.right.error;
      message(status.any_active ? "等待画面" : "未连接", error || "请连接双相机，或从图像来源选择已保存的样本。");
      return;
    }
    if (!frame) {
      let detail = "正在校正左右图像并计算深度…";
      if (tuning.engine) detail = "正在进行模型推理，首次加载需要几秒钟…";
      if (supportsRefinement() && el("param-refine_geometry")?.checked) {
        detail = "正在验证极线校正并计算深度，首次验证需要几秒钟…";
      }
      message("计算中", detail);
    }
    requestFrame();
  }

  function frameDetail(header, swapped) {
    const baseline = Number(header("Baseline-Mm")) || status.calibration.summary.baseline_mm;
    const ref = swapped ? "右相机" : "左相机";
    const parts = ["基线 " + baseline.toFixed(2) + " mm", "点云坐标以校正后的" + ref + "为准"];
    if (supportsRefinement()) {
      const refined = header("Geometry-Refined") === "on";
      parts.push(refined ? "已优化校正" : "沿用原标定");
      const before = parseFloat(header("Epipolar-Before")), after = parseFloat(header("Epipolar-After"));
      if (refined && Number.isFinite(before) && Number.isFinite(after)) {
        parts.push(`背景垂直偏差中位数 ${before.toFixed(2)} → ${after.toFixed(2)} px（按 640 px 宽）`);
      }
      if (!source.value) parts.push(header("Temporal") === "on" ? "时域融合" : "单帧");
    }
    return parts.join(" · ");
  }

  async function requestFrame() {
    const req = new AbortController();
    pending = req;
    const params = new URLSearchParams({width: width.value, matcher: matcher.value});
    params.set("match_isp", String(matchIsp.checked));
    tuning.addTo(params);
    if (source.value) params.set("sample_id", source.value);
    else if (token) params.set("previous", token);
    let wait = 0, retry = true;
    try {
      const response = await fetch("/api/imaging/frame?" + params, {signal: req.signal, cache: "no-store"});
      if (response.status === 204) {
        wait = 20;
        return;
      }
      if (!response.ok) {
        const data = await response.json();
        if (pending !== req) return;
        if ([400, 422, 503].includes(response.status)) {
          retry = false;
          tuning.notice(data.detail || "请检查算法参数", true);
        }
        throw new Error(data.detail || "成像失败");
      }
      const bytes = await response.arrayBuffer();
      if (req !== pending) return;
      const header = key => response.headers.get("X-" + key);
      if (header("XYZ-Format") !== "float32-le-m") {
        throw new Error("点云数据格式不匹配，请重启新版成像服务并刷新页面。");
      }
      const w = Number(header("Width")), h = Number(header("Height")), n = w * h;
      // 前 12N 字节为小端 float32 XYZ（米），后 3N 字节为同序 RGB。
      const rgbOffset = n * 3 * Float32Array.BYTES_PER_ELEMENT;
      if (!n || bytes.byteLength !== rgbOffset + n * 3) throw new Error("成像数据不完整");
      token = header("Frame");
      const swapped = header("Reference-Camera") === "right";
      frame = { w, h, swapped, detail: frameDetail(header, swapped),
        xyz: new Float32Array(bytes, 0, n * 3), rgb: new Uint8Array(bytes, rgbOffset),
        indices: new Uint32Array(n), count: 0 };
      const now = performance.now();
      if (lastTime) {
        const elapsed = now - lastTime;
        interval = interval ? 0.9 * interval + 0.1 * elapsed : elapsed;
      }
      lastTime = now;
      el("size").textContent = w + " × " + h;
      el("fps").textContent = source.value || !interval ? "—" : (1000 / interval).toFixed(1) + " fps";
      el("sync").textContent = source.value ? "—" : header("Sync-Ms") + " ms";
      el("time").textContent = header("Compute-Ms") + " ms";
      const device = header("Inference-Device");
      if (device) el("engine").textContent = tuning.engine + " · " + device.toUpperCase();
      renderImages();
    } catch (err) {
      if (pending !== req) return;
      clear();
      message("暂无画面", err.message, "warn");
      wait = 700;
    } finally {
      if (pending === req) {
        pending = null;
        if (retry && !source.value && !paused && active) timer = setTimeout(requestFrame, wait);
      }
    }
  }

  function inRange(z) {
    // 用与深度值相同的浮点精度比较，保留恰好落在边界上的点。
    return z >= Math.fround(near) && z <= Math.fround(far);
  }

  function renderImages() {
    if (!frame) return;
    const {w, h, xyz, rgb, indices} = frame;
    for (const canvas of [depth, color]) {
      if (canvas.width !== w || canvas.height !== h) {
        canvas.width = w;
        canvas.height = h;
      }
    }
    const a = depthCtx.createImageData(w, h), b = colorCtx.createImageData(w, h);
    let count = 0;
    for (let i = 0; i < w * h; i++) {
      const k = i * 3, j = i * 4, z = xyz[k + 2];
      b.data[j] = rgb[k];
      b.data[j + 1] = rgb[k + 1];
      b.data[j + 2] = rgb[k + 2];
      b.data[j + 3] = a.data[j + 3] = 255;
      if (!inRange(z)) continue;
      indices[count++] = k;
      const p = Math.round(255 * (z - near) / (far - near)) * 4;
      a.data[j] = palette[p];
      a.data[j + 1] = palette[p + 1];
      a.data[j + 2] = palette[p + 2];
    }
    frame.count = count;
    el("color-title").textContent = frame.swapped ? "右相机彩色图" : "左相机彩色图";
    el("order").textContent = frame.swapped ? "已自动换序并校正" : "已校正";
    depthCtx.putImageData(a, 0, 0);
    colorCtx.putImageData(b, 0, 0);
    el("count").textContent = count.toLocaleString();
    el("save").disabled = !count;
    if (!count) message("无有效点", "请检查左右相机顺序、场景纹理和距离范围。", "warn");
    else if (!paused) message(source.value ? "样本 · " + source.value : "实时成像", frame.detail, "ok");
    updateProbe();
    cloudView.update(frame);
  }

  function updateProbe() {
    if (!probe || !frame) {
      el("probe").textContent = "移入查看距离";
      return;
    }
    const x = Math.floor(frame.w * probe.x), y = Math.floor(frame.h * probe.y);
    const z = frame.xyz[3 * (y * frame.w + x) + 2];
    el("probe").textContent = inRange(z) ? z.toFixed(4) + " m" : "无有效深度";
  }

  function saveCloud() {
    if (!frame?.count) return;
    const {xyz, rgb, indices, count} = frame;
    const header = ["ply", "format binary_little_endian 1.0", "comment unit meters", "element vertex " + count,
      "property float x", "property float y", "property float z", "property uchar red", "property uchar green",
      "property uchar blue", "end_header", ""].join("\n");
    const data = new DataView(new ArrayBuffer(count * 15));
    for (let i = 0; i < count; i++) {
      for (let channel = 0; channel < 3; channel++) {
        const k = indices[i] + channel;
        data.setFloat32(i * 15 + channel * 4, xyz[k], true);
        data.setUint8(i * 15 + 12 + channel, rgb[k]);
      }
    }
    const link = document.createElement("a");
    link.href = URL.createObjectURL(new Blob([header, data]));
    link.download = "cloud_" + (source.value || Date.now()) + ".ply";
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 10000);
  }

  function rangeChanged() {
    const lo = Number(el("near").value);
    const hi = Number(el("far").value);
    if (lo >= 0.01 && hi <= 30 && Math.fround(lo) < Math.fround(hi)) {
      near = lo;
      far = hi;
    } else {
      el("near").value = near;
      el("far").value = far;
      el("far").setCustomValidity("最远距离应大于最近距离，范围为 0.01～30 m");
      el("far").reportValidity();
      el("far").setCustomValidity("");
      return;
    }
    el("near-label").textContent = near.toFixed(2) + " m";
    el("far-label").textContent = far.toFixed(2) + " m";
    renderImages();
  }

  function route() {
    active = location.hash === "#imaging";
    document.body.classList.toggle("imaging", active);
    for (const a of document.querySelectorAll(".page-tabs a")) {
      if (a.hash === (active ? "#imaging" : "#calibration")) a.setAttribute("aria-current", "page");
      else a.removeAttribute("aria-current");
    }
    document.querySelector(".brand h1").textContent = document.title = active ? "双目成像工作台" : "双目相机标定工作台";
    document.querySelector(".brand p").textContent = active ? "stereo_vision · 深度图与三维点云" : "OpenCV 单目 / 双目标定 · 实时棋盘格检测 · 立体校正检查";
    if (active) start();
    else stop();
    window.scrollTo(0, 0);
  }

  function selectMatcher() {
    if (autoWidth) width.value = supportsRefinement() ? "640" : width.options[0].value;
    tuning.select();
  }

  window.imagingView = {
    status(st) {
      el("stereo-precision").hidden = el("stereo-precision").disabled = !st.stereo_precision_available;
      el("census5").hidden = el("census5").disabled = !st.census5_available;
      el("rgb-near").hidden = el("rgb-near").disabled = !st.rgb_near_available;
      el("sgbm-detail").hidden = el("sgbm-detail").disabled = !st.sgbm_detail_available;
      if (matcher.selectedOptions[0]?.disabled) {
        matcher.value = "stereo";
        selectMatcher();
        clear();
      }
      const changed = !status || st.both_connected !== status.both_connected ||
        st.stereo_precision_available !== status.stereo_precision_available ||
        st.census5_available !== status.census5_available ||
        st.rgb_near_available !== status.rgb_near_available ||
        st.sgbm_detail_available !== status.sgbm_detail_available ||
        st.calibration.summary?.created_at !== status.calibration.summary?.created_at ||
        st.calibration.stale !== status.calibration.stale ||
        st.cameras.left.error !== status.cameras.left.error || st.cameras.right.error !== status.cameras.right.error;
      status = st;
      if (active && changed && !paused) start();
    },
    samples(samples) {
      const selected = source.value;
      source.replaceChildren(new Option("实时双相机", ""), ...samples.map(s => new Option("样本 · " + s.id, s.id)));
      if (samples.some(s => s.id === selected)) source.value = selected;
      if (active && source.value !== selected) start();
    },
    live() {
      source.value = "";
      if (active) start();
    },
  };
  source.onchange = () => start();
  width.onchange = () => {
    autoWidth = false;
    start();
  };
  matcher.onchange = () => {
    selectMatcher();
    start();
  };
  el("near").onchange = el("far").onchange = rangeChanged;
  el("pause").onclick = () => {
    if (paused) start(false);
    else {
      stop();
      paused = true;
      matchIsp.disabled = true;
      el("pause").textContent = "继续";
      lastTime = interval = 0;
      message("已暂停", "画面已冻结，相机仍在采集。");
    }
  };
  el("save").onclick = saveCloud;
  depth.onpointermove = e => {
    const rect = depth.getBoundingClientRect();
    probe = {x: (e.clientX - rect.left) / rect.width, y: (e.clientY - rect.top) / rect.height};
    updateProbe();
  };
  depth.onpointerleave = () => { probe = null; updateProbe(); };
  window.addEventListener("hashchange", route);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) { stop(); lastTime = interval = 0; }
    else if (active && !paused) start(false);
  });
  rangeChanged();
  route();
  tuning.load().then(() => { if (active && !paused) start(); });
})();
