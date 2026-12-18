// Integration only. All editing, review decisions, playback and storage use the Run 02 core.
const originalImport = $('file').onchange;
$('file').onchange = async () => {
  try {
    flushEdits();
    const incoming = rebasePreeditProgress(JSON.parse(await $('file').files[0].text()),D,S.binding,test);
    if (incoming.binding !== S.binding || incoming.synthetic !== test)
      throw Error('来源 SHA 或模拟/真人状态不匹配');
    const equal = (left, right) => JSON.stringify(left) === JSON.stringify(right);
    const fields = ['rows', 'operations', 'exclusions', 'text_replacements', 'legacy_sources',
      'editorial_decisions', 'editorial_effort'];
    // A state seeded from the bundled handoff and still untouched holds no local work.
    const seed = (await (await fetch('workbench_data.json', {cache:'no-store'})).json()).review_handoff?.progress;
    const pristine = seed?.binding === S.binding && seed.revision === S.revision &&
      fields.filter(field => field !== 'operations').every(field => equal(S[field], seed[field]));
    if (S.revision > 0 && !pristine && fields.some(field => !equal(S[field], incoming[field]))) {
      msg('备份与当前进度有分歧。请先导出当前进度，在空白浏览器配置中恢复备份。');
      return;
    }
    if (!Number.isSafeInteger(incoming.revision) || incoming.revision < 0) throw Error('版本号无效');
    await originalImport();
  } catch (error) { msg('导入失败：' + error.message); }
};

const editorTimeline = document.createElement('section');
editorTimeline.className = 'timeline-editor';
editorTimeline.setAttribute('aria-label', '发言时间轴');
$('editTitle').after(editorTimeline);
editorTimeline.after($('times'));
a.controls = false;
a.hidden = true;
$('seek').hidden = true;
for (const id of ['play','loopCurrent']) $(id).parentElement.hidden = true;
const waveform = document.createElement('div');
editorTimeline.append(waveform, $('clock'));
$('preview').hidden = true;
const toolbar = document.createElement('div');
toolbar.className = 'bar timeline-actions';
editorTimeline.prepend(toolbar);
const marked = new Set();
function button(label, action) {
  const control = document.createElement('button');
  control.textContent = label;
  control.onclick = action;
  toolbar.append(control);
  return control;
}
const rangeLabel = document.createElement('output');
rangeLabel.setAttribute('aria-live', 'polite');
let auditionRange = null;
function fitWindow() {
  const window = D.windows[win];
  Timeline.setView(window.start_ms, window.end_ms);
}
button('播放 / 暂停', buttonPlayback);
for (const id of ['play', 'loopCurrent', 'context']) toolbar.append($(id));
for (const id of ['play','context']) {
  const playAction = $(id).onclick;
  $(id).onclick = () => { $('loop').checked = false; playAction(); };
}
toolbar.append($('speed'));
$('speed').setAttribute('aria-label', '播放速度');
button('试听选区', () => {
  if (!auditionRange) return msg('在波形空白处拖出试听选区');
  $('loop').checked = false;
  play(...auditionRange);
});
button('循环选区', () => {
  if (!auditionRange) return msg('在波形空白处拖出试听选区');
  $('loopA').value = stamp(auditionRange[0]); $('loopB').value = stamp(auditionRange[1]);
  $('loop').checked = true;
  play(...auditionRange);
});
button('放大', () => Timeline.zoom(0.5));
button('缩小', () => Timeline.zoom(2));
button('全窗口概览', fitWindow);
function focusUtterance() {
  const row = current();
  if (row && valid(row)) Timeline.setView(row.start_ms - 250, row.end_ms + 250);
  else fitWindow();
}
button('适应当前发言', focusUtterance);
button('下一待核窗口', () => navigate(1));
button('撤销调轴／编辑', () => undoOperation());
button('合并选中两条', () => {
  const pair = rows().filter(row => marked.has(row.id)).sort((left,right) => left.start_ms-right.start_ms);
  if (pair.length !== 2) return msg('按 Ctrl 或 Shift 点击两个发言区间');
  mergePreview(pair[0],pair[1]);
});
toolbar.append(rangeLabel);
const help = document.createElement('p');
help.className = 'muted timeline-help';
help.textContent = '点击选中，拖两端调轴，拖中部平移。空白拖选试听，Alt 拖动平移视口，Ctrl／⌘ 滚轮缩放。Ctrl／Shift 点击多选。';
editorTimeline.append(help);
const style = document.createElement('style');
style.textContent = `
  *,*::before,*::after{box-sizing:border-box}
  main,.panel,.timeline-editor,.tl-wrap{min-width:0;max-width:100%}
  .timeline-editor{width:100%;overflow:hidden;border:1px solid #b9c7d2;border-radius:8px}
  .tl-wrap{width:100%;overflow:hidden}
  .tl-canvas{display:block;max-width:100%;touch-action:none}
  .timeline-actions,.timeline-help{padding:8px;margin:0}
  .timeline-actions button{padding:3px 6px;font-size:13px}
  #editor{margin:8px 0;padding:10px}
  #editor h2{margin:0 0 8px;font-size:17px}
  #editor textarea{min-height:42px}
  #times{margin:6px 0}
  #times button{padding:3px 5px;font-size:13px}
  #times input{width:145px;padding:3px}
  #times label{display:block;font-size:13px}
  .timeline-help{font-size:12px}
  input,select,textarea{max-width:100%}
  .merge-partner select{min-width:0;max-width:100%}
  pre{white-space:pre-wrap;overflow-wrap:anywhere}
  #clock{font-variant-numeric:tabular-nums;margin:4px 8px;font-size:13px}
  [hidden]{display:none!important}
`;
document.head.append(style);
Timeline.mount({
  container: waveform,
  audio: a,
  bounds: () => ({start: D.audio_origin_ms, end: D.audio_end_ms}),
  getRows: () => windowRows(),
  getParents: () => D.windows[win].parents.map(id => D.parents[id]),
  isReady: () => Boolean(D && S),
  isReadOnly: () => readOnly,
  isConfirmed: row => acceptedSpeaker(row) !== '待归属',
  isMarked: id => marked.has(id),
  time: now,
  format: stamp,
  audioOrigin: () => D.audio_origin_ms,
  onSeek: ms => {
    stop = null;
    $('loop').checked = false;
    a.currentTime = (ms - D.audio_origin_ms) / 1000;
    sync();
  },
  onRange: (start,end) => {
    auditionRange = [start,end];
    rangeLabel.textContent = '选区 ' + stamp(start) + ' – ' + stamp(end);
  },
  onSelect: (row, additive, focus) => {
    if (additive) {
      if (marked.has(row.id)) marked.delete(row.id); else marked.add(row.id);
      rangeLabel.textContent = '选中 ' + marked.size + ' 条';
    } else {
      marked.clear();
      rangeLabel.textContent = '';
    }
    if (additive) mountedRow = row.id;
    edit(row.id);
    if (focus) $('ja').focus();
  },
  onPreview: row => {
    if (selected !== row.id) return;
    for (const field of ['start_ms','end_ms']) if ($(field)) $(field).value = stamp(row[field]);
  },
  onCommit: (row,start,end) => {
    if (readOnly || (start === row.start_ms && end === row.end_ms)) return;
    const saved = {...clone(row),history:undefined};
    selected = row.id;
    beginOperation('timeline_timing');
    row.start_ms = start; row.end_ms = end;
    mountedRow = row.id;
    invalidate(row,'start_ms');
    history(row,'timeline_timing',saved);
    persist();
    S.active_operation = null;
    edit(row.id);
  },
});
const canvas = waveform.querySelector('canvas');
canvas.tabIndex = 0;
canvas.setAttribute('aria-label','字幕区域时间轴，空格播放或暂停，方向键平移，加减号缩放');
canvas.addEventListener('keydown', event => {
  if (event.key === ' ') buttonPlayback();
  else if (event.key === '+' || event.key === '=') Timeline.zoom(0.5);
  else if (event.key === '-') Timeline.zoom(2);
  else if (event.key === 'ArrowLeft') Timeline.pan(-500);
  else if (event.key === 'ArrowRight') Timeline.pan(500);
  else return;
  event.preventDefault();
});
function buttonPlayback() {
  if (a.paused) { $('loop').checked = false; play(now(), D.windows[win].end_ms); }
  else a.pause();
}
const nativeSync = sync;
sync = () => {
  nativeSync();
  $('clock').textContent = '原片 ' + stamp(now());
  Timeline.invalidate();
};
const baseWindow = setWindow;
setWindow = index => {
  baseWindow(index);
  marked.clear(); auditionRange = null; rangeLabel.textContent = '';
  Timeline.clearRange();
};
let mountedRow = null;
function chooseMergePartner(card, row) {
  if (readOnly) return;
  document.querySelector('.merge-partner')?.remove();
  const candidates = windowRows().filter(other => other.id !== row.id && valid(other));
  if (!valid(row) || !candidates.length) return msg('当前窗口没有其他可合并的有效发言');
  const chooser = document.createElement('div');
  chooser.className = 'bar merge-partner';
  const select = document.createElement('select');
  select.setAttribute('aria-label', '选择合并对象');
  select.add(new Option('请选择要合并的发言', ''));
  const sameSpeaker = candidate => Boolean(row.speaker && row.speaker === candidate.speaker);
  candidates.sort((left,right) =>
    Number(sameSpeaker(right)) - Number(sameSpeaker(left)) ||
    Math.abs(left.start_ms-row.start_ms) - Math.abs(right.start_ms-row.start_ms));
  for (const candidate of candidates) {
    const prefix = sameSpeaker(candidate) ? '同人物候选 · ' : '';
    const text = candidate.zh || candidate.ja;
    select.add(new Option(prefix + stamp(candidate.start_ms) + ' · ' +
      displaySpeaker(candidate) + ' · ' + text.slice(0,60), candidate.id));
  }
  const preview = document.createElement('button');
  preview.textContent = '预览跳合并';
  preview.disabled = true;
  select.onchange = () => { preview.disabled = !select.value; };
  preview.onclick = () => {
    const partner = windowRows().find(other => other.id === select.value && valid(other));
    if (readOnly || !partner || !rows().some(other => other.id === row.id)) return;
    const [first,second] = [row,partner].sort((left,right) =>
      left.start_ms-right.start_ms || S.rows.indexOf(left)-S.rows.indexOf(right));
    chooser.remove();
    mergePreview(first,second);
  };
  const cancel = document.createElement('button');
  cancel.textContent = '取消选择';
  cancel.onclick = () => chooser.remove();
  chooser.append(select,preview,cancel);
  card.querySelector(':scope > .bar').after(chooser);
  select.focus();
}
const baseRender = render;
render = () => {
  baseRender();
  for (const card of $('tracks').querySelectorAll(':scope > .track')) {
    const button = [...card.querySelectorAll(':scope > .bar > button')]
      .find(control => control.textContent === '与下一条合并');
    const row = S.rows.find(record => record.id === card.dataset.id);
    if (button && row) {
      button.textContent = '选择合并对象';
      button.onclick = () => chooseMergePartner(card,row);
    }
  }
  const changed = mountedRow !== selected;
  mountedRow = selected;
  if (changed && current()) {
    marked.clear();
    auditionRange = null;
    rangeLabel.textContent = '';
    Timeline.clearRange();
    focusUtterance();
  }
  const selectedCard = $('editor').closest('.track');
  if (selectedCard) {
    const duplicate = new Set(['试听此发言','循环此发言','立即暂停','就地编辑日中／人物']);
    for (const button of selectedCard.querySelectorAll(':scope > .bar > button')) {
      if (duplicate.has(button.textContent)) button.hidden = true;
    }
  }
  Timeline.setSelected(selected);
  Timeline.invalidate();
};
fetch('peaks.json').then(response => response.json()).then(peaks => Timeline.setPeaks(peaks));

const baselineTrial = $('trial').onclick;
installSentenceEditor();
$('trial').onclick = () => {
  if (D.parents['7'] && D.parents['13']) return baselineTrial();
  const pending = new Set(rows().filter(r => r.pending.length).map(r => r.parent));
  const ids = D.windows.map((window, index) => ({window,index}))
    .filter(({window}) => window.parents.some(id => pending.has(id)))
    .slice(0,6).map(({index}) => index);
  if (ids.length) fillNav(ids);
  msg(ids.length ? '已进入续段待核试审队列' : '当前没有待核窗口');
};

const srtButton = $('srt');
srtButton.textContent = '导出日中 SRT 草稿';
srtButton.onclick = () => {
  flushEdits();
  const active = DraftExport.dialogueRows(rows());
  const failures = DraftExport.validate(S, active, valid, ['ja']);
  if (failures.length) {
    msg('草稿导出已阻止：请检查正文、时间、ID 或覆盖窗合并 ' + failures.join('、'));
    return;
  }
  const ready = DraftExport.exportable(active), pending = DraftExport.pendingTranslation(active);
  download((test ? 'SIMULATED_' : '') + 'DRAFT_日中字幕.srt',
    DraftExport.srt(ready, stamp, speakerName), 'text/plain;charset=utf-8');
  msg('已导出 ' + ready.length + ' 条日中字幕' + (pending.length
    ? '；' + pending.length + ' 条待翻译未导出：' + pending.map(row => row.id).join('、') : '') + '。');
};

const assButton = document.createElement('button');
assButton.id = 'ass';
assButton.textContent = '导出三人 ASS 候选';
$('srt').after(assButton);
assButton.onclick = async () => {
  flushEdits();
  const active = DraftExport.dialogueRows(rows());
  const failures = DraftExport.validate(S, active, valid);
  if (failures.length) {
    msg('草稿导出已阻止：请检查中文、时间、ID 或覆盖窗合并 ' + failures.join('、'));
    return;
  }
  const names = { A: '巡', B: '纱兰兰', C: '羽那' };
  const time = ms => stamp(Math.round(ms / 10) * 10).replace(/^0(?=\d:)/, '').slice(0, -1);
  const events = DraftExport.exportable(active).sort((x, y) => x.start_ms - y.start_ms).map(r => {
    const person = r.speaker;
    const text = r.zh.replace(/[{}]/g, ch => ch === '{' ? '｛' : '｝').replace(/\r?\n/g, '\\N');
    const end = Math.max(r.end_ms, Math.round(r.start_ms / 10) * 10 + 10);
    return `Dialogue: 0,${time(r.start_ms)},${time(end)},${names[person] || '待归属'},${speakerName(person)},0,0,0,,${text}`;
  });
  const header = await fetch('ass_header.json').then(response => response.json());
  download((test ? 'SIMULATED_' : '') + '三人审核候选.ass',
    header + '\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n' + events.join('\n') + '\n', 'text/plain;charset=utf-8');
};
