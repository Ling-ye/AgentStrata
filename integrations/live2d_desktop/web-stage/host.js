'use strict';
const $=id=>document.getElementById(id);
const client=$('client');
const current=$('current');
const sound=new Audio();
sound.preload='none';
function requestPreview(){
  return new Promise((resolve,reject)=>{
    const ws=new WebSocket('ws://'+location.host+'/tts-ws');
    let done=false;
    function finish(url) {
      if(done)return;
      done=true;clearTimeout(timer);ws.close();
      if(url)resolve(url);else reject(Error('TTS unavailable'));
    }
    const timer=setTimeout(()=>finish(),120000);
    ws.onopen=()=>ws.send(JSON.stringify({text:'下午好，桌上的果冻，你想要哪一种口味？'}));
    ws.onmessage=e=>{
      let msg;try{msg=JSON.parse(e.data);}catch{return finish();}
      const name=String(msg.audioPath||'').replaceAll('\\','/');
      if(msg.status==='partial'&&/^cache\/[\w-]+\.wav$/.test(name))finish('/'+name);
      else finish();
    };
    ws.onerror=ws.onclose=()=>finish();
  });
}
const clamp=x=>Math.min(1, Math.max(0,Number.isFinite(x)?x:0));
let audio, meter, samples, overlay, baseCanvas, selection='calibrate', page='', fileName='';
let x=0,y=0,last=0, mouth=0, originalOpacity='', previous='', serial=0;
function note(text) {
  $('note').textContent=text;
  $('note').hidden=!text;
}
function stopSample() {
  sound.pause();
  sound.currentTime=0;
  $('preview').textContent='试听配音';
}
sound.onended=stopSample;
$('preview').onclick=async()=>{
  if(!sound.paused){stopSample();return;}
  try{
    if(!audio){
      audio=new AudioContext();
      meter=audio.createAnalyser();
      meter.fftSize=1024;
      samples=new Float32Array(meter.fftSize);
      audio.createMediaElementSource(sound).connect(meter).connect(audio.destination);
    }
    await audio.resume();
    if(!sound.getAttribute('src')){
      $('preview').disabled=true;
      $('preview').textContent='合成中…';
      sound.src=await requestPreview();
    }
    await sound.play();
    $('preview').textContent='停止试听';
    note('');
  }catch{stopSample();sound.removeAttribute('src');note('试听失败，请检查桌宠后端、音频设备和配音服务。');}
  finally{$('preview').disabled=false;}
};
function removeSurface(){
  if(overlay){overlay.remove();overlay=null;}
  if(baseCanvas)baseCanvas.style.opacity=originalOpacity;
  baseCanvas=null;
}
function mount(){
  removeSurface();
  for(const id of ['base','calibrate','import'])$(id).setAttribute('aria-pressed',String(id===selection));
  if(selection==='base')return;
  const doc=client.contentDocument;
  const canvas=doc?.getElementById('canvas');
  if(!canvas?.parentElement)return;
  baseCanvas=canvas;
  originalOpacity=canvas.style.opacity;
  const frame=doc.createElement('iframe');
  frame.title='网页模型图层';
  frame.setAttribute('sandbox','allow-scripts');
  frame.setAttribute('allow',"camera 'none'; microphone 'none'; geolocation 'none'; clipboard-read 'none'; clipboard-write 'none'");
  frame.referrerPolicy='no-referrer';
  frame.style.cssText='position:absolute;inset:0;width:100%;height:100%;border:0;pointer-events:none;background:transparent';
  if(selection==='import') {
    const policy="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src 'none'; connect-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'";
    frame.srcdoc='<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="'+policy+'"><meta name="referrer" content="no-referrer"><style>html,body{margin:0;background:transparent}</style>'+page;
  } else frame.src='/web-stage/calibration.html'+(location.search==='?renderer=canvas'?'?renderer=canvas':'');
  overlay=frame;
  canvas.parentElement.appendChild(frame);
  canvas.style.opacity='0';
}
function select(mode) {
  serial++;
  selection=mode;
  if(mode!=='import'){page='';fileName='';}
  note('');
  mount();
}
$('base').onclick=()=>select('base');
$('calibrate').onclick=()=>select('calibrate');
$('import').onclick=()=>$('file').click();
$('file').onchange=async e=>{
  const file=e.target.files?.[0];
  e.target.value='';
  if(!file)return;
  if(!/\.html?$/i.test(file.name)||file.size>48*1024*1024||!file.size){
    note('请选择不超过 48 MiB 的单文件 HTML。');return;
  }
  const id=++serial;
  try{
    const html=await file.text();
    if(id!==serial)return;
    if(!/<(?:html|script|svg|canvas|body)[\s>]/i.test(html))throw Error();
    page=html;
    fileName=file.name;
    select('import');
    note('网页仅在本次会话中使用。仅支持内嵌资源，口型需网页接收姿态消息。');
  }catch{note('无法读取单文件网页，请检查文件格式。');}
};
client.addEventListener('load',()=>{
  const d=client.contentDocument;
  if(!d)return;
  d.addEventListener('pointermove',e=>{
    const b=d.getElementById('canvas')?.getBoundingClientRect();
    if(!b?.width||!b.height)return;
    x=clamp((e.clientX-b.left)/b.width)*2-1;
    y=clamp((e.clientY-b.top)/b.height)*2-1;
  });
  d.addEventListener('pointerleave',()=>{x=0;y=0;});
  mount();
});
function tick(time){
  requestAnimationFrame(tick);
  if(time-last<1000/60-1)return;
  last=time;
  let model,canvas;
  try{
    model=client.contentWindow?.getLive2DManager?.()?.getModel?.(0);
    canvas=client.contentDocument?.getElementById('canvas');
  }catch{return;}
  if(selection!=='base'&&canvas&&(baseCanvas!==canvas||!overlay?.isConnected))mount();
  let value=clamp((model?._wavFileHandler?.getRms?.()||0)*1.5);
  if(!sound.paused&&meter){
    meter.getFloatTimeDomainData(samples);
    let sum=0;
    for(const s of samples)sum+=s*s;
    value=clamp(Math.sqrt(sum/samples.length)*6.2);
  }
  mouth+= (value-mouth)*(value>mouth ? .75 : .4);
  if(mouth<.003)mouth=0;
  $('level').style.transform='scaleX('+mouth+')';
  const label=selection==='base'?'原模型':selection==='import'?fileName:'口型校准';
  const status=label+' · '+(model?._wavFileHandler?'音频已连接':'等待桌宠音频');
  if(previous!==status){current.textContent=status;previous=status;}
  // The page receives only animation controls, never the parent app's audio or text.
  overlay?.contentWindow?.postMessage({type:'agentstrata:pose',mouth,x,y},'*');
}
requestAnimationFrame(tick);
window.addEventListener('pagehide',()=>{stopSample();audio?.close();removeSurface();});
