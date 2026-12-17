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
 page('desk');body3=state();trial='';layout=0;acc=0
 for(const id of ['desk','intel','assets'])$(id).hidden=!at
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
$('back').onclick=()=>{page('desk');layout=0;trial='';cancelMove();$('terminal').inert=true;live=false;direction=-1;$('back').hidden=true;if(quiet)finish(0)}
$('skip').onclick=jump
$('hold').onclick=()=>{if(direction){paused=!paused;$('hold').textContent=paused?'继续镜头':'暂停镜头'}}
$('seek').oninput=()=>{page('desk');layout=0;trial='';$('back').hidden=true;direction=1;live=false;paused=true;progress=+$('seek').value/1000;$('terminal').inert=$('room').inert=true;$('hold').textContent='继续镜头';cancelMove()}
function motion(){$('quiet').textContent=quiet?'精简':'动态'}
$('quiet').onclick=()=>{quiet=!quiet;motion();cancelMove();if(quiet)jump()}
function bounds(el){
 const r=el.getBoundingClientRect(),p=main.getBoundingClientRect()
 return {x:(r.left-p.left)/scale,y:(r.top-p.top)/scale,w:r.width/scale}
}
const panels=['market','trade','news','contract','account']
let lastFrame=0,tilt=0,owned=false
const part=$('sheet')
function page(next){
 view=next;cancelMove()
 part.hidden=next==='desk'
 for(const id of ['desk','intel','assets'])$(id).classList.toggle('selected',id===next)
 $('contract').inert=$('account').inert=!part.hidden
 if(next==='intel'){
  $('heading').textContent='情报局　 /　黑市与私人收藏'
  $('content').innerHTML=owned?
    '<div class="cover">已归档<br>№ 071</div><div><b>供应商的停运通知</b><p>停用的只是两间空仓库。真实文件，夸张封面。阅读权仅限本人。</p><button class="dark" id="convert">引用 AXI 起草合约 →</button></div>':
    '<div class="cover">？<br>独家</div><div><b>安克索　绝密附件 071</b><p>卖家声称「全港都要停了！」　·　模拟阅读权　10 CR</p><button class="primary" id="buyIntel">购买并收入收藏</button></div>'
  if(owned)$('convert').onclick=()=>{
   if(contract||stale){say('先处理原合同。草稿已保留。',true);return}
   page('desk');choose(0)
   if(!$('draft').value.startsWith('标的 AXI')){say('先将草稿标的改为 AXI，原文已保留。',true);return}
   $('draft').focus();$('draft').select()
   $('contract').querySelector('h2').firstChild.textContent='条件合约 · 参考 071 '
   $('draft').oninput()
  }
  else $('buyIntel').onclick=()=>{
    if(cash-frozen()<1000){say('可用款不足。',true);return}
    cash-=1000;owned=true;balance();ledger('情报阅读权 −10.00');page('intel');say('两间空仓库。要不要再看一眼标题？',true)
  }
 }else if(next==='assets'){
  $('heading').textContent='资产组合　 /　实时市值与成交记录'
  $('content').innerHTML='<div id="holdings"></div><div id="audit"></div>'
  portfolio()
 }
}
function portfolio(){
 if(view!=='assets')return
 $('holdings').textContent=stock.map((s,i)=>s+'　'+shares[i]+' 股　市值 '+money(shares[i]*prices[i])).join('\n')+'\n可用 '+money(cash-frozen())+'　冻结 '+money(frozen())
 $('audit').textContent=notes.slice(0,5).join('\n')
}
for(let k of ['intel','assets','desk'])$(k).onclick=()=>page(k)
$('debug').onclick=()=>{debug=!debug;$('debug').textContent=debug?'隐藏碰撞体':'显示碰撞体';$('controls').hidden=true}
for(const k of ['bump','depth'])$(k).onclick=()=>{
 if(!live||trial)return
 if(view!=='desk')page('desk')
 cancelMove();elapsed=0;trial=k;body3.speed=0;$('controls').hidden=true
}
$('again').onclick=()=>{page('desk');visited=false;finish(0);enter()}
function stage(u,dt,now){
 const rot=ease(.055,.46,u)*pi
 const distance=345+176*ease(.19,.44,u)+559*ease(.43,.8,u)
 const zoom=ease(.39,.74,u)
 const aimX=mix(-218,0,zoom),aimY=mix(-16,0,zoom)
 cam.position.set(aimX+distance*Math.sin(rot),aimY+70*Math.sin(rot),26*(1-zoom)-distance*Math.cos(rot))
 cam.lookAt(aimX,aimY,26*(1-zoom))
 cam.updateMatrixWorld()
 room3.visible=u<.465
 sofa.position.y=-86-260*ease(.247,.398,u)
 room3.children.forEach(obj=>{if(obj!==sofa)obj.visible=u<.31})
 // Once the camera approaches the wall, the horizon continues in CSS.
 $('terminal').style.background=live?'#dfdbcc':''
 $('terminal').style.opacity=1
 $('vista').style.opacity=arc(.29,.66,u)
 $('vista').style.transform='translateX('+(-180*ease(.29,.66,u))+'px)'
 $('room').style.opacity=1-ease(.01,.18,u)
 $('hello').style.transform='translateX('+ease(.01,.24,u)*780+'px) rotate('+(-3+u*28)+'deg)'
 const b=live?body3:entryAt(u)
 if(live)simulate(dt)
 const deck=live?support():entryDeck(u)
 lip.visible=u>.235&&u<.58
 lip.position.set(-40,deck.max.y,26)
 lip.scale.x=.16+.84*ease(.25,.52,u)
 lip.scale.z=1-.96*ease(.45,.58,u)
 lip.position.x=mix(-130,-40,ease(.25,.52,u))
 const z=deck.min.z+14 // back lip at z=0 for the resting deck
 const join=ease(.53,.81,u)
 for(const [i,id] of panels.entries()){
  const el=$(id)
  const alpha=ease(.38+.027*i,.54+.034*i,u)
  el.style.opacity=alpha
  if(!alpha)continue
  const dodge=trial&&i>2?(i===3?-1:1)*400*(ease(0,.17,elapsed)-ease(2.28,2.75,elapsed)):0
  const x=el.offsetLeft+el.offsetWidth/2-720,y=450-el.offsetTop-el.offsetHeight/2
  const center=new V(x+dodge+(i?(i%2?1:-1)*330*(1-join):0),i?y:y+deck.max.y+86-54*layout,i?-i*78*(1-join):z)
  const projected=center.clone().project(cam)
  const depth=-center.clone().applyMatrix4(cam.matrixWorldInverse).z
  const sy=i?1:1-.24*layout
  const ratio=1080/Math.max(1,depth)
  el.style.transform='translate('+(projected.x*720-x)+'px,'+(-projected.y*450+y)+'px) scale('+ratio+','+ratio*sy+') rotateY('+((pi-rot)*57)+'deg)'
 }
 const watch=now<attention,reading=busy()
 const want=watch?(mood==='news'?-1:mood==='watch'?.85:mood==='paper'?-.55:0):.2*Math.sin(now/1400)
 tilt+=Math.min(1,dt*7)*(want-tilt)
 const turn=ease(.79,.98,u),sit=1-ease(.29,.46,u)
 const falling=b.ground?0:clip(-b.vy/490)
 const t=quiet?0:direction?u*duration:now/1000
 const small=live&&reading&&!trial?.55:1
 root.visible=!hidden
 root.position.set(b.x,b.y,b.z)
 root.rotation.y=pi*(1-turn)+.18*Math.sin(rot)+tilt*.42
 root.scale.set(small*(1+b.hit*.25),small*(1-b.hit*.37),small)
 const gesture=arc(.2,.57,u)
 const nap=live&&!reading&&!watch&&now-lastInput>14000?ease(.42,.94,Math.sin(t*.28)):0
 const slideAge=slide?(now-slide)/1000:0
 if(live&&!reading&&!trial&&view==='desk'&&slide&&!freeze){
  const a=ease(0,.47,slideAge)-ease(1.48,2.15,slideAge)
  const cursor=Math.floor(mix(slideStart,points.length-1,ease(.3,1.45,slideAge)))
  const chart=bounds($('chart'))
  root.position.x=mix(b.x,chart.x+points[cursor][0]-720,a)
  root.position.y=mix(b.y,450-chart.y-points[cursor][1],a)
  root.rotation.z=.42*a
  if(slideAge>=2.15)slide=0
 }else root.rotation.z=0
 const peak=impact?arc(0,1.6,(now-impact)/1000):0
 pose(t,sit,Math.max(falling,peak,root.rotation.z*2),b.hit,tilt,gesture,nap)
 if(!live&&u<.5){head.rotation.x+=.08*Math.sin(t*2);head.rotation.y-=.18}
 inspect(deck,b)
 renderer.render(scene,cam)
 $('safety').hidden=!(trial==='depth')
 const depth=$('side')
 depth.hidden=!debug
 if(debug){
  $('sideFoot').style.transform='translate(109px,'+(54-b.y*.26)+'px)'
  $('sideDeck').style.transform='translate('+(90-(-z)*.26)+'px,'+(54-deck.max.y*.26)+'px)'
 }
 $('impact').style.display=peak>0?'block':'none'
 $('bubble').hidden=now>until||hidden||!!direction||reading||!!slide
 $('bubble').style.left=live?'654px':'495px';$('bubble').style.top=live?(view==='desk'?'299px':'222px'):'192px'
 $('clock').textContent=live?'模拟 '+stamp():direction?'接入中':'LOUNGE  /  07'
 if(!live&&!direction&&!visited&&!reading&&$('controls').hidden&&now-lastInput>12500&&!unread){
   unread=true;$('topics').style.transform='translateX(900px)';$('topics').inert=true;say('再等，早班船都要开走了。')
 }
 $('why').textContent=live?(reading?'编辑保护':b.ground?'脚底接触中':'自由落体'):'进入交易室后可移动支点'
}
function animate(now){
 requestAnimationFrame(animate)
 const dt=Math.min(.18,(now-lastFrame)/1000)
 if(dt<(quiet?.12:.028))return
 lastFrame=now
 if(direction&&!paused){
   progress=clip(progress+dt*direction/(direction===1?duration:3))
   $('seek').value=progress*1000
   if(progress===0||progress===1)finish(progress)
 }
 stage(progress,dt,now)
}
headline(...bulletins[2]);headline(...bulletins[1]);headline(...bulletins[0]);ledger('模拟账户已建立')
motion();quotes();pending();explain()
setInterval(()=>{tick();portfolio()},1000)
requestAnimationFrame(animate)
for(const [id,target] of [['news','news'],['market','watch'],['trade','watch'],['contract','paper']])$(id).onpointerenter=()=>{if(live&&!busy())look(target)}
document.addEventListener('visibilitychange',()=>{cancelMove();lastInput=performance.now()})
