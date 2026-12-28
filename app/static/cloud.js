/* 正交点云视图。所有变换只影响画布，保留原始坐标和颜色供 PLY 导出。 */
function createCloudView(canvas) {
  "use strict";
  const ctx = canvas.getContext("2d");
  const size = document.getElementById("im-point-size");
  const mapRgb = document.getElementById("im-cloud-rgb");
  const readout = document.getElementById("im-point-value");
  const identity = [1, 0, 0, 0, 1, 0, 0, 0, 1];
  let frame, drawnXYZ, image, depths, owners, scheduled;
  let matrix = identity, pivot, panX = 0, panY = 0, span, drag, markerTimer;

  // 把屏幕坐标投到虚拟轨迹球上。球外接双曲面，避免边缘拖动时突然翻转。
  function trackball(x, y) {
    const r = Math.min(canvas.width, canvas.height) * 0.45;
    x = (x - canvas.width / 2) / r;
    y = (y - canvas.height / 2) / r;
    const d = x * x + y * y;
    const z = d < 0.5 ? -Math.sqrt(1 - d) : -0.5 / Math.sqrt(d);
    const n = Math.hypot(x, y, z);
    return [x / n, y / n, z / n];
  }

  // 以拖动起点为基准，把起始向量转到当前向量，再与已有视角合成。
  function rotate([a, b, c], [u, v, w], initial) {
    const x = b*w - c*v, y = c*u - a*w, z = a*v - b*u;
    const dot = a*u + b*v + c*w;
    const k = 1 / Math.max(1e-12, 1 + dot);
    const r = [
      dot + k*x*x, k*x*y - z, k*x*z + y,
      k*y*x + z, dot + k*y*y, k*y*z - x,
      k*z*x - y, k*z*y + x, dot + k*z*z,
    ];
    const result = [];
    for (let i = 0; i < 9; i += 3) {
      for (let j = 0; j < 3; j++) {
        result.push(r[i]*initial[j] + r[i+1]*initial[j+3] + r[i+2]*initial[j+6]);
      }
    }
    return result;
  }

  function redraw() {
    if (!scheduled) scheduled = requestAnimationFrame(draw);
  }

  // 首帧按主体的中位深度设置比例，实时更新时保持相机和旋转中心稳定。
  function initialize() {
    const {xyz, indices, count} = frame;
    const samples = new Float32Array(Math.ceil(count / 16));
    pivot = [];
    for (let axis = 0; axis < 3; axis++) {
      for (let i = 0; i < count; i += 16) samples[i / 16] = xyz[indices[i] + axis];
      pivot.push(samples.sort()[Math.floor(samples.length / 2)]);
    }
    span = pivot[2] * 1.65;
  }

  function draw() {
    scheduled = null;
    const width = canvas.clientWidth, height = canvas.clientHeight;
    drawnXYZ = null;
    if (!width || !height || !frame?.count) {
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      return;
    }
    if (!image || canvas.width !== width || canvas.height !== height) {
      canvas.width = width;
      canvas.height = height;
      image = ctx.createImageData(width, height);
      depths = new Float32Array(width * height);
      owners = new Int32Array(width * height);
    }
    if (!pivot) initialize();
    image.data.fill(0);
    depths.fill(Infinity);
    owners.fill(-1);
    const {xyz, rgb, indices, count} = frame;
    const useRgb = mapRgb.checked;
    const scale = Math.min(width, height) / span;
    const cx = width / 2 + panX, cy = height / 2 + panY;
    const m = matrix, pixels = image.data, n = size.valueAsNumber;
    for (let i = 0; i < count; i++) {
      const k = indices[i];
      const x = xyz[k] - pivot[0], y = xyz[k+1] - pivot[1], z = xyz[k+2] - pivot[2];
      const left = Math.round(cx + (x*m[0] + y*m[1] + z*m[2]) * scale - (n-1)/2);
      const top = Math.round(cy + (x*m[3] + y*m[4] + z*m[5]) * scale - (n-1)/2);
      if (left >= width || top >= height || left + n <= 0 || top + n <= 0) continue;
      const distance = x*m[6] + y*m[7] + z*m[8];
      const r = useRgb ? rgb[k] : 210;
      const g = useRgb ? rgb[k+1] : 210;
      const b = useRgb ? rgb[k+2] : 210;
      const x0 = Math.max(0, left), x1 = Math.min(width, left+n), y1 = Math.min(height, top+n);
      for (let row = Math.max(0, top); row < y1; row++) {
        for (let j = row*width+x0, end = row*width+x1; j < end; j++) {
          if (distance >= depths[j]) continue;
          depths[j] = distance;
          owners[j] = k;
          const offset = j * 4;
          pixels[offset] = r;
          pixels[offset+1] = g;
          pixels[offset+2] = b;
          pixels[offset+3] = 255;
        }
      }
    }
    ctx.putImageData(image, 0, 0);
    drawnXYZ = xyz;
    if (markerTimer || (drag && !drag.pan && drag.moved)) {
      ctx.beginPath();
      ctx.arc(cx, cy, 7, 0, Math.PI * 2);
      ctx.strokeStyle = "#071424";
      ctx.lineWidth = 4;
      ctx.stroke();
      ctx.strokeStyle = "#66eaff";
      ctx.lineWidth = 2;
      ctx.stroke();
    }
  }

  function reset() {
    matrix = identity;
    panX = panY = 0;
    pivot = drag = null;
    clearTimeout(markerTimer);
    markerTimer = null;
    redraw();
  }

  // 在当前视角下计算投影包围盒，包括所有通过距离过滤的点。
  function fit() {
    if (!frame?.count || !pivot) return;
    const {xyz, indices, count} = frame;
    const m = matrix;
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (let i = 0; i < count; i++) {
      const k = indices[i];
      const x = xyz[k] - pivot[0], y = xyz[k+1] - pivot[1], z = xyz[k+2] - pivot[2];
      const u = x*m[0] + y*m[1] + z*m[2], v = x*m[3] + y*m[4] + z*m[5];
      x0 = Math.min(u, x0); x1 = Math.max(u, x1);
      y0 = Math.min(v, y0); y1 = Math.max(v, y1);
    }
    const scale = 0.94 * Math.min(canvas.width / Math.max(0.001, x1-x0), canvas.height / Math.max(0.001, y1-y0));
    span = Math.min(canvas.width, canvas.height) / scale;
    panX = -(x0+x1)*scale/2;
    panY = -(y0+y1)*scale/2;
    redraw();
  }

  function pick(e) {
    if (!drawnXYZ || !pivot) return;
    // 仅选中深度测试后实际可见的点，稀疏点云允许 5 像素拾取半径。
    let nearest = 26, k = -1;
    for (let dy = -5; dy <= 5; dy++) {
      for (let dx = -5; dx <= 5; dx++) {
        const x = Math.floor(e.offsetX) + dx, y = Math.floor(e.offsetY) + dy;
        if (x < 0 || y < 0 || x >= canvas.width || y >= canvas.height) continue;
        const index = owners[y * canvas.width + x];
        const d = dx*dx + dy*dy;
        if (index >= 0 && d < nearest) { nearest = d; k = index; }
      }
    }
    if (k < 0) return;
    const next = drawnXYZ.slice(k, k+3);
    const x = next[0]-pivot[0], y = next[1]-pivot[1], z = next[2]-pivot[2];
    const scale = Math.min(canvas.width, canvas.height) / span;
    // 补偿原点变化，双击前后画面不跳动。
    panX += (matrix[0]*x + matrix[1]*y + matrix[2]*z) * scale;
    panY += (matrix[3]*x + matrix[4]*y + matrix[5]*z) * scale;
    pivot = next;
    clearTimeout(markerTimer);
    markerTimer = setTimeout(() => { markerTimer = null; redraw(); }, 1200);
    redraw();
  }

  function setPointSize(value) {
    size.value = value;
    readout.value = size.value + " px";
    try { localStorage.setItem("imaging.pointSize", size.value); } catch {}
    redraw();
  }

  try {
    const saved = Number(localStorage.getItem("imaging.pointSize"));
    if (saved >= 1 && saved <= 12) setPointSize(saved);
  } catch {}
  size.oninput = () => setPointSize(size.value);
  mapRgb.onchange = redraw;
  window.addEventListener("pageshow", redraw);
  document.getElementById("im-reset").onclick = reset;
  document.getElementById("im-fit").onclick = fit;
  canvas.oncontextmenu = e => e.preventDefault();
  canvas.ondblclick = pick;
  canvas.onpointerdown = e => {
    if (!e.isPrimary || !frame?.count) return;
    e.preventDefault();
    canvas.focus({preventScroll: true});
    canvas.setPointerCapture(e.pointerId);
    drag = {id: e.pointerId, x: e.clientX, y: e.clientY, pan: e.button !== 0 || e.shiftKey,
      panX, panY, matrix, start: trackball(e.offsetX, e.offsetY)};
  };
  canvas.onpointermove = e => {
    if (drag?.id !== e.pointerId) return;
    const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
    if (!drag.moved && Math.hypot(dx, dy) < 2) return;
    drag.moved = true;
    if (drag.pan) {
      panX = drag.panX + dx;
      panY = drag.panY + dy;
    } else {
      matrix = rotate(drag.start, trackball(e.offsetX, e.offsetY), drag.matrix);
    }
    redraw();
  };
  canvas.onlostpointercapture = e => {
    if (drag?.id === e.pointerId) { drag = null; redraw(); }
  };
  canvas.addEventListener("wheel", e => {
    e.preventDefault();
    if (e.ctrlKey) {
      setPointSize(size.valueAsNumber - Math.sign(e.deltaY));
      return;
    }
    if (!pivot || drag) return;
    const dy = e.deltaY * (e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? canvas.height : 1);
    const next = Math.min(200, Math.max(0.001, span * Math.exp(dy * 0.0015)));
    const ratio = span / next;
    const x = e.offsetX - canvas.width/2, y = e.offsetY - canvas.height/2;
    panX = x + (panX-x)*ratio;
    panY = y + (panY-y)*ratio;
    span = next;
    redraw();
  }, {passive: false});
  canvas.onkeydown = e => {
    if (e.ctrlKey || e.altKey || e.metaKey) return;
    if (e.key.toLowerCase() === "z") fit();
    else if (e.key === "+" || e.key === "=") setPointSize(size.valueAsNumber + 1);
    else if (e.key === "-") setPointSize(size.valueAsNumber - 1);
    else return;
    e.preventDefault();
  };
  new ResizeObserver(redraw).observe(canvas);
  return {
    update(data) {
      frame = data;
      if (!data) reset();
      else redraw();
    },
  };
}
