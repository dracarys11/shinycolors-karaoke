// Storage only. Plain JSON as before; when that exceeds the browser quota, the
// reference implementation's lossless codec stores the same progress compactly.
// Loading uses decodeProgress, which also accepts plain JSON. Exports are unchanged.
function storeProgress(storageKey, progress) {
  try {
    localStorage.setItem(storageKey, JSON.stringify(progress));
  } catch (error) {
    localStorage.setItem(storageKey, encodeProgress(progress));
  }
}

// A release may explicitly bind the previous edition of this exact cue set.
// Only untouched seed text advances. Progress and undo history belong to the editor.
function rebasePreeditProgress(progress, data, binding, synthetic) {
  const previous = data.preedit_predecessor;
  if (!previous || !progress || progress.schema !== 'speaker-progress-v2' ||
      progress.binding !== previous.binding || progress.synthetic !== synthetic ||
      !previous.audio_sha256 || previous.audio_sha256 !== data.audio_sha256 ||
      !Number.isSafeInteger(progress.revision) || progress.revision < 0 ||
      !Array.isArray(progress.rows) || !previous.rows ||
      progress.rows.some(row => !row || typeof row.id !== 'string' || !Array.isArray(row.pending) || !Array.isArray(row.history)) ||
      new Set(progress.rows.map(row => row.id)).size !== progress.rows.length ||
      !data.rows.every(row => typeof previous.rows[row.id] === 'string')) return progress;
  const sourceRows = new Map(data.rows.map(row => [row.id,row]));
  const decisions = new Set((progress.editorial_decisions || []).map(d => d.row_id));
  const advanced = [];
  const rows = progress.rows.map(row => {
    const current = sourceRows.get(row.id);
    const savedDraft = row.history.some(h => h.action === 'save_draft') ||
      (row.review_saved_at && !row.history.length && !row.review_submissions?.length);
    if (!current || row.deleted || row.split_from || row.merge_parents || row.parent !== current.parent ||
        row.ja !== previous.rows[row.id] || row.ja === current.ja || decisions.has(row.id) ||
        savedDraft || row.legacy_record || row.status === 'HumanDecisionRecorded' ||
        /^(human|manual_)/.test(row.source || '') ||
        row.protected_human || row.human_accepted || row.acceptance === 'HumanAccepted' ||
        row.status === 'HumanConfirmed' || row.review?.text || row.review_confirmed_at ||
        row.review_submissions?.some(s => s.text) || progress.text_replacements?.[row.parent] ||
        row.history?.some(h => h.action === 'text_edit_batch' && h.before?.ja !== h.after?.ja)) return row;
    advanced.push(row.id);
    return {...row,ja:current.ja};
  });
  return {...progress,binding,rows,preedit_migration:{
    from_binding:previous.binding, from_revision:progress.revision, advanced_row_ids:advanced
  }};
}

function priorPreeditProgress(data, binding, synthetic) {
  if (!data.preedit_predecessor) return null;
  const oldKey = 'shared-review-v1-run02-' + data.preedit_predecessor.binding + (synthetic ? '-SIMULATED' : '');
  const raw = localStorage.getItem(oldKey);
  if (!raw) return null;
  const previous = decodeProgress(raw);
  const migrated = rebasePreeditProgress(previous,data,binding,synthetic);
  if (migrated !== previous) return migrated;
  return null;
}
