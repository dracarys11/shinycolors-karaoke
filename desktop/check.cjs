// Smoke-test the extracted application through its actual browser UI.
const {chromium} = require('playwright-core');
const assert = require('node:assert/strict');
const home = 'http://127.0.0.1:19491/';
(async () => {
  const browser = await chromium.launch({channel:'chrome'});
  try {
    const p = await browser.newPage();
    p.on('pageerror', console.error);
    p.on('dialog', async dialog => { console.log(dialog.message()); await dialog.accept(); });
    await p.goto(home);
    await p.locator('#file').setInputFiles('test.wav');
    await p.selectOption('#engine', 'tiny');
    if (process.env.STUDIO_MIRROR) await p.selectOption('#source', 'mirror');
    await p.click('#start');
    for (let n = 0; !p.url().endsWith('/review.html'); n++) {
      const {jobs} = await (await p.request.get(home + 'api/jobs')).json();
      if (n % 5 === 0) console.log(jobs[0]?.message);
      if (jobs[0]?.status === 'error' || n > 420) throw Error(JSON.stringify(jobs[0]));
      await p.waitForTimeout(1000);
    }
    await p.waitForSelector('#ja');
    const ja = await p.inputValue('#ja'), zh = await p.inputValue('#zh');
    console.log('ASR + translation:', ja, zh);
    assert(ja.trim() && zh.trim() && !zh.includes('待翻译'));
    await p.fill('#ja','今日はどこまで歩きましょうか。川沿いの道を通って、駅まで行きましょう。');
    await p.click('#translateCue');
    await p.waitForSelector('#translateCue:enabled');
    assert((await p.inputValue('#zh')).includes('站'));
    const edit = '今天走多远？沿河走到车站吧。';
    await p.fill('#zh', edit);
    const downloaded = p.waitForEvent('download');
    await p.click('#finalizeDelivery');
    await (await downloaded).saveAs('delivery.zip');
    await p.reload();
    await p.waitForSelector('#zh');
    assert.equal(await p.inputValue('#zh'), edit);
    console.log('PASS edit, retranslate, export, reload');
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exitCode = 1; });
