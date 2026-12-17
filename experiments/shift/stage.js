const main=document.querySelector('main')
let scale,progress=0,direction=0,paused=false,live=false,visited=false
let quiet=matchMedia('(prefers-reduced-motion: reduce)').matches,hidden=false,mute=false,ctx
let newsPulse=-10000,lastSlide=-20,until=0,lastInput=performance.now(),mood='idle',attention=0,slide=0,slideStart=0,boing=0,impact=0,profit=0,unread=false
const focus=()=>['INPUT','TEXTAREA'].includes(document.activeElement.tagName)&&document.activeElement.type!=='range'
const busy=()=>focus()||held||document.hidden||!$('history').hidden
function fit(){scale=Math.min(innerWidth/1440,innerHeight/900);main.style.transform='translate(-50%,-50%) scale('+scale+')'}
onresize=fit;fit()
function sound(f){
 if(!ctx||mute)return
 const o=ctx.createOscillator(),g=ctx.createGain(),t=ctx.currentTime
 o.type='triangle';o.frequency.value=f;g.gain.setValueAtTime(.12,t);g.gain.exponentialRampToValueAtTime(.001,t+.25)
 o.connect(g).connect(ctx.destination);o.start();o.stop(t+.27)
}
document.addEventListener('pointerdown',e=>{
 if(!mute&&window.AudioContext){ctx??=new AudioContext();ctx.resume()}
 if((e.target.closest('#controls')||e.target.id==='lab')&&e.target.tagName==='BUTTON')e.preventDefault()
 else{lastInput=performance.now();if(live)cancelMove()}
},true)
document.addEventListener('focusin',()=>{if(focus()){cancelMove();until=0}})
document.addEventListener('keydown',e=>{lastInput=performance.now();if(e.key==='Escape'){if(direction)jump();else{cancelMove();$('controls').hidden=$('history').hidden=true;document.activeElement.blur()}}})
onpointerup=onpointercancel=()=>held=false
function say(text,explicit=false){
 if(!explicit&&(busy()||hidden))return
 $('bubble').textContent=text;until=performance.now()+4200
 lines.push(stamp()+'　PATCH　'+text)
 $('history').textContent=lines.join('\n')
 if(explicit)look('talk')
}
function look(kind){mood=kind;attention=performance.now()+2300}
function cancelMove(){slide=impact=boing=attention=0;until=0}
function celebrate(v){
 if(busy()||quiet)return
 impact=performance.now();profit=v
 $('impact').textContent=(v>0?'已实现 +':'已实现 ')+money(v)
 sound(v>0?740:180)
}
function observe(previous){
 const diff=prices[idx]-previous
 if(diff< -50){
   look('watch')
   if(!busy()&&!quiet&&!freeze&&!slide&&!hidden&&sec-lastSlide>15){
     let i=points.length-1
     while(i>0&&points[i][1]-points[i-1][1]>3)i--
     if(i<points.length-6&&points.at(-1)[1]-points[i][1]>55){
       lastSlide=sec;slideStart=i;slide=performance.now();sound(280)
     }
   }
 }else if(diff>50&&slide){slide=0;boing=performance.now();sound(640)}
 if(sec%67===0&&!busy()&&performance.now()>until&&!slide&&!hidden){
  say(order?'那张委托还在排队。':shares[idx]?'光看市值，不等于已经落袋。':sec%2?'我看了半天，你比行情还沉得住气。':'有想试的条件吗？比如，跌破四十再买。')
 }
}
function ask(s){
 lines.push(stamp()+'　我　'+s);$('msg').blur()
 let answer='这版只会查账户、解释委托和起草限价买入。试试“跌破40买10股”。'
 if(/谁|猫/.test(s))answer='我是 PATCH。猫耳？默认头像太难看了。'
 if(/钱|账户|多少/.test(s))answer='能用 '+money(cash-frozen())+'，冻结 '+money(frozen())+'。'
 if(/开盘|开始|炒股|进入/.test(s)){answer='好。你看报价，我盯着委托。';if(!live&&!direction)enter()}
 if(/新闻|消息/.test(s))answer=feed[0].title+'。因果还得另查。'
 if(/委托|排队/.test(s))answer=order?'还有 '+order.left+' 股等成交，可以撤余量。':'没有排队的委托。'
 const a=s.match(/(低于|跌破)\s*(\d+(?:\.\d+)?)\D*买\s*(\d+)/)
 if(a&&live){
   if(contract||stale)answer='先处理当前版本，原文已保留。'
   else{
     $('draft').value=['标的 '+stock[idx],'价格 最新成交','条件 '+a[1]+' '+a[2],'动作 买入 '+a[3],'限价 '+a[2],'次数 一次','期限 300 秒'].join('\n')
     $('draft').oninput()
     answer='草稿用了同价限价、一次、300 秒。'+(a[1]==='跌破'?'已低于时要等再次穿越。':'若已低于，下个报价即可满足。')+'请核对。'
   }
 }
 say(answer,true)
}
$('chat').onsubmit=e=>{e.preventDefault();if($('msg').value.trim())ask($('msg').value.trim());$('msg').value=''}
document.querySelectorAll('[data-say]').forEach(b=>b.onclick=()=>ask(b.dataset.say))
$('log').onclick=()=>{$('history').hidden=!$('history').hidden;$('history').scrollTop=1e7}
$('lab').onclick=()=>{$('controls').hidden=!$('controls').hidden}
$('sound').onclick=()=>{mute=!mute;$('sound').textContent=mute?'♪ 静音':'♪ 有声'}
$('hide').onclick=()=>{hidden=!hidden;$('hide').textContent=hidden?'显示角色':'收起角色'}
function finish(at){
 progress=at;direction=0;paused=false;live=at===1
 $('hold').textContent='暂停镜头';$('terminal').inert=!live;$('room').inert=live
 $('back').hidden=!live;$('seek').value=at*1000
 if(live){
   visited=true;lastInput=performance.now()
   say(sec?'接着看吧。离开期间本地练习已暂停。':'先试试限价买 10 股。注意钱去了哪。',true)
 }else{
   $('greeting').textContent='练习已暂停。现金 '+money(cash-frozen())+'，还有 '+(order?.left||0)+' 股排队。'
   $('enter').textContent='回到交易室　↗'
 }
}
function enter(){
 cancelMove();$('history').hidden=true;$('room').inert=true;direction=1;sound(390)
 if(quiet||visited)finish(1)
}
function jump(){if(direction)finish(direction>0?1:0)}
$('enter').onclick=enter
$('back').onclick=()=>{cancelMove();$('terminal').inert=true;live=false;direction=-1;$('back').hidden=true;if(quiet)finish(0)}
$('skip').onclick=jump
$('hold').onclick=()=>{if(direction){paused=!paused;$('hold').textContent=paused?'继续镜头':'暂停镜头'}}
$('seek').oninput=()=>{direction=1;live=false;paused=true;progress=+$('seek').value/1000;$('terminal').inert=$('room').inert=true;$('hold').textContent='继续镜头';cancelMove()}
function motion(){$('quiet').textContent=quiet?'精简':'动态'}
$('quiet').onclick=()=>{quiet=!quiet;motion();cancelMove();if(quiet)jump()}
function bounds(el){
 const r=el.getBoundingClientRect(),p=main.getBoundingClientRect()
 return {x:(r.left-p.left)/scale,y:(r.top-p.top)/scale,w:r.width/scale}
}
function camera(t){
 const push=ease(.02,.61,t),side=arc(.06,.84,t)
 $('sky').style.transform='translateX('+(-95*push)+'px) scale('+(1+push*.16)+')'
 $('frame').style.transform='translateX('+(-282*push)+'px) scale('+(1+push*.32)+')'
 $('sofa').style.transform='translate('+(-640*push)+'px,'+push*340+'px) scale('+(1+push*.56)+')'
 $('hello').style.transform='translateX('+1050*ease(0,.23,t)+'px) rotate('+(t*48-2)+'deg)'
 $('room').style.opacity=1-ease(.44,.81,t)
 const join=ease(.58,.8,t),drop=ease(.7,.792,t)
 for(const [i,k] of ['market','news','trade','contract','account'].entries()){
   const a=ease(.17+i*.048,.52+i*.045,t),sign=i%2?-1:1
   const x=i===0?490*(1-a):sign*(900*(1-a)+66*(1-join))
   const y=i===0?-146*(1-drop):i>2?300*(1-a):30*(1-a)
   const z=-(1-a)*570-i*40*(1-join)
   $(k).style.opacity=a
   $(k).style.transform='translate3d('+x+'px,'+y+'px,'+z+'px) rotateY('+(-33*(1-join))+'deg) rotateX('+9*side+'deg)'
 }
}
function intro(t){
 const turn=ease(.05,.42,t)-ease(.74,.96,t),near=arc(.07,.61,t)
 const edge=bounds($('ledge')),step=ease(.39,.66,t),drop=ease(.758,.872,t)
 const size=1.88+.49*near-1.33*step
 const x=mix(425-130*near,mix(edge.x+edge.w*.37,590,ease(.76,1,t)),step)
 const stand=ease(.49,.66,t)-ease(.754,.86,t)
 const y=mix(661+162*near,mix(edge.y,385,ease(.68,.70,t)),step)-stand*size*80+drop*147-55*arc(.41,.66,t)
 const panic=arc(.711,.91,t)
 puppet(x,y,size,{stand,turn,panic,air:panic,lean:-panic*.33,reach:arc(.2,.6,t),point:arc(.36,.7,t),face:near,slump:t===0?Math.max(0,1-time/1.8):0,squash:arc(.858,.95,t)})
 if(panic>.1){
   c.save();c.translate(x+45+89*panic,y-17-104*panic);c.rotate(4*panic)
   box(-17,-24,34,48,ink);box(-13,-19,26,35,gold);c.restore()
 }
}
let prevFrame=0,lastT=-1,tilt=0,body=0
function animate(now){
 requestAnimationFrame(animate)
 const dt=Math.min(.1,(now-prevFrame)/1000)
 if(dt<(quiet?.1:1/45))return
 prevFrame=now;time=quiet?2:now/1000
 if(direction&&!paused){
  progress=clip(progress+dt*direction/(direction>0?5.1:2.7))
  $('seek').value=progress*1000
  if(progress===0||progress===1)finish(progress)
 }
 if(lastT!==progress){camera(progress);lastT=progress}
 c.clearRect(0,0,1440,900);c.lineCap='round'
 let x=590,y=230,job='休息室'
 const reading=busy(),active=now<attention
 const alert=impact?arc(0,1.62,(now-impact)/1000):0
 $('impact').style.display=alert>0?'block':'none'
 $('flash').style.background=alert?'linear-gradient(125deg,transparent 35%,rgba(255,175,20,'+alert*.35+') 35% 43%,transparent 43%)':''
 if(!live){
   if(!hidden)intro(progress)
   job=direction?'镜头交接':'休息室'
   if(!direction&&!visited&&!reading&&$('controls').hidden&&now-lastInput>12500&&!unread){
     unread=true;$('topics').style.transform='translateX(800px)'
     $('topics').inert=true;say('等你选完都该收盘了。先去看看？')
   }
 }else{
   const t=slide?(now-slide)/1000:0
   const air=boing?arc(0,.84,(now-boing)/1000):0
   const glance=active?(mood==='news'?-1:mood==='watch'?1:mood==='paper'?-.5:0):Math.sin(time*.53)*.33
   tilt+=(glance-tilt)*Math.min(1,dt*10)
   body+=((reading?0:tilt)-body)*Math.min(1,dt*3)
   let ax=590+body*116,ay=532,panic=0
   if(slide){
     const a=ease(.02,.43,t)-ease(1.56,2.16,t)
     const cursor=mix(slideStart,points.length-1,ease(.32,1.55,t))
     const i=Math.min(points.length-2,Math.floor(cursor)),frac=cursor-i
     const chart=bounds($('chart'))
     ax=mix(ax,chart.x+mix(points[i][0],points[i+1][0],frac),a)
     ay=mix(ay,chart.y+mix(points[i][1],points[i+1][1],frac),a)-46*arc(0,.44,t)
     panic=a
     if(t>=2.16)slide=0
   }
   if(quiet){ax=590;ay=532}
   job=reading?'专注保护':slide?'沿已知走势滑落':active?mood:'观察行情'
   const rest=!quiet&&!reading&&!active&&!slide&&now-lastInput>14000?ease(.4,.95,Math.sin(time*.24)):0
   if(!hidden&&!quiet&&!reading&&now-newsPulse<2200){
     const reach=arc(0,2.2,(now-newsPulse)/1000)
     c.save();c.translate(316+20*(1-reach),235);c.scale(reach,reach)
     poly([0,0,26,-20,26,-10,51,-10,51,10,26,10,26,20],gold,ink,3)
     c.restore()
   }
   if(!hidden)puppet(ax,ay-air*87-alert*58,quiet?.30:reading?.30:.49-.16*panic+alert*.13,{
     lean:quiet?0:body*.125-.48*panic,face:tilt,turn:reading||quiet?0:Math.abs(body)*.76*(1-panic),
     slump:rest,panic,air:panic+air,joy:profit>0?alert:0,squash:profit<0?alert:0,
     ear:active?.28*Math.sin(time*14):0,point:reading||quiet?0:Math.max(0,body)*.65})
   x=359;y=286
 }
 $('bubble').hidden=now>until||hidden||direction||reading||alert>0||slide>0
 $('bubble').style.left=x+'px';$('bubble').style.top=y+'px'
 $('clock').textContent=live?'● 模拟交易　'+stamp():direction?'SHIFT  /  01':'PRIVATE LOUNGE　 /　07'
 if(!$('controls').hidden)$('why').textContent=job+'　·　'+sec+' 秒\n报价与委托由模拟时钟驱动'
}
headline(...bulletins[2]);headline(...bulletins[1]);headline(...bulletins[0]);ledger('模拟账户已建立')
motion();quotes();pending();explain();setInterval(tick,1000);requestAnimationFrame(animate)
for(const [id,target] of [['news','news'],['market','watch'],['trade','watch'],['contract','paper']]){
 $(id).addEventListener('pointerenter',()=>{if(live&&!busy()&&!slide)look(target)})
}
document.addEventListener('visibilitychange',()=>{cancelMove();lastInput=performance.now()})
