/* Lossless legacy import: source envelopes retained; decisions never inferred. */
(function(root){
function convert(p,D,current){
 const binding=p.binding||{};if(binding.gold_sha256!==D.gold_sha||binding.human_sha256!==D.human_sha)throw Error('旧进度 Gold/HUMAN SHA 不匹配，未导入');
 const entries=Object.entries(p.items||{}),rows=[],unmapped=[];
 for(const [key,v] of entries){if(v.split_parent_complete)continue;const parent=String(v.cue_id||key.split('::')[0]);let candidates=current.filter(r=>r.parent===parent);let target=key.includes('::')?candidates.find(r=>String(r.legacy_output_cue_id)===String(v.output_cue_id||key.split('::')[1])):candidates.length===1?candidates[0]:null;
 const manual=v.source==='manual_added_utterance'||v.decision_source==='manual_added_utterance';
 if(!target&&!manual){unmapped.push({key,record:v,reason:'无法唯一对应当前子条目，原记录完整保留，请选择目标'});continue}
 let row=target?JSON.parse(JSON.stringify(target)):{id:'legacy-added-'+key,parent:null,source:'manual_added_utterance',history:[],pending:['待核']};
 for(const f of ['speaker','ja','note','start_ms','end_ms'])if(v[f]!==undefined)row[f]=v[f];if(v.zh!==undefined||v.text!==undefined)row.zh=v.zh??v.text;
 row.legacy_record={key,record:v};row.status='HumanDecisionRecorded';row.pending=['旧判断已迁移；质量/边界接受状态未推断'];row.review_saved_at=v.saved_at||null;row.audio_verified=false;rows.push(row);
 }
 return {rows,unmapped,source_envelope:p};
}
root.SpeakerMigration={convert};if(typeof module!=='undefined')module.exports=root.SpeakerMigration;
})(typeof window!=='undefined'?window:globalThis);
