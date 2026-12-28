/* 每个标签页按算法保存相对预设的改动，切换算法时不串用参数。 */
window.createMatcherPanel = function (el, onChange) {
  "use strict";
  const matcher = el("matcher"), isp = el("match-isp");
  const panel = el("fields"), toggle = el("tune"), reset = el("reset-params");
  const status = el("param-status");
  const ispHint = el("isp-hint").textContent;
  const presets = new Map();
  let current;
  const field = key => el("param-" + key);
  const labels = {none: "关闭", clahe: "CLAHE", "3way": "3WAY", hh: "HH", hh4: "HH4", sgbm: "SGBM"};

  function notice(text = "", error = false) {
    status.hidden = !text;
    status.textContent = text;
    status.classList.toggle("error", error);
  }

  function describe() {
    const {schema, overrides} = current;
    const p = {...schema.defaults, ...overrides};
    const manual = p.num_disparities > 0;
    const count = Object.keys(overrides).length + Number(isp.checked !== schema.match_isp);
    el("changed").textContent = count ? "已改 " + count + " 项" : "";
    for (const input of panel.querySelectorAll("[data-key]")) {
      input.parentElement.classList.toggle("edited", input.dataset.key in overrides);
    }
    if (field("min_disparity")) field("min_disparity").disabled = !manual;
    if (field("working_near_m")) {
      field("working_near_m").disabled = field("working_far_m").disabled = manual;
    }
    if (field("history_gap_ms")) field("history_gap_ms").disabled = !p.temporal_fusion;
    if (field("preprocess")) {
      field("clahe_clip_limit").disabled = field("clahe_tile_grid").disabled = p.preprocess !== "clahe";
      field("match_min_texture").disabled = field("match_min_correlation").disabled = !p.match_filter_window;
    }
    if (p.valid_iters) {
      el("profile").textContent = `${p.valid_iters} 次迭代 · 最大视差 ${p.max_disp} px · 推理比例 ${p.scale * 100}%`;
      return;
    }
    const search = manual ? `视差 ${p.min_disparity}–${p.min_disparity + p.num_disparities - 1} px` :
      p.working_near_m ? `自动匹配 ${p.working_near_m.toFixed(2)}–${p.working_far_m.toFixed(2)} m` :
        "按输出尺寸自动计算视差范围";
    let summary = "";
    if (matcher.value === "stereo_precision") {
      summary = `Stereo + SGBM · ${p.block_size}×${p.block_size}`;
    } else if (matcher.value === "census5") {
      summary = `五路径 Census · ${p.census}×${p.census} · ${p.quantize_disparity ? "1/32 px" : "浮点视差"}`;
    } else if (p.mode) {
      const square = p.block_size ** 2;
      summary = `${labels[p.mode]} · ${p.block_size}×${p.block_size} · P1/P2 ${square * p.p1_factor}/${square * p.p2_factor}`;
    } else if (p.paths) {
      summary = `${p.paths} 路径 · ${p.box}×${p.box} · P1/P2 ${p.p1}/${p.p2}`;
    } else {
      summary = p.temporal_fusion ? "实时模式开启融合" : "单帧匹配";
    }
    el("profile").textContent = summary + " · " + search;
    if (p.refine_geometry) el("profile").textContent += "。优化校正后视场可能收窄，原标定文件保持不变。";
  }

  function control(spec) {
    const {key, label, choices, boolean} = spec;
    const value = current.overrides[key] ?? current.schema.defaults[key];
    const row = document.createElement("label");
    row.className = "param-field";
    row.title = key + " · 默认 " + (boolean ? (current.schema.defaults[key] ? "开启" : "关闭") : current.schema.defaults[key]);
    const title = document.createElement("span");
    title.textContent = label;
    const input = document.createElement(choices ? "select" : "input");
    input.id = "im-param-" + key;
    input.dataset.key = key;
    if (choices) {
      for (const option of choices) input.add(new Option(labels[option] ?? String(option), option));
      input.value = value;
    } else if (boolean) {
      input.type = "checkbox";
      input.checked = value;
    } else {
      Object.assign(input, {type: "number", min: spec.min, max: spec.max, step: spec.step, value, required: true});
      row.title += ` · 范围 ${spec.min}–${spec.max}`;
      input.addEventListener("keydown", e => {
        if (e.key === "Enter") input.blur();
      });
    }
    input.addEventListener("change", () => {
      if (!input.reportValidity()) {
        notice(label + " 的范围为 " + spec.min + "–" + spec.max + "，步长 " + spec.step, true);
        return;
      }
      const initial = current.schema.defaults[key];
      const next = boolean ? input.checked : typeof initial === "number" ? Number(input.value) : input.value;
      if (next === initial) delete current.overrides[key];
      else current.overrides[key] = next;
      if (key === "num_disparities" && !next) {
        delete current.overrides.min_disparity;
        field("min_disparity").value = 0;
      }
      describe();
      notice();
      onChange();
    });
    row.append(title, input);
    return row;
  }

  function select() {
    current = presets.get(matcher.value);
    if (!current) return;
    const precision = matcher.value === "stereo_precision";
    el("engine").textContent = current.schema.engine || (precision ? "stereo_vision + OpenCV · CPU" : "stereo_vision");
    if (matcher.value === "census5") el("engine").textContent = "Census · CPU";
    el("isp-hint").textContent = current.schema.isp_hint || ispHint;
    if (precision) el("isp-hint").textContent = "增强 SGBM 的局部对比度，Stereo 沿用原始灰度。点云颜色不受影响。";
    isp.checked = current.isp;
    panel.replaceChildren();
    for (const [index, group] of current.schema.groups.entries()) {
      const details = document.createElement("details");
      details.open = index === 0;
      const title = document.createElement("summary");
      title.textContent = group.title;
      const grid = document.createElement("div");
      grid.className = "param-grid";
      grid.append(...group.fields.map(control));
      details.append(title, grid);
      if (group.hint) {
        const help = document.createElement("p");
        help.className = "hint";
        help.textContent = group.hint;
        details.append(help);
      }
      panel.append(details);
    }
    panel.scrollTop = 0;
    describe();
    notice();
  }

  toggle.onclick = () => {
    panel.hidden = !panel.hidden;
    toggle.setAttribute("aria-expanded", String(!panel.hidden));
  };
  reset.onclick = () => {
    current.overrides = {};
    isp.checked = current.isp = current.schema.match_isp;
    for (const input of panel.querySelectorAll("[data-key]")) {
      const value = current.schema.defaults[input.dataset.key];
      if (input.type === "checkbox") input.checked = value;
      else input.value = value;
    }
    describe();
    notice("已恢复当前算法的默认参数");
    onChange();
  };
  isp.onchange = () => {
    current.isp = isp.checked;
    describe();
    onChange();
  };

  async function load() {
    try {
      const response = await fetch("/api/imaging/parameters", {cache: "no-store"});
      if (!response.ok) throw new Error();
      const schemas = await response.json();
      for (const [name, schema] of Object.entries(schemas)) {
        if (schema.label && schema.available) matcher.add(new Option(schema.label, name), el("rgb-near"));
        presets.set(name, {schema, overrides: {}, isp: schema.match_isp});
      }
      select();
      toggle.disabled = reset.disabled = isp.disabled = false;
    } catch {
      notice("无法读取算法参数，请检查工作台服务并刷新页面。", true);
    }
  }
  return {load, select, notice, get ready() { return !!current; },
    get engine() { return current?.schema.engine; },
    addTo(query) {
      if (Object.keys(current.overrides).length) query.set("params", JSON.stringify(current.overrides));
    }};
};
