/* 双目相机标定工作台 —— 前端逻辑（无框架依赖） */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);

  const state = {
    config: null,
    devices: [],
    status: null,
    samples: { list: [], version: -1, count: 0 },
    calib: { data: null, loadedKey: null, fetching: false, starting: false },
    streams: { left: false, right: false },
    statusBusy: false,
    optionsBusy: 0,
    autoBusy: false,
    capturing: false,
    rectify: { requestSeq: 0, timer: null, sampleId: "", alpha: 0 },
  };

  // ------------------------------------------------------------------
  // 基础工具
  // ------------------------------------------------------------------
  async function api(path, options = {}) {
    const opts = { ...options, headers: { ...(options.headers || {}) } };
    if (opts.body !== undefined && typeof opts.body !== "string") {
      opts.body = JSON.stringify(opts.body);
      opts.headers["Content-Type"] = "application/json";
    }
    let res;
    try {
      res = await fetch(path, opts);
    } catch (err) {
      throw new Error("无法连接服务器，请确认服务正在运行");
    }
    const ct = res.headers.get("content-type") || "";
    let data = null;
    if (ct.includes("application/json")) {
      data = await res.json().catch(() => null);
    }
    if (!res.ok) {
      let msg = data && data.detail ? data.detail : `请求失败 (${res.status})`;
      if (Array.isArray(msg)) {
        msg = msg.map((d) => (d && d.msg) || JSON.stringify(d)).join("；");
      }
      throw new Error(String(msg));
    }
    return data;
  }

  function toast(message, type = "info", timeout = 3600) {
    const box = $("toasts");
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = message;
    box.appendChild(el);
    setTimeout(() => {
      el.classList.add("leaving");
      setTimeout(() => el.remove(), 220);
    }, timeout);
  }

  function fmt(value, digits = 3) {
    if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
    return Number(value).toFixed(digits);
  }

  function matrixText(mat, digits = 4) {
    if (!Array.isArray(mat)) return String(mat);
    const rows = Array.isArray(mat[0]) ? mat : [mat];
    const cells = rows.map((r) => r.map((v) => Number(v).toFixed(digits)));
    const colW = Math.max(...cells.flat().map((s) => s.length));
    return cells.map((r) => r.map((s) => s.padStart(colW)).join("  ")).join("\n");
  }

  function alignLabel(name) {
    switch (name) {
      case "identity": return "一致";
      case "reverse": return "旋转 180°";
      case "flip_u": return "U 向翻转";
      case "flip_v": return "V 向翻转";
      default: return name || "—";
    }
  }

  function deviceLabel(id) {
    return state.devices.find(d => d.id === String(id))?.label || "";
  }

  // ------------------------------------------------------------------
  // 配置与设备
  // ------------------------------------------------------------------
  const hardware = window.cameraHardware(api);

  function syncResolutionPreset() {
    const w = Number($("cfg-width").value);
    const h = Number($("cfg-height").value);
    const key = `${w}x${h}`;
    const presets = $("cfg-resolution");
    presets.value = [...presets.options].some(o => o.value === key) ? key : "custom";
    hardware.updateRates();
  }

  function renderConfigForm(cfg) {
    $("cfg-width").value = cfg.width;
    $("cfg-height").value = cfg.height;
    $("cfg-fps").value = cfg.fps;
    hardware.config(cfg);
    $("cfg-board-cols").value = cfg.board_cols;
    $("cfg-board-rows").value = cfg.board_rows;
    $("cfg-square").value = cfg.square_size_mm;
    $("cfg-auto-interval").value = cfg.auto_interval_ms;
    $("cfg-fix-intrinsics").checked = !!cfg.fix_intrinsics;
    $("cfg-use-k3").checked = !!cfg.use_k3;
    syncResolutionPreset();
    renderIsp(cfg);
  }

  function ispKey(cfg) {
    return cfg.isp_enabled ? [cfg.isp_gamma, cfg.isp_contrast, +cfg.isp_denoise].join("-") : "off";
  }

  let ispPending = Promise.resolve();
  let ispSaving = 0;
  function updateIspLabels() {
    $("isp-gamma-value").value = Number($("isp-gamma").value).toFixed(1);
    $("isp-contrast-value").value = $("isp-contrast").value + "%";
    for (const id of ["isp-gamma", "isp-contrast", "isp-denoise"]) {
      $(id).disabled = !$("isp-enabled").checked;
    }
  }

  function renderIsp(cfg) {
    $("isp-enabled").checked = cfg.isp_enabled;
    $("isp-denoise").checked = cfg.isp_denoise;
    $("isp-gamma").value = cfg.isp_gamma;
    $("isp-contrast").value = cfg.isp_contrast;
    updateIspLabels();
  }

  function saveIsp() {
    const body = {
      isp_enabled: $("isp-enabled").checked,
      isp_gamma: Number($("isp-gamma").value),
      isp_contrast: Number($("isp-contrast").value),
      isp_denoise: $("isp-denoise").checked,
    };
    ispSaving++;
    ispPending = ispPending.then(async () => {
      try {
        const data = await api("/api/config", {method: "PUT", body});
        state.config = data.config;
        if (ispSaving === 1) renderSamples();
      } catch (err) {
        toast(err.message, "error");
        if (ispSaving === 1) renderIsp(state.config);
      } finally {
        ispSaving--;
      }
    });
  }

  function renderDeviceSelects(diagnostics) {
    const left = $("cfg-left-device");
    const right = $("cfg-right-device");
    const ids = state.devices.map(d => d.id);
    const selected = [left, right].map((sel, i) => {
      const saved = state.config?.[i === 0 ? "left_device" : "right_device"];
      return [sel.value, saved].find(id => ids.includes(id));
    });
    if (selected[0] === selected[1]) selected[1] = undefined;
    for (const [i, sel] of [left, right].entries()) {
      selected[i] ??= ids.find(id => id !== selected[1 - i]);
      sel.replaceChildren(...state.devices.map(d => new Option(d.label, d.id)));
      sel.value = selected[i] || "";
    }
    const hint = $("device-hint");
    hint.textContent = diagnostics?.hint || (ids.length < 2 ? "请接入两台相机后刷新设备。" : "");
    hint.classList.toggle("hidden", !hint.textContent);
    hardware.loadModes();
  }

  async function loadDevices(showToast = false) {
    try {
      const query = showToast ? "?refresh=1" : "";
      const data = await api(`/api/devices${query}`);
      state.devices = (data.devices || []).filter(d =>
        d.kind === "dshow" || (!data.diagnostics?.is_wsl && d.kind === "usb")
      );
      renderDeviceSelects(data.diagnostics);
      if (showToast) toast(`已刷新设备列表（${state.devices.length} 项）`, "success");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function collectCameraConfig() {
    const num = (id, name) => {
      const v = Number($(id).value);
      if (!Number.isFinite(v)) throw new Error(`${name} 必须是数字`);
      return v;
    };
    const payload = {
      left_device: $("cfg-left-device").value,
      right_device: $("cfg-right-device").value,
      width: num("cfg-width", "宽度"),
      height: num("cfg-height", "高度"),
      fps: num("cfg-fps", "帧率"),
      ...hardware.captureSettings(),
      board_cols: num("cfg-board-cols", "内角点列数"),
      board_rows: num("cfg-board-rows", "内角点行数"),
      square_size_mm: num("cfg-square", "方格边长"),
    };
    if (!payload.left_device || !payload.right_device) {
      throw new Error("请选择左右相机设备");
    }
    if (payload.left_device === payload.right_device) {
      throw new Error("左右相机不能选择同一个设备");
    }
    return payload;
  }

  // ------------------------------------------------------------------
  // 实时预览
  // ------------------------------------------------------------------
  function resetStreams() {
    for (const side of ["left", "right"]) {
      const img = $(`${side}-stream`);
      img.removeAttribute("src");
      state.streams[side] = false;
    }
  }

  function applySideStatus(side, st) {
    const cam = st.cameras[side] || {};
    const det = st.detection[side] || {};
    const upper = side === "left" ? "L" : "R";

    const camName = $(`${side}-cam-name`);
    camName.textContent = deviceLabel(cam.device);

    const badge = $(`${side}-badge`);
    badge.classList.remove("ok", "warn", "off");
    if (cam.connected && det.ok) {
      badge.classList.add("ok");
      badge.textContent = `已检测 ${det.corners}/${det.expected}`;
    } else if (cam.connected) {
      badge.classList.add("warn");
      badge.textContent = "未检测";
    } else {
      badge.classList.add("off");
      badge.textContent = "未检测";
    }

    const placeholder = $(`${side}-placeholder`);
    const phText = $(`${side}-placeholder-text`);
    const phSub = $(`${side}-placeholder-sub`);
    placeholder.classList.remove("show", "error", "loading");
    if (!cam.connected) {
      placeholder.classList.add("show");
      if (cam.state === "connecting") {
        placeholder.classList.add("loading");
        phText.textContent = "正在打开相机…";
        phSub.textContent = `设备 ${cam.device}`;
      } else if (cam.state === "connected") {
        placeholder.classList.add("loading");
        phText.textContent = "正在获取画面…";
        phSub.textContent = `设备 ${cam.device}`;
      } else if (cam.state === "reconnecting") {
        placeholder.classList.add("loading", "error");
        phText.textContent = "相机重连中…";
        phSub.textContent = cam.error || "请检查设备是否被占用";
      } else {
        phText.textContent = "相机未连接";
        phSub.textContent = "在左侧选择设备并点击“应用设置并连接”";
      }
    }

    const wantStream = !document.hidden && location.hash !== "#imaging" &&
      ["connected", "connecting", "reconnecting"].includes(cam.state);
    const img = $(`${side}-stream`);
    if (wantStream && !state.streams[side]) {
      state.streams[side] = true;
      img.src = `/api/stream/${side}?t=${Date.now()}`;
    } else if (!wantStream && state.streams[side]) {
      state.streams[side] = false;
      img.removeAttribute("src");
    }

    $(`${side}-res`).textContent = cam.connected ? `${cam.width}×${cam.height}` : "—";
    $(`${side}-fps`).textContent = cam.connected ? `${Number(cam.fps).toFixed(1)} fps` : "—";
    $(`${side}-preview-fps`).textContent = wantStream && cam.connected && cam.preview_fps != null
      ? `${Number(cam.preview_fps).toFixed(1)} fps` : "—";
    if (det.ok && det.corners) {
      $(`${side}-corners`).textContent = `${det.corners}/${det.expected}`;
      $(`${side}-time`).textContent = `${fmt(det.elapsed_ms, 1)} ms`;
    } else {
      $(`${side}-corners`).textContent = det.expected ? `0/${det.expected}` : "—";
      $(`${side}-time`).textContent = det.elapsed_ms ? `${fmt(det.elapsed_ms, 1)} ms` : "—";
    }
  }

  function applyPairStatus(st) {
    const pair = st.pair || {};
    const pill = $("pair-pill");
    pill.classList.remove("ok", "wait", "bad");
    const dot = $("pair-dot");
    dot.classList.remove("ok", "wait", "bad");
    const pairText = $("pair-text");
    const sub = $("capture-sub");
    const meta = $("capture-meta");
    const btn = $("btn-capture");

    if (pair.ready) {
      pill.classList.add("ok");
      pill.textContent = "左右同步 · 可采集";
      dot.classList.add("ok");
      pairText.textContent = "左右画面同步，棋盘格检测正常";
      sub.textContent = `左右帧时间差 ${fmt(pair.sync_diff_ms, 1)} ms，保持棋盘格静止后点击采集`;
    } else if (!st.any_active) {
      pill.textContent = "等待连接";
      pairText.textContent = "请先连接左右相机";
      sub.textContent = "需左右画面同时检测到完整棋盘格后方可采集";
    } else if (pair.resolution_ok === false) {
      pill.classList.add("bad");
      pill.textContent = "分辨率不一致";
      dot.classList.add("bad");
      pairText.textContent = pair.reason || "左右相机分辨率不一致";
      sub.textContent = "请为左右相机选择相同的分辨率后重新连接";
    } else {
      pill.classList.add("wait");
      pill.textContent = "等待棋盘格";
      dot.classList.add("wait");
      pairText.textContent = pair.reason || "等待左右两侧同时检测到棋盘格";
      sub.textContent = "需左右画面同时检测到完整棋盘格后方可采集";
    }
    btn.disabled = !pair.ready || state.capturing;

    if (pair.sync_diff_ms !== null && pair.sync_diff_ms !== undefined) {
      const last = st.last_capture ? ` · 上次 ${st.last_capture.id}` : "";
      meta.textContent = `Δt ${fmt(pair.sync_diff_ms, 1)} ms${last}`;
    } else {
      meta.textContent = "";
    }
  }

  function applyStatus(st) {
    state.status = st;
    hardware.status(st.cameras);
    window.imagingView.status(st);
    if (st.config) {
      if (!ispSaving && (!state.config || ispKey(st.config) !== ispKey(state.config))) {
        renderIsp(st.config);
        state.config = st.config;
        renderSamples();
      }
      state.config = st.config;
    }

    const camChip = (side) => {
      const cam = st.cameras[side] || {};
      const chip = $(`chip-${side}`);
      const text = $(`chip-${side}-text`);
      chip.classList.remove("ok", "warn", "bad");
      if (cam.connected) {
        chip.classList.add("ok");
        text.textContent = `已连接 ${cam.width}×${cam.height}`;
      } else if (cam.state === "connecting" || cam.state === "reconnecting") {
        chip.classList.add("warn");
        text.textContent = "连接中";
      } else {
        text.textContent = "未连接";
      }
    };
    camChip("left");
    camChip("right");

    const sampleChip = $("chip-samples");
    sampleChip.querySelector("b").textContent = st.samples.count;

    const calibChip = $("chip-calib");
    const calibChipText = $("chip-calib-text");
    calibChip.classList.remove("ok", "warn", "bad");
    const cstate = st.calibration.state;
    const preset = st.bundled_calibration;
    const hint = $("pair-hint");
    if (preset && !st.calibration.stale) {
      const size = preset.image_size.join("×");
      const order = preset.order_checked ? "已按图像核对采集顺序。" :
        `请核对采集顺序，左预览应对应从相机背面看过去的${preset.reversed ? "右" : "左"}侧镜头。`;
      hint.textContent = `内置标定适用于原相机组件，采集分辨率 ${size}。${order}`;
    } else {
      hint.textContent = "请选择两台不同的相机，连接后遮住一侧镜头核对左右顺序。";
    }
    if (cstate === "running") {
      calibChip.classList.add("warn");
      calibChipText.textContent = "标定中…";
    } else if (cstate === "done") {
      if (st.calibration.stale) {
        calibChip.classList.add("warn");
        calibChipText.textContent = "结果已过期";
      } else {
        calibChip.classList.add("ok");
        calibChipText.textContent = preset ? "内置标定" : "已完成";
      }
    } else if (cstate === "error") {
      calibChip.classList.add("bad");
      calibChipText.textContent = "失败";
    } else {
      calibChipText.textContent = "未进行";
    }

    applySideStatus("left", st);
    applySideStatus("right", st);
    applyPairStatus(st);

    // 连接按钮状态
    const anyActive = !!st.any_active;
    const btnConnect = $("btn-connect");
    if (!btnConnect.dataset.busy) {
      btnConnect.textContent = anyActive ? "应用设置并重连" : "应用设置并连接";
    }
    $("btn-disconnect").classList.toggle("hidden", !anyActive);

    // 自动采集开关与间隔
    if (!state.autoBusy) {
      $("auto-capture").checked = !!st.auto_capture.enabled;
    }
    const intervalEl = $("cfg-auto-interval");
    if (document.activeElement !== intervalEl) {
      intervalEl.value = st.config.auto_interval_ms;
    }

    // 标定选项同步（服务端配置为准）
    if (!state.optionsBusy) {
      $("cfg-fix-intrinsics").checked = !!st.config.fix_intrinsics;
      $("cfg-use-k3").checked = !!st.config.use_k3;
    }

    // 样本库版本变化时刷新
    if (st.samples.version !== state.samples.version) {
      refreshSamples();
    }

    // 标定面板
    applyCalibStatus(st);
  }

  function applyCalibStatus(st) {
    const c = st.calibration;
    const running = c.state === "running";
    const btn = $("btn-calibrate");
    btn.disabled = running || state.calib.starting || st.samples.count < 3;
    btn.textContent = running ? "标定中…" : "开始标定";

    const progress = $("calib-progress");
    if (running) {
      progress.classList.remove("hidden");
      const p = c.progress || {};
      $("calib-progress-stage").textContent = p.stage || "正在标定…";
      $("calib-progress-count").textContent = p.total ? `${p.current}/${p.total}` : "";
      const fill = $("calib-progress-fill");
      if (p.total && p.stage && p.stage.includes("检测")) {
        fill.classList.remove("indeterminate");
        fill.style.width = `${Math.min(100, Math.round((p.current / p.total) * 100))}%`;
      } else {
        fill.classList.add("indeterminate");
        fill.style.width = "";
      }
    } else {
      progress.classList.add("hidden");
    }

    const errEl = $("calib-error");
    if (c.state === "error" && c.error) {
      errEl.textContent = c.error;
      errEl.classList.remove("hidden");
    } else {
      errEl.classList.add("hidden");
    }

    const resultEl = $("calib-result");
    const emptyEl = $("calib-empty");
    const staleEl = $("calib-stale");
    if (c.state === "done") {
      staleEl.classList.toggle("hidden", !c.stale);
      const loaded = !!state.calib.data && !!c.summary && state.calib.loadedKey === c.summary.created_at;
      if (loaded) {
        resultEl.classList.remove("hidden");
        emptyEl.classList.add("hidden");
      } else {
        resultEl.classList.add("hidden");
        emptyEl.classList.add("hidden");
      }
      if (!state.calib.fetching && c.summary && state.calib.loadedKey !== c.summary.created_at) {
        fetchCalibration();
      }
    } else if (c.state === "idle") {
      resultEl.classList.add("hidden");
      staleEl.classList.add("hidden");
      emptyEl.classList.remove("hidden");
    } else {
      resultEl.classList.add("hidden");
      staleEl.classList.add("hidden");
      emptyEl.classList.add("hidden");
    }
  }

  async function pollStatus() {
    if (state.statusBusy) return;
    state.statusBusy = true;
    try {
      const st = await api("/api/status");
      applyStatus(st);
    } catch (err) {
      /* 轮询失败时保持上次界面，等待下一次重试 */
    } finally {
      state.statusBusy = false;
    }
  }

  // ------------------------------------------------------------------
  // 操作
  // ------------------------------------------------------------------
  async function connectCameras() {
    if ($("btn-connect").dataset.busy) return;
    let payload;
    try {
      payload = collectCameraConfig();
    } catch (err) {
      toast(err.message, "error");
      return;
    }
    const btn = $("btn-connect");
    btn.dataset.busy = "1";
    btn.disabled = true;
    btn.textContent = payload.capture_format === "yuyv422" ? "正在验证双路 YUY2…" : "正在连接…";
    $("btn-disconnect").disabled = true;
    try {
      const st = await api("/api/cameras/connect", { method: "POST", body: payload });
      resetStreams();
      window.imagingView.live();
      applyStatus(st);
      toast(st.both_connected ? "双目相机已连接" : "已发送连接请求，正在打开相机…", "success");
      pollStatus();
    } catch (err) {
      toast(err.message, "error", 6000);
      if (payload.capture_format === "yuyv422" && state.config) {
        resetStreams();
        renderConfigForm(state.config);
        for (const side of ["left", "right"]) {
          const device = state.config[side + "_device"];
          if (state.devices.some(d => d.id === device)) $("cfg-" + side + "-device").value = device;
        }
        hardware.loadModes();
      }
    } finally {
      $("btn-disconnect").disabled = false;
      delete btn.dataset.busy;
      btn.disabled = false;
      if (state.status) applyStatus(state.status);
      else btn.textContent = "应用设置并连接";
    }
  }

  async function disconnectCameras() {
    try {
      const st = await api("/api/cameras/disconnect", { method: "POST" });
      resetStreams();
      applyStatus(st);
      toast("相机已断开", "info");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function captureImage() {
    if (state.capturing) return;
    state.capturing = true;
    $("btn-capture").disabled = true;
    const original = $("btn-capture").textContent;
    $("btn-capture").textContent = "采集中…";
    try {
      const resp = await api("/api/capture", { method: "POST" });
      toast(resp.message || "采集成功", "success");
      await refreshSamples();
      await pollStatus();
    } catch (err) {
      toast(err.message, "error", 4500);
    } finally {
      state.capturing = false;
      $("btn-capture").textContent = original;
      if (state.status) applyPairStatus(state.status);
    }
  }

  async function refreshSamples() {
    try {
      const data = await api("/api/samples");
      state.samples = {
        list: data.samples || [],
        version: data.version,
        count: data.count,
      };
      window.imagingView.samples(state.samples.list);
      renderSamples();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function renderSamples() {
    const list = state.samples.list;
    $("samples-count").textContent = `${list.length} 对`;
    $("gallery-empty").classList.toggle("hidden", list.length > 0);
    const gallery = $("gallery");
    gallery.innerHTML = "";
    const cfg = state.config || {};
    for (const s of [...list].reverse()) {
      const card = document.createElement("div");
      card.className = "sample-card";
      card.title = "点击查看大图";
      const query = `?isp=1&settings=${ispKey(cfg)}&created=${s.created_at}`;
      const mismatch = Number(s.board_cols) !== Number(cfg.board_cols)
        || Number(s.board_rows) !== Number(cfg.board_rows);
      card.innerHTML = `
        <div class="sample-thumbs">
          <img loading="lazy" src="/api/samples/${encodeURIComponent(s.id)}/image/left${query}" alt="${s.id} 左图">
          <img loading="lazy" src="/api/samples/${encodeURIComponent(s.id)}/image/right${query}" alt="${s.id} 右图">
        </div>
        ${mismatch ? '<span class="sample-warn-tag">棋盘格配置不同</span>' : ""}
        <button class="sample-del" title="删除该样本">×</button>
        <div class="sample-foot">
          <div class="sample-row">
            <span class="sample-id">${s.id}</span>
            <span class="sample-time">${(s.created_str || "").slice(11)}</span>
          </div>
          <div class="sample-corners">角点 <b>${s.left_corners}</b> / <b>${s.right_corners}</b> · ${s.width}×${s.height}</div>
        </div>`;
      card.addEventListener("click", () => openLightbox(s));
      card.querySelector(".sample-del").addEventListener("click", async (ev) => {
        ev.stopPropagation();
        try {
          await api(`/api/samples/${encodeURIComponent(s.id)}`, { method: "DELETE" });
          toast(`已删除样本 ${s.id}`, "success");
          await refreshSamples();
          pollStatus();
        } catch (err) {
          toast(err.message, "error");
        }
      });
      gallery.appendChild(card);
    }
  }

  async function clearSamples() {
    if (!state.samples.list.length) return;
    if (!window.confirm("确定清空全部样本？此操作不可恢复，已有标定结果将标记为过期。")) return;
    try {
      const resp = await api("/api/samples", { method: "DELETE" });
      toast(`已清空 ${resp.deleted} 对样本`, "success");
      await refreshSamples();
      pollStatus();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function openLightbox(sample) {
    $("lightbox-title").textContent = `样本 ${sample.id} · ${sample.created_str || ""} · ${sample.width}×${sample.height}`;
    $("lightbox-left").src = `/api/samples/${encodeURIComponent(sample.id)}/image/left?full=1&isp=1&settings=${ispKey(state.config)}&created=${sample.created_at}`;
    $("lightbox-right").src = `/api/samples/${encodeURIComponent(sample.id)}/image/right?full=1&isp=1&settings=${ispKey(state.config)}&created=${sample.created_at}`;
    $("lightbox").classList.remove("hidden");
    document.body.style.overflow = "hidden";
  }

  function closeLightbox() {
    $("lightbox").classList.add("hidden");
    $("lightbox-left").removeAttribute("src");
    $("lightbox-right").removeAttribute("src");
    document.body.style.overflow = "";
  }

  // ------------------------------------------------------------------
  // 标定
  // ------------------------------------------------------------------
  async function startCalibration() {
    if (state.calib.starting) return;
    state.calib.starting = true;
    const btn = $("btn-calibrate");
    btn.disabled = true;
    btn.textContent = "启动中…";
    try {
      await api("/api/calibrate", {
        method: "POST",
        body: {
          fix_intrinsics: $("cfg-fix-intrinsics").checked,
          use_k3: $("cfg-use-k3").checked,
          alpha: state.status ? state.status.config.rectify_alpha : 0,
        },
      });
      state.calib.loadedKey = null;
      state.calib.data = null;
      $("calib-result").classList.add("hidden");
      $("calib-empty").classList.add("hidden");
      $("calib-error").classList.add("hidden");
      $("calib-progress").classList.remove("hidden");
      $("calib-progress-stage").textContent = "准备标定…";
      $("calib-progress-count").textContent = "";
      toast("标定任务已启动", "info");
      pollStatus();
    } catch (err) {
      toast(err.message, "error", 4500);
    } finally {
      state.calib.starting = false;
      pollStatus();
    }
  }

  async function fetchCalibration() {
    if (state.calib.fetching) return;
    state.calib.fetching = true;
    try {
      const data = await api("/api/calibration");
      if (data.state === "done" && data.result) {
        const key = data.result.created_at;
        const isNew = state.calib.loadedKey !== key;
        state.calib.data = data.result;
        state.calib.loadedKey = key;
        if (isNew) {
          renderCalibrationResult(data.result);
        }
        $("calib-result").classList.remove("hidden");
        $("calib-empty").classList.add("hidden");
        $("calib-stale").classList.toggle("hidden", !data.stale);
      } else {
        state.calib.data = null;
        state.calib.loadedKey = null;
        $("calib-result").classList.add("hidden");
        if (data.state !== "idle") $("calib-empty").classList.add("hidden");
      }
    } catch (err) {
      /* 轮询会重试 */
    } finally {
      state.calib.fetching = false;
    }
  }

  function metricClass(el, value, goodMax, warnMax) {
    el.classList.remove("good", "warn", "bad");
    el.classList.add(value <= goodMax ? "good" : value <= warnMax ? "warn" : "bad");
  }

  function renderCalibrationWarnings(r) {
    const box = $("calib-warnings");
    box.replaceChildren();
    const warnings = r.warnings || [];
    const tx = r.T?.[0]?.[0], disparity = r.epipolar?.mean_disparity_px;
    // 与成像页的正视差换序条件一致。仅合并两条已知的方向提示，保留其他异常。
    const reversed = tx > 0 && disparity < 0 && r.P2?.[0]?.[3] > 0 &&
      r.P2?.[1]?.[3] === 0 && r.baseline_mm > 0;
    const orderWarnings = reversed ? warnings.filter(w =>
      w.startsWith("平移向量 T 的 X 分量为正") || w.startsWith("校正后平均视差非正")) : [];
    if (orderWarnings.length) {
      const details = document.createElement("details");
      details.className = "order-note";
      const summary = document.createElement("summary");
      summary.textContent = "双目成像会自动对调左右图像进行匹配。请保持标定时的相机顺序，无需为此重拍。";
      details.appendChild(summary);
      const metrics = document.createElement("div");
      metrics.textContent = `原始顺序下 Tx = ${fmt(tx, 2)} mm，平均视差 ${fmt(disparity, 2)} px。换序仅用于工作台成像，原图和标定文件保留采集顺序。`;
      details.appendChild(metrics);
      for (const w of orderWarnings) {
        const item = document.createElement("div");
        item.textContent = w;
        details.appendChild(item);
      }
      box.appendChild(details);
    }
    for (const w of warnings) {
      if (orderWarnings.includes(w)) continue;
      const item = document.createElement("div");
      item.className = "warn-item";
      item.textContent = w;
      box.appendChild(item);
    }
  }

  function renderCalibrationResult(r) {
    $("val-rms-left").textContent = fmt(r.rms_mono_left, 3);
    $("val-rms-right").textContent = fmt(r.rms_mono_right, 3);
    $("val-rms-stereo").textContent = fmt(r.rms_stereo, 3);
    $("val-baseline").textContent = fmt(r.baseline_mm, 2);
    $("val-samples").textContent = `${r.num_samples_used}`;
    $("val-samples-total").textContent = `共 ${r.num_samples_total} 对 · ${r.image_size.join("×")}`;
    const epi = r.epipolar || {};
    $("val-epipolar").textContent = fmt(epi.after_mean_px, 3);

    metricClass($("metric-rms-left"), Number(r.rms_mono_left), 0.5, 1.0);
    metricClass($("metric-rms-right"), Number(r.rms_mono_right), 0.5, 1.0);
    metricClass($("metric-rms-stereo"), Number(r.rms_stereo), 0.5, 1.0);
    metricClass($("metric-epipolar"), Number(epi.after_mean_px), 0.5, 1.0);
    const metrics = document.querySelectorAll(".summary-grid .metric");
    metrics[4].classList.remove("good", "warn", "bad");
    metrics[4].classList.add(r.num_samples_used >= 10 ? "good" : "warn");

    renderCalibrationWarnings(r);

    // 未参与标定的样本
    const skipped = r.skipped || [];
    $("calib-skipped-wrap").classList.toggle("hidden", skipped.length === 0);
    $("skipped-count").textContent = skipped.length;
    const skippedList = $("calib-skipped");
    skippedList.innerHTML = "";
    for (const s of skipped) {
      const li = document.createElement("li");
      const b = document.createElement("b");
      b.textContent = s.sample_id;
      li.appendChild(b);
      li.appendChild(document.createTextNode(`：${s.reason}`));
      skippedList.appendChild(li);
    }

    // 逐对误差表
    const tbody = $("per-view-body");
    tbody.innerHTML = "";
    for (const v of r.per_view || []) {
      const tr = document.createElement("tr");
      const bad = v.rms_stereo > 1.0;
      const warn = !bad && v.rms_stereo > 0.7;
      const cells = [
        v.sample_id,
        fmt(v.rms_left, 3),
        fmt(v.rms_right, 3),
        fmt(v.rms_stereo, 3),
        alignLabel(v.alignment),
      ];
      for (const c of cells) {
        const td = document.createElement("td");
        td.textContent = c;
        tr.appendChild(td);
      }
      const statusTd = document.createElement("td");
      statusTd.className = "tag-cell";
      const badge = document.createElement("span");
      badge.className = `badge ${bad ? "bad" : warn ? "warn" : "ok"}`;
      badge.textContent = bad ? "偏大" : warn ? "注意" : "正常";
      statusTd.appendChild(badge);
      tr.appendChild(statusTd);
      tbody.appendChild(tr);
    }

    // 参数
    const params = [
      ["K_left（左相机内参）", matrixText(r.K_left, 4)],
      ["D_left（左相机畸变系数）", matrixText(r.D_left, 6)],
      ["K_right（右相机内参）", matrixText(r.K_right, 4)],
      ["D_right（右相机畸变系数）", matrixText(r.D_right, 6)],
      ["R（右相机相对左相机旋转）", matrixText(r.R, 6)],
      ["T（平移向量，mm）", matrixText(r.T, 4)],
      ["基线长度", `${fmt(r.baseline_mm, 4)} mm`],
      ["E（本质矩阵）", matrixText(r.E, 6)],
      ["F（基础矩阵）", matrixText(r.F, 8)],
      ["R1 / R2（校正旋转）", `R1:\n${matrixText(r.R1, 6)}\nR2:\n${matrixText(r.R2, 6)}`],
      ["P1（左投影矩阵）", matrixText(r.P1, 4)],
      ["P2（右投影矩阵）", matrixText(r.P2, 1)],
      ["Q（视差到深度映射）", matrixText(r.Q, 6)],
      ["标定配置", `图像尺寸: ${r.image_size[0]}×${r.image_size[1]}\n棋盘格内角点: ${r.board.cols}×${r.board.rows}\n方格边长: ${r.board.square_size_mm} mm\n固定内参: ${r.fix_intrinsics ? "是" : "否"}\nk3 畸变项: ${r.use_k3 ? "启用" : "关闭"}\n校正 alpha: ${r.rectify_alpha}\n左 ROI: ${r.roi_left.join(", ")}\n右 ROI: ${r.roi_right.join(", ")}\n角点对齐: ${r.corner_alignment}`],
    ];
    const grid = $("params-grid");
    grid.innerHTML = "";
    for (const [title, text] of params) {
      const box = document.createElement("div");
      box.className = "param-box";
      const h = document.createElement("h4");
      h.textContent = title;
      const pre = document.createElement("pre");
      pre.textContent = text;
      box.appendChild(h);
      box.appendChild(pre);
      grid.appendChild(box);
    }

    // 校正预览控件
    const select = $("rectify-sample");
    select.innerHTML = "";
    const existing = new Set(state.samples.list.map((s) => s.id));
    const candidates = (r.samples_used || []).filter((id) => existing.has(id));
    const options = r.bundled ? [] : (candidates.length ? candidates : (r.samples_used || []));
    select.closest(".result-block").classList.toggle("hidden", !!r.bundled);
    for (const id of options) {
      const opt = document.createElement("option");
      opt.value = id;
      opt.textContent = id;
      select.appendChild(opt);
    }
    if (options.length) {
      const prev = state.rectify.sampleId;
      select.value = options.includes(prev) ? prev : options[0];
      state.rectify.sampleId = select.value;
    }
    $("rectify-alpha").value = r.rectify_alpha;
    $("rectify-alpha-val").textContent = Number(r.rectify_alpha).toFixed(2);
    $("calib-meta").textContent = `标定时间 ${r.created_str} · ${r.num_samples_used}/${r.num_samples_total} 对 · alpha=${r.rectify_alpha}`;

    // 重置缓存并加载预览
    $("rectify-left").removeAttribute("src");
    $("rectify-right").removeAttribute("src");
    $("rectify-metrics").innerHTML = "";
    if (options.length) loadRectifyPreview();
  }

  async function loadRectifyPreview() {
    const sampleId = $("rectify-sample").value;
    const alpha = Number($("rectify-alpha").value);
    state.rectify.sampleId = sampleId;
    state.rectify.alpha = alpha;
    if (!sampleId) return;
    const seq = ++state.rectify.requestSeq;
    $("rectify-status").textContent = "正在生成校正预览…";
    try {
      const resp = await api(
        `/api/calibration/rectified-info?sample_id=${encodeURIComponent(sampleId)}&alpha=${alpha}`
      );
      if (seq !== state.rectify.requestSeq) return;
      const info = resp.info;
      const t = Date.now();
      $("rectify-left").src = `/api/calibration/rectified/left?sample_id=${encodeURIComponent(sampleId)}&alpha=${alpha}&t=${t}`;
      $("rectify-right").src = `/api/calibration/rectified/right?sample_id=${encodeURIComponent(sampleId)}&alpha=${alpha}&t=${t}`;
      renderRectifyInfo(info);
      $("rectify-status").textContent = "";
    } catch (err) {
      if (seq !== state.rectify.requestSeq) return;
      $("rectify-status").textContent = err.message;
      $("rectify-left").removeAttribute("src");
      $("rectify-right").removeAttribute("src");
      $("rectify-metrics").innerHTML = "";
    }
  }

  function renderRectifyInfo(info) {
    const box = $("rectify-metrics");
    box.innerHTML = "";
    const add = (label, value, cls = "") => {
      const span = document.createElement("span");
      if (cls) span.className = cls;
      span.appendChild(document.createTextNode(`${label} `));
      const b = document.createElement("b");
      b.textContent = value;
      span.appendChild(b);
      box.appendChild(span);
    };
    add("基线", `${fmt(info.baseline_mm, 2)} mm`);
    add("alpha", fmt(info.alpha, 2));
    add("左 ROI", `${info.roi_left[2]}×${info.roi_left[3]}`);
    add("右 ROI", `${info.roi_right[2]}×${info.roi_right[3]}`);
    const e = info.epipolar || {};
    if (e.detected) {
      const epiCls = e.after_mean_px <= 0.5 ? "good" : "warn";
      add("校正后极线误差（平均 |Δy|）", `${fmt(e.after_mean_px, 3)} px`, epiCls);
      add("最大 |Δy|", `${fmt(e.after_max_px, 3)} px`);
      add("平均视差", `${fmt(e.mean_disparity_px, 2)} px`, e.mean_disparity_px > 0 ? "good" : "warn");
      add("角点", `${e.corners} 个 · 对齐 ${alignLabel(e.alignment)}`);
      if (e.sampson_px !== undefined && e.sampson_px !== null) {
        add("校正前 Sampson", `${fmt(e.sampson_px, 3)} px`);
      }
    } else {
      add("该样本未检测到棋盘格，仅显示校正图像", "");
    }
  }

  function scheduleRectifyPreview() {
    if (state.rectify.timer) clearTimeout(state.rectify.timer);
    state.rectify.timer = setTimeout(() => {
      state.rectify.timer = null;
      loadRectifyPreview();
    }, 180);
  }

  function downloadExport(format) {
    const a = document.createElement("a");
    a.href = `/api/calibration/export?format=${encodeURIComponent(format)}`;
    a.download = "";
    document.body.appendChild(a);
    a.click();
    a.remove();
    toast(`正在导出 ${format.toUpperCase()} 参数文件`, "info", 2200);
  }

  async function updateOption(field, value, checkbox) {
    state.optionsBusy += 1;
    try {
      const data = await api("/api/config", { method: "PUT", body: { [field]: value } });
      state.config = data.config;
    } catch (err) {
      checkbox.checked = !value;
      toast(err.message, "error");
    } finally {
      state.optionsBusy -= 1;
    }
  }

  // ------------------------------------------------------------------
  // 事件绑定
  // ------------------------------------------------------------------
  function bindEvents() {
    for (const id of ["cfg-left-device", "cfg-right-device"]) {
      $(id).addEventListener("change", hardware.loadModes);
    }
    $("isp-controls").addEventListener("input", updateIspLabels);
    $("isp-controls").addEventListener("change", saveIsp);
    $("btn-refresh-devices").addEventListener("click", () => loadDevices(true));
    $("btn-connect").addEventListener("click", connectCameras);
    $("btn-disconnect").addEventListener("click", disconnectCameras);
    $("btn-capture").addEventListener("click", captureImage);
    $("btn-clear-samples").addEventListener("click", clearSamples);
    $("btn-calibrate").addEventListener("click", startCalibration);
    $("btn-export-json").addEventListener("click", () => downloadExport("json"));
    $("btn-export-sv").addEventListener("click", () => downloadExport("stereo_vision"));
    $("btn-export-yaml").addEventListener("click", () => downloadExport("yaml"));

    $("cfg-resolution").addEventListener("change", (e) => {
      const v = e.target.value;
      if (v === "custom") return;
      const [w, h] = v.split("x");
      $("cfg-width").value = w;
      $("cfg-height").value = h;
      hardware.updateRates();
    });
    for (const id of ["cfg-width", "cfg-height"]) {
      $(id).addEventListener("input", syncResolutionPreset);
    }

    $("auto-capture").addEventListener("change", async (e) => {
      const enabled = e.target.checked;
      state.autoBusy = true;
      try {
        await api("/api/auto_capture", { method: "POST", body: { enabled } });
        toast(enabled ? "已开启自动采集" : "已关闭自动采集", "success", 2200);
        await pollStatus();
      } catch (err) {
        e.target.checked = !enabled;
        toast(err.message, "error");
      } finally {
        state.autoBusy = false;
      }
    });

    $("cfg-auto-interval").addEventListener("change", async (e) => {
      const value = Number(e.target.value);
      if (!Number.isFinite(value) || value < 100 || value > 60000) {
        toast("采集间隔必须在 100~60000 ms 之间", "error");
        if (state.status) e.target.value = state.status.config.auto_interval_ms;
        return;
      }
      try {
        const data = await api("/api/config", { method: "PUT", body: { auto_interval_ms: value } });
        state.config = data.config;
        toast(`自动采集间隔已设为 ${value} ms`, "success", 2000);
      } catch (err) {
        toast(err.message, "error");
        if (state.status) e.target.value = state.status.config.auto_interval_ms;
      }
    });

    $("cfg-fix-intrinsics").addEventListener("change", (e) => {
      updateOption("fix_intrinsics", e.target.checked, e.target);
    });
    $("cfg-use-k3").addEventListener("change", (e) => {
      updateOption("use_k3", e.target.checked, e.target);
    });

    $("rectify-sample").addEventListener("change", () => {
      state.rectify.sampleId = $("rectify-sample").value;
      loadRectifyPreview();
    });
    $("rectify-alpha").addEventListener("input", (e) => {
      $("rectify-alpha-val").textContent = Number(e.target.value).toFixed(2);
      scheduleRectifyPreview();
    });

    for (const side of ["left", "right"]) {
      $(`${side}-stream`).addEventListener("error", () => {
        if (state.streams[side]) {
          state.streams[side] = false;
        }
      });
    }

    $("lightbox-backdrop").addEventListener("click", closeLightbox);
    $("lightbox-close").addEventListener("click", closeLightbox);
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !$("lightbox").classList.contains("hidden")) closeLightbox();
    });
  }

  // ------------------------------------------------------------------
  // 初始化
  // ------------------------------------------------------------------
  async function init() {
    bindEvents();
    window.addEventListener("hashchange", () => {
      resetStreams();
      if (state.status) applyStatus(state.status);
    });
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) resetStreams();
      else pollStatus();
    });
    try {
      const cfgResp = await api("/api/config");
      state.config = cfgResp.config;
      renderConfigForm(state.config);
    } catch (err) {
      toast(err.message, "error", 6000);
    }
    loadDevices();
    await refreshSamples();
    try {
      const calib = await api("/api/calibration");
      if (calib.state === "done" && calib.result) {
        state.calib.data = calib.result;
        state.calib.loadedKey = calib.result.created_at;
        renderCalibrationResult(calib.result);
      }
    } catch (err) {
      /* 忽略 */
    }
    await pollStatus();
    setInterval(pollStatus, 350);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
