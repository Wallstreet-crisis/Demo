const $=id=>document.getElementById(id), screenEl=$('screen')
let actor='a',step=0,checked=false,success=false,timer,audio,muted=false
let still=matchMedia('(prefers-reduced-motion: reduce)').matches
const nameOf=()=>actor==='a'?'PATCH':'PIP'
const pose=(n,cl='')=>'<img class="actor '+actor+' '+cl+'" src="art/'+actor+n+'.webp" alt="'+nameOf()+'">'
function tone(notes){
 if(muted||!window.AudioContext)return
 audio??=new AudioContext()
 if(audio.state==='suspended')audio.resume()
 notes.forEach((f,i)=>{
 const osc=audio.createOscillator(),gain=audio.createGain(),t=audio.currentTime+.125*i
 osc.type='triangle';osc.frequency.value=f
 gain.gain.setValueAtTime(.001,t);gain.gain.exponentialRampToValueAtTime(.12,t+.015);gain.gain.exponentialRampToValueAtTime(.001,t+.38)
 osc.connect(gain).connect(audio.destination);osc.start(t);osc.stop(t+.4)
 })
}
const button=(label,act,alt=false)=>'<button class="'+(alt?'alt':'primary')+'" data-act="'+act+'">'+label+'</button>'
function dock(a,b,actions){
 return '<div class="dock"><span class="name">'+nameOf()+'　/　值班中</span><div class="speech" aria-live="polite">'+(actor==='a'?a:b)+'</div>'+actions+'</div>'
}
function harbor(){
 const back=step===6
 return `<div class="bench"></div><svg class="birds" viewBox="0 0 180 65"><path d="M0 30q13-8 22 2 7-15 30-17-18 5-29 24Q16 29 0 30M80 40q18-6 24 4 4-14 23-17-16 6-22 25-6-12-25-12M130 9q8-6 15-2 6-8 21-7-13 3-20 13Z" fill="#182434"/></svg>
 <svg class="ship" viewBox="0 0 240 85"><path fill="#fff3d5" d="M36 55V26H29V21H64V26H58V55M43 26V6H46V26"/><path fill="#d84626" d="M66 53V33H102V53M139 53V32H174V53"/><path fill="#25495c" d="M103 53V32H138V53M175 53V32H209V53"/><path fill="#162739" d="M14 48H209V42H236L211 74H26Z"/><path fill="#f8efd6" d="M0 76H231L27 80Z"/></svg>
 <div class="title"><span class="tag">ACT 01　／　潮汐剧场</span>
 <h1>最后一个<br><span>泊位</span><i>THE LAST<br>BERTH.</i></h1></div>
 ${pose(0)}
 ${back?'<div class="receipt">✂　07 / '+(success?'已使用 · 船期票根':'已失效 · 船期申请')+'</div>':''}
 ${back?dock(success?'船开了。那张票根，我替你留着。':'船开了，贷款还在。下次记得查登记。',success?'已为您归档。祝这张票根晚年愉快。':'很遗憾，复印件无法登船。',button('回看结算','review',true)+button('再来一局　→','start')):
 dock('还差 18 万，船就要开了。要赌一把吗？','下午好。您的资金缺口依旧非常准时。',button('进入交易室　↗','start'))}`
}
function chart(){
 const down=step>=2
 const pts=down?'0,104 42,81 78,92 120,36 168,57 208,51 240,81 300,86 341,132 374,125 409,171 445,178 499,168 540,194 600,183':'0,104 105,81 195,92 300,36 420,57 520,51 600,81'
 return `<div class="plot phase${step}"><svg viewBox="0 0 600 220" preserveAspectRatio="none"><path stroke="#c8c2b6" d="M0 40H600M0 90H600M0 140H600M0 190H600M100 0V210M200 0V210M300 0V210M400 0V210M500 0V210"/>
 <polygon points="0,210 ${pts} 600,210" fill="${down?'#d54323':'#367758'}18"/>
 <polyline points="${pts}" fill="none" stroke="${down?'#c73821':'#38674f'}" stroke-width="4" vector-effect="non-scaling-stroke"/></svg>
 ${pose(step===2?3:step===1?1:step===3?2:success?6:5,step===2?'slide':'')}</div>`
}
function terminal(){
 const end=step===4, loan=step>=3,paid=end&&success
 const rows=[['可用现金',paid?0:loan?80:62],['贷款负债',loan?18:0],['交割缺口',loan?0:18]]
 let msg=step===1?['船期照片收到了。照片可以复制，登记权只有一份。','请核验登记。两张相同的照片，只够一条船出港。',button('直接采信','skip',true)+button('核验船期　→','check')]:
 step===2?[checked&&!useB?'甲方没有登记权。继续用它，交割会被拒绝。':checked?'抓到了。甲方只有复印件，乙方才有登记权。':'没查登记？那就先用甲方的照片申请贷款。',checked&&!useB?'您选了未登记的甲方。请留意，放款后债务仍然有效。':checked?'乙方登记有效。银行另有 18 万可供借用。':'已收妥甲方的照片。对照片的信任由您负责。',button(checked?(useB?'改选甲方':'改选乙方'):'补做核验',checked?'switch':'check',true)+button('借入 18 万　→','borrow')]:
 step===3?['现金够了，负债也多了 18 万。交割时才查验船期。','借款已到账。您的资产和负债一起长大了。',button('放弃交割','giveup',true)+button('提交交割　→','settle')]:
 [paid?'赶上了！不过这 18 万，明天还是要还的。':'没拿到权利。钱还在，债也还在。',paid?'恭喜。您现在拥有一份矿权和一份债务。':'遗憾地通知您，银行依然认识您。',(still?'':button('重播演出','play',true))+button('回休息室　→','home')]
 return `<div class="bar"><span>蓝金矿业　 /　交割日　 ${['','15:42','15:51','15:58','16:00'][step]}</span><em>0${step}　/　04　 ${['','权属核验','融资','确认','结算'][step]}</em></div>
 <div class="grid"><section class="left"><div class="row"><span>港口快讯　 /　07</span><span>幻潮海峡　◇　公共频道</span></div>
 <h2>${end?(paid?'蓝金完成交割，货轮离港':'蓝金错失最后一个泊位'):step===1?'两份船期证明，一个泊位':'航运板块跳水，船期即将截止'}</h2>
 <div class="row">航运指数　 /　分时模拟 <span class="quote ${step>1?'red':''}">${step>1?'824.00　−8.44%':'916.00　+1.78%'}</span></div>${chart()}
 <div class="row"><span>14:00</span> <span>本账户无指数持仓</span><span>当前</span></div></section>
 <section class="right phase${step}"><div class="row">01　账户总览 <span>单位　万信用点</span></div>
 <div class="row">${rows.map(([n,v])=>'<div>'+n+'<div class="num">'+v+'.00</div></div>').join('')}</div>
 <article class="ticket"><div class="row">ANCHOR　/　矿权交割 <b class="red">B–007</b></div>
 <div class="detail">16:00 前须备足 <b>80 万</b> 和有效船期。<br>核验通过才支付，无手续费。贷款独立生效。</div>
 <div class="row">甲　船期照片 #07 <b>${checked?'未登记':end&&!abandoned?'核验失败':'未核验'}</b></div>
 <div class="row">乙　船期照片 #07 <b>${checked?'✓ 登记有效':'未核验'}</b></div>
 <div class="row">${step===1?'默认提交甲方凭证　':end?(paid?'已支付 80 万 · 已取得矿权':'未付款 · 未取得矿权'):'当前提交　'+(useB?'乙方':'甲方')} ${end?'<span class="stamp">'+(paid?'已交割':abandoned?'已放弃':'已拒绝')+'</span>':loan?'借款已到账':'待确认'}</div></article>
 <div class="ledger">${loan?'<b>放款回执　</b> 现金 +18　／　负债 +18':checked?'<b>登记簿　</b> 乙方持有唯一船期权':'<b>注意　</b> 照片编号不证明当前归属'}</div></section></div>${dock(...msg)}`
}
let abandoned=false, useB=false
function render(){
 clearTimeout(timer)
 $('who').textContent='◆ '+nameOf()
 $('motion').textContent='演出 · '+(still?'精简':'完整')
 document.body.classList.toggle('quiet',still)
 const home=step===0||step===6
 screenEl.className=home?'home':'terminal'
 $('loc').textContent=home?'07　 /　私人休息室　　潮汐剧场':'07　 /　交易室　　蓝金矿业'
 screenEl.innerHTML=home?harbor():terminal()

}
function show(){
 if(still)return
 screenEl.insertAdjacentHTML('beforeend',`<aside class="burst ${success?'':'bad'}">${pose(success?4:5)}<div class="headline"><span class="tag">ANCHOR　 /　16:00</span><b>${success?'赶上了！':'错失船期'}</b><strong>${success?'矿权交割完成　／　支付 80 万':abandoned?'放弃交割　／　未扣款':'船期无效　／　未扣款'}</strong></div><button data-act="close">跳过　→</button></aside>`)
 timer=setTimeout(()=>screenEl.querySelector('aside')?.remove(),3650)
}
function act(a){
 if(screenEl.querySelector('aside')&&a!=='close')return
 if(a==='close'){screenEl.querySelector('aside')?.remove();return}
 if(a==='play'){tone(success?[294,440,587,880]:[294,220,147]);show();return}
 if(a==='start'||a==='reset'){useB=checked=success=abandoned=false;step=a==='start'?1:0}
 if(a==='skip'||a==='check'){useB=checked=a==='check';step=2}
 if(a==='switch')useB=!useB
 if(a==='borrow')step=3
 if(a==='giveup'||a==='settle'){abandoned=a==='giveup';success=useB&&!abandoned;step=4}
 if(a==='home')step=6
 if(a==='review')step=4
 render()
 if(step===4&&a!=='review'){tone(success?[294,440,587,880]:[294,220,147]);show()}
 else tone(a==='borrow'?[392,294]:a==='check'?[392,523]:[330])
}
screenEl.onclick=e=>{let a=e.target.closest('[data-act]')?.dataset.act;if(a)act(a)}
$('who').onclick=()=>{actor=actor==='a'?'b':'a';render()}
$('motion').onclick=()=>{still=!still;render()}
$('sound').onclick=()=>{muted=!muted;$('sound').textContent=muted?'♪ 音效关':'♪ 音效开';tone([330,440])}
$('reset').onclick=()=>act('reset')
onkeydown=e=>{if(e.key==='Escape')act('close')}
render()
