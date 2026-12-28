// 采集模式在重连时生效。硬件参数只按“应用到相机”时的差异写入当前连接。
window.cameraHardware = function (api) {
  "use strict";
  const $ = id => document.getElementById(id);
  const sides = ["left", "right"];
  const resolution = $("cfg-resolution"), format = $("cfg-format"), rate = $("cfg-driver-fps");
  const presets = [...resolution.options].map(o => o.value).filter(v => v !== "custom");
  const size = () => $("cfg-width").value + "x" + $("cfg-height").value;
  let modes = [], modeSeq = 0, direct = false, open = false, busy = false, session = "";
  let snapshot = null, cells = [], preferredRate = 0;

  function updateRates() {
    const match = modes.find(m => m.format === format.value && m.size === size());
    const rates = match?.rates || [];
    rate.replaceChildren(new Option("自动", "0"), ...rates.map(f => new Option(f + " fps", f)));
    rate.value = String(rates.includes(preferredRate) ? preferredRate : 0);
    const hint = $("mode-hint");
    hint.classList.toggle("hidden", !direct);
    hint.textContent = !match && modes.length ? "未发现两台相机共同支持的此规格。" :
      (rates.length ? "驱动报告 " + rates.join(" / ") + " fps。" : "驱动自动选择帧率。") +
      (format.value === "yuyv422" ? "重连时会验证双路出帧，失败时尝试恢复原 MJPEG 连接。" :
        "接收上限仅控制软件抽帧。");
  }

  function updateSizes() {
    const sizes = modes.filter(m => m.format === format.value).map(m => m.size);
    const area = value => value.split("x").reduce((n, v) => n * Number(v), 1);
    const list = (sizes.length ? sizes : presets).slice().sort((a, b) => area(a) - area(b));
    resolution.replaceChildren(...list.map(s => new Option(s.replace("x", " × "), s)), new Option("自定义", "custom"));
    resolution.value = list.includes(size()) ? size() : "custom";
    updateRates();
  }
  rate.addEventListener("change", () => { preferredRate = Number(rate.value); });
  format.addEventListener("change", updateSizes);

  async function loadModes() {
    const seq = ++modeSeq;
    const [left, right] = sides.map(s => $("cfg-" + s + "-device").value);
    direct = left.startsWith("dshow:") && right.startsWith("dshow:");
    $("driver-mode").classList.toggle("hidden", !direct);
    $("fps-label").textContent = direct ? "接收上限" : "帧率";
    $("btn-driver").classList.toggle("hidden", !direct && !session);
    modes = [];
    for (const option of format.options) option.disabled = false;
    updateSizes();
    if (!direct || left === right) return;
    $("mode-hint").textContent = "正在读取两台相机共同支持的规格…";
    try {
      const data = await api("/api/cameras/modes?" + new URLSearchParams({left, right}));
      if (seq !== modeSeq) return;
      modes = data.modes;
      for (const option of format.options) {
        option.disabled = modes.length > 0 && !modes.some(m => m.format === option.value);
      }
      if (format.selectedOptions[0]?.disabled) format.value = modes[0].format;
      updateSizes();
    } catch (err) {
      if (seq === modeSeq) $("mode-hint").textContent = err.message;
    }
  }

  const message = $("driver-message"), rows = $("driver-rows");
  function info(text, kind = "") {
    message.textContent = text;
    message.dataset.kind = kind;
  }

  function changes() {
    const edits = {};
    for (const cell of cells) {
      const {side, key, original, auto, input, box} = cell;
      const value = auto.checked ? original.value : Number(input.value);
      const changed = auto.checked !== original.auto || value !== original.value || input.value === "";
      box.classList.toggle("edited", changed);
      if (changed) (edits[side] ??= {})[key] = {auto: auto.checked, value};
    }
    return edits;
  }

  function actions() {
    const count = Object.values(changes()).reduce((n, group) => n + Object.keys(group).length, 0);
    const invalid = cells.some(c => !c.input.disabled && !c.input.validity.valid);
    $("driver-fields").disabled = busy || !snapshot;
    $("driver-apply").disabled = busy || !count || invalid || !session;
    $("driver-revert").disabled = busy || !count;
    $("driver-defaults").disabled = busy || !cells.length;
    $("driver-reload").disabled = busy || !session || !!count;
    $("driver-link").disabled = busy || !cells.length;
    $("driver-back").disabled = busy;
    if (invalid) info("请检查输入值、范围和步长。", "warn");
    else if (count) info("有 " + count + " 处修改待应用。", "pending");
    else if (snapshot) info(cells.length ? "已读取相机当前值" : "驱动未报告可调参数");
  }

  function element(tag, cls, text) {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text !== undefined) el.textContent = text;
    return el;
  }

  function makeCell(side, key, spec, title) {
    const box = element("div", "driver-cell");
    if (!spec) {
      box.textContent = "—";
      return box;
    }
    const id = "hw-" + side + "-" + key;
    const name = (side === "left" ? "左目" : "右目") + title;
    const auto = element("input");
    Object.assign(auto, {type: "checkbox", id: id + "-auto", disabled: !spec.canManual});
    auto.setAttribute("aria-label", name + "自动");
    if (spec.canAuto) {
      const label = element("label");
      label.append(auto, "自动");
      box.append(label);
    }
    const binary = spec.min === 0 && spec.max === 1;
    const choices = key === "PowerLine" ? ["关闭", "50 Hz", "60 Hz", "自动"] : binary ? ["关闭", "开启"] : null;
    const input = element(choices ? "select" : "input");
    input.id = id;
    input.setAttribute("aria-label", name);
    input.title = name + " · 默认值 " + spec.defaultValue + " · 步长 " + spec.step;
    box.append(input);
    let range;
    if (choices) {
      choices.forEach((label, v) => {
        if (v >= spec.min && v <= spec.max && (v - spec.min) % spec.step === 0) input.add(new Option(label, v));
      });
    } else {
      const bounds = {min: spec.min, max: spec.max, step: spec.step};
      Object.assign(input, {type: "number", required: true, ...bounds});
      range = element("input");
      Object.assign(range, {type: "range", id: id + "-range", ...bounds});
      range.setAttribute("aria-label", name + "滑块");
      box.append(range);
      range.oninput = () => { input.value = range.value; edit(); };
    }
    function set(value, automatic) {
      auto.checked = automatic;
      input.value = value;
      input.disabled = automatic || !spec.canManual;
      if (range) {
        range.disabled = input.disabled;
        range.value = value;
      }
    }
    function edit() {
      input.disabled = auto.checked || !spec.canManual;
      if (range) {
        range.disabled = input.disabled;
        if (input.validity.valid) range.value = input.value;
      }
      if ($("driver-link").checked && input.validity.valid) {
        const other = cells.find(c => c.key === key && c.side !== side);
        if (other && compatible(spec, other.original)) other.set(input.value, auto.checked);
      }
      actions();
    }
    input.oninput = edit;
    auto.onchange = () => {
      if (auto.checked) input.value = spec.value;
      edit();
    };
    set(spec.value, spec.auto);
    cells.push({side, key, original: spec, box, input, auto, set});
    return box;
  }

  function compatible(a, b) {
    return a && b && ["min", "max", "step", "canAuto", "canManual"].every(k => a[k] === b[k]);
  }

  function render(data) {
    snapshot = data;
    cells = [];
    rows.replaceChildren();
    $("driver-count").textContent = "";
    if (!data) return;
    const {left, right} = data.controls;
    for (const [key, label] of Object.entries(data.labels)) {
      const a = left[key], b = right[key];
      if (!a && !b) continue;
      const row = element("div", "driver-grid driver-row");
      const name = element("div", "driver-name", label);
      const bounds = s => s ? s.min + " ~ " + s.max : "—";
      name.append(element("small", "", compatible(a, b) ? bounds(a) : "单独调节"));
      if (!compatible(a, b)) name.title = "左 " + bounds(a) + " · 右 " + bounds(b);
      row.append(name, makeCell("left", key, a, label), makeCell("right", key, b, label));
      rows.append(row);
    }
    $("driver-count").textContent = rows.childElementCount + " 项";
  }

  const keyOf = ids => ids.left && ids.right ? ids.left + "/" + ids.right : "";
  async function sync(write = false) {
    if (busy || !session) return;
    const current = session, edits = write ? changes() : null;
    const options = write ? {method: "PUT", body: {connection: snapshot.connection, changes: edits}} : {};
    busy = true;
    actions();
    info(write ? "正在写入并回读…" : "正在读取驱动参数…");
    try {
      const data = await api("/api/cameras/controls", options);
      if (current !== session || keyOf(data.connection) !== session) return;
      render(data);
      busy = false;
      actions();
      if (write) {
        const mismatches = cells.filter(({side, key, original}) => {
          const wanted = edits[side]?.[key];
          return wanted && (wanted.auto !== original.auto || (!wanted.auto && wanted.value !== original.value));
        });
        if (mismatches.length) {
          const names = mismatches.map(c => (c.side === "left" ? "左" : "右") + data.labels[c.key]);
          info(names.join("、") + "回读与请求不一致，已显示实际值。", "warn");
        } else info("已应用并回读相机参数", "ok");
      }
    } catch (err) {
      if (current !== session) return;
      busy = false;
      render(null);
      actions();
      info(err.message, "warn");
    } finally {
      busy = false;
      if (current !== session) {
        actions();
        if (open && session) sync();
      }
    }
  }

  function status(cameras) {
    const next = keyOf({left: cameras.left.control_id, right: cameras.right.control_id});
    $("btn-driver").disabled = !next;
    $("btn-driver").title = next ? "调节当前已连接的两台相机" : "连接两台 Windows 直连相机后可调节";
    $("btn-driver").classList.toggle("hidden", !direct && !next);
    if (session === next) return;
    session = next;
    render(null);
    actions();
    if (!session) info("请返回连接设置，等待两台相机就绪。", "warn");
    else if (open) sync();
  }

  function toggle(show) {
    open = show;
    $("camera-config").classList.toggle("hidden", show);
    $("driver-panel").classList.toggle("hidden", !show);
    if (show && !Object.keys(changes()).length) sync();
    else if (!show) $("btn-driver").focus({preventScroll: true});
  }
  $("btn-driver").onclick = () => toggle(true);
  $("driver-back").onclick = () => toggle(false);
  $("driver-reload").onclick = () => sync();
  $("driver-apply").onclick = () => sync(true);
  $("driver-revert").onclick = () => { render(snapshot); actions(); };
  $("driver-defaults").onclick = () => {
    for (const c of cells) {
      if (!c.auto.checked && c.original.canManual) c.set(c.original.defaultValue, false);
    }
    actions();
    info("已载入双目手动项的默认值，自动模式保持不变。");
  };
  return {
    status, loadModes, updateRates,
    config(cfg) {
      format.value = cfg.capture_format || "mjpeg";
      preferredRate = cfg.driver_fps || 0;
    },
    captureSettings() {
      return direct ? {capture_format: format.value, driver_fps: Number(rate.value)} : {};
    },
  };
};
