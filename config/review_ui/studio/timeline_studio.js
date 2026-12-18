/* Studio HiDPI multi-lane waveform timeline with dedicated track gutter, A-B markers, and hover crosshair. */
const Timeline = (function () {
  const LANES = ['A', 'B', 'C', ''];
  const LANE_LABEL = { A: '峯田茉優', B: '田嶌紗蘭', C: '三川華月', '': '待归属／其他' };
  const LANE_COLOR = { A: '#be315d', B: '#245fd1', C: '#167a47', '': '#64748b' };
  const LANE_BG = { A: '#fdf1f5', B: '#eff4ff', C: '#edf8f2', '': '#f8fafc' };
  const RULER_H = 24, WAVE_H = 52, LANE_H = 26, GAP = 2, EDGE_PX = 7;

  let cfg = null, wrap = null, cv = null, ctx = null;
  let peaks = null, pps = 100;
  let view = { start: 0, end: 1000 };
  let selectedId = null, dirty = true, dpr = 1;
  let drag = null, selection = null, activeLanes = LANES;
  let hoverPos = null;

  function laneOf(r) { return LANES.includes(r.speaker) ? r.speaker : ''; }
  function gutterW() { return (cv && cv.width / dpr < 540) ? 74 : 92; }

  function mount(o) {
    cfg = o;
    wrap = o.container;
    wrap.classList.add('tl-wrap');
    wrap.innerHTML = '';
    cv = document.createElement('canvas');
    cv.className = 'tl-canvas';
    cv.height = RULER_H + WAVE_H + activeLanes.length * (LANE_H + GAP);
    wrap.appendChild(cv);
    ctx = cv.getContext('2d');
    const ro = new ResizeObserver(resize);
    ro.observe(wrap);
    cv.addEventListener('pointerdown', down);
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', up);
    cv.addEventListener('pointerleave', () => { hoverPos = null; dirty = true; });
    cv.addEventListener('pointercancel', () => {
      if (drag?.mode === 'range') selection = drag.previousRange;
      if (drag?.hit) cfg.onPreview(drag.hit.row);
      drag = null;
      dirty = true;
    });
    cv.addEventListener('dblclick', dbl);
    cv.addEventListener('wheel', wheel, { passive: false });
    loop();
  }

  function resize() {
    dpr = window.devicePixelRatio || 1;
    const width = Math.max(200, wrap.clientWidth);
    const totalH = RULER_H + WAVE_H + activeLanes.length * (LANE_H + GAP);
    cv.width = Math.round(width * dpr);
    cv.height = Math.round(totalH * dpr);
    cv.style.width = '100%';
    cv.style.height = totalH + 'px';
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    dirty = true;
  }

  function W() { return cv.width / dpr; }
  function trackW() { return Math.max(1, W() - gutterW()); }
  function timeAt(x) { return view.start + ((x - gutterW()) / trackW()) * (view.end - view.start); }
  function xAt(t) { return gutterW() + ((t - view.start) / (view.end - view.start)) * trackW(); }
  function laneY(i) { return RULER_H + WAVE_H + i * (LANE_H + GAP); }
  function laneIndexAt(y) {
    const i = Math.floor((y - RULER_H - WAVE_H) / (LANE_H + GAP));
    return (i >= 0 && i < activeLanes.length) ? i : -1;
  }

  function visibleRows() {
    return cfg.getRows()
      .map(row => drag?.preview?.id === row.id ? drag.preview : row)
      .filter(r => !r.deleted && r.end_ms > view.start && r.start_ms < view.end &&
        Number.isInteger(r.start_ms) && Number.isInteger(r.end_ms));
  }

  function regionAt(x, y) {
    const gw = gutterW();
    if (x < gw) return null;
    const li = laneIndexAt(y);
    if (li < 0) return null;
    const lane = activeLanes[li];
    const rs = visibleRows().filter(r => laneOf(r) === lane).reverse();
    const sel = rs.find(r => r.id === selectedId &&
      Math.min(Math.abs(x - xAt(r.start_ms)), Math.abs(x - xAt(r.end_ms))) <= EDGE_PX);
    if (sel) rs.unshift(rs.splice(rs.indexOf(sel), 1)[0]);
    const top = laneY(li) + 3, bot = laneY(li) + LANE_H - 3;
    for (const r of rs) {
      const x0 = Math.max(gw, xAt(r.start_ms));
      const x1 = Math.max(x0 + 2, xAt(r.end_ms));
      if (x >= x0 - EDGE_PX && x <= x1 + EDGE_PX && y >= top && y <= bot) {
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
    if (x < gutterW()) return;
    const hit = regionAt(x, y);
    const mode = e.altKey ? 'pan' : hit ? (hit.edge || 'move') : 'range';
    drag = {
      pointer: e.pointerId, mode, x, time: boundedTime(x), hit,
      view: { ...view }, previousRange: selection,
      additive: e.ctrlKey || e.metaKey || e.shiftKey, moved: false
    };
    cv.setPointerCapture(e.pointerId);
  }

  function move(e) {
    const { x, y } = point(e);
    const gw = gutterW();
    if (x >= gw && x <= W() && y >= 0 && y <= cv.height / dpr) {
      hoverPos = { x, y };
      dirty = true;
    } else if (hoverPos) {
      hoverPos = null;
      dirty = true;
    }
    if (!drag) {
      const hit = regionAt(x, y);
      cv.style.cursor = x < gw ? 'default' : hit?.edge ? 'ew-resize' : hit ? 'grab' : 'crosshair';
      return;
    }
    if (drag.pointer !== e.pointerId || (!drag.moved && Math.abs(x - drag.x) < 3)) return;
    drag.moved = true;
    const time = boundedTime(x);
    if (drag.mode === 'pan') {
      view = { ...drag.view };
      pan((drag.x - x) * (view.end - view.start) / trackW());
    } else if (drag.mode === 'range') {
      selection = [Math.min(drag.time, time), Math.max(drag.time, time)];
    } else if (!drag.additive && !cfg.isReadOnly()) {
      const r = drag.hit.row, bounds = cfg.bounds();
      let start = r.start_ms, end = r.end_ms;
      if (drag.mode === 'start') start = Math.min(time, end - 20);
      else if (drag.mode === 'end') end = Math.max(time, start + 20);
      else {
        const length = end - start;
        start = Math.min(bounds.end - length, Math.max(bounds.start, start + time - drag.time));
        end = start + length;
      }
      if (start >= bounds.start && end <= bounds.end) {
        drag.preview = { ...r, start_ms: start, end_ms: end };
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
    const { x, y } = point(e);
    const hit = regionAt(x, y);
    if (hit) cfg.onSelect(hit.row, false, true);
  }

  function wheel(e) {
    e.preventDefault();
    const { x } = point(e);
    const t = timeAt(Math.max(gutterW(), x));
    if (e.ctrlKey || e.metaKey) {
      zoom(Math.exp(e.deltaY * 0.002), t);
    } else {
      const span = view.end - view.start;
      const dt = (e.deltaY !== 0 ? e.deltaY : e.deltaX) * (span / trackW()) * 0.002 * 16;
      pan(dt);
    }
    dirty = true;
  }

  function place(start, span) {
    const bounds = cfg.bounds();
    span = Math.min(bounds.end - bounds.start, Math.max(200, span));
    start = Math.max(bounds.start, Math.min(start, bounds.end - span));
    view = { start, end: start + span };
    dirty = true;
  }
  function pan(delta) { place(view.start + delta, view.end - view.start); }
  function zoom(factor, center) {
    const span = view.end - view.start;
    center = Math.max(view.start, Math.min(center ?? cfg.time(), view.end));
    const target = Math.min(cfg.bounds().end - cfg.bounds().start, Math.max(200, span * factor));
    place(center - (center - view.start) * target / span, target);
  }

  function setPeaks(json) {
    const bin = atob(json.data);
    const buf = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) buf[i] = bin.charCodeAt(i);
    peaks = new Int16Array(buf.buffer);
    pps = json.points_per_second;
    dirty = true;
  }
  function setView(start, end) { place(start, end - start); }
  function clearRange() { selection = null; dirty = true; }
  function getView() { return { ...view }; }
  function setSelected(id) { selectedId = id; dirty = true; }
  function invalidate() { dirty = true; }

  function drawWave(y0, h, selRow) {
    if (!peaks) return;
    const p0 = Math.floor((view.start - cfg.audioOrigin()) / 1000 * pps);
    const p1 = Math.ceil((view.end - cfg.audioOrigin()) / 1000 * pps);
    if (p1 <= p0) return;
    const gw = gutterW();
    const tw = trackW(), pxPerPoint = tw / (p1 - p0);
    const mid = y0 + h / 2, amp = h / 2 - 4;

    // Zero baseline
    ctx.strokeStyle = '#d7dee7';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(gw, mid);
    ctx.lineTo(W(), mid);
    ctx.stroke();

    const selX0 = selRow ? xAt(selRow.start_ms) : -1;
    const selX1 = selRow ? xAt(selRow.end_ms) : -1;

    // Draw base waveform then highlighted active-cue waveform
    for (let pass = 0; pass < 2; pass++) {
      if (pass === 1 && !selRow) continue;
      ctx.strokeStyle = pass === 0 ? '#64748b' : '#0f6b58';
      ctx.globalAlpha = pass === 0 ? 0.52 : 0.92;
      ctx.lineWidth = 1;
      ctx.beginPath();
      for (let px = 0; px < tw; px++) {
        const cx = gw + px + 0.5;
        const inSel = selRow && cx >= selX0 && cx <= selX1;
        if ((pass === 0 && inSel) || (pass === 1 && !inSel)) continue;
        const a = p0 + Math.floor(px / pxPerPoint);
        const b = p0 + Math.floor((px + 1) / pxPerPoint);
        let mn = 10001, mx = -10001;
        for (let i = a; i < Math.max(a + 1, b) && i < p1; i++) {
          if (i < 0 || i >= peaks.length / 2) continue;
          const lo = peaks[i * 2], hi = peaks[i * 2 + 1];
          if (lo < mn) mn = lo;
          if (hi > mx) mx = hi;
        }
        if (mn > mx) continue;
        ctx.moveTo(cx, mid - (mx / 10000) * amp);
        ctx.lineTo(cx, mid - (mn / 10000) * amp);
      }
      ctx.stroke();
    }
    ctx.globalAlpha = 1;
  }

  function roundRect(x, y, w, h, r) {
    const rad = Math.min(r, w / 2, h / 2);
    ctx.beginPath();
    ctx.moveTo(x + rad, y);
    ctx.lineTo(x + w - rad, y);
    ctx.quadraticCurveTo(x + w, y, x + w, y + rad);
    ctx.lineTo(x + w, y + h - rad);
    ctx.quadraticCurveTo(x + w, y + h, x + w - rad, y + h);
    ctx.lineTo(x + rad, y + h);
    ctx.quadraticCurveTo(x, y + h, x, y + h - rad);
    ctx.lineTo(x, y + rad);
    ctx.quadraticCurveTo(x, y, x + rad, y);
    ctx.closePath();
  }

  function draw() {
    const rows = visibleRows();
    if (!drag) {
      const lanes = LANES.filter(lane => rows.some(row => laneOf(row) === lane));
      const next = lanes.length ? lanes : [''];
      if (next.join(',') !== activeLanes.join(',')) {
        activeLanes = next;
        resize();
      }
    }
    const w = W(), h = cv.height / dpr;
    const gw = gutterW();
    const selRow = rows.find(r => r.id === selectedId) || null;
    ctx.clearRect(0, 0, w, h);

    // Waveform background
    ctx.fillStyle = '#f8fafc';
    ctx.fillRect(gw, RULER_H, trackW(), WAVE_H);

    // Highlight selected cue span across waveform
    if (selRow) {
      const sx0 = Math.max(gw, xAt(selRow.start_ms));
      const sx1 = Math.min(w, xAt(selRow.end_ms));
      if (sx1 > sx0) {
        ctx.fillStyle = 'rgba(15, 107, 88, 0.08)';
        ctx.fillRect(sx0, RULER_H, sx1 - sx0, WAVE_H);
      }
    }

    drawWave(RULER_H + 4, WAVE_H - 8, selRow);

    // Audition selection overlay
    if (selection) {
      const sx0 = Math.max(gw, xAt(selection[0]));
      const sx1 = Math.min(w, xAt(selection[1]));
      if (sx1 > sx0) {
        ctx.fillStyle = 'rgba(36, 95, 209, 0.16)';
        ctx.fillRect(sx0, RULER_H, sx1 - sx0, h - RULER_H);
        ctx.strokeStyle = '#245fd1';
        ctx.lineWidth = 1;
        ctx.strokeRect(sx0 + 0.5, RULER_H + 0.5, sx1 - sx0 - 1, WAVE_H - 1);
      }
    }

    // A-B Loop markers if active
    const loopRange = cfg.getLoopRange?.();
    if (loopRange && loopRange[1] > loopRange[0]) {
      for (const [label, ms] of [['A', loopRange[0]], ['B', loopRange[1]]]) {
        if (ms < view.start || ms > view.end) continue;
        const lx = xAt(ms);
        ctx.strokeStyle = '#7c3aed';
        ctx.lineWidth = 1.5;
        ctx.setLineDash([4, 3]);
        ctx.beginPath();
        ctx.moveTo(lx, RULER_H);
        ctx.lineTo(lx, h);
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.fillStyle = '#7c3aed';
        ctx.fillRect(lx - 7, RULER_H, 14, 13);
        ctx.fillStyle = '#fff';
        ctx.font = 'bold 9.5px system-ui';
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText(label, lx, RULER_H + 6.5);
      }
    }

    // Swimlanes background
    for (let i = 0; i < activeLanes.length; i++) {
      const y0 = laneY(i);
      ctx.fillStyle = i % 2 ? '#f8fafc' : '#ffffff';
      ctx.fillRect(gw, y0, trackW(), LANE_H);
      ctx.fillStyle = '#e5e9f0';
      ctx.fillRect(0, y0 + LANE_H, w, GAP);
    }

    // Parent Gold markers
    const span = view.end - view.start;
    for (const p of cfg.getParents()) {
      if (p.start_ms < view.start || p.start_ms > view.end) continue;
      const x = xAt(p.start_ms);
      if (x < gw) continue;
      ctx.strokeStyle = '#c89b1e';
      ctx.globalAlpha = 0.35;
      ctx.setLineDash([2, 3]);
      ctx.beginPath();
      ctx.moveTo(x, RULER_H);
      ctx.lineTo(x, h);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.globalAlpha = 1;
    }

    // Cue regions (clipped to track area)
    ctx.save();
    ctx.beginPath();
    ctx.rect(gw, RULER_H, trackW(), h - RULER_H);
    ctx.clip();

    for (const r of rows) {
      const li = activeLanes.indexOf(laneOf(r));
      if (li < 0) continue;
      const y0 = laneY(li) + 3;
      const bh = LANE_H - 6;
      const x0 = xAt(r.start_ms);
      const x1 = xAt(r.end_ms);
      const rw = Math.max(4, x1 - x0);
      const isSel = r.id === selectedId || cfg.isMarked(r.id);
      const confirmed = cfg.isConfirmed(r);
      const color = LANE_COLOR[laneOf(r)];

      ctx.fillStyle = color;
      ctx.globalAlpha = isSel ? 0.94 : confirmed ? 0.82 : 0.62;
      roundRect(x0, y0, rw, bh, 4);
      ctx.fill();
      ctx.globalAlpha = 1;

      if (!confirmed) {
        ctx.strokeStyle = isSel ? '#0f172a' : color;
        ctx.lineWidth = isSel ? 2 : 1;
        ctx.setLineDash([3, 2]);
        roundRect(x0 + 0.5, y0 + 0.5, rw - 1, bh - 1, 4);
        ctx.stroke();
        ctx.setLineDash([]);
      } else if (isSel) {
        ctx.strokeStyle = '#0f172a';
        ctx.lineWidth = 2;
        roundRect(x0 + 0.5, y0 + 0.5, rw - 1, bh - 1, 4);
        ctx.stroke();
      }

      // Edge handles for selected region
      if (isSel && rw >= 10) {
        ctx.fillStyle = '#0f172a';
        ctx.fillRect(x0 + 2, y0 + 4, 2.5, bh - 8);
        ctx.fillRect(x0 + rw - 4.5, y0 + 4, 2.5, bh - 8);
      }

      if (rw > 48) {
        ctx.fillStyle = '#ffffff';
        ctx.font = '500 11px -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif';
        ctx.textAlign = 'left';
        ctx.textBaseline = 'middle';
        const prefix = confirmed ? '' : '· ';
        const txt = prefix + (r.ja || r.zh || '');
        const maxChars = Math.max(2, Math.floor((rw - 12) / 11));
        const clipped = txt.length > maxChars ? txt.slice(0, maxChars - 1) + '…' : txt;
        ctx.fillText(clipped, x0 + 6, y0 + bh / 2 + 0.5);
      }
    }
    ctx.restore();

    // Left Gutter (drawn over tracks so scrolling/zooming regions never bleed into labels)
    ctx.fillStyle = '#f1f4f8';
    ctx.fillRect(0, 0, gw, h);
    ctx.strokeStyle = '#dde2ea';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(gw - 0.5, 0);
    ctx.lineTo(gw - 0.5, h);
    ctx.stroke();

    ctx.fillStyle = '#475569';
    ctx.font = '600 10.5px -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif';
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    ctx.fillText(gw < 80 ? '人声波形' : '混合人声波形', 8, RULER_H + WAVE_H / 2);

    for (let i = 0; i < activeLanes.length; i++) {
      const lane = activeLanes[i];
      const y0 = laneY(i);
      ctx.fillStyle = LANE_BG[lane];
      ctx.fillRect(0, y0, gw - 1, LANE_H);
      ctx.fillStyle = LANE_COLOR[lane];
      ctx.beginPath();
      ctx.arc(10, y0 + LANE_H / 2, 3.5, 0, Math.PI * 2);
      ctx.fill();
      ctx.fillStyle = '#1e293b';
      ctx.font = '600 10.5px -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif';
      const lbl = gw < 80 && lane === '' ? '待归属' : LANE_LABEL[lane];
      ctx.fillText(lbl, 18, y0 + LANE_H / 2 + 0.5);
    }

    // Time Ruler
    ctx.fillStyle = '#f1f4f8';
    ctx.fillRect(gw, 0, trackW(), RULER_H);
    ctx.strokeStyle = '#dde2ea';
    ctx.beginPath();
    ctx.moveTo(0, RULER_H - 0.5);
    ctx.lineTo(w, RULER_H - 0.5);
    ctx.stroke();

    const steps = [100, 200, 500, 1000, 2000, 5000, 10000, 30000, 60000, 120000, 300000];
    const step = steps.find(s => s / span * trackW() >= 76) || 600000;
    ctx.fillStyle = '#475569';
    ctx.font = '500 10px "SF Mono", ui-monospace, Menlo, monospace';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    for (let t = Math.ceil(view.start / step) * step; t <= view.end; t += step) {
      const x = xAt(t);
      if (x < gw + 24 || x > w - 24) continue;
      ctx.strokeStyle = '#cbd5e1';
      ctx.beginPath();
      ctx.moveTo(x, RULER_H - 5);
      ctx.lineTo(x, RULER_H);
      ctx.stroke();
      ctx.fillText(cfg.format(t), x, 5);
    }

    // Hover Crosshair
    if (hoverPos && hoverPos.x >= gw && !drag) {
      ctx.strokeStyle = 'rgba(15, 23, 42, 0.22)';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(hoverPos.x + 0.5, RULER_H);
      ctx.lineTo(hoverPos.x + 0.5, h);
      ctx.stroke();
    }

    // Playback Head
    const t = cfg.time();
    if (t >= view.start && t <= view.end) {
      const x = xAt(t);
      if (x >= gw) {
        ctx.strokeStyle = '#dc2626';
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        ctx.moveTo(x, 0);
        ctx.lineTo(x, h);
        ctx.stroke();
        ctx.fillStyle = '#dc2626';
        ctx.beginPath();
        ctx.moveTo(x - 4.5, 0);
        ctx.lineTo(x + 4.5, 0);
        ctx.lineTo(x, 7);
        ctx.closePath();
        ctx.fill();
      }
    }
  }

  function loop() {
    if (dirty || !(cfg?.audio?.paused ?? true)) {
      if (!cfg.isReady || cfg.isReady()) {
        try { draw(); } catch {}
      }
      dirty = false;
    }
    requestAnimationFrame(loop);
  }

  const regionY = row => laneY(activeLanes.indexOf(laneOf(row))) + LANE_H / 2;
  return { regionY, mount, setPeaks, setView, getView, zoom, pan, setSelected, invalidate, clearRange, laneOf, LANE_COLOR };
})();
