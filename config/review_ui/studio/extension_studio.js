/* Studio Extension: integrates sentence preedit evidence, ASR comparison, effort tracking, timeline mount, and bilingual SRT/ASS exports over core.js. */
(function () {
  const el = (tag, text, cls) => {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  };

  function installSentenceEditor() {
    const box = el('section');
    box.id = 'sentenceEvidence';
    box.setAttribute('aria-label', '逐句校对与多模型证据');
    document.querySelector('.bilingual-grid').after(box);

    const effortLabel = $('editorEffort');
    const nav = $('preeditNavigation');
    const scope = $('preeditScope');
    const queueLabels = { all: '全部候选', text: '正文争议', identity: '身份待核', timing: '时间疑点' };
    scope.replaceChildren();
    for (const [k, label] of Object.entries(queueLabels)) scope.add(new Option(label, k));
    const back = $('preeditBack');
    const forward = $('preeditNext');
    const queueStatus = $('preeditQueueStatus');

    const idleMs = 30000;
    let activeId = null, lastInput = 0, accounted = 0, dirty = false, audition = null;

    function effort(id) {
      S.editorial_effort ??= { version: 1, since: new Date().toISOString(), by_cue: {} };
      return S.editorial_effort.by_cue[id] ??= { active_ms: 0, auditions: 0, relistens: 0 };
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
      if (!event.target.closest('#editor,#tracks,#undo,#saveWindow,#add,#windows,#next,#prev,#go,#preeditNavigation,.deck-panel')) return;
      const time = performance.now();
      accrue(time);
      if (activeId !== selected) accounted = time;
      activeId = selected;
      lastInput = time;
    }
    for (const event of ['pointerdown', 'keydown', 'input']) document.addEventListener(event, engaged, true);

    function updateCounts() {
      if (!S) return;
      const all = Object.values(S.editorial_effort?.by_cue || {});
      const row = S.editorial_effort?.by_cue[selected];
      const returns = (S.editorial_decisions || []).filter(x => x.action === 'return');
      const fmt = ms => Math.floor(ms / 60000) + ':' + String(Math.floor(ms / 1000 % 60)).padStart(2, '0');
      effortLabel.textContent = (test ? '模拟 · ' : '') +
        '活跃 ' + fmt(all.reduce((sum, x) => sum + x.active_ms, 0)) +
        ' · 回听 ' + all.reduce((sum, x) => sum + x.relistens, 0) +
        ' · 退回 ' + returns.length +
        (selected ? ' ｜ 本句 ' + fmt(row?.active_ms || 0) + ' · 回听 ' + (row?.relistens || 0) : '');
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

    const nativePlay = play;
    let wordPlayback = false;
    play = (lo, hi) => {
      const r = current();
      audition = r && valid(r) && !readOnly && hi > lo &&
        (lo >= r.start_ms && hi <= r.end_ms || wordPlayback) ? { id: r.id, lo, hi, started: false } : null;
      nativePlay(lo, hi);
    };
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
    a.addEventListener('playing', () => { if (audition) audition.started = true; });
    a.addEventListener('timeupdate', () => { if (!a.paused) heard(); }, true);
    a.addEventListener('pause', () => { if (a.paused) { heard(); audition = null; } }, true);
    a.addEventListener('error', () => { audition = null; });

    const nativeInvalidate = invalidate;
    invalidate = (row, field) => {
      nativeInvalidate(row, field);
      if (field !== 'ja' && field !== 'zh') return;
      if (row.human_accepted === true) row.human_accepted = false;
      if (row.acceptance === 'HumanAccepted') row.acceptance = 'Candidate';
      if (row.audio_verified === true) row.audio_verified = false;
    };

    const completed = {
      keep: '保留现稿', adopt: '采用所选原文', recommend: '采用主脑建议',
      rewrite: '人工改写', pending: '标为待回听', return: '复审退回'
    };
    const models = {
      qwen: 'Qwen3-ASR', hydrogen: 'Hydrogen', flash: 'Gemini Flash',
      fw: 'Faster-Whisper', scribe: 'Scribe v2', transcribe: 'Transcribe', unplaced: '邻近未定位'
    };
    const precisionLabels = { cue: '逐句对齐', window: '窗口投影', unplaced: '归属待核', word: '逐词' };
    const range = (lo, hi) => stamp(lo) + '–' + stamp(hi);
    const scopeLabel = { text: '正文', identity: '身份', timing: '时间' };
    const sections = { AUTO_CORRECT: '主脑预校正', RECOMMENDED_CORRECTION: '主脑推荐稿', HUMAN_DECISION: '多模型核对' };

    let packageRows;
    function packageRow(id) {
      if (!packageRows) packageRows = new Map(D.rows.map(r => [r.id, r]));
      return packageRows.get(id);
    }
    function preeditOf(row) {
      if (!row || row.merge_parents || row.split_from) return null;
      return D.parents[row.parent]?.editorial?.preedit || packageRow(row.id)?.preedit || null;
    }
    function machineIssues(row) {
      const record = preeditOf(row);
      const issues = (record?.issues || []).filter(i => i.needs_human !== false);
      if (record?.text_needs_human && !issues.some(i => i.scope === 'text')) {
        issues.push({ scope: 'text', reason: record.recommendation?.reason || '本句正文需结合原音决定。' });
      }
      return issues.map((issue, index) => ({
        ...issue,
        scope: issue.scope || 'text',
        key: issue.id || [row.parent, issue.scope || 'text', issue.kind || 'decision', index].join('/')
      }));
    }
    function decisionStillApplies(decision, ja, fragment) {
      if (!decision || ['pending', 'return'].includes(decision.action)) return false;
      const approved = decision.after_ja;
      if (approved === ja) return true;
      if (!fragment || !approved) return false;
      const at = approved.indexOf(fragment);
      if (at < 0 || approved.indexOf(fragment, at + 1) >= 0) return false;
      let prefix = 0, suffix = 0;
      const length = Math.min(approved.length, ja.length);
      while (prefix < length && approved[prefix] === ja[prefix]) prefix++;
      while (suffix < length - prefix && approved.at(-1 - suffix) === ja.at(-1 - suffix)) suffix++;
      return at + fragment.length <= prefix || at >= approved.length - suffix;
    }
    function pendingIssues(row) {
      const decisions = (S.editorial_decisions || []).filter(d => d.row_id === row.id);
      const retained = machineIssues(row).filter(issue => {
        if (issue.scope === 'identity') return acceptedSpeaker(row) === '待归属';
        if (issue.scope === 'timing') return !review(row).timing;
        if (review(row).text) return false;
        const last = decisions.findLast(d => d.preedit_issue_key === issue.key);
        return !decisionStillApplies(last, row.ja, last?.resolved_fragment || issue.draft_fragment);
      });
      const latest = decisions.findLast(d => !d.preedit_issue_key || d.preedit_issue_key === 'manual-text');
      if (latest && ['return', 'pending'].includes(latest.action) && !review(row).text) {
        retained.push({
          scope: 'text', key: 'manual-text', reason: latest.reason,
          start_ms: latest.start_ms, end_ms: latest.end_ms, alternatives: latest.sources
        });
      }
      return retained;
    }
    function inScope(row, filter, issues) {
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
      if (navIds && !navIds.includes(index)) fillNav(D.windows.map((_, i) => i));
      if (win !== index) setWindow(index);
      edit(row.id);
    }
    function step(direction) {
      const visible = rows().filter(r => inScope(r, scope.value, pendingIssues(r)));
      if (!visible.length) return render();
      const idx = visible.findIndex(r => r.id === selected);
      const pick = idx < 0 ? (direction < 0 ? visible.length - 1 : 0) :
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
      const row = wanted && rows().find(r => String(canonicalCue(r) ?? '') === wanted || r.parent?.endsWith('-' + wanted.padStart(3, '0')));
      if (!row) return originalGo();
      scope.value = 'all';
      openRow(row);
    };

    function syncQueue() {
      const active = rows();
      const hasPreedit = active.some(r => preeditOf(r));
      nav.hidden = !hasPreedit;
      if (!hasPreedit) return;
      const issues = new Map(active.map(r => [r.id, pendingIssues(r)]));
      const queues = {};
      for (const option of scope.options) {
        const k = option.value;
        queues[k] = active.filter(r => inScope(r, k, issues.get(r.id)));
        option.textContent = queueLabels[k] + '（' + queues[k].length + '）';
      }
      const visible = queues[scope.value];
      const selectedIndex = visible.findIndex(r => r.id === selected);
      back.disabled = forward.disabled = !visible.length;
      queueStatus.textContent = !visible.length ? '无待处理项' :
        selectedIndex < 0 ? '0 / ' + visible.length : (selectedIndex + 1) + ' / ' + visible.length;

      // Sync scope tab pills
      const tabsEl = $('scopeTabs');
      if (tabsEl) {
        tabsEl.replaceChildren();
        for (const [k, label] of Object.entries(queueLabels)) {
          const btn = el('button', `${label} ${queues[k].length}`, 'scope-tab tabular' + (scope.value === k ? ' is-active' : ''));
          btn.type = 'button';
          btn.onclick = () => { scope.value = k; scope.onchange(); };
          tabsEl.append(btn);
        }
      }

      const activeById = new Map(active.map(r => [r.id, r]));
      const visibleIds = new Set(visible.map(r => r.id));
      for (const track of $('tracks').querySelectorAll(':scope > .track')) {
        const row = activeById.get(track.dataset.id);
        // Keep the actively edited row visible even if a split/merge just created a row without preedit issues.
        track.hidden = !visibleIds.has(track.dataset.id) && track.dataset.id !== selected;
        if (!row) continue;
        const cue = canonicalCue(row);
        if (cue != null && row.id === selected) $('editTitle').textContent = '原句 #' + cue;
      }

      const settledCount = active.filter(r => acceptedSpeaker(r) !== '待归属' && review(r).text).length;
      const pct = active.length ? Math.round((settledCount / active.length) * 100) : 0;
      if ($('progressFill')) $('progressFill').style.width = pct + '%';
      $('stats').textContent = `${active.length} 句 · 正文争议 ${queues.text.length} · 身份待核 ${queues.identity.length} · 时间疑点 ${queues.timing.length}`;

      window.StudioAPI?.onSyncQueue?.({ active, issues, queues, navIds });
    }

    function evidenceText(source) {
      const time = Number.isInteger(source.start_ms) && Number.isInteger(source.end_ms) ? ' · ' + range(source.start_ms, source.end_ms) : '';
      const ref = typeof source.ref === 'string' ? source.ref : source.ref?.path;
      return (source.model || source.role || source.kind || '证据') + '　' + (source.text || '') + time + (ref ? ' · ' + ref : '');
    }

    function playRange(lo, hi) {
      lo = Math.max(lo, D.audio_origin_ms);
      hi = Math.min(hi, D.audio_end_ms);
      if (!Number.isFinite(lo) || !Number.isFinite(hi) || hi <= lo) return msg('片段超出本窗试听范围。');
      $('loop').checked = false;
      wordPlayback = true;
      try { play(lo, hi); } finally { wordPlayback = false; }
    }

    function snapshot(source) {
      const { words, ...fields } = source;
      return clone(fields);
    }

    function referenceOnly(source) {
      return source.role === 'unplaced' || source.precision === 'unplaced' ||
        source.precision === 'word' || (source.precision === 'window' && Array.isArray(source.chars));
    }

    function highlightDiff(candidateText, currentJa) {
      const span = el('span', null, 'asr-text');
      const aText = (candidateText || '').trim();
      const bText = (currentJa || '').trim();
      if (!aText || !bText || aText === bText) {
        span.textContent = candidateText || '';
        return span;
      }
      // Highlight differing middle slice vs currentJa
      let prefix = 0, suffix = 0;
      const minLen = Math.min(aText.length, bText.length);
      while (prefix < minLen && aText[prefix] === bText[prefix]) prefix++;
      while (suffix < minLen - prefix && aText.at(-1 - suffix) === bText.at(-1 - suffix)) suffix++;
      const pre = aText.slice(0, prefix);
      const mid = aText.slice(prefix, aText.length - suffix);
      const suf = suffix ? aText.slice(aText.length - suffix) : '';
      if (pre) span.append(document.createTextNode(pre));
      if (mid) {
        const mark = el('mark', mid, 'diff-hit');
        span.append(mark);
      }
      if (suf) span.append(document.createTextNode(suf));
      if (!mid && aText.length < bText.length) {
        const gapNote = el('span', '（缺部分字词）', 'asr-precision');
        gapNote.style.marginLeft = '6px';
        span.append(gapNote);
      }
      return span;
    }

    function draw(row) {
      box.replaceChildren();
      if (!row) return;
      const ids = row.merge_parents || (row.parent ? [row.parent] : []);
      const cards = ids.map(id => D.parents[id]?.editorial).filter(Boolean);
      const derived = row.split_from || row.merge_parents;
      const record = preeditOf(row);
      const issues = pendingIssues(row);
      let applyRecommendation = null;

      const seed = derived ? '人工拆并稿 · 证据来自原句' : cards[0]?.seed === 'qwen' ? '起稿来源 · Qwen' :
        cards[0]?.seed === 'saved' ? '起稿来源 · 已保存人工正文' : '多模型 ASR 对照与裁决';
      const hasHumanText = row.human_accepted || review(row).text || (record && row.ja !== record.candidate);
      let heading = seed;
      if (record) {
        heading = sections[record.level] || seed;
        if (record.protected && DraftExport.isDialogue(row) && row.ja === record.candidate) heading = '已保存的人工稿';
        else if (hasHumanText) heading = '当前人工工作稿';
        else if (record.disposition === 'KEEP_DRAFT' && !record.edits?.length && !record.recommendation &&
          !issues.some(i => i.scope === 'text' || i.scope === 'timing')) heading = '正文无争议 · 多模型核对';
      }

      const header = el('div', null, 'evidence-header');
      const titleWrap = el('div', null, 'evidence-title-wrap');
      titleWrap.append(el('h3', heading));
      if (record?.level) {
        titleWrap.append(el('span', record.level === 'HUMAN_DECISION' ? '需裁决' : '参考对照',
          'mini-pill' + (issues.some(i => i.scope === 'text') ? ' is-dispute' : ' is-ok')));
      }
      const auditionCue = el('button', '▶ 试听本句', 'btn btn-secondary btn-xs');
      auditionCue.id = 'preeditPlay';
      auditionCue.type = 'button';
      auditionCue.disabled = !valid(row);
      auditionCue.onclick = () => playRange(row.start_ms, row.end_ms);
      header.append(titleWrap, auditionCue);
      box.append(header);

      // Text & timing issues callout (keep identity reminder compact since speaker bar handles identity directly)
      const textAndTimingIssues = issues.filter(i => i.scope !== 'identity');
      const callout = el('div', null, 'dispute-callout' + (textAndTimingIssues.length ? '' : ' is-clean'));
      if (!textAndTimingIssues.length) {
        const cleanLine = el('div', null, 'dispute-item');
        cleanLine.append(el('span', '本句正文暂无待裁决争议。可对照下方各模型原文后勾选「日中文本已核对」。', 'dispute-item-text'));
        callout.append(cleanLine);
      } else {
        for (const issue of textAndTimingIssues) {
          const item = el('div', null, 'dispute-item');
          const txt = el('div', null, 'dispute-item-text');
          txt.append(el('span', (scopeLabel[issue.scope] || '争议') + '待核', 'dispute-scope-tag'));
          if (issue.draft_fragment) txt.append(el('strong', '「' + issue.draft_fragment + '」 '));
          txt.append(document.createTextNode(issue.reason));
          item.append(txt);
          const lo = issue.start_ms ?? row.start_ms, hi = issue.end_ms ?? row.end_ms;
          if (Number.isInteger(lo) && Number.isInteger(hi) && hi > lo) {
            const listen = el('button', '试听 ' + stamp(lo) + '–' + stamp(hi), 'btn btn-secondary btn-xs tabular');
            listen.type = 'button';
            listen.onclick = () => playRange(lo, hi);
            item.append(listen);
          }
          callout.append(item);
          if (issue.alternatives?.length) {
            const alternatives = el('details', null, 'dispute-alternatives');
            alternatives.append(el('summary', '候选片段（' + issue.alternatives.length + '）'));
            const list = el('ul');
            for (const source of issue.alternatives) list.append(el('li', evidenceText(source)));
            alternatives.append(list);
            callout.append(alternatives);
          }
        }
      }
      box.append(callout);

      if (record?.recommendation) {
        const recBar = el('div', null, 'dispute-callout');
        const recItem = el('div', null, 'dispute-item');
        recItem.append(el('span', '主脑建议：' + record.recommendation.text + '（' + record.recommendation.reason + '）', 'dispute-item-text'));
        if (row.ja === record.candidate && record.recommendation.text !== row.ja && !readOnly) {
          applyRecommendation = el('button', '采用建议', 'btn btn-primary btn-xs');
          applyRecommendation.type = 'button';
          recItem.append(applyRecommendation);
        }
        recBar.append(recItem);
        box.append(recBar);
      }

      // Multi-Model ASR Comparison Table (Always visible!)
      const choices = [];
      const table = el('div', null, 'asr-compare-table');
      const evidence = role => cards.flatMap(c => c.sources?.[role] || []);

      function addSourceRow(roleKey, label, source) {
        const isExact = (source.text || '').trim() === (row.ja || '').trim();
        const needsRewrite = roleKey === 'unplaced' || referenceOnly(source);
        const item = el('div', null, 'asr-row ' + (isExact ? 'is-same' : 'is-diff'));
        item.dataset.role = roleKey;
        item.title = evidenceText(source);

        const check = el('input');
        check.type = 'checkbox';
        check.setAttribute('aria-label', '引用 ' + label + ' 证据');
        choices.push({ check, source, needsRewrite });

        const badge = el('div', null, 'asr-model-badge');
        badge.append(el('span', label, 'asr-model-name'));
        const refText = typeof source.ref === 'string' ? source.ref : source.ref?.path ? source.ref.path.split('/').slice(-2).join('/') : '';
        const spanText = Number.isInteger(source.start_ms) && Number.isInteger(source.end_ms) ? `${stamp(source.start_ms)}–${stamp(source.end_ms)}` : '';
        const metaLine = [precisionLabels[source.precision] || source.precision || '证据', spanText].filter(Boolean).join(' · ');
        badge.append(el('span', metaLine, 'asr-precision tabular'));

        const textWrap = el('div', null, 'asr-text-wrap');
        textWrap.append(highlightDiff(source.text, row.ja));
        if (refText) {
          const refEl = el('div', '来源：' + refText + (source.record != null ? ' #' + source.record : ''), 'asr-ref-meta');
          textWrap.append(refEl);
        }

        const actions = el('div', null, 'asr-row-actions');
        if (Number.isInteger(source.start_ms) && Number.isInteger(source.end_ms) && source.end_ms > source.start_ms &&
            source.end_ms - source.start_ms <= 25000) {
          const playBtn = el('button', '听', 'btn btn-ghost btn-xs');
          playBtn.type = 'button';
          playBtn.title = '试听片段 ' + range(source.start_ms, source.end_ms);
          playBtn.onclick = () => playRange(source.start_ms, source.end_ms);
          actions.append(playBtn);
        }
        if (isExact) {
          // Pure status indicator: never clickable and never writes an adopt decision.
          actions.append(el('span', '一致', 'mini-pill is-ok'));
        } else if (needsRewrite) {
          // Unplaced or partial fragments are for reference or manual rewrite, never blind full-cue overwrite.
          const prefillBtn = el('button', '填入改写', 'btn btn-ghost btn-xs');
          prefillBtn.type = 'button';
          prefillBtn.disabled = readOnly;
          prefillBtn.title = '仅作为参考填入人工改写框，由人工编辑确认后才保存';
          prefillBtn.onclick = () => {
            for (const c of choices) c.check.checked = false;
            check.checked = true;
            action.value = 'rewrite';
            action.onchange();
            form.open = true;
            revised.value = source.text || '';
            revised.focus();
          };
          actions.append(prefillBtn);
        } else if ((source.text || '').trim()) {
          const adoptBtn = el('button', '采用', 'btn btn-secondary btn-xs');
          adoptBtn.type = 'button';
          adoptBtn.disabled = readOnly;
          adoptBtn.title = '记录手选采用此完整候选原文（不会授予听音或文本已核状态）';
          adoptBtn.onclick = () => {
            for (const c of choices) c.check.checked = false;
            check.checked = true;
            action.value = 'adopt';
            action.onchange();
            if (!reason.value.trim()) {
              const activeIssue = issues.find(i => i.key === issueSelect.value);
              reason.value = activeIssue?.reason || ('手选采用 ' + label + ' 候选原文');
            }
            submit.click();
          };
          actions.append(adoptBtn);
        }

        item.append(check, badge, textWrap, actions);
        table.append(item);
        return check;
      }

      for (const role of ['fw', 'qwen', 'flash', 'hydrogen', 'transcribe']) {
        for (const src of evidence(role)) addSourceRow(role, models[role], src);
      }
      for (const src of evidence('unplaced')) addSourceRow('unplaced', models.unplaced + ' · ' + (src.model || ''), src);
      for (const src of evidence('scribe')) {
        if (src.text) addSourceRow('scribe', models.scribe, src);
        if (src.words?.length) {
          const wordsStrip = el('div', null, 'scribe-words-strip');
          const pickedWrap = el('div', null, 'scribe-picked-wrap');
          let previous;
          for (const w of src.words) {
            if (!w.text.trim()) continue;
            const word = el('button', w.text + ' ' + stamp(w.start_ms), 'word tabular');
            word.type = 'button';
            word.title = range(w.start_ms, w.end_ms);
            word.onclick = () => {
              if (previous) {
                const prevIdx = choices.indexOf(previous);
                if (prevIdx >= 0) choices.splice(prevIdx, 1);
              }
              pickedWrap.replaceChildren();
              const ck = el('input');
              ck.type = 'checkbox';
              ck.checked = true;
              const wordSource = { ...snapshot(src), ...w, records: [w.record], precision: 'word' };
              const entry = { check: ck, source: wordSource };
              choices.push(entry);
              previous = entry;

              const pickedRow = el('label', null, 'scribe-picked-item tabular');
              pickedRow.append(ck, document.createTextNode(` 选词引用：${w.text}（${range(w.start_ms, w.end_ms)}）`));
              const removeBtn = el('button', '取消引用', 'btn btn-ghost btn-xs');
              removeBtn.type = 'button';
              removeBtn.onclick = ev => {
                ev.preventDefault();
                ck.checked = false;
                const idx = choices.indexOf(entry);
                if (idx >= 0) choices.splice(idx, 1);
                if (previous === entry) previous = null;
                pickedWrap.replaceChildren();
              };
              ck.onchange = () => {
                if (!ck.checked) {
                  const idx = choices.indexOf(entry);
                  if (idx >= 0) choices.splice(idx, 1);
                  if (previous === entry) previous = null;
                  pickedWrap.replaceChildren();
                }
              };
              pickedRow.append(removeBtn);
              pickedWrap.append(pickedRow);
              playRange(w.start_ms, w.end_ms);
            };
            wordsStrip.append(word);
          }
          table.append(wordsStrip, pickedWrap);
        }
      }
      if (table.children.length) box.append(table);

      // Verdict / Dispute Form (quick buttons + expandable form fields)
      const form = el('details');
      form.id = 'disputeForm';
      form.append(el('summary', '裁决记录与人工改写／退回'));
      const issueSelect = el('select');
      issueSelect.id = 'preeditDispute';
      issueSelect.setAttribute('aria-label', '选择正文争议');
      for (const issue of issues.filter(i => i.scope === 'text')) issueSelect.add(new Option(issue.reason, issue.key));
      issueSelect.add(new Option('其他正文争议', 'manual-text'));
      if (record) form.append(issueSelect);

      const action = el('select');
      action.id = 'disputeAction';
      action.setAttribute('aria-label', '人工裁决');
      for (const [k, label] of Object.entries(completed)) {
        if (k !== 'recommend' || applyRecommendation) action.add(new Option(label, k));
      }
      const reason = el('textarea');
      reason.id = 'disputeReason';
      reason.setAttribute('aria-label', '争议片段与理由');
      reason.placeholder = '争议片段或退回理由…';
      const revised = el('textarea');
      revised.id = 'disputeRevision';
      revised.setAttribute('aria-label', '人工改写全文');
      revised.placeholder = '人工改写后的本句全文…';
      revised.hidden = true;
      action.onchange = () => {
        revised.hidden = action.value !== 'rewrite';
        if (!revised.hidden && !revised.value) revised.value = row.ja;
      };
      const submit = el('button', '记录裁决', 'btn btn-primary btn-xs');
      submit.id = 'recordDecision';
      submit.type = 'button';
      form.append(action, reason, revised, submit);

      // Quick Verdict Action Bar
      const verdictBar = el('div', null, 'verdict-bar');
      const quickBtns = el('div', null, 'verdict-quick-btns');
      for (const [kind, label, cls] of [
        ['keep', '保留现稿', 'btn btn-secondary btn-xs'],
        ['rewrite', '人工改写…', 'btn btn-ghost btn-xs'],
        ['pending', '标为待回听', 'btn btn-ghost btn-xs'],
        ['return', '复审退回', 'btn btn-danger-ghost btn-xs'],
      ]) {
        const b = el('button', label, cls);
        b.type = 'button';
        b.disabled = readOnly;
        b.onclick = () => {
          action.value = kind;
          action.onchange();
          if (kind === 'rewrite') {
            form.open = true;
            revised.focus();
            return;
          }
          if ((kind === 'pending' || kind === 'return') && !reason.value.trim()) {
            form.open = true;
            reason.focus();
            msg('请填写退回或待回听理由后再提交');
            return;
          }
          submit.click();
        };
        quickBtns.append(b);
      }
      verdictBar.append(quickBtns);
      box.append(verdictBar, form);

      // Preedit audit trail (full provenance, confidence, and evidence details)
      if (record) {
        const audit = el('details');
        audit.id = 'preeditAudit';
        audit.append(
          el('summary', '预编辑记录与依据'),
          el('p', 'Qwen 原稿：' + (record.original_qwen ?? '本句无定位稿')),
          el('p', '校正前：' + record.before + ' ｜ 候选正文：' + record.candidate)
        );
        for (const change of record.edits || []) {
          audit.append(el('p', `字符 [${change.start}, ${change.end}) ${change.before} → ${change.after} · ${change.reason} · 置信 ${change.confidence}${change.needs_human ? ' · 待人工' : ' · 已预校正'}`));
          for (const src of change.evidence || []) audit.append(el('small', evidenceText(src)));
        }
        for (const src of record.recommendation?.evidence || []) audit.append(el('small', evidenceText(src)));
        box.append(audit);
      }

      const logs = (S.editorial_decisions || []).filter(d => d.row_id === row.id || d.parents?.some(id => ids.includes(id)));
      if (logs.length) {
        const past = el('details');
        past.id = 'sentenceDecisions';
        past.append(el('summary', '裁决记录（' + logs.length + '）'));
        for (const d of logs) {
          past.append(el('p', `${completed[d.action] || d.action} · ${d.at} · ${range(d.start_ms, d.end_ms)} · ${d.reason} · ${d.before_ja} → ${d.after_ja}`));
          for (const s of d.sources || []) {
            past.append(el('small', `${s.model || '当前工作稿'}　${s.text}　${range(s.start_ms, s.end_ms)}${['window', 'unplaced'].includes(s.precision) ? '（来源窗）' : ''}`));
          }
        }
        box.append(past);
      }

      submit.onclick = () => {
        if (readOnly || !valid(row)) return msg('请先选择时段有效的发言');
        const kind = action.value, issue = issues.find(i => i.key === issueSelect.value);
        const note = reason.value.trim() ||
          (['keep', 'adopt', 'recommend', 'rewrite'].includes(kind)
            ? (issue?.reason || ({ keep: '保留当前工作稿原文', adopt: '采用所选候选原文', recommend: '采用主脑建议', rewrite: '人工改写正文' }[kind]))
            : '');
        const checked = choices.filter(choice => choice.check.checked);
        const sources = kind === 'recommend' ? (record.recommendation.evidence || []).map(snapshot) :
          checked.map(choice => snapshot(choice.source));
        if (!note) return msg('请写下争议片段或退回理由');
        if (kind === 'adopt' && (sources.length !== 1 || checked[0].needsRewrite || referenceOnly(sources[0]))) {
          return msg('采用原文时请仅勾选一条完整的已定位句子候选；未定位或词片段请使用人工改写');
        }
        if (kind === 'rewrite' && !revised.value.trim()) return msg('请填写人工改写后的本句');
        flushEdits();
        const prior = row.ja;
        if (kind === 'recommend' && row.ja !== record.candidate) return msg('当前正文已有编辑，可用人工改写保留这些修改。');
        if (kind === 'adopt' || kind === 'rewrite' || kind === 'recommend') {
          row.ja = kind === 'recommend' ? record.recommendation.text : kind === 'adopt' ? sources[0].text : revised.value;
          $('ja').value = row.ja;
          invalidate(row, 'ja');
        }
        if (kind === 'pending' || kind === 'return') invalidate(row, 'ja');
        if (!sources.length) {
          if (issue?.alternatives) sources.push(...issue.alternatives.map(snapshot));
          if (!record && !derived && cards[0]?.seed === 'qwen') sources.push(...evidence('qwen').map(snapshot));
          sources.push({ model: null, ref: 'working_draft', text: prior, precision: 'cue', start_ms: row.start_ms, end_ms: row.end_ms });
        }
        (S.editorial_decisions ??= []).push({
          id: crypto.randomUUID(), at: new Date().toISOString(),
          actor: test ? 'simulated_editor' : 'local_human_editor', row_id: row.id, parents: ids,
          ...(record ? {
            preedit_issue_key: issueSelect.value, draft_fragment: issue?.draft_fragment ?? null,
            resolved_fragment: kind === 'recommend' ? record.recommendation.after : issue?.draft_fragment ?? null
          } : {}),
          start_ms: issue?.start_ms ?? row.start_ms, end_ms: issue?.end_ms ?? row.end_ms, action: kind, reason: note, sources,
          before_ja: prior, after_ja: row.ja
        });
        history(row, 'editorial_' + kind, { ja: prior });
        const saved = persist();
        edit(row.id);
        if (saved) msg('已记录' + completed[kind]);
      };

      if (applyRecommendation) {
        applyRecommendation.onclick = () => {
          const rec = record.recommendation;
          const related = issues.find(i => i.scope === 'text' && rec.before && i.draft_fragment === rec.before);
          issueSelect.value = related?.key || 'manual-text';
          action.value = 'recommend';
          reason.value = rec.reason;
          submit.click();
        };
      }
    }

    const oldRender = render;
    render = () => {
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

    window.StudioAPI = Object.assign(window.StudioAPI || {}, {
      pendingIssues,
      preeditOf,
      canonicalCue,
      inScope,
      stepScope: step,
      playRange,
      getNavIds: () => navIds,
    });

    if (S && selected) { draw(current()); syncQueue(); updateCounts(); }
  }

  // Import divergence protection
  const originalImport = $('file').onchange;
  $('file').onchange = async () => {
    try {
      flushEdits();
      const incoming = rebasePreeditProgress(JSON.parse(await $('file').files[0].text()), D, S.binding, test);
      if (incoming.binding !== S.binding || incoming.synthetic !== test) throw Error('来源 SHA 或模拟/真人状态不匹配');
      const equal = (left, right) => JSON.stringify(left) === JSON.stringify(right);
      const fields = ['rows', 'operations', 'exclusions', 'text_replacements', 'legacy_sources', 'editorial_decisions', 'editorial_effort'];
      const seed = (await (await fetch('workbench_data.json', { cache: 'no-store' })).json()).review_handoff?.progress;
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

  // Timeline mounting & playback wiring
  const marked = new Set();
  let auditionRange = null;

  function fitWindow() {
    const w = D.windows[win];
    Timeline.setView(w.start_ms, w.end_ms);
  }
  function focusUtterance() {
    const row = current();
    if (row && valid(row)) Timeline.setView(row.start_ms - 250, row.end_ms + 250);
    else fitWindow();
  }
  function ensureCueInView() {
    const row = current();
    if (!row || !valid(row)) return fitWindow();
    const v = Timeline.getView();
    const span = v.end - v.start;
    const dur = row.end_ms - row.start_ms;
    // Keep a natural 4s–6s contextual view on normal cue switches unless user explicitly zoomed in/out
    const targetSpan = Math.min(D.windows[win].end_ms - D.windows[win].start_ms, Math.max(4500, dur + 2200));
    if (span > 19000 || span < 1600) {
      const mid = (row.start_ms + row.end_ms) / 2;
      Timeline.setView(mid - targetSpan / 2, mid + targetSpan / 2);
    } else if (row.start_ms < v.start + 150 || row.end_ms > v.end - 150) {
      const mid = (row.start_ms + row.end_ms) / 2;
      Timeline.setView(mid - span / 2, mid + span / 2);
    }
  }
  function buttonPlayback() {
    if (a.paused) { $('loop').checked = false; play(now(), D.windows[win].end_ms); }
    else a.pause();
  }

  for (const id of ['play', 'context']) {
    const playAction = $(id).onclick;
    $(id).onclick = () => { $('loop').checked = false; playAction(); };
  }
  $('btnPlayPause').onclick = buttonPlayback;
  $('playTail').onclick = () => {
    const r = current();
    if (r && valid(r)) { $('loop').checked = false; play(Math.max(r.start_ms, r.end_ms - 300), r.end_ms); }
  };
  $('zoomInBtn').onclick = () => Timeline.zoom(0.5);
  $('zoomOutBtn').onclick = () => Timeline.zoom(2);
  $('fitWinBtn').onclick = fitWindow;
  $('fitCueBtn').onclick = focusUtterance;
  $('playRangeBtn').onclick = () => {
    if (!auditionRange) return msg('在波形空白处拖出试听选区');
    $('loop').checked = false;
    play(...auditionRange);
  };
  $('loopRangeBtn').onclick = () => {
    if (!auditionRange) return msg('在波形空白处拖出试听选区');
    $('loopA').value = stamp(auditionRange[0]);
    $('loopB').value = stamp(auditionRange[1]);
    $('loop').checked = true;
    play(...auditionRange);
  };
  $('mergeMarkedBtn').onclick = () => {
    const pair = rows().filter(row => marked.has(row.id)).sort((l, r) => l.start_ms - r.start_ms);
    if (pair.length !== 2) return msg('按 Ctrl 或 Shift 点击两个发言区间');
    mergePreview(pair[0], pair[1]);
  };

  function updateRangeUI() {
    const hasRange = Boolean(auditionRange);
    const hasMerge = marked.size === 2;
    $('playRangeBtn').hidden = !hasRange;
    $('loopRangeBtn').hidden = !hasRange;
    $('mergeMarkedBtn').hidden = !hasMerge;
    if (hasMerge) {
      $('rangeReadout').hidden = false;
      $('rangeReadout').textContent = '已选 2 条可合并';
    } else if (hasRange) {
      $('rangeReadout').hidden = false;
      $('rangeReadout').textContent = '选区 ' + stamp(auditionRange[0]) + '–' + stamp(auditionRange[1]);
    } else if (marked.size > 0) {
      $('rangeReadout').hidden = false;
      $('rangeReadout').textContent = '已选 ' + marked.size + ' 条';
    } else {
      $('rangeReadout').hidden = true;
      $('rangeReadout').textContent = '';
    }
  }

  Timeline.mount({
    container: $('timelineHost'),
    audio: a,
    bounds: () => ({ start: D.audio_origin_ms, end: D.audio_end_ms }),
    getRows: () => windowRows(),
    getParents: () => D.windows[win].parents.map(id => D.parents[id]),
    getLoopRange: () => {
      if (!$('loop').checked) return null;
      const s = parse($('loopA').value), e = parse($('loopB').value);
      return (s !== null && e !== null && e > s) ? [s, e] : null;
    },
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
    onRange: (start, end) => {
      auditionRange = [start, end];
      updateRangeUI();
    },
    onSelect: (row, additive, focus) => {
      if (additive) {
        if (marked.has(row.id)) marked.delete(row.id);
        else marked.add(row.id);
      } else {
        marked.clear();
      }
      updateRangeUI();
      if (additive) mountedRow = row.id;
      edit(row.id);
      if (focus) $('ja').focus();
    },
    onPreview: row => {
      if (selected !== row.id) return;
      for (const field of ['start_ms', 'end_ms']) if ($(field)) $(field).value = stamp(row[field]);
    },
    onCommit: (row, start, end) => {
      if (readOnly || (start === row.start_ms && end === row.end_ms)) return;
      const saved = { ...clone(row), history: undefined };
      selected = row.id;
      beginOperation('timeline_timing');
      row.start_ms = start;
      row.end_ms = end;
      mountedRow = row.id;
      invalidate(row, 'start_ms');
      history(row, 'timeline_timing', saved);
      persist();
      S.active_operation = null;
      edit(row.id);
    },
  });

  const canvas = $('timelineHost').querySelector('canvas');
  canvas.tabIndex = 0;
  canvas.setAttribute('aria-label', '字幕区域时间轴，空格播放或暂停，方向键平移，加减号缩放');
  canvas.addEventListener('keydown', event => {
    if (event.key === '+' || event.key === '=') Timeline.zoom(0.5);
    else if (event.key === '-') Timeline.zoom(2);
    else if (event.key === 'ArrowLeft') Timeline.pan(-500);
    else if (event.key === 'ArrowRight') Timeline.pan(500);
    else return;
    event.preventDefault();
  });

  const nativeSync = sync;
  sync = () => {
    nativeSync();
    $('clock').textContent = '原片 ' + stamp(now());
    Timeline.invalidate();
  };

  const baseWindow = setWindow;
  setWindow = index => {
    baseWindow(index);
    marked.clear();
    auditionRange = null;
    updateRangeUI();
    Timeline.clearRange();
    fitWindow();
  };

  let mountedRow = null;
  function chooseMergePartner(card, row) {
    if (readOnly || current()?.id !== row.id) return;
    const candidates = windowRows().filter(other => other.id !== row.id && valid(other));
    if (!valid(row) || !candidates.length) return msg('当前窗口没有其他可合并的有效发言');
    const chooser = document.createElement('div');
    chooser.className = 'merge-partner';
    const select = document.createElement('select');
    select.setAttribute('aria-label', '选择合并对象');
    select.add(new Option('请选择要合并的发言…', ''));
    const sameSpeaker = candidate => Boolean(row.speaker && row.speaker === candidate.speaker);
    candidates.sort((left, right) =>
      Number(sameSpeaker(right)) - Number(sameSpeaker(left)) ||
      Math.abs(left.start_ms - row.start_ms) - Math.abs(right.start_ms - row.start_ms));
    for (const candidate of candidates) {
      const prefix = sameSpeaker(candidate) ? '同人物 · ' : '';
      const text = candidate.zh || candidate.ja;
      select.add(new Option(prefix + stamp(candidate.start_ms) + ' · ' +
        displaySpeaker(candidate) + ' · ' + text.slice(0, 48), candidate.id));
    }
    const preview = el('button', '预览合并', 'btn btn-primary btn-xs');
    preview.type = 'button';
    preview.disabled = true;
    select.onchange = () => { preview.disabled = !select.value; };
    preview.onclick = () => {
      const partner = windowRows().find(other => other.id === select.value && valid(other));
      if (readOnly || !partner || current()?.id !== row.id || !valid(current())) return;
      const [first, second] = [row, partner].sort((left, right) =>
        left.start_ms - right.start_ms || S.rows.indexOf(left) - S.rows.indexOf(right));
      chooser.remove();
      mergePreview(first, second);
    };
    const cancel = el('button', '取消', 'btn btn-ghost btn-xs');
    cancel.type = 'button';
    cancel.onclick = () => window.StudioAPI.clearOverlay();
    chooser.append(select, preview, cancel);
    window.StudioAPI.showOverlay(chooser);
    select.focus();
  }

  const baseRender = render;
  render = () => {
    baseRender();
    const changed = mountedRow !== selected;
    mountedRow = selected;
    if (changed && current()) {
      marked.clear();
      auditionRange = null;
      updateRangeUI();
      Timeline.clearRange();
      ensureCueInView();
    }
    Timeline.setSelected(selected);
    Timeline.invalidate();
    window.StudioAPI?.afterRender?.({ marked, updateRangeUI, chooseMergePartner, buttonPlayback });
  };

  fetch('peaks.json').then(response => response.json()).then(peaks => Timeline.setPeaks(peaks));

  const baselineTrial = $('trial').onclick;
  installSentenceEditor();
  $('trial').onclick = () => {
    $('trial').classList.add('is-active');
    $('fullQueue').classList.remove('is-active');
    if (D.parents['7'] && D.parents['13']) return baselineTrial();
    const pending = new Set(rows().filter(r => r.pending.length).map(r => r.parent));
    const ids = D.windows.map((window, index) => ({ window, index }))
      .filter(({ window }) => window.parents.some(id => pending.has(id)))
      .slice(0, 6).map(({ index }) => index);
    if (ids.length) fillNav(ids);
    msg(ids.length ? '已进入试审队列' : '当前没有待核窗口');
  };
  const baseFullQueue = $('fullQueue').onclick;
  $('fullQueue').onclick = () => {
    $('fullQueue').classList.add('is-active');
    $('trial').classList.remove('is-active');
    baseFullQueue();
  };

  // Bilingual SRT and Three-Speaker ASS draft exports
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

  const assButton = $('ass');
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

  window.StudioAPI = Object.assign(window.StudioAPI || {}, {
    buttonPlayback,
    chooseMergePartner,
    marked,
    updateRangeUI,
  });
})();
