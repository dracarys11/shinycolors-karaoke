// Current human edits are authoritative for draft exports.
const DraftExport = {
  isDialogue(row) {
    if (row.review_only) return row.promote_review_only === true;
    return !row.source_original || this.isDialogue(row.source_original);
  },

  dialogueRows(active) {
    return active.filter(row => this.isDialogue(row));
  },

  hasTranslation(row) {
    const text = typeof row.zh === 'string' ? row.zh.trim() : '';
    return text !== '' && text !== '［待翻译］' && text !== '[待翻译]';
  },

  // Rows still awaiting translation are reported and skipped; they never block the rest.
  pendingTranslation(active) {
    return active.filter(row => !this.hasTranslation(row));
  },

  exportable(active) {
    return active.filter(row => this.hasTranslation(row));
  },

  // fields: text required on translated rows, e.g. ['ja'] for the bilingual SRT.
  validate(progress, active, validTime, fields = []) {
    if (!Array.isArray(progress.rows) || progress.rows.some(row =>
      !row || typeof row.id !== 'string' || !row.id.trim()) ||
      new Set(progress.rows.map(row => row.id)).size !== progress.rows.length) {
      return ['进度结构无效或发言 ID 重复'];
    }
    return active.filter(row => !validTime(row) ||
      (this.hasTranslation(row) && fields.some(field => typeof row[field] !== 'string' || !row[field].trim())) ||
      row.merge_sources?.some(source => !this.isDialogue(source))).map(row => row.id);
  },

  srt(rows, stamp, speakerName) {
    const time = ms => stamp(ms).replace('.', ',');
    return [...rows].sort((a, b) => a.start_ms - b.start_ms || a.end_ms - b.end_ms)
      .map((row, i) => {
        const text = value => value.trim().replace(/\r\n?/g, '\n').replace(/\n[ \t]*\n+/g, '\n');
        const speaker = row.speaker ? `【${speakerName(row.speaker)}】` : '';
        return `${i + 1}\n${time(row.start_ms)} --> ${time(row.end_ms)}\n${text(row.ja)}\n${speaker}${text(row.zh)}`;
      }).join('\n\n') + '\n';
  },

  audit(progress, active, differences) {
    return differences.map(id => {
      const sources = progress.rows.filter(row => row.parent === id);
      const visible = active.filter(row => row.parent === id || row.merge_parents?.includes(id));
      const actions = [...new Set(sources.flatMap(row => (row.history || []).map(entry => entry.action)))];
      const merge = visible.some(row => row.merge_parents?.includes(id));
      const split = visible.some(row => row.split_from);
      const category = progress.text_replacements?.[id] ? '修订记录与当前内容不匹配'
        : merge || split ? '拆分或合并'
        : actions.length ? '有历史操作记录'
        : !visible.length ? '无有效发言，去向待查'
        : '来源差异，证据不足';
      return {id, category, actions, active_ids: visible.map(row => row.id),
        source_ids: sources.map(row => row.id), absence_verified: false};
    });
  }
};
