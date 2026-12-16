const $=id=>document.getElementById(id)
const canvas=document.querySelector('canvas'),c=canvas.getContext('2d')
const ink='#182538',paper='#faf1d9',red='#cc351d',gold='#ffc044',green='#265f50'
const [sky,wheel,deck]=['sky','wheel','deck'].map(n=>{const im=new Image();im.src=n+'.svg';return im})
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
function layer(im,x=0,y=0){if(im.naturalWidth)c.drawImage(im,x,y,1440,800)}
let pip=false,quiet=matchMedia('(prefers-reduced-motion: reduce)').matches,muted=false,audio
let time=0,age=0,start=0,current='home',moving='',length=0,checked=false,useB=false,outcome='',soundIndex=0
const lengths={enter:3.5,verify:2.75,loan:1.9,settle:4.8,return:3.4}
const target={enter:'proof',verify:'choice',loan:'pay',settle:'result',return:'back'}
const cues={enter:[.58,1.21,1.75,2.53,3.08],verify:[.21,.72,1.32,1.61,2.15],loan:[.22,.77,1.29],settle:[.22,.53,1.03,1.72,1.89,2.06,2.24,3.6],return:[.32,1.16,2.64]}
function note(freq,span=.27){
 if(muted||!audio)return
 const t=audio.currentTime,o=audio.createOscillator(),v=audio.createGain()
 o.type='triangle';o.frequency.value=freq
 v.gain.setValueAtTime(.001,t);v.gain.exponentialRampToValueAtTime(.13,t+.015);v.gain.exponentialRampToValueAtTime(.001,t+span)
 o.connect(v).connect(audio.destination);o.start(t);o.stop(t+span)
}
function action(id){
 if(!muted&&window.AudioContext){audio??=new AudioContext();audio.resume()}
 if(id==='reset'){current='home';checked=useB=false;outcome=moving='';return ui()}
 if(moving){if(id==='skip')finish();return}
 if(id==='switch'){useB=!useB;note(330);return ui()}
 if(id==='enter'){checked=useB=false;outcome=''}
 if(id==='check'||id==='trust'){checked=useB=id==='check';id='verify'}
 if(id==='pay'||id==='quit'||id==='replay'){
   if(id!=='replay')outcome=id==='quit'?'放弃':useB?'交割':'拒绝'
   id='settle'
 }
 moving=id;start=performance.now();age=0;soundIndex=0;length=lengths[id]
 note(185);if(quiet)finish();else ui()
}
function finish(){current=target[moving];moving='';age=0;ui()}
function ui(){
 const ok=outcome==='交割'
 const lines={
 home:['船还在等。手里只有 62 万，离交割差 18 万。','下午好。您的资金缺口依旧非常准时。','enter','进入交易室　↗'],
 proof:['同一张照片发了两份。要不要查查谁真有船期？','一张照片，两位卖家。建议先检查登记簿。','trust','采信甲方','check','核验船期'],
 choice:[!checked?'甲方只有照片。你确定要押这张？':useB?'登记人是乙。拿好这张，再借 18 万补足。':'甲没有登记权，交割会被拒绝。',useB?'登记相符。还差一份 18 万的贷款。':'甲方凭据未经证实。贷款仍会独立生效。',checked?'switch':'check',checked?(useB?'换成甲方':'换成乙方'):'补做核验','loan','借入 18 万'],
 pay:['现金够了。别笑太早，右边还挂着 18 万的债。','贷款已入账。请确认是否用 80 万交割。','quit','放弃交割','pay','提交交割'],
 result:[ok?'赶上了！明天还得想办法还这 18 万。':'没拿到矿权。钱还在，债也还在。',ok?'矿权归您，欠条归银行。手续齐全。':'银行依然记得您。','replay','重播演出','return','回休息室'],
 back:[ok?'窗外那艘就是我们的船。票根我留下了。':'我把申请单留下了。下次再看一遍。',ok?'航次已归档。祝这张票根晚年愉快。':'已替您归档一份未使用的申请。','enter','再来一局　↗']
 }
 let row=lines[current]
 $('line').textContent=moving?({enter:'来，拉开看看。',verify:checked?'正在比对船期登记……':'先拿甲方的凭据。',loan:'银行放款，核对账户……',settle:'看回执。',return:'走，回家。'})[moving]:row[+pip]
 $('name').textContent=(pip?'PIP':'PATCH')+'　/　'+(moving?'···':current==='back'?'归档':'值班中')
 $('who').textContent='◆ '+(pip?'PIP':'PATCH')
 $('motion').textContent=quiet?'演出 · 精简':'演出 · 完整'
 $('sound').textContent=muted?'♪ 静音':'♪ 有声'
 $('actions').replaceChildren()
 function add(id,label){let b=document.createElement('button');b.dataset.act=id;b.textContent=label;b.onclick=()=>action(id);$('actions').append(b)}
 if(moving)add('skip','跳过　›')
 else for(let i=2;i<row.length;i+=2)if(!(quiet&&row[i]==='replay'))add(row[i],row[i+1])
}
$('who').onclick=()=>{pip=!pip;ui()}
$('reset').onclick=()=>action('reset')
$('sound').onclick=()=>{muted=!muted;ui()}
$('motion').onclick=()=>{quiet=!quiet;if(quiet&&moving)finish();else ui()}
onkeydown=e=>{if(e.key==='Escape'&&moving)finish()}
ui()


// Local origin is the pelvis. Hands, shoes and the tail end have separate trajectories.
function puppet(x,y,size,{turn=0,lean=0,reach=0,air=0,panic=0,face=0,joy=0,slump=0,point=0,squash=0,stand=0}={}){
  const breath=Math.sin(time*2.6), blink=time%3.72<.115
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
  c.translate(face*6,-145+(pip?33:0)+slump*17)
  c.rotate(.05*breath-.21*reach+.24*panic+.2*slump)
  c.scale(1-.16*Math.sin(turn*Math.PI),1)
  if(!pip){
    for(const s of [-1,1]){
      c.save();c.translate(s*41,-38);c.rotate(s*(.15+panic*.55+.12*Math.sin(4*time)+slump*.8))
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

function port(p,blast,leave){
 c.save()
 c.translate(720,425);c.scale(1+p*.22,1+p*.22);c.translate(-720-p*63,-425+90*p)
 layer(sky)
 for(let i=0;i<15;i++){
  const x=(i*271+time*13)%1440
  line(x,494+i*7,x+32+i*3,494+i*7,'#fffae1',2)
 }
 c.save();c.translate(170+leave*253+Math.sin(time*.15)*45,510+Math.sin(time*2)*2)
 poly([0,-28,193,-28,215,-39,196,0,19,0],ink)
 box(27,-65,25,36,paper);box(21,-64,40,7,ink);box(37,-86,3,22,ink)
 for(let i=0;i<4;i++)box(57+i*33,-48,31,19,i%2?ink:red)
 line(-25,0,228,0,paper,3)
 c.restore()
 c.save();c.translate(1043+p*220,392);c.rotate(.04*Math.sin(time*.3)+p*.39+blast*.68+leave*.5)
 layer(wheel,-1043,-392);c.restore()
 layer(deck,120*p,0)
 c.restore()
 if(p<1){
   c.save();c.translate(90-780*p,215);c.rotate(-.065)
   box(0,-53,327,42,ink);txt('ACT 01     /     潮 汐 剧 场',16,-24,22,paper)
   c.shadowColor=paper;c.shadowOffsetX=5;c.shadowOffsetY=7
   txt('最后一个',-12,82,124);txt('泊位',-12,238,151,red)
   c.shadowOffsetX=c.shadowOffsetY=0;box(315,159,147,76,paper)
   txt('THE LAST',326,191,24);txt('BERTH.',326,221,26)
   c.restore()
 }
}
const curve=[[0,0],[74,-36],[113,-19],[163,-37],[211,-15],[258,-29],[298,0],[349,22],[396,52],[452,66],[503,122],[539,114],[580,175],[640,199],[682,177],[736,208]]
function pathY(x){
 for(let i=1;i<curve.length;i++){
   let [a,b]=curve[i-1],[u,v]=curve[i]
   if(x<=u)return mix(b,v,(x-a)/(u-a))
 }
 return 208
}
function graph(p,fall,loan,paid,result,blast){
 if(!p)return
 c.save();c.translate(-820*(1-p)-220*blast,0)
 box(40,90,806,553,paper)
 box(40,90,806,44,ink)
 txt('幻潮海峡     /     公共频道',62,119,19,paper)
 txt(result?'16:00':loan?'15:58':fall?'15:51':'15:42',739,120,21,gold)
 txt(result?(paid?'蓝金完成交割，货轮离港':'蓝金错失最后一个泊位'):fall?'航运指数跳水，船期即将截止':'两份船期证明，一个泊位',61,198,40)
 line(62,223,823,223)
 txt('航运指数   /   模拟分时',63,260,19)
 txt(fall>=1?'824.00   −8.44%':fall?'急跌中':'916.00   +1.78%',553,262,29,fall?red:green)
 c.save();c.translate(77,391);c.scale(1,.76)
 for(let i=0;i<6;i++)line(0,i*64-110,736,i*64-110,'#c9c3ae',1)
 const end=298+438*fall
 c.beginPath();c.moveTo(0,0)
 for(let [x,y] of curve)if(x<=end)c.lineTo(x,y)
 c.lineTo(end,pathY(end));c.strokeStyle=fall?red:green;c.lineWidth=5;c.stroke()
 c.lineTo(end,230);c.lineTo(0,230);c.closePath();c.fillStyle=fall?'#d2341c20':'#32654920';c.fill()
 oval(end,pathY(end),7,7,ink)
 c.restore()
 line(63,585,819,585);txt('14:00',63,616,18);txt('本账户无指数持仓',342,616,18);txt('当前',763,616,18)
 c.restore()
}
function account(p,known,loan,result,blast){
 if(!p)return
 c.save();c.translate(875+615*(1-p)+125*blast,90);c.rotate((1-p)*.13)
 box(0,0,525,553,paper);box(0,0,525,44,ink)
 txt('蓝金矿业     /     交割日',20,30,19,paper);txt('万信用点',412,30,18,gold)
 const paid=result&&outcome==='交割'
 ;['可用现金','贷款负债','交割缺口'].forEach((label,i)=>{
  const x=22+168*i
  txt(label,x,84,19)
  txt(([paid?0:loan?80:62,loan?18:0,loan?0:18][i]).toFixed(2),x,133,39,i===1&&loan?red:ink)
 })
 line(20,151,504,151)
 txt('ANCHOR    /    矿权交割',21,192,25);txt('B–007',418,192,22,red)
 txt('16:00 前付清 80 万，并持有有效船期。',21,232,20)
 txt('核验通过才付款，贷款独立生效。',21,264,20)
 for(let i=0;i<2;i++){
   const y=285+i*62
   box(17,y,490,54,+(known&&useB)===i?'#ffcf69':'#ece2cc')
   txt((i?'乙':'甲')+'　船期照片   #07',31,y+34,20)
   txt(known&&checked?(i?'✓  登记有效':'×  未登记'):result&&!i&&outcome==='拒绝'?'核验失败':'未核验',373,y+34,19)
 }
 txt(result?(paid?'支付 80 万，取得矿权':'未支付，未取得矿权'):loan?'放款到账     +18 现金   /   +18 负债':'照片可以复制，登记权仅有一份。',22,452,21)
 if(result){
  c.save();c.translate(404,497);c.rotate(-.11)
  const scale=moving==='settle'?1+1.25*(1-ease(1,1.26,age)):1
  c.scale(scale,scale);c.strokeStyle=red;c.lineWidth=4;c.strokeRect(-76,-26,152,52)
  txt('已'+outcome,-51,12,34,red);c.restore()
 }else txt('当前提交   /   '+(known&&useB?'乙方':'甲方'),22,513,23)
 c.restore()
}
function token(x,y,r,sc){
 c.save();c.translate(x,y);c.rotate(r);c.scale(sc,sc)
 box(-105,-39,210,78,ink);box(-101,-35,202,70,gold)
 txt('07',-85,16,44);txt(outcome==='交割'?'船期票根':'申请存根',-17,7,21)
 for(let i=0;i<6;i++)oval(80,-29+i*12,2,3,ink)
 c.restore()
}
function crash(f){
 if(f<=0)return
 const ok=outcome==='交割'
 c.save();c.globalAlpha=f
 for(let i=0;i<24;i++){
  c.save();c.translate(875,369);c.rotate(i*Math.PI/12+f*.22)
  poly([150,0,1650,-117,1650,94],ok?(i%2?gold:red):'#263448');c.restore()
 }
 c.translate(64-650*(1-f),318);c.rotate(-.105)
 box(0,-54,331,55,ok?gold:ink);txt('ANCHOR     /     16:00',18,-16,26,ok?ink:paper)
 box(0,0,615,171,ink);txt(ok?'赶上了！':'错失船期',19,137,137,paper)
 box(0,171,512,65,paper);txt(ok?'矿权交割完成   /   支付 80 万':outcome==='放弃'?'放弃交割   /   未付款':'船期无效   /   未付款',16,216,32)
 c.restore()
}

let lastPaint=-100
function frame(now){
 if(!moving && now-lastPaint<(quiet?125:32)){requestAnimationFrame(frame);return}
 lastPaint=now
 if(moving){
  age=(now-start)/1000
  const beat=cues[moving]
  while(soundIndex<beat.length&&age>=beat[soundIndex]){
   const i=soundIndex++
   if(age-beat[i]<.15)note(moving==='settle'?(outcome==='交割'?[170,196,98,294,440,587,880,392]:[170,196,98,220,185,147,110,98])[i]:moving==='verify'?520-i*85:[220,330,440,523,392][i],.4)
  }
  if(age>=length)finish()
 }
 time=quiet?0:now/1000
 const enter=moving==='enter',ret=moving==='return',verify=moving==='verify',borrow=moving==='loan',settle=moving==='settle'
 const home=current==='home'||current==='back'
 const p=enter?ease(.61,2.9,age):ret?1-ease(.5,2.94,age):home?0:1
 const after=current==='choice'||current==='pay'||current==='result'
 const fall=verify?ease(.34,1.76,age):after?1:0
 const loan=borrow?age>=1.25:current==='pay'||current==='result'
 const known=verify?age>.38:after
 const result=settle?age>=1:current==='result'
 const ok=outcome==='交割'
 const blast=settle?ease(1.45,2.08,age)-ease(3.46,4.57,age):0
 const leave=ok?(ret?ease(.42,3.3,age):current==='back'?1:0):0
 c.lineCap='round';box(0,0,1440,810,paper)
 port(p,blast,leave)
 box(0,60,1440,750,'rgba(12,30,48,'+(.48*p)+')')
 graph(enter?ease(.63,2.08,age):p,fall,loan,ok&&result,result,blast)
 account(enter?ease(1.14,2.65,age):p,known,loan,result,blast)
 // The seat moves under the same pelvis, then retracts before the drop.
 let x=1010,y=518,size=1.59,lean=0,reach=0,air=0,panic=0,joy=0,point=0,slump=0,squash=0,stand=0
 let rail=1,seatX=x,seatY=y
 if(enter){
   const travel=ease(.75,2.22,age), drop=ease(2.42,3.04,age)
   reach=arc(.08,1.85,age);lean=-.24*reach+.16*arc(2.2,3.15,age)
   seatX=mix(1010,375,travel);seatY=mix(518,273,travel)
   x=seatX;y=seatY;size=mix(1.59,.62,travel)
   stand=arc(.32,1.91,age);y-=stand*size*(pip?29:68)
   point=arc(1.1,2.56,age);air=arc(2.23,3.08,age);panic=air
   y+=118*drop-18*arc(2.24,2.8,age);rail=1-ease(2.21,2.57,age)
   squash=arc(3,3.36,age)
 }else if(!home){
   x=375;y=391;size=.62;rail=0
   if(verify){
      const slide=ease(.62,2.14,age),tip=ease(2,2.72,age)
      const dx=298+384*slide
      x=77+dx;y=391+.76*pathY(dx)
      panic=arc(.21,2.39,age);lean=-.46*panic;air=panic
      squash=arc(2.04,2.4,age);point=tip
   }else if(after){
      x=759;y=391+.76*177;point=1
   }
   if(borrow){
     const t=ease(0,.71,age)
     point=1-t;reach=arc(.4,1.76,age);lean=-.17*reach
     y-=arc(.48,1.46,age)*108;air=arc(.48,1.46,age)
     for(let i=0;i<2;i++){
       const v=ease(.24+i*.23,1.15+i*.1,age)
       if(v>0&&v<1){
         const xx=mix(715,962,v)+i*170,yy=mix(418,204,v)-86*Math.sin(v*Math.PI)
         box(xx-74,yy-23,148,46,i?ink:gold);txt(i?'+18 负债':'+18 现金',xx-56,yy+9,25,i?paper:ink)
       }
     }
   }else if(current==='pay'||current==='result')point=0
   if(settle){
      const prep=arc(.35,1.65,age)
      slump=prep;lean=.23*prep
      x+=228*blast;size+=.91*blast;y-=44*blast
      if(ok){joy=blast;air=blast;y-=59*arc(1.58,3.1,age);lean+=.28*arc(1.58,3.1,age)}
      else{slump+=blast;squash=blast;lean-=.28*blast}
      squash+=arc(4.52,4.79,age)
   }
   if(ret){
     rail=ease(.1,.61,age);const t=ease(.65,2.85,age)
     x=seatX=mix(759,1010,t);y=seatY=mix(391+.76*177,518,t)-113*arc(.65,2.85,age);size=mix(.62,1.59,t)
     reach=arc(.25,2.85,age);lean=-reach*.14
   }
 }
 if(rail>0){
   const w=400*rail*size/1.59
   box(seatX-w/2,seatY,w,19,ink);box(seatX-w/2,seatY,w,6,gold)
   line(seatX+w*.48,seatY+14,seatX+w*.32,seatY+83*rail,ink,10)
 }
 if(enter&&age<2.6){
   // Ribbon grips link the hands to the moving inner edges.
   const k=ease(.18,.46,age)-ease(1.93,2.38,age)
   for(const s of [-1,1]){
     const grip=s<0?reach:point
     const ax=x+size*s*(64+78*grip),ay=y+size*(-12-101*grip)
     const bx=s<0?846-820*(1-ease(.63,2.08,age)):875+615*(1-ease(1.14,2.65,age))
     c.save();c.globalAlpha=k
     const by=mix(ay,294,k)
     line(ax,ay,bx,by,ink,9);line(ax,ay,bx,by,gold,4)
     oval(bx,by,10,10,gold,ink,4)
     c.restore()
   }
 }
 crash(blast)
 puppet(x,y,size,{turn:enter?arc(.44,2.5,age):ret?arc(.58,2.62,age):0,lean,reach,air,panic,joy,point,slump,squash,stand,face:mix(-1,1,p)})
 if(ret||current==='back'&&!enter){
    const t=ret?ease(.1,3.05,age):1
    token(mix(1250,699,t),mix(582,612,t)-174*Math.sin(t*Math.PI),-.12+Math.sin(t*Math.PI)*.51,.54+t*.46)
 }
 requestAnimationFrame(frame)
}
requestAnimationFrame(frame)
