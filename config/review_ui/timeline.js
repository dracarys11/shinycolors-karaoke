/* Run 02 canvas timeline, extended for one shared waveform and transactional region gestures. */
const Timeline = (function () {
  const LANES = ['A', 'B', 'C', ''];
  const LANE_LABEL = { A: '峯田茉優', B: '田嶌紗蘭', C: '三川華月', '': '待归属／其他' };
  const LANE_COLOR = { A: '#b03060', B: '#2b6cad', C: '#2e7d4f', '': '#8a8f98' };
  const RULER_H = 26, WAVE_H = 48, LANE_H = 32, GAP = 2, EDGE_PX = 7;

  let cfg = null, wrap = null, cv = null, ctx = null;
  let peaks = null, pps = 100; // peaks: Int16Array interleaved [min,max,...]
  let view = { start: 0, end: 1000 };
  let selectedId = null, dirty = true, dpr = 1;
  let drag = null, selection = null, activeLanes = LANES;

  function laneOf(r) { return LANES.includes(r.speaker) ? r.speaker : ''; }

  function mount(o) {
    cfg = o;
    wrap = o.container; wrap.classList.add('tl-wrap'); wrap.innerHTML = '';
    cv = document.createElement('canvas'); cv.className = 'tl-canvas'; cv.height = RULER_H + WAVE_H + activeLanes.length * (LANE_H + GAP);
    wrap.appendChild(cv); ctx = cv.getContext('2d');
    const ro = new ResizeObserver(resize); ro.observe(wrap);
    cv.addEventListener('pointerdown', down);
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', up);
    cv.addEventListener('pointercancel', () => { if (drag?.mode === 'range') selection = drag.previousRange; if (drag?.hit) cfg.onPreview(drag.hit.row); drag = null; dirty = true; });
    cv.addEventListener('dblclick', dbl);
    cv.addEventListener('wheel', wheel, { passive: false });
    loop();
  }

  function resize() {
    dpr = window.devicePixelRatio || 1;
    const width = Math.max(1, wrap.clientWidth);
    cv.width = Math.round(width * dpr);
    cv.height = Math.round((RULER_H + WAVE_H + activeLanes.length * (LANE_H + GAP)) * dpr);
    cv.style.width = '100%';
    cv.style.height = (cv.height / dpr) + 'px';
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    dirty = true;
  }

  function W() { return cv.width / dpr; }
  function timeAt(x) { return view.start + (x / W()) * (view.end - view.start); }
  function xAt(t) { return (t - view.start) / (view.end - view.start) * W(); }
  function laneY(i) { return RULER_H + WAVE_H + i * (LANE_H + GAP); }
  function laneIndexAt(y) { const i = Math.floor((y - RULER_H - WAVE_H) / (LANE_H + GAP)); return (i >= 0 && i < activeLanes.length) ? i : -1; }

  function visibleRows() {
    return cfg.getRows().map(row => drag?.preview?.id === row.id ? drag.preview : row).filter(r => !r.deleted && r.end_ms > view.start && r.start_ms < view.end &&
      Number.isInteger(r.start_ms) && Number.isInteger(r.end_ms));
  }
  function regionAt(x, y) {
    const li = laneIndexAt(y); if (li < 0) return null;
    const lane = activeLanes[li];
    const rs = visibleRows().filter(r => laneOf(r) === lane).reverse();
    // At a shared endpoint, give the selected region's handle priority.
    const selected = rs.find(r => r.id === selectedId &&
      Math.min(Math.abs(x - xAt(r.start_ms)), Math.abs(x - xAt(r.end_ms))) <= EDGE_PX);
    if (selected) rs.unshift(rs.splice(rs.indexOf(selected), 1)[0]);
    for (const r of rs) {
      const x0 = xAt(r.start_ms), x1 = xAt(r.end_ms);
      if (x >= x0 - EDGE_PX && x <= x1 + EDGE_PX && y >= laneY(li) + 12 && y <= laneY(li) + 30) {
        const grip = Math.min(EDGE_PX, (x1 - x0) / 3);
        const edge = x <= x0 + grip ? 'start' : x >= x1 - grip ? 'end' : null;
        return { row: r, edge, x0, x1 };
      }
    }
    return null;
  }

  const boundedTime = x => Math.round(Math.min(cfg.bounds().end, Math.max(cfg.bounds().start, timeAt(x))));
  function point(e) {
    const rect = cv.getBoundingClientRect();
    return { x: e.clientX - rect.left, y: e.clientY - rect.top };
  }
  function down(e) {
    if (!cfg.isReady() || e.button !== 0) return;
    const { x, y } = point(e);
    const hit = regionAt(x, y);
    const mode = e.altKey ? 'pan' : hit ? (hit.edge || 'move') : 'range';
    drag = { pointer: e.pointerId, mode, x, time: boundedTime(x), hit, view: {...view}, previousRange:selection,
             additive: e.ctrlKey || e.metaKey || e.shiftKey, moved: false };
    cv.setPointerCapture(e.pointerId);
  }
  function move(e) {
    const { x, y } = point(e);
    if (!drag) {
      const hit = regionAt(x, y);
      cv.style.cursor = hit?.edge ? 'ew-resize' : hit ? 'grab' : 'crosshair';
      return;
    }
    if (drag.pointer !== e.pointerId || (!drag.moved && Math.abs(x - drag.x) < 3)) return;
    drag.moved = true;
    const time = boundedTime(x);
    if (drag.mode === 'pan') {
      view = {...drag.view};
      pan((drag.x - x) * (view.end - view.start) / W());
    } else if (drag.mode === 'range') {
      selection = [Math.min(drag.time,time), Math.max(drag.time,time)];
    } else if (!drag.additive && !cfg.isReadOnly()) {
      const r = drag.hit.row, bounds = cfg.bounds();
      let start = r.start_ms, end = r.end_ms;
      if (drag.mode === 'start') start = Math.min(time, end - 20);
      else if (drag.mode === 'end') end = Math.max(time, start + 20);
      else {
        const length = end - start;
        start = Math.min(bounds.end - length, Math.max(bounds.start,start + time - drag.time));
        end = start + length;
      }
      if (start >= bounds.start && end <= bounds.end) {
        drag.preview = {...r,start_ms:start,end_ms:end};
        cfg.onPreview(drag.preview);
      }
    }
    dirty = true;
  }
  function up(e) {
    if (!drag || drag.pointer !== e.pointerId) return;
    const finished = drag;
    drag = null;
    if (finished.preview) {
      const next = finished.preview;
      cfg.onCommit(finished.hit.row, next.start_ms, next.end_ms);
    } else if (finished.mode === 'range') {
      if (finished.moved && selection && selection[1] > selection[0]) cfg.onRange(...selection);
      else { selection = null; cfg.onSeek(boundedTime(point(e).x)); }
    } else if (!finished.moved && finished.hit) {
      cfg.onSelect(finished.hit.row, finished.additive);
    }
    dirty = true;
  }
  function dbl(e) {
    const {x,y} = point(e);
    const hit = regionAt(x,y);
    if (hit) cfg.onSelect(hit.row, false, true);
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
  function place(start, span) {
    const bounds = cfg.bounds();
    span = Math.min(bounds.end - bounds.start, Math.max(200, span));
    start = Math.max(bounds.start, Math.min(start, bounds.end - span));
    view = {start, end: start + span};
    dirty = true;
  }
  function pan(delta) { place(view.start + delta, view.end - view.start); }
  function zoom(factor, center) {
    const span = view.end - view.start;
    center = Math.max(view.start, Math.min(center ?? cfg.time(), view.end));
    const target = Math.min(cfg.bounds().end-cfg.bounds().start, Math.max(200, span*factor));
    place(center - (center-view.start) * target/span,target);
  }

  function setPeaks(json) {
    const bin = atob(json.data);
    const buf = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) buf[i] = bin.charCodeAt(i);
    peaks = new Int16Array(buf.buffer);
    pps = json.points_per_second;
    dirty = true;
  }
  function setView(start, end) { place(start,end-start); }
  function clearRange(){selection=null;dirty=true;}
  function getView() { return { ...view }; }
  function setSelected(id) { selectedId = id; dirty = true; }
  function invalidate() { dirty = true; }

  function fmtRuler(ms) {
    return cfg.format(ms);
  }

  function drawWave(laneIdx, y0, h, color) {
    if (!peaks) return;
    const p0 = Math.floor((view.start - cfg.audioOrigin()) / 1000 * pps);
    const p1 = Math.ceil((view.end - cfg.audioOrigin()) / 1000 * pps);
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
        if (i < 0 || i >= peaks.length / 2) continue;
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
    const rows = visibleRows();
    // Keep lane geometry fixed during a gesture so a preview cannot move the hit target.
    if (!drag) {
      const lanes = LANES.filter(lane => rows.some(row => laneOf(row) === lane));
      const next = lanes.length ? lanes : [''];
      if (next.join(',') !== activeLanes.join(',')) { activeLanes = next; resize(); }
    }
    const w = W(), h = cv.height / dpr;
    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = '#edf2f6'; ctx.fillRect(0,RULER_H,w,WAVE_H);
    drawWave(0,RULER_H+12,WAVE_H-14,'#293e50');
    if(selection){
      ctx.fillStyle='#227dc638';
      ctx.fillRect(xAt(selection[0]),RULER_H,xAt(selection[1])-xAt(selection[0]),WAVE_H);
    }
    ctx.fillStyle='#24384c';ctx.font='11px system-ui';ctx.textAlign='left';ctx.textBaseline='top';
    ctx.fillText('混合人声波形 · 下方为人物发言标注',6,RULER_H+3);
    // 泳道底
    for (let i = 0; i < activeLanes.length; i++) {
      const y0 = laneY(i);
      ctx.fillStyle = i % 2 ? '#f6f7f5' : '#fdfdfc';
      ctx.fillRect(0, y0, w, LANE_H);
      ctx.fillStyle = '#e3e6e3'; ctx.fillRect(0, y0 + LANE_H, w, GAP);
      ctx.fillStyle = LANE_COLOR[activeLanes[i]]; ctx.globalAlpha = 0.9;
      ctx.font = '11px system-ui'; ctx.textAlign = 'left'; ctx.textBaseline = 'top';
      ctx.fillText(LANE_LABEL[activeLanes[i]], 6, y0 + 3);
      ctx.globalAlpha = 1;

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
    for (const r of rows) {
      const li = activeLanes.indexOf(laneOf(r));
      if (li < 0) continue;
      const y0 = laneY(li), x0 = xAt(r.start_ms), x1 = xAt(r.end_ms);
      const sel = r.id === selectedId || cfg.isMarked(r.id);
      ctx.fillStyle = LANE_COLOR[laneOf(r)];
      ctx.globalAlpha = sel ? 0.9 : cfg.isConfirmed(r) ? 0.8 : 0.5;
      const bh = 17;
      ctx.fillRect(x0, y0 + 12, Math.max(2, x1 - x0), bh);
      ctx.globalAlpha = 1;
      ctx.strokeStyle = sel ? '#111' : '#ffffff88';
      ctx.lineWidth = sel ? 2 : 1;
      if (!cfg.isConfirmed(r)) ctx.setLineDash([4,3]);
      ctx.strokeRect(x0, y0 + 12, Math.max(2, x1 - x0), bh);
      ctx.setLineDash([]);
      ctx.fillStyle='#152638';
      const grip = Math.min(4, (x1-x0)/3);
      ctx.fillRect(x0,y0+13,grip,bh-2);ctx.fillRect(x1-grip,y0+13,grip,bh-2);
      if (x1 - x0 > 70) {
        ctx.fillStyle = '#fff'; ctx.font = '11px system-ui';
        ctx.textAlign = 'left'; ctx.textBaseline = 'middle';
        const label = (cfg.isConfirmed(r) ? '' : '待核 · ') + (r.ja || r.zh || '').slice(0, 14);
        ctx.fillText(label, x0 + 4, y0 + 12 + bh / 2);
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

  const regionY = row => laneY(activeLanes.indexOf(laneOf(row))) + 21;
  return { regionY, mount, setPeaks, setView, getView, zoom, pan, setSelected, invalidate, clearRange, laneOf, LANE_COLOR };
})();
