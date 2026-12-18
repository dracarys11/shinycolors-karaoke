// Deduplicate repeated provenance in browser storage. Exports remain ordinary JSON.
const progressFields = new Set(['evidence','before','before_row','before_rows','merge_before','merge_sources','source_parent_record','history','native']);
function encodeProgress(progress) {
 const records=[], ids=new Map();
 function pack(value,key) {
  if(!value||typeof value!=='object')return value;
  const packed=Array.isArray(value)?value.map(x=>pack(x)):
   Object.fromEntries(Object.entries(value).map(([k,v])=>[k,pack(v,k)]));
  if(!progressFields.has(key))return packed;
  const text=JSON.stringify(packed);
  if(!ids.has(text)){ids.set(text,records.length);records.push(packed);}
  return [ids.get(text)];
 }
 const body=pack(progress);
 return JSON.stringify({codec:'993-provenance-v1',body,records});
}
function decodeProgress(raw) {
 if(!raw)return null;
 const parsed=JSON.parse(raw);
 if(parsed.codec!=='993-provenance-v1')return parsed;
 function unpack(value,key) {
  if(!value||typeof value!=='object')return value;
  if(progressFields.has(key))value=parsed.records[value[0]];
  return Array.isArray(value)?value.map(x=>unpack(x)):
   Object.fromEntries(Object.entries(value).map(([k,v])=>[k,unpack(v,k)]));
 }
 return unpack(parsed.body);
}
