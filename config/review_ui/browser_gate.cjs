const {spawn} = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const assert = require('node:assert/strict');

const origin = 'http://127.0.0.1:' + process.argv[2] + '/';
const output = process.argv[3];
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));

async function test() {
  const range = await fetch(origin + 'review_audio.wav', {headers: {Range: 'bytes=0-63'}});
  assert.equal(range.status, 206);
  assert.equal((await range.arrayBuffer()).byteLength, 64);
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'review-contract-'));
  const chrome = spawn('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', [
    '--headless', '--remote-debugging-port=0', '--user-data-dir=' + profile,
    '--mute-audio', '--autoplay-policy=no-user-gesture-required',
    '--window-size=1440,1000', origin + 'review.html?test=1'
  ], {stdio:'ignore'});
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
      const response = await call('Runtime.evaluate', {expression, userGesture:true, awaitPromise:true, returnByValue:true});
      if (response.result.exceptionDetails) throw Error(JSON.stringify(response.result.exceptionDetails));
      return response.result.result.value;
    };
    async function ready() {
      for (let i=0; i<60; i++) {
        if (await ev('typeof S !== "undefined" && !!S && !!document.querySelector("#tracks .track")')) return;
        await delay(200);
      }
      throw Error('workbench did not load');
    }
    await ready();
    assert.equal(await ev(`document.querySelectorAll('canvas.tl-canvas').length===1 &&
      $('editor').contains(document.querySelector('.tl-canvas')) &&
      $('editor').contains($('ja')) && $('editor').contains($('zh'))`),true);
    const layout = [];
    for (const [width,height] of [[1280,800],[1440,900],[1920,1080]]) {
      await call('Emulation.setDeviceMetricsOverride',{width,height,deviceScaleFactor:1,mobile:false});
      await delay(120);
      const dimensions = await ev(`(()=>{
        const canvas=document.querySelector('.tl-canvas');
        return {width:innerWidth,scroll:document.documentElement.scrollWidth,
          canvas:canvas.getBoundingClientRect().width,container:canvas.parentElement.clientWidth,
          audio:document.querySelectorAll('audio').length,
          visibleAudio:!a.hidden,visibleProgress:!$('seek').hidden};
      })()`);
      assert.ok(dimensions.scroll<=width && dimensions.canvas<=dimensions.container+1,JSON.stringify(dimensions));
      assert.equal(dimensions.audio,1);
      assert.equal(dimensions.visibleAudio,false);
      assert.equal(dimensions.visibleProgress,false);
      layout.push(dimensions);
    }
    const drag = async (x,y,dx,modifiers=0) => {
      await call('Input.dispatchMouseEvent',{type:'mouseMoved',x,y,modifiers});
      await call('Input.dispatchMouseEvent',{type:'mousePressed',x,y,button:'left',buttons:1,clickCount:1,modifiers});
      await call('Input.dispatchMouseEvent',{type:'mouseMoved',x:x+dx/2,y,button:'left',buttons:1,modifiers});
      await call('Input.dispatchMouseEvent',{type:'mouseMoved',x:x+dx,y,button:'left',buttons:1,modifiers});
    };
    const release = (x,y,modifiers=0) => call('Input.dispatchMouseEvent',{type:'mouseReleased',x,y,button:'left',buttons:0,clickCount:1,modifiers});
    const timeline = await ev(`(()=>{
      const isRun02=Boolean(D.parents['13']);
      const r=isRun02?rows().find(x=>x.parent==='13'):rows().find(x=>x.end_ms-x.start_ms>1000);
      $('jump').value=r.parent;$('go').click();edit(r.id);
      const canvas=document.querySelector('.tl-canvas');
      canvas.scrollIntoView({block:'center'});
      Timeline.setView(r.start_ms-200,r.end_ms+200);
      return {id:r.id,isRun02};
    })()`);
    async function coords(rowId,edge) {
      return ev(`(()=>{
        const row=rows().find(r=>r.id===${JSON.stringify(rowId)});
        const rect=document.querySelector('.tl-canvas').getBoundingClientRect(),view=Timeline.getView();
        const lane=['A','B','C',''].indexOf(row.speaker);
        const t=${JSON.stringify(edge)}==='start'?row.start_ms:${JSON.stringify(edge)}==='end'?row.end_ms:(row.start_ms+row.end_ms)/2;
        return {x:rect.left+(t-view.start)*rect.width/(view.end-view.start),
          y:rect.top+Timeline.regionY(row),start:row.start_ms,end:row.end_ms,
          revision:S.revision,history:row.history.length,identity:review(row).identity,text:review(row).text,timing:review(row).timing,scale:(view.end-view.start)/rect.width};
      })()`);
    }
    async function edgeDrag(rowId,edge,delta) {
      await delay(90);
      await ev("document.querySelector('.tl-canvas').scrollIntoView({block:'center'})");
      const before=await coords(rowId,edge);
      const dx=delta/before.scale;
      await drag(before.x,before.y,dx);
      const during=await coords(rowId,edge);
      assert.equal(during.revision,before.revision);
      assert.equal(during.start,before.start);
      assert.equal(during.end,before.end);
      await release(before.x+dx,before.y);
      const after=await coords(rowId,edge);
      assert.equal(after.revision,before.revision+1);
      assert.equal(after.history,before.history+1);
      assert.equal(after.identity,before.identity);
      assert.equal(after.text,before.text);
      assert.equal(after.timing,false);
      assert.equal(await ev("parse($('start_ms').value)===current().start_ms && parse($('end_ms').value)===current().end_ms"),true);
      if(edge==='start') {
        assert.ok(Math.abs(after.start-before.start-delta)<=2,JSON.stringify({before,after,delta}));
        assert.equal(after.end,before.end);
      } else if(edge==='end') {
        assert.ok(Math.abs(after.end-before.end-delta)<=2,JSON.stringify({before,after,delta}));
        assert.equal(after.start,before.start);
      } else {
        assert.ok(Math.abs(after.start-before.start-delta)<=2,JSON.stringify({before,after,delta}));
        assert.equal(after.end-after.start,before.end-before.start);
      }
      return {edge,before,after};
    }
    const gestures = [];
    const targets = timeline.isRun02 ? await ev("rows().filter(r=>r.parent==='13').map(r=>r.id)") : [timeline.id];
    for(const rowId of targets){
      await ev(`(()=>{const r=rows().find(x=>x.id===${JSON.stringify(rowId)});edit(r.id);Timeline.setView(r.start_ms-300,r.end_ms+300)})()`);
      if(timeline.isRun02)await ev("$('accept').click();$('textChecked').checked=true;$('timeChecked').checked=true;$('submitReview').click()");
      gestures.push(await edgeDrag(rowId,'start',20));
      gestures.push(await edgeDrag(rowId,'end',30));
    }
    gestures.push(await edgeDrag(targets.at(-1),'middle',25));
    await ev("undoOperation()");
    if(timeline.isRun02)assert.equal(await ev("(()=>{const [x,y]=rows().filter(r=>r.parent==='13');return x.end_ms>y.start_ms && y.end_ms>x.start_ms})()"),true);
    const wave = await ev(`(()=>{
      const rect=document.querySelector('.tl-canvas').getBoundingClientRect();
      return {x:rect.left+rect.width*0.25,y:rect.top+48,width:rect.width,rev:S.revision,view:Timeline.getView()};
    })()`);
    await drag(wave.x,wave.y,wave.width*0.2);
    await release(wave.x+wave.width*0.2,wave.y);
    assert.equal(await ev("S.revision==="+wave.rev+" && !!auditionRange"),true);
    await call('Input.dispatchMouseEvent',{type:'mouseWheel',x:wave.x,y:wave.y,deltaX:0,deltaY:-400,modifiers:2});
    const zoomed=await ev('Timeline.getView()');
    assert.ok(zoomed.end-zoomed.start < wave.view.end-wave.view.start);
    await drag(wave.x,wave.y,-wave.width*0.2,1);
    await release(wave.x-wave.width*0.2,wave.y,1);
    const panned=await ev('Timeline.getView()');
    assert.ok(panned.start>zoomed.start);
    await ev(`$('ja').focus()`);
    await call('Input.dispatchKeyEvent',{type:'keyDown',key:' ',code:'Space',text:' '});
    await call('Input.dispatchKeyEvent',{type:'keyUp',key:' ',code:'Space'});
    assert.equal(await ev('a.paused'),true);
    // Restore just the initial drag edits before running the existing split/export regression.
    for(let i=0;i<targets.length*2;i++)await ev('undoOperation()');
    const driftRows=await ev(`rows().filter(r=>r.end_ms-r.start_ms>450&&
      rows().filter(peer=>peer.parent===r.parent).length===1).slice(0,20).map(r=>r.id)`);
    assert.equal(driftRows.length,20);
    const driftChecks=[];
    for(const rowId of driftRows){
      await ev(`(()=>{const r=rows().find(x=>x.id===${JSON.stringify(rowId)});
        $('jump').value=r.parent;$('go').click();edit(r.id);
        document.querySelector('.tl-canvas').scrollIntoView({block:'center'});
        Timeline.setView(r.start_ms-100,r.start_ms+400);
      })()`);
      const adjusted=await edgeDrag(rowId,'start',10);
      driftChecks.push({id:rowId,start:adjusted.after.start,delta:adjusted.after.start-adjusted.before.start});
    }
    assert.equal(await ev(`${JSON.stringify(driftChecks)}.every(x=>JSON.parse(localStorage.getItem(key)).rows.find(r=>r.id===x.id).start_ms===x.start)`),true);
    for(const ignored of driftRows)await ev('undoOperation()');
    const mergeEvidence=await ev(`(()=>{
      const pair=D.parents['69']?[rows().find(x=>x.parent==='69'),rows().find(x=>x.parent==='70')]:rows().slice(0,2);
      $('jump').value=pair[0].parent;$('go').click();edit(pair[0].id);
      marked.add(pair[0].id);marked.add(pair[1].id);
      [...document.querySelectorAll('.timeline-actions button')].find(b=>b.textContent==='合并选中两条').click();
      [...document.querySelectorAll('button')].find(b=>b.textContent==='确认合并').click();
      const merged=current();
      const pass=merged.merge_parents?.length===2 && !coverageFailures().some(id=>merged.merge_parents.includes(id));
      undoOperation();marked.clear();
      return {parents:pair.map(x=>x.parent),coverage:pass,undo:pair.every(x=>rows().some(r=>r.id===x.id))};
    })()`);
    assert.ok(mergeEvidence.coverage&&mergeEvidence.undo,JSON.stringify(mergeEvidence));
    const hasSkipFixture = await ev("['blind01-agy-004','blind01-agy-005','blind01-agy-006'].every(id=>rows().some(r=>r.id===id))");
    const skipMerge = !hasSkipFixture ? null : await ev(`(async()=>{
      const ids=['blind01-agy-004','blind01-agy-005','blind01-agy-006'];
      const [first,middle,last]=ids.map(id=>rows().find(r=>r.id===id));
      const middleBefore=JSON.stringify(middle);
      // Start from the later card to verify chronological concatenation.
      $('jump').value=last.parent;$('go').click();edit(last.id);
      [...document.querySelector('.track.selected').querySelectorAll('button')]
        .find(button=>button.textContent==='选择合并对象').click();
      const picker=document.querySelector('.merge-partner select');
      picker.value=first.id;picker.dispatchEvent(new Event('change'));
      [...document.querySelector('.merge-partner').querySelectorAll('button')]
        .find(button=>button.textContent==='预览跳合并').click();
      [...document.querySelectorAll('button')].find(button=>button.textContent==='确认合并').click();
      const merged=current();
      window.skipMergeDownloads=[];
      const nativeDownload=download;download=(name,text)=>skipMergeDownloads.push({name,text});
      try{await $('ass').onclick();}finally{download=nativeDownload;}
      const result={
        sources:merged.merge_parents,
        chronological:merged.ja===first.ja+last.ja&&merged.zh===first.zh+last.zh,
        middleUntouched:JSON.stringify(rows().find(r=>r.id===middle.id))===middleBefore,
        coverage:coverageFailures().length===0,
        exported:skipMergeDownloads.some(file=>file.name.endsWith('.ass')&&
          file.text.includes(',,'+merged.zh)&&file.text.includes(',,'+middle.zh+'\\n'))
      };
      undoOperation();
      result.undo=ids.every(id=>rows().some(r=>r.id===id))&&coverageFailures().length===0;
      return result;
    })()`);
    if(skipMerge)assert.deepEqual(skipMerge,{
      sources:['blind01-agy-004','blind01-agy-006'],chronological:true,
      middleUntouched:true,coverage:true,exported:true,undo:true
    });
    const loops=[];
    for(const rowId of targets){
      loops.push(await ev(`(async()=>{
        const row=rows().find(r=>r.id===${JSON.stringify(rowId)});
        $('jump').value=row.parent;$('go').click();edit(row.id);$('loopCurrent').click();
        const start=(current().start_ms-D.audio_origin_ms)/1000;
        const end=(current().end_ms-D.audio_origin_ms)/1000;
        let previous=start,wrapped=false;
        for(let i=0;i<Math.ceil((end-start+3)*25);i++){
          await new Promise(r=>setTimeout(r,40));
          const position=a.currentTime;
          if(position<previous-0.08&&position>=start-0.06&&position<end){wrapped=true;break;}
          previous=position;
        }
        a.pause();$('loop').checked=false;
        return {id:current().id,wrapped,start,end};
      })()`));
    }
    assert.ok(loops.every(result=>result.wrapped),JSON.stringify(loops));
    await ev(`(()=>{const r=rows().find(x=>x.id===${JSON.stringify(targets[0])});$('jump').value=r.parent;$('go').click();edit(r.id);
      Timeline.setView(r.start_ms-200,r.end_ms+200);})()`);
    const persistedDrag=await edgeDrag(targets[0],'start',20);
    await call('Page.reload');await ready();
    assert.equal(await ev(`rows().find(r=>r.id===${JSON.stringify(targets[0])}).start_ms`),persistedDrag.after.start);
    await ev('undoOperation()');
    const result = await ev(`(async()=>{
      const must=(condition,message)=>{if(!condition)throw Error(message)};
      const click=(root,label)=>[...root.querySelectorAll('button')].find(b=>b.textContent===label).click();
      const isRun02=!!D.parents['7'];
      must(test && S.synthetic && key.endsWith('-SIMULATED'),'simulation isolation');
      const manifest=await fetch('review_manifest.json').then(r=>r.json());
      must(D.rows.length===manifest.expected_rows,'input count matches registered adapter source');
      must(D.rows.every(r=>D.parents[r.parent]&&Array.isArray(r.history)&&Array.isArray(r.pending)),'source and review shape');
      must(document.querySelectorAll('.tl-canvas').length===1,'waveform track');
      if(!isRun02){
        $('trial').click();must($('windows').options.length===6,'continuation trial windows');
        $('fullQueue').click();
      }
      if(isRun02){
        const siblings=rows().filter(r=>r.parent==='13');
        must(siblings.length===2 && siblings[0].end_ms>siblings[1].start_ms,'Gold13 initial overlap');
        const second=siblings[1].start_ms;
        $('jump').value='13';$('go').click();edit(siblings[0].id);
        click($('start_ms').parentElement,'+10ms');
        must(siblings[1].start_ms===second && siblings[0].end_ms>second,'Gold13 independent overlap');
      }
      const parent=isRun02 ? rows().find(r=>r.parent==='7') :
        rows().find(r=>r.pending.includes('mixed_or_unaligned_text_requires_listening')&&r.ja.length>4&&r.zh.length>4&&r.end_ms-r.start_ms>1000);
      $('jump').value=parent.parent;$('go').click();edit(parent.id);
      click(document.querySelector('.track.selected'),'拆分为多条发言');
      const panel=document.querySelector('.split-preview');
      if(isRun02){
        must([...panel.querySelectorAll('select')].map(s=>s.value).join('')==='AB','Gold7 speaker prefill');
      }else{
        if(panel.querySelectorAll('textarea').length===2)click(panel,'＋预览分句');
        const fields=panel.querySelectorAll('textarea');
        const ja=parent.ja.replace(/[／/]/g,''),zh=parent.zh.replace(/[／/]/g,'');
        must(fields.length>=4,'split inputs');
        const values=[ja.slice(0,Math.floor(ja.length/2)),zh.slice(0,Math.floor(zh.length/2)),ja.slice(Math.floor(ja.length/2)),zh.slice(Math.floor(zh.length/2))];
        for(let i=0;i<fields.length;i++){
          fields[i].value=values[i]||'';
          if(i>=4)fields[i].closest('.track').remove();
        }
        // Some candidates already contain multiple phrase separators. Use one actual two-part window.
        must(fields.length===4,'choose a two-part mixed window');
        panel.querySelector('select').value='A';panel.querySelectorAll('select')[1].value='B';
      }
      click(panel,'确认拆分');
      const kids=rows().filter(r=>r.split_from===parent.id);
      must(kids.length===2,'split committed');
      const second=kids[1].start_ms;
      edit(kids[0].id);
      const first=kids[0].start_ms;
      click($('start_ms').parentElement,'+10ms');
      must(kids[0].start_ms===first+10&&kids[1].start_ms===second,'10ms only selected');
      $('loop').checked=false;
      const start=kids[0].start_ms;
      const end=Math.min(kids[0].end_ms,start+450);
      play(start,end);
      await new Promise(r=>setTimeout(r,200));
      must(!a.paused&&a.currentTime>=(start-D.audio_origin_ms)/1000,'actual playback');
      for(let i=0;i<20&&!a.paused;i++)await new Promise(r=>setTimeout(r,100));
      must(a.paused&&Math.abs(a.currentTime-(end-D.audio_origin_ms)/1000)<0.04,'stop at boundary');
      $('accept').click();
      must(review(kids[0]).identity&&!review(kids[0]).text&&!review(kids[0]).timing,'identity only');
      for(const [field,value] of [['ja','。'],['zh','。']]){
        $(field).value+=value;$(field).dispatchEvent(new Event('input'));
      }
      $('textChecked').checked=true;$('timeChecked').checked=true;$('submitReview').click();
      must(review(kids[0]).text&&review(kids[0]).timing&&!kids[0].audio_verified,'separate checks');
      $('add').click();
      const added=current();
      must(added.source==='manual_added_utterance','manual row');
      for(const [field,value] of [['ja','うん'],['zh','嗯'],['speaker','C']]){
        $(field).value=value;$(field).dispatchEvent(new Event('input'));
      }
      flushEdits();$('accept').click();
      click($('start_ms').parentElement,'+10ms');
      must(valid(added),'manual valid axis');
      window.capture=[];download=(name,text)=>capture.push({name,text});
      $('backup').click();
      const backup=capture.at(-1).text;
      const conflict=JSON.parse(backup);conflict.rows[0].zh+='冲突';
      const selectFile=value=>Object.defineProperty($('file'),'files',{configurable:true,value:[new File([value],'review.json')]});
      selectFile(JSON.stringify(conflict));await $('file').onchange();
      must($('status').textContent.includes('分歧'),'same revision conflict blocked');
      selectFile(backup);await $('file').onchange();
      must($('status').textContent.includes('已导入'),'backup import');
      await $('ass').onclick();
      $('srt').click();
      must(capture.some(item=>item.name.endsWith('.srt')),'SRT projection');
      const ass=capture.find(item=>item.name.endsWith('.ass'));
      must(ass&&ass.text.includes(',羽那,三川華月,0,0,0,,嗯'),'ASS includes new response '+$('status').textContent);
      must(ass.text.includes(',巡,峯田茉優,'),'ASS includes identity');
      window.recoveryBackup=backup;
      return {fixture:isRun02?'Run02':'continuation',inputRows:D.rows.length,mixed:parent.id,
        split:kids.map(r=>r.id),added:added.id,range206:true,identityTextTiming:true,
        independentNudge:true,actualSeekStop:true,conflictBlocked:true,backupImport:true,
        assEvents:ass.text.split('\\n').filter(line=>line.startsWith('Dialogue:')).length};
    })()`);
    await call('Page.reload');
    await ready();
    assert.equal(await ev(`rows().some(r=>r.id===${JSON.stringify(result.added)}&&r.zh==='嗯')`), true);
    result.reloadRestored = true;
    result.layout=layout;result.pointerGestures=gestures;result.waveRangeZoomPan=true;result.textInputIsolation=true;
    result.skipMerge=skipMerge;result.driftChecks=driftChecks;result.merge=mergeEvidence;result.loops=loops;
    async function selectCard(rowId) {
      await ev(`(()=>{
        const r=rows().find(x=>x.id===${JSON.stringify(rowId)});
        if(r.parent){$('jump').value=r.parent;$('go').click();}
        edit(r.id);$('editor').scrollIntoView({block:'start'});
      })()`);
      await delay(120);
      assert.equal(await ev(`$('editor').closest('.track')?.dataset.id===${JSON.stringify(rowId)} &&
        $('editor').contains(document.querySelector('.tl-canvas'))`),true);
    }
    async function capture(name) {
      await ev("$('editor').scrollIntoView({block:'start'})");
      await delay(120);
      const shot=await call('Page.captureScreenshot',{format:'png'});
      fs.writeFileSync(path.join(output,name),Buffer.from(shot.result.data,'base64'));
    }
    await call('Emulation.setDeviceMetricsOverride',{width:1440,height:1000,deviceScaleFactor:1,mobile:false});
    result.inlineSplitGestures=[];
    for(const rowId of result.split){
      await selectCard(rowId);
      await ev('Timeline.setView(current().start_ms-200,current().start_ms+800)');
      const peer=result.split.find(id=>id!==rowId);
      const peerBefore=await coords(peer,'start');
      result.inlineSplitGestures.push(await edgeDrag(rowId,'start',15));
      const peerAfter=await coords(peer,'start');
      assert.equal(peerAfter.start,peerBefore.start);assert.equal(peerAfter.end,peerBefore.end);
    }
    assert.equal(await ev(`(()=>{
      const [x,y]=${JSON.stringify(result.split)}.map(id=>rows().find(r=>r.id===id));
      return x.end_ms>y.start_ms&&y.end_ms>x.start_ms;
    })()`),true);
    await ev(`(()=>{
      const kids=${JSON.stringify(result.split)}.map(id=>rows().find(r=>r.id===id));
      Timeline.setView(Math.min(...kids.map(r=>r.start_ms))-200,Math.max(...kids.map(r=>r.end_ms))+200);
    })()`);
    await capture('inline_split.png');
    await selectCard(result.added);
    result.addedInlineDrag=await edgeDrag(result.added,'end',20);
    if(timeline.isRun02){
      result.gold50=await ev(`(()=>{
        const r=rows().find(x=>x.parent==='50');
        $('jump').value='50';$('go').click();edit(r.id);
        [...document.querySelector('.track.selected').querySelectorAll('button')].find(b=>b.textContent==='拆分为多条发言').click();
        const pane=document.querySelector('.split-preview');
        [...pane.querySelectorAll('button')].find(b=>b.textContent==='确认拆分').click();
        const kids=rows().filter(x=>x.split_from===r.id);
        if(kids.length!==2)return {count:kids.length};
        edit(kids[0].id);
        for(const [field,value] of [['speaker','B'],['ja',kids[0].ja+'。'],['zh',kids[0].zh+'。']]){
          $(field).value=value;$(field).dispatchEvent(new Event('input'));
        }
        $('textChecked').checked=true;$('submitReview').click();
        return {count:kids.length,actor:kids[0].speaker,retainedSource:kids[0].source_original?.id===r.id,
          text:review(kids[0]).text,coverage:!coverageFailures().includes('50')};
      })()`);
      assert.deepEqual(result.gold50,{count:2,actor:'B',retainedSource:true,text:true,coverage:true});
    }
    await selectCard(result.split[0]);
    result.sameCard=true;
    result.persistedDragRestored=true;
    result.waveToChinesePx=await ev("$('zh').getBoundingClientRect().top-document.querySelector('.tl-canvas').getBoundingClientRect().bottom");
    await capture('browser.png');
    fs.writeFileSync(path.join(output,'browser_evidence.json'), JSON.stringify(result,null,2)+'\n');
    console.log(JSON.stringify(result));
  } finally {
    ws?.close();
    chrome.kill();
    await delay(500);
    fs.rmSync(profile,{recursive:true,force:true});
  }
}
test().catch(error=>{console.error(error);process.exitCode=1;});
