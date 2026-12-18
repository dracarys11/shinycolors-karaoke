// Generic headless draft export from a shared Review Workbench bundle.
// The exporter logic is NOT duplicated here: this script opens the real
// workbench page over CDP, optionally imports a saved progress JSON through
// the page's own import handler (the same path a human uses), then triggers
// the page's own export buttons (progress backup, draft SRT, ASS) while
// capturing their download bodies. Pattern proven in
// agent_reports/Codex/2026-11-11_real05_export_cleanup/replay_browser.cjs.
//
// Usage: node config/review_ui/headless_draft_export.cjs <port> <outDir> <prefix> [progress.json]
// Writes: <outDir>/<prefix>_progress.json, <prefix>.srt, <prefix>.ass, export_result.json
//         (status EXPORTED | BLOCKED | IMPORT_FAILED, with the page status text)
const {spawn} = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const assert = require('node:assert/strict');

const origin = 'http://127.0.0.1:' + process.argv[2] + '/';
const output = process.argv[3];
const prefix = process.argv[4] || 'draft';
const progressFile = process.argv[5] || null;
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));

async function test() {
  const range = await fetch(origin + 'review_audio.wav', {headers: {Range: 'bytes=0-63'}});
  assert.equal(range.status, 206, 'audio Range request must be 206');
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'e2e-draft-export-'));
  const chrome = spawn(process.env.CHROME_BIN || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', [
    '--headless', '--remote-debugging-port=0', '--user-data-dir=' + profile,
    '--mute-audio', '--autoplay-policy=no-user-gesture-required',
    '--window-size=1440,1000', origin + 'review.html'
  ], {stdio: 'ignore'});
  let ws;
  try {
    const portFile = path.join(profile, 'DevToolsActivePort');
    for (let i = 0; i < 60 && !fs.existsSync(portFile); i++) await delay(200);
    const port = fs.readFileSync(portFile, 'utf8').split('\n')[0];
    const tabs = await fetch('http://127.0.0.1:' + port + '/json').then(r => r.json());
    ws = new WebSocket(tabs.find(tab => tab.type === 'page').webSocketDebuggerUrl);
    await new Promise((resolve, reject) => { ws.onopen = resolve; ws.onerror = reject; });
    const pending = new Map();
    let id = 0;
    ws.onmessage = event => {
      const message = JSON.parse(event.data);
      const resolve = pending.get(message.id);
      if (resolve) { pending.delete(message.id); resolve(message); }
    };
    const call = (method, params = {}) => new Promise(resolve => {
      pending.set(++id, resolve);
      ws.send(JSON.stringify({id, method, params}));
    });
    const ev = async expression => {
      const response = await call('Runtime.evaluate', {expression, userGesture: true, awaitPromise: true, returnByValue: true});
      if (response.result.exceptionDetails) throw Error(JSON.stringify(response.result.exceptionDetails));
      return response.result.result.value;
    };
    async function ready() {
      for (let i = 0; i < 60; i++) {
        if (await ev('typeof S !== "undefined" && !!S && !!document.querySelector("#tracks .track")')) return;
        await delay(200);
      }
      throw Error('workbench did not load');
    }
    await ready();
    const rows = await ev('S.rows.length');
    let importStatus = null;
    if (progressFile) {
      const body = fs.readFileSync(progressFile, 'utf8');
      importStatus = await ev(`(async () => {
        const transfer = new DataTransfer();
        transfer.items.add(new File([${JSON.stringify(body)}], 'progress.json'));
        $('file').files = transfer.files;
        await $('file').onchange();
        return $('status').textContent;
      })()`);
      if (!/已导入/.test(importStatus)) {
        fs.writeFileSync(path.join(output, 'export_result.json'), JSON.stringify({
          status: 'IMPORT_FAILED', rows, import_status: importStatus
        }, null, 2) + '\n');
        console.log(JSON.stringify({status: 'IMPORT_FAILED', import_status: importStatus}));
        return;
      }
    }
    const humanAccepted = await ev('S.rows.filter(r => r.human_accepted).length');
    // Capture the page's own downloads by overriding the shared download() global,
    // then invoke the three real export handlers in the user's order.
    const capture = await ev(`(async () => {
      const artifacts = {};
      download = (name, body) => { artifacts[name] = body; };
      $('backup').click();
      const backupStatus = $('status').textContent;
      $('srt').click();
      const srtStatus = $('status').textContent;
      await $('ass').onclick();
      const assStatus = $('status').textContent;
      return {artifacts, statuses: {backup: backupStatus, srt: srtStatus, ass: assStatus}};
    })()`);
    const byExt = {};
    for (const [name, body] of Object.entries(capture.artifacts)) {
      byExt[name.split('.').pop()] = {name, body};
    }
    const blocked = !byExt.json || !byExt.srt || !byExt.ass;
    const result = {
      status: blocked ? 'BLOCKED' : 'EXPORTED',
      rows,
      human_accepted_rows: humanAccepted,
      import_status: importStatus,
      statuses: capture.statuses,
      files: Object.fromEntries(Object.entries(byExt).map(([ext, v]) => [ext, v.name]))
    };
    if (byExt.json) fs.writeFileSync(path.join(output, prefix + '_progress.json'), byExt.json.body);
    if (byExt.srt) fs.writeFileSync(path.join(output, prefix + '.srt'), byExt.srt.body);
    if (byExt.ass) fs.writeFileSync(path.join(output, prefix + '.ass'), byExt.ass.body);
    fs.writeFileSync(path.join(output, 'export_result.json'), JSON.stringify(result, null, 2) + '\n');
    console.log(JSON.stringify({status: result.status, rows, srt: !!byExt.srt, ass: !!byExt.ass}));
  } finally {
    if (ws) ws.close();
    chrome.kill();
    await delay(400);
    fs.rmSync(profile, {recursive: true, force: true, maxRetries: 3});
  }
}

test().catch(err => { console.error(err); process.exitCode = 1; });
