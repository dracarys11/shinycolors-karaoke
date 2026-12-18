/* Lossless storage compression only. Public exports and progress schema stay unchanged. */
(function(){
 const encodePrior=encodeProgress,decodePrior=decodeProgress;
 const MAX=32766,CLEAR=256;
 function pack(input){
  const bytes=new TextEncoder().encode(input);if(!bytes.length)return {utf8_length:0,data:''};
  const dict=new Map(),codes=[];let next=257,prefix=bytes[0];
  for(let i=1;i<bytes.length;i++){
   const byte=bytes[i],pair=prefix*256+byte;
   if(dict.has(pair)){prefix=dict.get(pair);continue;}
   codes.push(String.fromCharCode(prefix+1));
   if(next<=MAX)dict.set(pair,next++);else{codes.push(String.fromCharCode(CLEAR+1));dict.clear();next=257;}
   prefix=byte;
  }
  codes.push(String.fromCharCode(prefix+1));return {utf8_length:bytes.length,data:codes.join('')};
 }
 function unpack(value){
  if(!Number.isSafeInteger(value.utf8_length)||value.utf8_length<0||value.utf8_length>500000000||typeof value.data!=='string')throw Error('压缩进度格式无效');
  let dict=[],next=257,previous='';const parts=[];
  function reset(){dict=Array.from({length:256},(_,i)=>String.fromCharCode(i));next=257;previous='';}reset();
  for(let i=0;i<value.data.length;i++){
   const code=value.data.charCodeAt(i)-1;if(code===CLEAR){reset();continue;}
   let entry=dict[code];if(entry===undefined){if(code!==next||!previous)throw Error('压缩进度损坏');entry=previous+previous[0];}
   parts.push(entry);if(previous&&next<=MAX)dict[next++]=previous+entry[0];previous=entry;
  }
  const binary=parts.join('');if(binary.length!==value.utf8_length)throw Error('压缩进度长度不符');
  const bytes=new Uint8Array(binary.length);for(let i=0;i<binary.length;i++)bytes[i]=binary.charCodeAt(i);
  return new TextDecoder('utf-8',{fatal:true}).decode(bytes);
 }
 encodeProgress=function(progress){const ordinary=encodePrior(progress);if(ordinary.length<100000)return ordinary;const packed=JSON.stringify({codec:'993-provenance-lzw-v1',...pack(ordinary)});return packed.length<ordinary.length?packed:ordinary;};
 decodeProgress=function(raw){if(!raw)return null;const envelope=JSON.parse(raw);return envelope.codec==='993-provenance-lzw-v1'?decodePrior(unpack(envelope)):decodePrior(raw);};
})();
