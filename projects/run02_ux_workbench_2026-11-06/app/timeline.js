/* Run02 裁决工作台 — 多人泳道波形时间轴（自绘 canvas，零第三方依赖）。
 *
 * 设计说明（与选定方案 A 的关系）：方案 A 原计划用 wavesurfer.js 渲染波形 + 自绘泳道层。
 * 本实现把波形也改为自绘 canvas + 服务端预计算 peaks.json：泳道层本就无现成开源实现
 * （方案 A tradeoff ①），自绘可同时解决泳道着色、v7 Shadow DOM 间接性、以及波形与
 * 现役单 audio 实例的游标同步（Label Studio issue #3924 教训）三个问题，且满足 BRIEF §7
 * 「优先单文件/零构建方案」。交互保持方案 A 承诺：泳道 region 点击选中、拖边缘调轴、
 * 拖主体移动、空白双击新增、播放游标、Gold 父事件刻度、缩放。
 * 本文件不含任何第三方代码。
 */
const Timeline = (function () {
  const LANES = ['A', 'B', 'C', ''];
  const LANE_LABEL = { A: '峯田茉優', B: '田嶌紗蘭', C: '三川華月', '': '待归属／其他' };
  const LANE_COLOR = { A: '#b03060', B: '#2b6cad', C: '#2e7d4f', '': '#8a8f98' };
  const RULER_H = 26, LANE_H = 62, GAP = 2, EDGE_PX = 6;

  let cfg = null, wrap = null, cv = null, ctx = null;
  let peaks = null, pps = 100; // peaks: Int16Array interleaved [min,max,...]
  let view = { start: 0, end: 1000 };
  let selectedId = null, dirty = true, dpr = 1;
  let drag = null, hoverT = null;

  function laneOf(r) { return LANES.includes(r.speaker) ? r.speaker : ''; }

  function mount(o) {
    cfg = o;
    wrap = o.container; wrap.classList.add('tl-wrap'); wrap.innerHTML = '';
    cv = document.createElement('canvas'); cv.className = 'tl-canvas'; cv.height = RULER_H + LANES.length * (LANE_H + GAP);
    wrap.appendChild(cv); ctx = cv.getContext('2d');
    const ro = new ResizeObserver(resize); ro.observe(wrap);
    cv.addEventListener('pointerdown', down);
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', up);
    cv.addEventListener('dblclick', dbl);
    cv.addEventListener('wheel', wheel, { passive: false });
    loop();
  }

  function resize() {
    dpr = window.devicePixelRatio || 1;
    const w = wrap.clientWidth || 800;
    cv.width = Math.round(w * dpr);
    cv.style.height = cv.height + 'px';
    cv.width = Math.round(w * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    dirty = true;
  }

  function W() { return cv.width / dpr; }
  function timeAt(x) { return view.start + (x / W()) * (view.end - view.start); }
  function xAt(t) { return (t - view.start) / (view.end - view.start) * W(); }
  function laneY(i) { return RULER_H + i * (LANE_H + GAP); }
  function laneIndexAt(y) { const i = Math.floor((y - RULER_H) / (LANE_H + GAP)); return (i >= 0 && i < LANES.length) ? i : -1; }

  function visibleRows() {
    return cfg.getRows().filter(r => !r.deleted && r.end_ms > view.start && r.start_ms < view.end &&
      Number.isInteger(r.start_ms) && Number.isInteger(r.end_ms));
  }
  function regionAt(x, y) {
    const li = laneIndexAt(y); if (li < 0) return null;
    const lane = LANES[li];
    const rs = visibleRows().filter(r => laneOf(r) === lane);
    for (const r of rs) {
      const x0 = xAt(r.start_ms), x1 = xAt(r.end_ms);
      if (x >= x0 - EDGE_PX && x <= x1 + EDGE_PX) {
        const edge = (x <= x0 + EDGE_PX) ? 'start' : (x >= x1 - EDGE_PX) ? 'end' : (x1 - x0 < EDGE_PX * 2 ? 'start' : null);
        return { row: r, edge, x0, x1 };
      }
    }
    return null;
  }

  function down(e) {
    if (cfg.isReady && !cfg.isReady()) return;
    const rect = cv.getBoundingClientRect(), x = e.clientX - rect.left, y = e.clientY - rect.top;
    const hit = regionAt(x, y);
    if (hit && !cfg.isReadOnly()) {
      if (hit.edge) {
        drag = { mode: 'edge-' + hit.edge, row: hit.row, moved: false };
      } else {
        drag = { mode: 'move', row: hit.row, grabT: timeAt(x), s0: hit.row.start_ms, e0: hit.row.end_ms, moved: false };
      }
      cv.setPointerCapture?.(e.pointerId);
    } else {
      drag = { mode: 'seek', moved: false };
      seek(x);
    }
  }
  function move(e) {
    const rect = cv.getBoundingClientRect(), x = e.clientX - rect.left, y = e.clientY - rect.top;
    const t = Math.min(Math.max(timeAt(x), cfg.bounds().start), cfg.bounds().end);
    hoverT = t;
    if (!drag) { cv.style.cursor = regionAt(x, y)?.edge ? 'ew-resize' : (regionAt(x, y) ? 'pointer' : 'crosshair'); return; }
    if (drag.mode === 'seek') { drag.moved = true; seek(x); return; }
    if (cfg.isReadOnly()) return;
    const r = drag.row;
    if (drag.mode === 'edge-start') {
      const ms = Math.round(Math.min(t, r.end_ms - 20));
      if (ms !== r.start_ms) { drag.moved = true; cfg.onTimeEdit(r, 'start_ms', ms, false); }
    } else if (drag.mode === 'edge-end') {
      const ms = Math.round(Math.max(t, r.start_ms + 20));
      if (ms !== r.end_ms) { drag.moved = true; cfg.onTimeEdit(r, 'end_ms', ms, false); }
    } else if (drag.mode === 'move') {
      const dt = Math.round(t - drag.grabT);
      if (dt) {
        drag.moved = true;
        const len = drag.e0 - drag.s0;
        let s = Math.max(cfg.bounds().start, drag.s0 + dt);
        s = Math.min(s, cfg.bounds().end - len);
        cfg.onTimeMove(r, s, s + len, false);
      }
    }
    dirty = true;
  }
  function up(e) {
    if (!drag) return;
    const rect = cv.getBoundingClientRect(), x = e.clientX - rect.left, y = e.clientY - rect.top;
    const t = timeAt(x);
    if (!drag.moved && drag.mode === 'seek') seek(x);
    else if (drag.moved && drag.row) {
      if (drag.mode === 'move') cfg.onTimeMove(drag.row, drag.row.start_ms, drag.row.end_ms, true);
      else cfg.onTimeEdit(drag.row, drag.mode === 'edge-start' ? 'start_ms' : 'end_ms',
        drag.mode === 'edge-start' ? drag.row.start_ms : drag.row.end_ms, true);
    } else if (!drag.moved) {
      const hit = regionAt(x, y);
      if (hit) cfg.onSelect(hit.row);
    }
    drag = null; dirty = true;
  }
  function dbl(e) {
    const rect = cv.getBoundingClientRect(), x = e.clientX - rect.left, y = e.clientY - rect.top;
    if (regionAt(x, y) || cfg.isReadOnly()) return;
    cfg.onCreateAt(Math.round(Math.min(Math.max(timeAt(x), cfg.bounds().start), cfg.bounds().end)));
  }
  function seek(x) {
    const t = Math.min(Math.max(timeAt(x), cfg.bounds().start), cfg.bounds().end);
    cfg.onSeek(Math.round(t));
  }
  function wheel(e) {
    e.preventDefault();
    const rect = cv.getBoundingClientRect(), x = e.clientX - rect.left;
    const t = timeAt(x);
    if (e.ctrlKey || e.metaKey) {
      zoom(Math.exp(e.deltaY * 0.002), t);
    } else {
      const span = view.end - view.start;
      const dt = (e.deltaY !== 0 ? e.deltaY : e.deltaX) * (span / W()) * 0.002 * 16;
      pan(dt);
    }
    dirty = true;
  }
  function pan(dt) {
    const b = cfg.bounds();
    view.start = Math.min(Math.max(view.start + dt, b.start - 500), b.end - 200);
    view.end = Math.min(view.start + (view.end - view.start), b.end + 500);
    if (view.end - view.start < 200) view.end = view.start + 200;
    dirty = true;
  }
  function zoom(factor, center) {
    const b = cfg.bounds(); center = center ?? (view.start + view.end) / 2;
    let span = Math.min(Math.max((view.end - view.start) * factor, 200), b.end - b.start + 2000);
    view.start = center - span * (center - view.start) / (view.end - view.start);
    view.end = view.start + span;
    view.start = Math.max(view.start, b.start - 500);
    view.end = Math.min(view.end, b.end + 500);
    dirty = true;
  }

  function setPeaks(json) {
    const bin = atob(json.data);
    const buf = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) buf[i] = bin.charCodeAt(i);
    peaks = new Int16Array(buf.buffer);
    pps = json.points_per_second;
    dirty = true;
  }
  function setView(start, end) { view = { start: start - 500, end: end + 500 }; dirty = true; }
  function getView() { return { ...view }; }
  function setSelected(id) { selectedId = id; dirty = true; }
  function invalidate() { dirty = true; }

  function fmtRuler(ms) {
    const s = Math.floor(ms / 1000), m = Math.floor(s / 60);
    return m + ':' + String(s % 60).padStart(2, '0') + '.' + String(Math.floor(ms % 1000)).padStart(3, '0');
  }

  function drawWave(laneIdx, y0, h, color) {
    if (!peaks) return;
    const p0 = Math.max(0, Math.floor(view.start / 1000 * pps));
    const p1 = Math.min(peaks.length / 2, Math.ceil(view.end / 1000 * pps));
    if (p1 <= p0) return;
    const w = W(), pxPerPoint = w / (p1 - p0);
    ctx.strokeStyle = color; ctx.globalAlpha = 0.30; ctx.lineWidth = 1;
    ctx.beginPath();
    const mid = y0 + h / 2, amp = h / 2 - 4;
    for (let px = 0; px < w; px++) {
      const a = p0 + Math.floor(px / pxPerPoint);
      const b = p0 + Math.floor((px + 1) / pxPerPoint);
      let mn = 10001, mx = -10001;
      for (let i = a; i < Math.max(a + 1, b) && i < p1; i++) {
        const lo = peaks[i * 2], hi = peaks[i * 2 + 1];
        if (lo < mn) mn = lo; if (hi > mx) mx = hi;
      }
      if (mn > mx) continue;
      const x = px + 0.5;
      ctx.moveTo(x, mid - (mx / 10000) * amp);
      ctx.lineTo(x, mid - (mn / 10000) * amp);
    }
    ctx.stroke(); ctx.globalAlpha = 1;
  }

  function draw() {
    const w = W(), h = cv.height / dpr;
    ctx.clearRect(0, 0, w, h);
    // 泳道底
    for (let i = 0; i < LANES.length; i++) {
      const y0 = laneY(i);
      ctx.fillStyle = i % 2 ? '#f6f7f5' : '#fdfdfc';
      ctx.fillRect(0, y0, w, LANE_H);
      ctx.fillStyle = '#e3e6e3'; ctx.fillRect(0, y0 + LANE_H, w, GAP);
      ctx.fillStyle = LANE_COLOR[LANES[i]]; ctx.globalAlpha = 0.9;
      ctx.font = '11px system-ui'; ctx.textAlign = 'left'; ctx.textBaseline = 'top';
      ctx.fillText(LANE_LABEL[LANES[i]], 6, y0 + 3);
      ctx.globalAlpha = 1;
      drawWave(i, y0 + 14, LANE_H - 18, LANE_COLOR[LANES[i]]);
    }
    // Gold 父事件边界刻度
    const span = view.end - view.start;
    ctx.textAlign = 'center';
    for (const p of cfg.getParents()) {
      if (p.start_ms < view.start || p.start_ms > view.end) continue;
      const x = xAt(p.start_ms);
      ctx.strokeStyle = '#c9a227'; ctx.globalAlpha = 0.55; ctx.setLineDash([3, 3]);
      ctx.beginPath(); ctx.moveTo(x, RULER_H); ctx.lineTo(x, h); ctx.stroke();
      ctx.setLineDash([]); ctx.globalAlpha = 1;
      if (span < 120000) { ctx.fillStyle = '#8a6d1a'; ctx.font = '10px system-ui'; ctx.textBaseline = 'top'; ctx.fillText('#' + p.id, x, 2); }
    }
    // region
    for (const r of visibleRows()) {
      const li = LANES.indexOf(laneOf(r));
      const y0 = laneY(li), x0 = xAt(r.start_ms), x1 = xAt(r.end_ms);
      const sel = r.id === selectedId;
      ctx.fillStyle = LANE_COLOR[laneOf(r)];
      ctx.globalAlpha = sel ? 0.85 : 0.55;
      const bh = Math.min(34, LANE_H - 22);
      ctx.fillRect(x0, y0 + 15, Math.max(2, x1 - x0), bh);
      ctx.globalAlpha = 1;
      ctx.strokeStyle = sel ? '#111' : '#ffffff88';
      ctx.lineWidth = sel ? 2 : 1;
      ctx.strokeRect(x0, y0 + 15, Math.max(2, x1 - x0), bh);
      if (x1 - x0 > 70) {
        ctx.fillStyle = '#fff'; ctx.font = '11px system-ui';
        ctx.textAlign = 'left'; ctx.textBaseline = 'middle';
        const label = (r.speaker ? '' : '？') + (r.ja || r.zh || '').slice(0, 14);
        ctx.fillText(label, x0 + 4, y0 + 15 + bh / 2);
      }
    }
    // 时间尺
    ctx.fillStyle = '#eef0ee'; ctx.fillRect(0, 0, w, RULER_H);
    ctx.strokeStyle = '#c4c9c4'; ctx.beginPath(); ctx.moveTo(0, RULER_H - .5); ctx.lineTo(w, RULER_H - .5); ctx.stroke();
    const steps = [100, 200, 500, 1000, 2000, 5000, 10000, 30000, 60000, 120000, 300000];
    const step = steps.find(s => s / span * w >= 72) || 600000;
    ctx.fillStyle = '#5a646d'; ctx.font = '10px system-ui'; ctx.textAlign = 'center'; ctx.textBaseline = 'top';
    for (let t = Math.ceil(view.start / step) * step; t <= view.end; t += step) {
      const x = xAt(t);
      ctx.strokeStyle = '#b9bfb9'; ctx.beginPath(); ctx.moveTo(x, RULER_H - 5); ctx.lineTo(x, RULER_H); ctx.stroke();
      ctx.fillText(fmtRuler(t), x, RULER_H - 14);
    }
    // 播放游标
    const t = cfg.time();
    if (t >= view.start && t <= view.end) {
      const x = xAt(t);
      ctx.strokeStyle = '#d0342c'; ctx.lineWidth = 1.5;
      ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, h); ctx.stroke();
      ctx.fillStyle = '#d0342c'; ctx.beginPath(); ctx.moveTo(x - 5, 0); ctx.lineTo(x + 5, 0); ctx.lineTo(x, 8); ctx.fill();
    }
  }

  function loop() {
    if (dirty || !(cfg?.audio?.paused ?? true)) {
      if (!cfg.isReady || cfg.isReady()) { try { draw(); } catch (e) { /* data not ready yet */ } }
      dirty = false;
    }
    requestAnimationFrame(loop);
  }

  return { mount, setPeaks, setView, getView, zoom, pan, setSelected, invalidate, laneOf, LANE_COLOR };
})();
