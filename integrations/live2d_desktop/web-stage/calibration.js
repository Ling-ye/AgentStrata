'use strict';
const state={backend:'',showMesh:false};
function partCanvas(width,height) {
  return Object.assign(document.createElement('canvas'),{width,height});
}
const canvas=document.getElementById('surface');
const label=document.getElementById('readout');
const draw=getRenderer(canvas);
let mouth=0,x=0,y=0,last=0;
addEventListener('message',e=>{
  const p=e.data;
  if(e.source!==window.top||p?.type!=='agentstrata:pose'||![p.mouth,p.x,p.y].every(Number.isFinite))return;
  mouth=Math.min(1,Math.max(0,p.mouth));
  x=Math.tanh(p.x);
  y=Math.tanh(p.y);
});
function band(color){
  const sheet=partCanvas(700,192),g=sheet.getContext('2d');
  const grad=g.createLinearGradient(0,0,700,0);
  grad.addColorStop(0,color+'00');grad.addColorStop(.2,color+'b0');
  grad.addColorStop(.5,color);grad.addColorStop(.8,color+'b0');grad.addColorStop(1,color+'00');
  g.strokeStyle=grad;
  for(let i=0;i<23;i++){
    g.lineWidth=i===0||i===22?3.25:2.05;
    g.globalAlpha=i===0||i===22 ? 1 : .68;
    g.beginPath();g.moveTo(0,3+i*8.4);g.lineTo(700,3+i*8.4);g.stroke();
  }
  return sheet;
}
const bands=[band('#7ba8ff'),band('#55e5d1'),band('#d6ffed')];
function paint(t){
  requestAnimationFrame(paint);
  if(t-last<30)return;
  last=t;
  const d=Math.min(2,devicePixelRatio);
  const w=Math.round(innerWidth*d),h=Math.round(innerHeight*d);
  if(w<=0||h<=0)return;
  if(canvas.width!==w||canvas.height!==h){canvas.width=w;canvas.height=h;}
  const scale=Math.min(w/680,h/570);
  draw.begin(scale,w*.5+x*9*scale,h*.33+y*5*scale);
  for(let i=0;i<bands.length;i++){
    const phase=t*.00078+i*1.63;
    draw.surface('band'+i,bands[i],[-275,-1,550,2],68,13,(s,r)=>{
      const u=s/275;
      const taper=(1-u*u)**2;
      const offset=i===0?1:i===1?-1:0;
      const wobble=Math.sin(5*u+phase)*18+Math.cos(8*u+phase*.8)*7;
      const center=taper*(offset*(23+mouth*54)+wobble+mouth*11*Math.sin(11*u-phase));
      const spread=1.2+taper*(17+mouth*7)*(1+.49*Math.cos(9*u-phase));
      return [s,(center+r*spread)*.71,1,i===2 ? .52 : .93];
    },{compact:[46,6]});
  }
  const next=state.backend+'  ·  开口度 '+Math.round(mouth*100)+'%';
  if(label.textContent!==next)label.textContent=next;
}
requestAnimationFrame(paint);
