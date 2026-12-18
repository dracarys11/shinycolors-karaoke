// The shared Run 02 editor owns draft rows, playback, import/export and storage.
function installSentenceEditor() {
  const el = (tag, text) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const box = el('section');
  box.id = 'sentenceEvidence';
  box.setAttribute('aria-label', '逐句校对');
  $('ja').closest('label').after(box);
  const effortLabel = el('p');
  effortLabel.id = 'editorEffort';
  effortLabel.className = 'muted';
  $('stats').after(effortLabel);
  const nav = el('div');
  nav.id = 'preeditNavigation';
  nav.className = 'bar';
  nav.hidden = true;
  const scope = el('select');
  scope.id = 'preeditScope';
  const queueLabels = {all:'全部候选',text:'正文争议',identity:'说话人待归属',timing:'时间疑点'};
  for (const [key,label] of Object.entries(queueLabels)) scope.add(new Option(label,key));
  const navLabel = el('label','查看 ');
  navLabel.append(scope);
  const back = el('button','上一处'), forward = el('button','下一处'), queueStatus = el('span');
  back.id = 'preeditBack';
  forward.id = 'preeditNext';
  queueStatus.id = 'preeditQueueStatus';
  queueStatus.setAttribute('role','status');
  nav.append(navLabel,back,forward,queueStatus);
  effortLabel.before(nav);
  const css = el('style');
  css.textContent = '#sentenceEvidence{margin:8px 0 14px;padding:10px 14px;border-left:3px solid #b4c3ce;background:white;overflow-wrap:anywhere}#sentenceEvidence label{display:block}#sentenceEvidence h3{margin:0 0 6px;font-size:1rem}#sentenceEvidence small{display:block;color:#52616a}#sentenceEvidence details{margin:.45em 0}#sentenceEvidence .word{padding:2px 5px;margin:2px}#sentenceEvidence textarea{min-height:2.8em}#sentenceEvidence p{margin:.35em 0}#preeditQueueStatus{font-size:.9em}';
  document.head.append(css);

  const idleMs = 30000;
  let activeId = null, lastInput = 0, accounted = 0, dirty = false, audition = null;
  function effort(id) {
    S.editorial_effort ??= {version:1, since:new Date().toISOString(), by_cue:{}};
    return S.editorial_effort.by_cue[id] ??= {active_ms:0, auditions:0, relistens:0};
  }
  function accrue(time = performance.now()) {
    if (!activeId || readOnly) return;
    const end = Math.min(time, lastInput + idleMs);
    const delta = Math.floor(end - accounted);
    if (delta > 0) {
      effort(activeId).active_ms += delta;
      accounted += delta;
      dirty = true;
    }
    if (time >= lastInput + idleMs) activeId = null;
  }
  function engaged(event) {
    if (!S || !selected || readOnly || !document.hasFocus() || document.hidden || !event.isTrusted) return;
    if (!event.target.closest('#editor,#tracks,#undo,#saveWindow,#add,#windows,#next,#prev,#go,#preeditNavigation')) return;
    const time = performance.now();
    accrue(time);
    if (activeId !== selected) accounted = time;
    activeId = selected;
    lastInput = time;
  }
  for (const event of ['pointerdown','keydown','input']) document.addEventListener(event, engaged, true);
  function updateCounts() {
    if (!S) return;
    const all = Object.values(S.editorial_effort?.by_cue || {});
    const row = S.editorial_effort?.by_cue[selected];
    const returns = (S.editorial_decisions || []).filter(x => x.action === 'return');
    const fmt = ms => Math.floor(ms / 60000) + '分' + Math.floor(ms / 1000 % 60) + '秒';
    effortLabel.textContent = (test ? '模拟操作 · ' : '') + '交互活跃时间 ' +
      fmt(all.reduce((sum,x) => sum + x.active_ms,0)) + ' · 主动回听 ' +
      all.reduce((sum,x) => sum + x.relistens,0) + ' 次 · 复审退回 ' + returns.length + ' 次' +
      (selected ? ' ｜ 当前句 ' + fmt(row?.active_ms || 0) + ' · 回听 ' + (row?.relistens || 0) +
        ' 次 · 退回 ' + returns.filter(x => x.row_id === selected).length + ' 次' : '');
  }
  const saveProgress = persist;
  persist = () => {
    accrue();
    const ok = saveProgress();
    if (ok) dirty = false;
    updateCounts();
    return ok;
  };
  function checkpoint(stopClock) {
    if (!S || readOnly) return;
    accrue();
    if (stopClock) activeId = null;
    if (dirty) persist();
  }
  window.addEventListener('pagehide', () => checkpoint(true));
  window.addEventListener('blur', () => checkpoint(true));
  document.addEventListener('visibilitychange', () => { if (document.hidden) checkpoint(true); });
  setInterval(() => checkpoint(false), 10000);
  $('backup').addEventListener('click', () => checkpoint(true), true);
  $('file').addEventListener('change', () => checkpoint(true), true);

  // Count an explicit replay only after media advances inside that bounded audition.
  const nativePlay = play;
  play = (lo,hi) => {
    const r = current();
    audition = r && valid(r) && !readOnly && hi > lo &&
      (lo >= r.start_ms && hi <= r.end_ms || wordPlayback) ? {id:r.id, lo, hi, started:false} : null;
    nativePlay(lo,hi);
  };
  let wordPlayback = false;
  function heard() {
    if (!audition?.started || readOnly || a.seeking) return;
    const t = now();
    if (t <= audition.lo || t > audition.hi + 300) return;
    const metric = effort(audition.id);
    if (metric.auditions > 0) metric.relistens++;
    metric.auditions++;
    audition = null;
    dirty = true;
    updateCounts();
  }
  // timeupdate runs before the core stops a short cue. A superseding seek cannot count as a listen.
  a.addEventListener('playing', () => { if (audition) audition.started = true; });
  a.addEventListener('timeupdate', () => { if (!a.paused) heard(); }, true);
  a.addEventListener('pause', () => {
    if (a.paused) { heard(); audition = null; }
  }, true);
  a.addEventListener('error', () => { audition = null; });

  const nativeInvalidate = invalidate;
  invalidate = (row,field) => {
    nativeInvalidate(row,field);
    if (field !== 'ja' && field !== 'zh') return;
    // The accepted version remains in the input. An edited working copy has its own status.
    if (row.human_accepted === true) row.human_accepted = false;
    if (row.acceptance === 'HumanAccepted') row.acceptance = 'Candidate';
    if (row.audio_verified === true) row.audio_verified = false;
  };
  const completed = {keep:'保留现稿', adopt:'用所选原文替换本句', recommend:'采用主脑建议',
    rewrite:'人工改写', pending:'待回听', return:'复审退回'};
  const models = {qwen:'Qwen · 逐句证据', hydrogen:'Hydrogen · 专名与句意', flash:'Flash · 短回应',
    fw:'FW · 定位', scribe:'Scribe v2 · 词时轴', transcribe:'Transcribe · 争议备查', unplaced:'邻近未定位的原句'};
  const range = (lo,hi) => stamp(lo) + '–' + stamp(hi);
  const scopeLabel = {text:'正文',identity:'身份',timing:'时间'};
  const sections = {AUTO_CORRECT:'主脑预校正',RECOMMENDED_CORRECTION:'主脑推荐稿',HUMAN_DECISION:'主脑预编辑'};
  let packageRows;
  function packageRow(id) {
    if (!packageRows) packageRows = new Map(D.rows.map(r => [r.id,r]));
    return packageRows.get(id);
  }
  function preeditOf(row) {
    if (!row || row.merge_parents || row.split_from) return null;
    return D.parents[row.parent]?.editorial?.preedit || packageRow(row.id)?.preedit || null;
  }
  function machineIssues(row) {
    const record = preeditOf(row);
    const issues = (record?.issues || []).filter(i => i.needs_human !== false);
    if (record?.text_needs_human && !issues.some(i => i.scope === 'text'))
      issues.push({scope:'text',reason:record.recommendation?.reason || '本句正文需结合原音决定。'});
    return issues.map((issue,index) => ({...issue,scope:issue.scope || 'text',key:issue.id ||
      [row.parent,issue.scope || 'text',issue.kind || 'decision',index].join('/')}));
  }
  function decisionStillApplies(decision,ja,fragment) {
    if (!decision || ['pending','return'].includes(decision.action)) return false;
    const approved = decision.after_ja;
    if (approved === ja) return true;
    if (!fragment || !approved) return false;
    const at = approved.indexOf(fragment);
    if (at < 0 || approved.indexOf(fragment,at+1) >= 0) return false;
    // A later change elsewhere in the sentence does not reopen this exact fragment.
    let prefix = 0, suffix = 0;
    const length = Math.min(approved.length,ja.length);
    while (prefix < length && approved[prefix] === ja[prefix]) prefix++;
    while (suffix < length-prefix && approved.at(-1-suffix) === ja.at(-1-suffix)) suffix++;
    return at + fragment.length <= prefix || at >= approved.length-suffix;
  }
  function pendingIssues(row) {
    const decisions = (S.editorial_decisions || []).filter(d => d.row_id === row.id);
    const retained = machineIssues(row).filter(issue => {
      if (issue.scope === 'identity') return acceptedSpeaker(row) === '待归属';
      if (issue.scope === 'timing') return !review(row).timing;
      if (review(row).text) return false;
      const last = decisions.findLast(d => d.preedit_issue_key === issue.key);
      return !decisionStillApplies(last,row.ja,last?.resolved_fragment || issue.draft_fragment);
    });
    // An editor can reopen a previously settled sentence, including an automatic correction.
    const latest = decisions.findLast(d => !d.preedit_issue_key || d.preedit_issue_key === 'manual-text');
    if (latest && ['return','pending'].includes(latest.action) && !review(row).text)
      retained.push({scope:'text',key:'manual-text',reason:latest.reason,start_ms:latest.start_ms,
        end_ms:latest.end_ms,alternatives:latest.sources});
    return retained;
  }
  function inScope(row,filter,issues) {
    if (filter === 'all') return true;
    if (filter === 'identity') return DraftExport.isDialogue(row) && acceptedSpeaker(row) === '待归属';
    return issues.some(i => i.scope === filter);
  }
  function windowOf(row) {
    const byParent = D.windows.findIndex(w => w.parents.includes(row.parent));
    if (byParent >= 0) return byParent;
    if (Number.isInteger(row.workbench_window)) return row.workbench_window;
    return D.windows.findIndex(w => row.start_ms < w.end_ms && row.end_ms > w.start_ms);
  }
  function openRow(row) {
    if (!row) return;
    const index = windowOf(row);
    if (index < 0) return;
    if (navIds && !navIds.includes(index)) fillNav(D.windows.map((_,i) => i));
    if (win !== index) setWindow(index);
    edit(row.id);
  }
  function step(direction) {
    const visible = rows().filter(r => inScope(r,scope.value,pendingIssues(r)));
    if (!visible.length) return render();
    const idx = visible.findIndex(r => r.id === selected);
    const pick = idx < 0 ? (direction < 0 ? visible.length-1 : 0) :
      (idx + direction + visible.length) % visible.length;
    openRow(visible[pick]);
  }
  scope.onchange = () => step(0);
  back.onclick = () => step(-1);
  forward.onclick = () => step(1);
  const canonicalCue = row => row.source_cue_number ?? D.parents[row.parent]?.source_cue_number ??
    packageRow(row.id)?.source_cue_number;
  const originalGo = $('go').onclick;
  $('go').onclick = () => {
    const wanted = $('jump').value.trim();
    const row = wanted && rows().find(r => String(canonicalCue(r) ?? '') === wanted);
    if (!row) return originalGo();
    scope.value = 'all';
    openRow(row);
  };
  function syncQueue() {
    const active = rows();
    if (!active.some(r => preeditOf(r))) { nav.hidden = true; return; }
    nav.hidden = false;
    const issues = new Map(active.map(r => [r.id,pendingIssues(r)]));
    const queues = {};
    for (const option of scope.options) {
      const key = option.value;
      queues[key] = active.filter(r => inScope(r,key,issues.get(r.id)));
      option.textContent = queueLabels[key] + '（' + queues[key].length + '）';
    }
    const visible = queues[scope.value];
    const selectedIndex = visible.findIndex(r => r.id === selected);
    back.disabled = forward.disabled = !visible.length;
    queueStatus.textContent = !visible.length ? '本类暂无待处理项。' : selectedIndex < 0 ?
      '按「下一处」进入本类待处理项。' : (selectedIndex+1) + ' / ' + visible.length;
    const activeById = new Map(active.map(r => [r.id,r]));
    const visibleIds = new Set(visible.map(r => r.id));
    for (const track of $('tracks').querySelectorAll(':scope > .track')) {
      const row = activeById.get(track.dataset.id);
      track.hidden = !visibleIds.has(track.dataset.id);
      if (!row) continue;
      const cue = canonicalCue(row);
      const title = track.firstElementChild;
      if (cue != null) title.textContent = title.textContent.replace(/原句 #.*$/,'原句 #' + cue);
      if (cue != null && row.id === selected) $('editTitle').textContent = '编辑发言 · 原句 #' + cue;
      if (!preeditOf(row)) continue;
      const textPending = issues.get(row.id).some(i => i.scope === 'text');
      const tags = [textPending ? '正文有争议' : '正文无待裁决项',
        acceptedSpeaker(row) === '待归属' ? '声音待归属' : '身份已接受'];
      if (issues.get(row.id).some(i => i.scope === 'timing')) tags.push('时间待核');
      if (row.note) tags.push(row.note);
      track.querySelector(':scope > .muted').textContent = tags.join(' · ');
    }
    $('stats').textContent = active.length + ' 条候选 · 正文争议 ' + queues.text.length +
      ' 条 · 说话人待归属 ' + queues.identity.length + ' 条 · 时间疑点 ' + queues.timing.length + ' 条';
  }
  function evidenceText(source) {
    const time = Number.isInteger(source.start_ms) && Number.isInteger(source.end_ms) ?
      ' · ' + range(source.start_ms,source.end_ms) : '';
    const ref = typeof source.ref === 'string' ? source.ref : source.ref?.path;
    return (source.model || source.role || source.kind || '证据') + '　' + (source.text || '') +
      time + (ref ? ' · ' + ref : '');
  }
  function playRange(lo,hi) {
    lo = Math.max(lo,D.audio_origin_ms);
    hi = Math.min(hi,D.audio_end_ms);
    if (!Number.isFinite(lo) || !Number.isFinite(hi) || hi <= lo) return msg('片段超出本窗试听范围。');
    $('loop').checked = false;
    wordPlayback = true;
    try { play(lo,hi); } finally { wordPlayback = false; }
  }
  function snapshot(source) {
    const {words,...fields} = source;
    return clone(fields);
  }
  function draw(row) {
    box.replaceChildren();
    if (!row) return;
    const ids = row.merge_parents || (row.parent ? [row.parent] : []);
    const cards = ids.map(id => D.parents[id]?.editorial).filter(Boolean);
    const derived = row.split_from || row.merge_parents;
    const record = preeditOf(row);
    const issues = pendingIssues(row);
    let applyRecommendation;
    const seed = derived ? '人工拆并稿 · 证据来自原句' : cards[0]?.seed === 'qwen' ? '起稿来源 · Qwen' :
      cards[0]?.seed === 'saved' ? '起稿来源 · 已保存的人工正文' : '起稿来源 · 既有工作稿';
    const hasHumanText = row.human_accepted || review(row).text || row.ja !== record?.candidate;
    let heading = seed;
    if (record) {
      heading = sections[record.level];
      if (record.protected && DraftExport.isDialogue(row) && row.ja === record.candidate) heading = '已保存的人工稿';
      else if (hasHumanText) heading = '当前人工工作稿';
      else if (record.disposition === 'KEEP_DRAFT' && !record.edits?.length && !record.recommendation &&
               !issues.some(i => i.scope === 'text' || i.scope === 'timing')) heading = '已核对，保留原稿';
    }
    box.append(el('h3',heading || '主脑预编辑'));
    if (record) {
      const auditionCue = el('button','试听本句');
      auditionCue.id = 'preeditPlay';
      auditionCue.disabled = !valid(row);
      auditionCue.onclick = () => playRange(row.start_ms,row.end_ms);
      box.append(auditionCue);
      const edits = record.edits || [];
      if (edits.length) for (const change of edits)
        box.append(el('p',(row.ja === record.candidate ? '已校正　' : '原预编辑　') +
          change.before + ' → ' + change.after + '　' + change.reason));
      const recommendation = record.recommendation;
      if (recommendation) {
        const proposal = el('p','主脑建议　' + recommendation.text + '　' + recommendation.reason + ' ');
        if (row.ja === record.candidate && recommendation.text !== row.ja && !readOnly) {
          applyRecommendation = el('button','采用此建议');
          proposal.append(applyRecommendation);
        }
        box.append(proposal);
      }
      if (!issues.some(i => i.scope === 'text')) box.append(el('small','本句正文没有待裁决项。'));
      if (issues.length) {
        const pending = el('div');
        pending.id = 'preeditIssues';
        for (const issue of issues) {
          const line = el('p',(scopeLabel[issue.scope] || '争议') + '待核　' +
            (issue.draft_fragment ? '「' + issue.draft_fragment + '」　' : '') + issue.reason + ' ');
          const lo = issue.start_ms ?? row.start_ms, hi = issue.end_ms ?? row.end_ms;
          if (Number.isInteger(lo) && Number.isInteger(hi) && hi > lo) {
            const listen = el('button','试听争议 ' + range(lo,hi));
            listen.onclick = () => playRange(lo,hi);
            line.append(listen);
          }
          pending.append(line);
          if (issue.alternatives?.length) {
            const alternatives = el('details');
            alternatives.append(el('summary','候选片段（' + issue.alternatives.length + '）'));
            for (const alternative of issue.alternatives) alternatives.append(el('p',evidenceText(alternative)));
            pending.append(alternatives);
          }
        }
        box.append(pending);
      }
      const audit = el('details');
      audit.id = 'preeditAudit';
      audit.append(el('summary','预编辑记录与依据'),el('p','Qwen 原稿　' + (record.original_qwen ?? '本句无定位稿')),
        el('p','校正前　' + record.before),el('p','候选正文　' + record.candidate));
      for (const change of edits) {
        audit.append(el('p','字符 [' + change.start + ', ' + change.end + ')　' + change.before + ' → ' +
          change.after + ' · ' + change.reason + ' · 置信 ' + change.confidence +
          (change.needs_human ? ' · 待人工' : ' · 已预校正')));
        for (const src of change.evidence || []) audit.append(el('small',evidenceText(src)));
      }
      for (const src of recommendation?.evidence || []) audit.append(el('small',evidenceText(src)));
      box.append(audit);
    }
    const choices = [];
    function choice(parent, label, source, role) {
      const line = el('label');
      if (role) line.dataset.role = role;
      const check = el('input');
      check.type = 'checkbox';
      const text = el('span', label + '　' + source.text);
      line.title = evidenceText(source);
      if (source.precision === 'unplaced') text.append('（归属待核）');
      line.append(check, ' ', text);
      parent.append(line);
      choices.push({check,source});
      return check;
    }
    const evidence = role => cards.flatMap(c => c.sources?.[role] || []);
    const more = el('details');
    more.id = 'preeditEvidence';
    more.append(el('summary', '模型原文、词时轴与前后文'));
    box.append(more);
    for (const role of ['hydrogen','flash']) {
      const list = evidence(role);
      for (const src of list) choice(more, models[role], src,role);
      if (!list.length) more.append(el('small', models[role] + '　无本句定位'));
    }
    if (evidence('hydrogen').length || evidence('flash').length)
      more.append(el('small', '逐句模型按文字估计定位。来源窗时间可在各条原文上查看。'));
    for (const src of evidence('unplaced')) choice(more, models.unplaced + ' · ' + src.model, src,'unplaced');
    for (const role of ['qwen','fw','transcribe']) for (const src of evidence(role)) choice(more, models[role], src,role);
    if (!evidence('scribe').length) more.append(el('small', 'Scribe v2　此句没有词时轴材料'));
    for (const src of evidence('scribe')) {
      if (src.text) choice(more, models.scribe, src,'scribe');
      more.append(el('p', '前后文　' + (src.words || []).map(w => w.text).join('')));
      const times = el('details');
      times.append(el('summary', '按词试听并引用 · 原片时间'));
      more.append(times);
      const picked = el('div'), tokens = el('div');
      times.append(picked,tokens);
      let previous;
      for (const w of src.words || []) {
        if (!w.text.trim()) continue;
        const word = el('button', w.text + ' ' + stamp(w.start_ms).slice(3));
        word.className = 'word';
        word.title = range(w.start_ms,w.end_ms);
        word.onclick = () => {
          if (previous) {
            previous.check.checked = false;
            choices.splice(choices.indexOf(previous),1);
          }
          picked.replaceChildren();
          const check = choice(picked, '选词', {...snapshot(src), ...w, records:[w.record], precision:'word'});
          check.checked = true;
          previous = choices.at(-1);
          playRange(w.start_ms,w.end_ms);
        };
        tokens.append(word);
      }
    }
    const form = el('details');
    form.id = 'disputeForm';
    form.append(el('summary', '裁决正文争议或复审退回'));
    const issueSelect = el('select');
    issueSelect.id = 'preeditDispute';
    issueSelect.setAttribute('aria-label','选择正文争议');
    for (const issue of issues.filter(i => i.scope === 'text')) issueSelect.add(new Option(issue.reason,issue.key));
    issueSelect.add(new Option('其他正文争议','manual-text'));
    if (record) form.append(issueSelect);
    const action = el('select');
    action.id = 'disputeAction';
    action.setAttribute('aria-label','人工裁决');
    for (const [key,label] of Object.entries(completed))
      if (key !== 'recommend' || applyRecommendation) action.add(new Option(label,key));
    const reason = el('textarea');
    reason.id = 'disputeReason';
    reason.setAttribute('aria-label','争议片段与理由');
    reason.placeholder = '争议片段或退回理由';
    const revised = el('textarea');
    revised.id = 'disputeRevision';
    revised.setAttribute('aria-label','人工改写全文');
    revised.placeholder = '人工改写后的本句全文';
    revised.hidden = true;
    action.onchange = () => {
      revised.hidden = action.value !== 'rewrite';
      if (!revised.hidden && !revised.value) revised.value = row.ja;
    };
    const submit = el('button','记录');
    submit.id = 'recordDecision';
    form.append(action,reason,revised,submit);
    box.append(form);
    const logs = (S.editorial_decisions || []).filter(d => d.row_id === row.id || d.parents?.some(id => ids.includes(id)));
    if (logs.length) {
      const past = el('details');
      past.id = 'sentenceDecisions';
      past.append(el('summary','裁决记录（' + logs.length + '）'));
      for (const d of logs) {
        past.append(el('p', completed[d.action] + ' · ' + d.at + ' · ' + range(d.start_ms,d.end_ms) +
          ' · ' + d.reason + '　' + d.before_ja + ' → ' + d.after_ja));
        for (const s of d.sources || []) past.append(el('small', (s.model || '当前工作稿') + '　' + s.text + '　' +
          range(s.start_ms,s.end_ms) + (['window','unplaced'].includes(s.precision) ? '（来源窗）' : '')));
      }
      box.append(past);
    }
    submit.onclick = () => {
      if (readOnly || !valid(row)) return msg('请先选择时段有效的发言');
      const kind = action.value, issue = issues.find(i => i.key === issueSelect.value);
      const note = reason.value.trim() || (['keep','adopt','recommend','rewrite'].includes(kind) && issue?.reason);
      const sources = kind === 'recommend' ? (record.recommendation.evidence || []).map(snapshot) :
        choices.filter(x => x.check.checked).map(x => snapshot(x.source));
      if (!note) return msg('请写下争议片段或退回理由');
      if (kind === 'adopt' && sources.length !== 1) return msg('采用原文时请勾选一条完整的本句候选；合并多个片段可用人工改写');
      if (kind === 'rewrite' && !revised.value.trim()) return msg('请填写人工改写后的本句');
      flushEdits();
      const prior = row.ja;
      if (kind === 'recommend' && row.ja !== record.candidate) return msg('当前正文已有编辑，可用人工改写保留这些修改。');
      if (kind === 'adopt' || kind === 'rewrite' || kind === 'recommend') {
        row.ja = kind === 'recommend' ? record.recommendation.text : kind === 'adopt' ? sources[0].text : revised.value;
        $('ja').value = row.ja;
        invalidate(row,'ja');
      }
      if (kind === 'pending' || kind === 'return') invalidate(row,'ja');
      if (!sources.length) {
        if (issue?.alternatives) sources.push(...issue.alternatives.map(snapshot));
        if (!record && !derived && cards[0]?.seed === 'qwen') sources.push(...evidence('qwen').map(snapshot));
        sources.push({model:null, ref:'working_draft', text:prior, precision:'cue',
          start_ms:row.start_ms,end_ms:row.end_ms});
      }
      (S.editorial_decisions ??= []).push({id:crypto.randomUUID(), at:new Date().toISOString(),
        actor:test ? 'simulated_editor' : 'local_human_editor', row_id:row.id, parents:ids,
        ...(record ? {preedit_issue_key:issueSelect.value,draft_fragment:issue?.draft_fragment ?? null,
          resolved_fragment:kind === 'recommend' ? record.recommendation.after : issue?.draft_fragment ?? null} : {}),
        start_ms:issue?.start_ms ?? row.start_ms, end_ms:issue?.end_ms ?? row.end_ms, action:kind, reason:note, sources,
        before_ja:prior, after_ja:row.ja});
      history(row,'editorial_' + kind,{ja:prior});
      // Re-enter the ordinary editor to refresh its fields and reset the cancel snapshot.
      const saved = persist();
      edit(row.id);
      if (saved) msg('已记录' + completed[kind]);
    };
    if (applyRecommendation) applyRecommendation.onclick = () => {
      const rec = record.recommendation;
      const related = issues.find(i => i.scope === 'text' && rec.before && i.draft_fragment === rec.before);
      issueSelect.value = related?.key || 'manual-text';
      action.value = 'recommend';
      reason.value = rec.reason;
      submit.click();
    };
  }
  const oldRender = render;
  render = () => {
    // The core selects the next row before render. Charge elapsed time to its original row.
    if (activeId && activeId !== selected) {
      const t = performance.now();
      accrue(t);
      if (activeId) { activeId = selected; accounted = t; }
    }
    oldRender();
    draw(current());
    syncQueue();
    updateCounts();
  };
  if (S && selected) { draw(current()); syncQueue(); updateCounts(); }
}
