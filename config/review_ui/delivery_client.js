// Applied by the local editing service. The frozen bundle still exports through the normal pipeline.
let deliveryRevision = deliverySnapshot?.revision || 0;
const saveBrowserCopy = storeProgress;
const deliveryPageId = crypto.randomUUID();

function writeDeliveryProgress(progress, base) {
  // Synchronous for the core's synchronous save contract. Keep a recoverable local copy if
  // a closing browser disallows the request, or the local service goes away mid-edit.
  const request = new XMLHttpRequest();
  request.open('POST', '/api/progress', false);
  request.setRequestHeader('Content-Type', 'application/json');
  request.send(JSON.stringify({base, progress}));
  if (request.status !== 200) {
    const error = Error(JSON.parse(request.responseText).error);
    error.conflict = request.status === 409;
    throw error;
  }
  deliveryRevision = progress.revision;
}

storeProgress = (storageKey, progress) => {
  if (progress.synthetic) return saveBrowserCopy(storageKey, progress);
  const pendingKey = storageKey + '-disk-pending-' + deliveryPageId;
  const pending = {base:deliveryRevision, progress:{...progress,unsaved:false}};
  try {
    writeDeliveryProgress(pending.progress, pending.base);
  } catch (error) {
    if (error.conflict) {
      lockEditing();
    } else {
      localStorage.setItem(pendingKey, encodeProgress(pending));
    }
    throw error;
  }
  // The disk copy is already durable even if this profile is out of cache space.
  try { saveBrowserCopy(storageKey, pending.progress); } catch {}
  localStorage.removeItem(pendingKey);
};

function restoreDeliveryProgress(storageKey, synthetic) {
  if (synthetic) return localStorage.getItem(storageKey);
  let recovered = null;
  const prefix = storageKey + '-disk-pending';
  for (const pendingKey of Object.keys(localStorage).filter(k => k === prefix || k.startsWith(prefix + '-'))) {
    const pending = decodeProgress(localStorage.getItem(pendingKey));
    try {
      writeDeliveryProgress(pending.progress, pending.base);
      recovered = pending.progress;
      localStorage.removeItem(pendingKey);
    } catch (error) {
      if (error.conflict) {
        // 409 is returned only after the server durably archives this branch.
        localStorage.removeItem(pendingKey);
      } else {
        const rescue = document.createElement('button');
        rescue.textContent = '下载本浏览器待同步进度';
        rescue.onclick = () => download('待同步进度.json', JSON.stringify(pending.progress));
        $('backup').after(rescue);
      }
    }
  }
  if (recovered) return JSON.stringify(recovered);
  for (const saved of Object.keys(localStorage).filter(k => k.startsWith(storageKey + '-conflict-'))) {
    const recovery = document.createElement('button');
    recovery.textContent = '下载未同步的进度副本 ' + saved.slice((storageKey + '-conflict-').length);
    recovery.onclick = () => download('未同步进度.json', JSON.stringify(decodeProgress(localStorage.getItem(saved)).progress));
    $('backup').after(recovery);
  }
  if (deliverySnapshot) {
    try { saveBrowserCopy(storageKey, deliverySnapshot); } catch {}
    return JSON.stringify(deliverySnapshot);
  }
  return localStorage.getItem(storageKey);
}

document.addEventListener('DOMContentLoaded', () => {
  if (test) return;
  const span = document.getElementById('headerSpan');
  if (span) {
    const clock = ms => new Date(ms).toISOString().slice(11, 19);
    span.textContent = deliveryBounds.map(clock).join(' – ');
  }
  const exportButton = document.createElement('button');
  exportButton.id = 'finalizeDelivery';
  exportButton.className = 'primary';
  exportButton.textContent = '保存并导出 SRT / ASS';
  const result = document.createElement('span');
  result.setAttribute('role','status');
  const feedback = $('deliveryFeedback');
  if (feedback) {
    $('backup').before(exportButton);
    feedback.append(result);
  } else {
    $('backup').before(exportButton, result);
  }
  if (deliveryConflicts.length) {
    const details = document.createElement('details');
    const summary = document.createElement('summary');
    summary.textContent = '已保留的冲突进度（' + deliveryConflicts.length + '）';
    details.append(summary);
    for (const name of deliveryConflicts) {
      const link = document.createElement('a');
      link.href = '/conflicts/' + name;
      link.download = name;
      link.textContent = '下载冲突副本 ' + name.slice(0, name.lastIndexOf('-') + 9);
      details.append(link, document.createElement('br'));
    }
    result.after(details);
  }
  // The complete export replaces individual, partial draft downloads in this service.
  $('srt').hidden = true;
  $('ass').hidden = true;
  exportButton.onclick = async () => {
    if (!S || readOnly) return;
    flushEdits();
    if (!persist()) return;
    exportButton.disabled = true;
    result.textContent = '正在校验并生成字幕…';
    try {
      const response = await fetch('/api/finalize', {method:'POST', headers:{'Content-Type':'application/json'},
        body:JSON.stringify({revision:deliveryRevision})});
      const data = await response.json();
      if (!response.ok) throw Error(data.error);
      result.textContent = '已校验 ' + data.cues + ' 条（保存版本 ' + data.revision + '） ';
      const pack = document.createElement('a');
      pack.href = '/exports/' + data.edition + '/delivery/bilingual.zip';
      pack.download = 'bilingual-r' + data.revision + '.zip';
      pack.textContent = ' 下载双语 ZIP ';
      result.append(pack);
      pack.click();
      for (const format of ['srt','ass']) {
        const link = document.createElement('a');
        link.href = '/exports/' + data.edition + '/delivery/draft.' + format;
        link.textContent = ' 下载 ' + format.toUpperCase() + ' ';
        link.download = 'bilingual-r' + data.revision + '.' + format;
        result.append(link);
      }
    } catch (error) {
      result.textContent = '导出失败：' + error.message;
    } finally {
      exportButton.disabled = false;
    }
  };
});

document.addEventListener('DOMContentLoaded', () => {
  const button = document.getElementById('translateCue');
  if (!button) return;
  button.onclick = async event => {
    event.preventDefault();
    const text = $('ja').value.trim();
    if (!text) return;
    const before = $('zh').value, cue = $('editTitle').textContent;
    button.disabled = true;
    button.textContent = '翻译中…';
    try {
      const response = await fetch('/api/translate', {method:'POST',
        headers:{'Content-Type':'application/json'}, body:JSON.stringify({text})});
      const data = await response.json();
      if (!response.ok || !data.zh) throw Error(data.error || '无译文');
      if (cue !== $('editTitle').textContent || text !== $('ja').value.trim() || before !== $('zh').value) return;
      if (!confirm('替换当前译文？\n\n' + data.zh)) return;
      $('zh').value = data.zh;
      $('zh').dispatchEvent(new Event('input', {bubbles:true}));
      $('zh').dispatchEvent(new Event('change', {bubbles:true}));
    } catch (error) {
      alert('重译失败：' + error.message);
    } finally {
      button.disabled = false;
      button.textContent = '重译本句';
    }
  };
});

document.addEventListener('DOMContentLoaded', () => {
  if (typeof studioMedia === 'undefined' || !studioMedia.video) return;
  const button = document.createElement('button');
  button.className = 'btn btn-secondary btn-sm';
  button.id = 'burnVideo';
  button.textContent = '一键压制 MP4';
  button.title = '保存当前修改，将双语字幕压入视频并下载新文件';
  $('backup').before(button);
  const status = document.createElement('span');
  status.setAttribute('role','status');
  $('deliveryFeedback').append(status);
  button.onclick = async () => {
    if (!S || readOnly) return;
    flushEdits();
    if (!persist()) return;
    button.disabled = true;
    status.textContent = '正在校验字幕…';
    try {
      const reply = await fetch('/api/burn', {method:'POST',headers:{'Content-Type':'application/json'},
                                              body:JSON.stringify({revision:deliveryRevision})});
      const data = await reply.json();
      if (!reply.ok) throw Error(data.error);
      const prefix = '/render/'+data.edition+'/';
      while (true) {
        const progress = await (await fetch(prefix+'status')).json();
        if (progress.ready) break;
        if (!progress.running) throw Error('请检查可用空间和视频格式');
        status.textContent = '压制版本 '+data.revision+' · 已编码 '+progress.seconds+' 秒，请勿退出应用';
        await new Promise(resolve=>setTimeout(resolve,1200));
      }
      const link = document.createElement('a');
      link.href = prefix+'bilingual.mp4';
      link.download = 'bilingual-r'+data.revision+'.mp4';
      link.textContent = '下载双语 MP4（版本 '+data.revision+'）';
      status.replaceChildren(link);
      link.click();
    } catch(error) { status.textContent = '压制失败 · '+error.message; }
    finally { button.disabled = false; }
  };
});
