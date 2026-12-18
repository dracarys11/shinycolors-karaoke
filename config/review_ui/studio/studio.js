/* Studio UI Orchestrator: docks inspector, renders native-accessible cue list & authorized heatbar, syncs speaker pills, overlays, and safe keyboard ergonomics. */
(function () {
  const api = (window.StudioAPI ??= {});
  const el = (tag, text, cls) => {
    const n = document.createElement(tag);
    if (text !== undefined && text !== null) n.textContent = text;
    if (cls) n.className = cls;
    return n;
  };

  let overlayOwnerId = null;
  let overlayOwnerWin = null;

  function clearOverlay() {
    const overlay = $('overlayHost');
    if (overlay) {
      overlay.replaceChildren();
      overlay.hidden = true;
    }
    overlayOwnerId = null;
    overlayOwnerWin = null;
  }

  function showOverlay(content) {
    const overlay = $('overlayHost');
    overlayOwnerId = selected;
    overlayOwnerWin = win;
    overlay.replaceChildren(content);
    overlay.hidden = false;
  }

  api.showOverlay = showOverlay;
  api.clearOverlay = clearOverlay;

  // Keep #editor always docked inside #inspectorPane (core.js tries to append #editor inside the active .track card)
  function dockEditor() {
    const editor = $('editor');
    const pane = $('inspectorPane');
    if (editor && pane && editor.parentElement !== pane) {
      pane.append(editor);
    }
  }

  // Re-parent splitPreview / mergePreview panels out of #tracks into #overlayHost for comfortable width
  const tracksObserver = new MutationObserver(() => {
    const overlay = $('overlayHost');
    if (!overlay) return;
    const panels = $('tracks').querySelectorAll(':scope .split-preview, :scope > .panel, :scope > .track > .panel');
    for (const panel of panels) {
      if (panel.classList.contains('split-preview') || panel.textContent.includes('合并预览')) {
        if (!panel.classList.contains('split-preview')) panel.classList.add('merge-preview-panel');
        showOverlay(panel);
      }
    }
    if (!overlay.children.length) overlay.hidden = true;
  });
  tracksObserver.observe($('tracks'), { childList: true, subtree: true });

  const overlayObserver = new MutationObserver(() => {
    const overlay = $('overlayHost');
    if (overlay) {
      overlay.hidden = overlay.children.length === 0;
      if (overlay.hidden) {
        overlayOwnerId = null;
        overlayOwnerWin = null;
      }
    }
  });
  overlayObserver.observe($('overlayHost'), { childList: true });

  // Clear stale preview overlays on structural undo or window switch
  if (typeof undoOperation === 'function') {
    const nativeUndo = undoOperation;
    undoOperation = () => {
      clearOverlay();
      return nativeUndo();
    };
  }
  if (typeof fillNav === 'function') {
    const nativeFillNav = fillNav;
    fillNav = ids => {
      clearOverlay();
      const res = nativeFillNav(ids);
      const isFull = Boolean(D?.windows && ids?.length === D.windows.length);
      $('fullQueue')?.classList.toggle('is-active', isFull);
      $('trial')?.classList.toggle('is-active', !isFull);
      updateHeatbar();
      return res;
    };
  }

  // Build crisp cue row cards inside #tracks with a real focusable native button + inline actions
  function enhanceTracks(markedSet, updateRangeUI) {
    const activeRows = rows();
    const byId = new Map(activeRows.map(r => [r.id, r]));
    const cards = [...$('tracks').querySelectorAll(':scope > .track')];
    for (const card of cards) {
      const r = byId.get(card.dataset.id);
      if (!r) continue;
      card.setAttribute('role', 'listitem');
      card.classList.toggle('is-marked', markedSet.has(r.id));

      const cueNum = api.canonicalCue?.(r);
      const shortId = r.merge_parents?.length
        ? '合 ' + r.merge_parents.map(p => p.replace(/^.*-/, '')).join('+')
        : r.parent
          ? '#' + (cueNum ?? r.parent.replace(/^.*-/, ''))
          : '新增';
      const issues = api.pendingIssues ? api.pendingIssues(r) : [];
      const textPending = issues.some(i => i.scope === 'text');
      const idAccepted = acceptedSpeaker(r) !== '待归属';
      const rev = review(r);
      const spkKey = r.speaker || 'none';
      const spkText = idAccepted ? speakerName(acceptedSpeaker(r)) : (r.speaker ? '候选: ' + speakerName(r.speaker) : '待归属');

      card.replaceChildren();

      const top = el('div', null, 'track-top');
      const selectBtn = el('button', null, 'track-select-btn');
      selectBtn.type = 'button';
      selectBtn.setAttribute('aria-pressed', String(r.id === selected));
      selectBtn.append(
        el('span', shortId, 'track-cue-id tabular'),
        el('span', spkText, 'track-spk-badge spk-' + spkKey),
        el('span', `${stamp(r.start_ms)}–${stamp(r.end_ms)}`, 'track-time tabular')
      );
      selectBtn.onclick = ev => {
        if (ev.ctrlKey || ev.metaKey || ev.shiftKey) {
          if (markedSet.has(r.id)) markedSet.delete(r.id);
          else markedSet.add(r.id);
          updateRangeUI?.();
        }
        edit(r.id);
      };

      const badges = el('div', null, 'track-badges');
      badges.append(
        el('span', '人', 'mini-pill' + (idAccepted ? ' is-ok' : '')),
        el('span', '文', 'mini-pill' + (rev.text ? ' is-ok' : textPending ? ' is-dispute' : '')),
        el('span', '轴', 'mini-pill' + (rev.timing ? ' is-ok' : ''))
      );
      top.append(selectBtn, badges);

      const jaLine = el('div', r.ja || '（日文为空）', 'track-ja');
      const zhLine = el('div', r.zh || '待翻译', 'track-zh');

      const bottom = el('div', null, 'track-actions-row');
      bottom.append(el('span', r.note || '', 'track-note-snippet'));
      const rowBtns = el('div', null, 'track-row-btns');
      if (r.merge_sources?.length) {
        const unmergeBtn = el('button', '取消合并', 'btn btn-secondary btn-xs track-unmerge-btn');
        unmergeBtn.type = 'button';
        unmergeBtn.disabled = readOnly;
        unmergeBtn.onclick = ev => {
          ev.stopPropagation();
          clearOverlay();
          unmerge(r);
        };
        rowBtns.append(unmergeBtn);
      }
      const quickPlay = el('button', '▶ 试听', 'btn btn-ghost btn-xs track-quick-play');
      quickPlay.type = 'button';
      quickPlay.onclick = ev => {
        ev.stopPropagation();
        edit(r.id);
        $('loop').checked = false;
        play(r.start_ms, r.end_ms);
      };
      rowBtns.append(quickPlay);
      bottom.append(rowBtns);

      card.append(top, jaLine, zhLine, bottom);
      card.onclick = ev => {
        if (ev.target.closest('button')) return;
        selectBtn.click();
      };
    }

    const tracksEl = $('tracks');
    const selCard = tracksEl.querySelector('.track.selected');
    if (selCard) {
      const top = selCard.offsetTop;
      const bottom = top + selCard.offsetHeight;
      if (top < tracksEl.scrollTop) tracksEl.scrollTop = top;
      else if (bottom > tracksEl.scrollTop + tracksEl.clientHeight) tracksEl.scrollTop = bottom - tracksEl.clientHeight;
    }
  }

  // Build window heatbar strictly synced to authorized navigable windows (full or trial)
  function updateHeatbar() {
    const bar = $('windowHeatbar');
    if (!bar || !D?.windows || !S) return;
    const active = rows();
    const allowedIds = api.getNavIds?.() || D.windows.map((_, i) => i);
    bar.style.gridTemplateColumns = `repeat(${Math.max(1, Math.min(15, allowedIds.length))}, minmax(0, 1fr))`;
    bar.replaceChildren();
    for (const i of allowedIds) {
      const w = D.windows[i];
      if (!w) continue;
      const wRows = active.filter(r => (r.parent && w.parents.includes(r.parent)) || r.workbench_window === i);
      const hasTextIssue = wRows.some(r => api.pendingIssues?.(r).some(iss => iss.scope === 'text'));
      const allSettled = wRows.length > 0 && wRows.every(r => acceptedSpeaker(r) !== '待归属' && review(r).text);
      const seg = el('button', String(i + 1), 'heat-seg tabular' +
        (i === win ? ' is-current' : '') +
        (allSettled ? ' is-done' : hasTextIssue ? ' has-text-issue' : ''));
      seg.type = 'button';
      seg.title = `窗口 ${i + 1} · ${stamp(w.start_ms)}–${stamp(w.end_ms)} · ${wRows.length} 句`;
      seg.onclick = () => setWindow(i);
      bar.append(seg);
    }
  }

  // Sync speaker pills, verification state, duration, unmerge, and character counters
  function syncInspectorControls() {
    const r = current();
    if (!r) return;
    if (typeof studioMedia !== 'undefined' && (studioMedia.voice || studioMedia.error)) {
      let panel = $('voiceHint');
      if(!panel){
        panel = document.createElement('div');
        panel.id = 'voiceHint';
        panel.className = 'field-meta';
        $('speakerPills').parentElement.after(panel);
      }
      const hit = studioMedia.voice?.[r.id];
      panel.textContent = studioMedia.error || '声纹 · 片段过短、无声或时间已变，请人工听校';
      if(hit && hit.start===r.start_ms && hit.end===r.end_ms){
        const ranked = Object.entries(hit.values).sort((a,b)=>b[1]-a[1]);
        const [key,score] = ranked[0];
        const good = score >= 0.5 && (!ranked[1] || score-ranked[1][1]>=0.1);
        panel.textContent = (good?'声纹候选 · ':'声纹不确定 · ') + ranked.map(([id,s])=>speakerName(id)+' '+s.toFixed(2)).join(' / ');
        panel.title = '余弦相似度，不是身份概率。请听原声后再选择上方说话人。';
        if(good && !r.speaker){
          const use = document.createElement('button');
          use.className = 'btn btn-secondary btn-xs';
          use.id = 'useCandidate';
          use.textContent = '选用 '+speakerName(key);
          use.onclick = () => {
            if(current() === r && !r.speaker && hit.start===r.start_ms && hit.end===r.end_ms)
              document.querySelector('[data-speaker="'+key+'"].spk-pill').click();
          };
          panel.append(' ',use);
        }
      }
    }
    const spkVal = $('speaker').value;
    for (const pill of document.querySelectorAll('#speakerPills .spk-pill')) {
      const match = pill.dataset.speaker === spkVal;
      pill.classList.toggle('is-selected', match);
      pill.setAttribute('aria-checked', String(match));
    }
    const idAccepted = acceptedSpeaker(r) !== '待归属';
    const idPill = $('identityStatePill');
    idPill.textContent = idAccepted ? '身份已接受：' + speakerName(acceptedSpeaker(r)) : '身份待核';
    idPill.classList.toggle('is-accepted', idAccepted);
    $('accept').classList.toggle('is-accepted', idAccepted);
    $('accept').textContent = idAccepted ? '已接受人物' : '接受人物身份';

    const durMs = (Number.isInteger(r.start_ms) && Number.isInteger(r.end_ms)) ? Math.max(0, r.end_ms - r.start_ms) : 0;
    const cueNum = api.canonicalCue?.(r);
    if (r.source === 'manual_added_utterance') $('editTitle').textContent = '人工新增发言';
    else if (r.merge_parents?.length) $('editTitle').textContent = '合并发言 · #' + r.merge_parents.map(p => p.replace(/^.*-/, '')).join(' + #');
    else $('editTitle').textContent = '原句 #' + (cueNum ?? (r.parent ? r.parent.replace(/^.*-/, '') : r.id));
    $('cueDurationBadge').textContent = (durMs / 1000).toFixed(2) + 's · ' + stamp(r.start_ms) + ' → ' + stamp(r.end_ms);
    $('jaCount').textContent = (r.ja || '').length + ' 字';
    $('zhCount').textContent = (r.zh || '').length + ' 字';

    const shortPending = [];
    if (!idAccepted) shortPending.push('人物');
    if (!review(r).text) shortPending.push('文本');
    if (!review(r).timing) shortPending.push('时间');
    if (!(r.zh || '').trim()) shortPending.push('译文');
    $('pendingLabel').textContent = shortPending.length ? '待核：' + shortPending.join(' · ') : '本句全项已核';

    const unmergeBtn = $('cueUnmergeBtn');
    if (unmergeBtn) {
      unmergeBtn.hidden = !r.merge_sources?.length;
      unmergeBtn.disabled = readOnly;
      unmergeBtn.onclick = () => {
        clearOverlay();
        unmerge(r);
      };
    }

    $('cueSplitBtn').onclick = () => splitPreview(r);
    $('cueMergeBtn').onclick = () => {
      const card = $('tracks').querySelector(`.track[data-id="${r.id}"]`);
      api.chooseMergePartner?.(card, r);
    };
  }

  // Speaker pill clicks -> update hidden #speaker and trigger input event for core.js
  for (const pill of document.querySelectorAll('#speakerPills .spk-pill')) {
    pill.setAttribute('role', 'radio');
    pill.onclick = () => {
      if (readOnly || !current()) return;
      $('speaker').value = pill.dataset.speaker;
      $('speaker').dispatchEvent(new Event('input', { bubbles: true }));
      syncInspectorControls();
      const chosen = pill.dataset.speaker ? speakerName(pill.dataset.speaker) : '待归属';
      msg(`已选候选人物：${chosen}（尚未接受，需点「接受人物身份」或按 Shift+A 确认）`);
    };
  }

  // Character counters live update
  for (const [id, out] of [['ja', 'jaCount'], ['zh', 'zhCount']]) {
    $(id).addEventListener('input', () => {
      $(out).textContent = $(id).value.length + ' 字';
    });
  }

  // Play/pause button label sync
  function syncPlayState() {
    const playing = !a.paused;
    $('playPauseLabel').textContent = playing ? '暂停' : '播放';
  }
  a.addEventListener('play', syncPlayState);
  a.addEventListener('pause', syncPlayState);

  // Cue prev/next buttons
  $('cuePrevBtn').onclick = () => api.stepScope?.(-1);
  $('cueNextBtn').onclick = () => api.stepScope?.(1);

  // Popover toggles (Data menu & A-B loop) with viewport clamping on narrow screens
  function wirePopover(btnId, menuId) {
    const btn = $(btnId), menu = $(menuId);
    btn.onclick = ev => {
      ev.stopPropagation();
      const opening = menu.hidden;
      document.querySelectorAll('.popover-menu').forEach(m => { m.hidden = true; });
      menu.style.left = '';
      menu.style.right = '';
      menu.hidden = !opening;
      btn.setAttribute('aria-expanded', String(opening));
      if (opening) {
        const b = btn.getBoundingClientRect();
        const w = menu.offsetWidth;
        const targetLeft = Math.max(8, Math.min(b.left, window.innerWidth - w - 8));
        menu.style.left = (targetLeft - b.left) + 'px';
        menu.style.right = 'auto';
      }
    };
  }
  wirePopover('dataMenuBtn', 'dataMenu');
  wirePopover('abToggleBtn', 'abPopover');
  document.addEventListener('click', ev => {
    if (!ev.target.closest('.popover-menu, #dataMenuBtn, #abToggleBtn')) {
      document.querySelectorAll('.popover-menu').forEach(m => { m.hidden = true; });
      $('dataMenuBtn').setAttribute('aria-expanded', 'false');
      $('abToggleBtn').setAttribute('aria-expanded', 'false');
    }
  });

  // Shortcuts dialog
  $('shortcutsBtn').onclick = () => $('shortcutsDialog').showModal();
  $('closeShortcutsBtn').onclick = () => $('shortcutsDialog').close();
  $('shortcutsDialog').addEventListener('click', ev => {
    if (ev.target === $('shortcutsDialog')) $('shortcutsDialog').close();
  });

  // Global Keyboard Ergonomics with strict dialog / IME / repeat / native-control guards
  document.addEventListener('keydown', ev => {
    if (ev.defaultPrevented || ev.isComposing || ev.keyCode === 229) return;

    const dialogOpen = $('shortcutsDialog')?.open;
    if (dialogOpen) {
      if (ev.key === 'Escape') $('shortcutsDialog').close();
      return;
    }

    const activeEl = document.activeElement;
    const tag = activeEl?.tagName;
    const isTyping = tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || activeEl?.isContentEditable;
    const inInteractiveControl = Boolean(activeEl?.closest('button, summary, a, [role="button"], [role="tab"], input, textarea, select, [contenteditable]'));
    const inOverlayOrMenu = Boolean(!$('overlayHost').hidden || document.querySelector('.popover-menu:not([hidden])'));

    if (ev.key === 'Escape') {
      document.querySelectorAll('.popover-menu').forEach(m => { m.hidden = true; });
      $('dataMenuBtn')?.setAttribute('aria-expanded', 'false');
      $('abToggleBtn')?.setAttribute('aria-expanded', 'false');
      if (isTyping) activeEl.blur();
      return;
    }

    // Cmd/Ctrl+S saves draft
    if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === 's') {
      ev.preventDefault();
      if (!readOnly && current()) $('save').click();
      return;
    }

    // Cmd/Ctrl+Z outside text inputs and overlays triggers structural undo
    if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === 'z' && !isTyping && !inOverlayOrMenu) {
      ev.preventDefault();
      $('undo').click();
      return;
    }

    if (isTyping || ev.metaKey || ev.ctrlKey || ev.altKey || inOverlayOrMenu) return;

    // Never hijack Space on native interactive controls (buttons, summaries, checkboxes, links)
    if (ev.key === ' ') {
      if (inInteractiveControl && activeEl?.tagName !== 'CANVAS') return;
      if (ev.repeat) { ev.preventDefault(); return; }
      ev.preventDefault();
      api.buttonPlayback?.();
      return;
    }

    if (ev.repeat) return;

    // Confirmation shortcut requires Shift+A to prevent accidental single-key identity approval
    if (ev.shiftKey && ev.key.toLowerCase() === 'a') {
      ev.preventDefault();
      $('accept').click();
      return;
    }

    if (ev.key === '?') {
      ev.preventDefault();
      $('shortcutsDialog').showModal();
      return;
    }

    if (ev.shiftKey) return;

    const k = ev.key.toLowerCase();
    if (k === 'p') {
      ev.preventDefault();
      $('play').click();
    } else if (k === 'l') {
      ev.preventDefault();
      $('loopCurrent').click();
    } else if (ev.key === '[') {
      ev.preventDefault();
      $('playTail').click();
    } else if (k === 'w') {
      ev.preventDefault();
      $('context').click();
    } else if (k === 'j') {
      ev.preventDefault();
      api.stepScope?.(1);
    } else if (k === 'k') {
      ev.preventDefault();
      api.stepScope?.(-1);
    } else if (ev.key === '1' || ev.key === '2' || ev.key === '3' || ev.key === '0') {
      ev.preventDefault();
      const map = { '1': 'A', '2': 'B', '3': 'C', '0': '' };
      document.querySelector(`#speakerPills .spk-pill[data-speaker="${map[ev.key]}"]`)?.click();
    } else if (ev.key === '+' || ev.key === '=') {
      ev.preventDefault();
      Timeline.zoom(0.5);
    } else if (ev.key === '-') {
      ev.preventDefault();
      Timeline.zoom(2);
    }
  });

  // Hook into StudioAPI post-render
  api.afterRender = ({ marked, updateRangeUI }) => {
    if (overlayOwnerId !== null && (selected !== overlayOwnerId || win !== overlayOwnerWin || !current())) {
      clearOverlay();
    }
    dockEditor();
    enhanceTracks(marked, updateRangeUI);
    syncInspectorControls();
    updateHeatbar();
  };

  api.onSyncQueue = () => {
    updateHeatbar();
  };

  // Run once if core.js already rendered before studio.js loaded
  if (typeof S !== 'undefined' && S) {
    dockEditor();
    enhanceTracks(api.marked || new Set(), api.updateRangeUI);
    syncInspectorControls();
    updateHeatbar();
  }
})();
