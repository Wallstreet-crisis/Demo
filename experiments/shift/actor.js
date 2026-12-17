const canvas=$('actor'),c=canvas.getContext('2d'),pip=false
let time=0
const ink='#182538',paper='#faf1d9',red='#cc351d',gold='#ffc044',green='#265f50'
const mix=(a,b,t)=>a+(b-a)*t, clip=x=>Math.max(0,Math.min(1,x))
function ease(a,b,t){let x=clip((t-a)/(b-a));return x*x*(3-2*x)}
const arc=(a,b,t)=>Math.sin(Math.PI*clip((t-a)/(b-a)))
function box(x,y,w,h,f){c.fillStyle=f;c.fillRect(x,y,w,h)}
function txt(str,x,y,n,col=ink,font='Arial',weight=900){
 c.fillStyle=col;c.font=weight+' '+n+'px '+font+', "Microsoft YaHei", sans-serif';c.fillText(str,x,y)
}
function line(x,y,u,v,col=ink,w=2){
 c.beginPath();c.moveTo(x,y);c.lineTo(u,v);c.lineWidth=w;c.strokeStyle=col;c.stroke()
}
function oval(x,y,a,b,f,s,w){c.beginPath();c.ellipse(x,y,a,b,0,0,7);paint(f,s,w)}
function poly(p,f,s,w){c.beginPath();c.moveTo(p[0],p[1]);for(let i=2;i<p.length;i+=2)c.lineTo(p[i],p[i+1]);c.closePath();paint(f,s,w)}
function paint(f,s,w){c.fillStyle=f;c.fill();if(s){c.strokeStyle=s;c.lineWidth=w;c.stroke()}}
function puppet(x,y,size,{ear=0,turn=0,lean=0,reach=0,air=0,panic=0,face=0,joy=0,slump=0,point=0,squash=0,stand=0}={}){
  const breath=Math.sin(time*2.6), blink=time%3.72<.115||slump>.7
  c.save();c.translate(x,y);c.scale(size,size);c.rotate(lean)
  c.scale(1+squash*.38,1-squash*.48)
  const suit=pip?'#8e9964':'#384258', skin=pip?'#e8a548':'#ffe1bf'
  if(!pip){
    const wag=24*Math.sin(time*2.1)
    const tail=new Path2D()
    tail.moveTo(-24,-18);tail.bezierCurveTo(-140,26,-88,-88,-113,-105+wag)
    tail.bezierCurveTo(-150,-142+wag,-171,-85+wag,-141,-80+wag)
    c.strokeStyle=ink;c.lineWidth=23;c.stroke(tail)
    c.strokeStyle='#413c48';c.lineWidth=15;c.stroke(tail)
    line(-105,-79+wag,-121,-74+wag,gold,6)
  }
  for(const s of [-1,1]){
    const kick=Math.sin(time*3+s)*13+air*s*27-35*panic
    const knee=s*(19+15*air)-14*(1-stand),foot=knee+kick*(1-stand)
    const h=pip?29:68
    line(s*21,-12,knee,h*.41,ink,pip?17:30)
    line(knee,h*.41,foot,h-14*air,ink,pip?16:25)
    oval(foot-5,h-14*air,pip?19:23,12,pip?'#673f30':'#eee0c9',ink,4)
  }
  c.scale(1-.34*Math.sin(turn*Math.PI),1)
  c.translate(0,breath*2+slump*18)
  oval(0,-50,58,pip?70:61,suit,ink,5)
  if(pip){
    poly([-12,-74,9,-74,15,-24,1,-10,-10,-26],'#823432')
    box(-10,-48,20,4,gold)
  }else{
    oval(0,-98,69,30,'#535672',ink,5)
    line(-28,-4,40,-92,ink,17);line(-28,-4,40,-92,gold,10)
    box(-40,-36,32,38,ink);box(-34,-31,20,15,'#abbab5')
  }
  for(const s of [-1,1]){
    const pull=s<0?reach:point
    const hy=-12-101*pull-118*joy-82*panic+Math.sin(5*time+s)*panic*22
    const hx=s*(64+78*pull+air*37+joy*31)
    const elbowX=s*(62+23*pull+air*16),elbowY=-39-39*pull-45*joy
    for(const [w,col] of [[pip?25:38,ink],[pip?18:30,suit]]){
      line(s*40,-75,elbowX,elbowY,col,w)
      line(elbowX,elbowY,hx,hy,col,w)
    }
    oval(hx,hy,14,13,pip?suit:skin,ink,3)
    if(pull>.3)line(hx,hy,hx+s*23*pull,hy-9*pull,skin,8)
  }
  c.translate(face*15,-145+(pip?33:0)+slump*17)
  c.rotate(.05*breath-.21*reach+.24*panic+.2*slump)
  c.scale(1-.16*Math.sin(turn*Math.PI),1)
  if(!pip){
    for(const s of [-1,1]){
      c.save();c.translate(s*41,-38);c.rotate(s*(.14+(s>0?.42:0)+ear+panic*.55+.12*Math.sin(4*time)+slump*.8))
      poly([-27,9,s*22,-56,27,5],'#302d3f',ink,4)
      poly([-11,-3,s*18,-40,14,-1],'#d8947c');c.restore()
    }
    oval(0,0,77,73,'#332f40',ink,5)
    for(const s of [-1,1])poly([s*60,-26,s*91,54,s*64,44,s*68,70,s*39,24],'#332f40')
    oval(0,6,59,54,skin,ink,3)
    poly([-65,-13,-52,-44,36,-58,69,-6,53,28,24,-19,17,1,-10,-21,-42,-1,-28,-26],'#332f40')
    for(const s of [-1,1]){
      oval(29*s,-54,27,15,gold,ink,5);line(s*27-7,-49,s*27+2,-59,paper,4)
    }
  }else{
    oval(0,0,67,58,suit,ink,4)
    poly([-10,-54,-17,-87,15,-92,13,-53],paper,ink,3);line(-5,-77,7,-79,ink,2)
  }
  for(const s of [-1,1]){
    const ex=s*26+face*4,ey=pip?-6:11
    oval(ex,ey+2,11,blink?1:10+panic*7,'#fff9ec')
    if(!blink)oval(ex+face*4,ey+2,panic>0?3:6,9,ink)
    line(ex-13,ey-7+slump*6-s*4*panic,ex+12,ey-7+slump*6+s*4*panic,ink,5)
    if(pip)line(ex-12,ey-7,ex+13,ey-7,'#65704e',8)
  }
  if(pip)oval(0,18,42,10+panic*8,'#da8d39',ink,3)
  else oval(0,36,6+joy*9,2+panic*9+joy*9,'#862e34',ink,2)
  if(turn<.55){
    for(let s of [-1,1]){
      oval(s*39,24,8,3,'#ed957b')
      if(!blink)oval(s*26+face*8+2,11,2.6,3,paper)
    }
    poly([-68,-37,-82,12,-77,84,-58,102,-62,46,-42,59,-54,14],'#373347',ink,3)
    line(-72,22,-69,51,gold,6)
    box(49,-44,27,16,gold);txt('</>',51,-32,12)
  }
  if(turn>0){
    c.globalAlpha=ease(.28,.75,turn)
    oval(0,0,pip?68:78,pip?59:74,pip?suit:'#332f40',ink,3)
    if(!pip){
       for(let i=-1;i<=1;i++)poly([i*42-24,28,i*47-7,78-7*i,i*42+25,28],'#332f40')
       line(-61,-14,-10,-24,'#514d5e',6)
       line(22,-25,59,-14,'#514d5e',6)
    }
  }
  c.restore()
}
