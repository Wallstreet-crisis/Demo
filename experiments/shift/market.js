const $=id=>document.getElementById(id), money=n=>(n/100).toFixed(2)
const stock=['AXI','TID'],prices=[5000,3240],base=prices.slice(),shares=[0,0],cost=[0,0]
let seed=7429
function rand(){seed=seed*16807%2147483647;return seed/2147483647}
const paths=base.map(n=>{let v=n;return Array.from({length:82},()=>{v+=Math.round(rand()*30-14);return v}).reverse().concat(n)})
let cash=1000000,sec=0,idx=0,order=null,seq=0,freeze=null,shock=null,latest=0,read=0
let contract=null,revision=1,deadline=300,stale=false,issued='',proto='',held=false
const notes=[],feed=[],lines=[]
function stamp(s=sec){return new Date((34200+s)*1000).toISOString().slice(11,19)}
function ledger(s){notes.unshift(stamp()+'　'+s);$('ledger').textContent=notes.slice(0,2).join('\n')}
function frozen(){return order?.side==='buy'?order.left*order.p:0}
function balance(){
 const mv=shares.reduce((v,n,i)=>v+n*prices[i],0)
 $('balance').innerHTML=['可用','冻结','持仓','总资产'].map((s,i)=>'<div>'+s+'　<b>'+money([cash-frozen(),frozen(),mv,cash+mv][i])+'</b></div>').join('')
 $('position').textContent='持有 '+shares[idx]+' 股　浮动 '+money(shares[idx]*prices[idx]-cost[idx])
}
function pending(){
 $('pending').textContent=order?'#'+order.id+' '+stock[order.i]+(order.side==='buy'?' 买':' 卖')+' · 剩 '+order.left+' 股 @ '+money(order.p):'暂无挂单　/　练习席限一笔'
 if(order){const b=document.createElement('button');b.textContent='撤余量';b.onclick=()=>{ledger('撤回 #'+order.id+' 剩余 '+order.left+' 股');order=null;pending();balance();say('已撤掉没成交的部分。',true)};$('pending').append(b)}
}
function place(i,side,n,p){
 let err=order?'请先处理现有委托':side==='buy'?n*p>cash?'现金不足':'':shares[i]<n?'持仓不足':''
 if(err){ledger('拒单 · '+err);say(err,true);return false}
 order={i,side,realized:0,left:n,p,id:++seq,due:sec+3,first:true}
 ledger(stock[i]+' #'+seq+' 排队 '+n+' 股');balance();pending();say(side==='buy'?'冻结了 '+money(n*p)+'。等卖家接单。':'已挂出，等买方出价。',true);return true
}
$('order').onsubmit=e=>{e.preventDefault();place(idx,e.submitter?.value||'buy',+$('qty').value,Math.round(100*$('limit').value))}
function fill(){
 if(!order||sec<order.due)return
 const {i,p,side,left,first,id}=order,buy=side==='buy'
 if(buy?prices[i]>p:prices[i]<p)return
 const n=first?Math.min(4,left):left,amt=n*prices[i]
 const basis=buy?0:Math.round(cost[i]*n/shares[i])
 cost[i]+=buy?amt:-basis;shares[i]+=buy?n:-n;cash+=buy?-amt:amt
 order.realized+=amt-basis;const realized=order.realized;order.left-=n;order.first=false;order.due=sec+9
 const rem=order.left
 if(!rem)order=null
 ledger(stock[i]+' #'+id+' 成交 '+n+' 股 × '+money(prices[i]))
 pending();sound(480)
 if(!buy&&!rem&&Math.abs(realized)>1000)celebrate(realized)
 else say(rem?'成交 '+n+' 股。还有 '+rem+' 股在排队。':'委托已全部成交。')
}
function headline(title,body){
 feed.unshift({id:++latest,t:stamp(),title,body})
 if(!read||!live)read=latest
 if(live){newsPulse=performance.now();sound(540)}
 drawNews()
}
function drawNews(){
 const articles=feed.slice(0,3)
 $('feed').replaceChildren(...articles.map(r=>{let b=document.createElement('button');b.textContent=r.t.slice(3)+'　'+r.title;b.className=r.id===read?'read':'';b.onclick=()=>{read=r.id;drawNews();look('news')};return b}))
 let r=feed.find(v=>v.id===read)
 $('story').textContent=r.title+'　'+r.body
 $('latest').textContent=read===latest?'● 最新消息':'↑ '+(latest-read)+' 条更新，查看最新'
}
$('latest').onclick=()=>{read=latest;drawNews();look('news')}
function parse(){
 const m=$('draft').value.trim().match(/^标的 (AXI|TID)\n价格 最新成交\n条件 (跌破|低于) (\d+(?:\.\d{1,2})?)\n动作 买入 (\d+)\n限价 (\d+(?:\.\d{1,2})?)\n次数 一次\n期限 (\d+) 秒$/)
 if(!m||+m[3]<=0||+m[3]>9999||+m[4]<1||+m[4]>500||+m[5]<1||+m[5]>9999||+m[6]<1||+m[6]>3600)return null
 return {i:stock.indexOf(m[1]),cross:m[2]==='跌破',threshold:Math.round(+m[3]*100),n:+m[4],p:Math.round(+m[5]*100),ttl:+m[6]}
}
function explain(){
 const a=parse()
 $('ver').textContent='v'+revision
 $('explain').textContent=stale?'旧确认失效，请保留草稿并核对新期限。':issued||(!a?'格式不符。按七行模板填写，支持“跌破”或“低于”。':stock[a.i]+(a.cross?' 从上方或等于穿到 ':' 报价只要低于 ')+money(a.threshold)+' 后，限价 '+money(a.p)+' 买 '+a.n+' 股。最多 '+money(a.p*a.n)+'，未必成交。')
 $('sign').disabled=!!contract||stale||!a||sec>=deadline
 $('sign').textContent=contract?'已签 · 等待':proto?'确认 v'+revision:'核对并签署'
 $('refresh').disabled=!!contract
 $('expiry').textContent=(contract?'有效至 ':'签署截止 ')+stamp(contract?contract.until:deadline)
}
$('draft').oninput=()=>{revision++;issued=proto='';explain()}
$('refresh').onclick=()=>{deadline=sec+300;revision++;issued=proto='';stale=false;explain()}
$('sign').onpointerdown=()=>held=true
$('sign').onclick=()=>{
 if(stale||contract||sec>=deadline)return
 if(!proto){proto=$('draft').value;say('看清触发条件和上限。再点一次才签署。',true)}
 else if(proto===$('draft').value){let a=parse();contract={...a,until:sec+a.ttl};$('draft').readOnly=true;issued='已签署。等待行情满足条件，尚未委托。';proto='';ledger('v'+revision+' 已签署')}
 explain()
}
function trigger(prev){
 if(!contract)return
 const a=contract
 if(sec>=a.until)issued='合约已到期，未下单。'
 else if(prices[a.i]<a.threshold&&(!a.cross||prev[a.i]>=a.threshold)){
   const ok=place(a.i,'buy',a.n,a.p)
   issued='条件已命中。'+(ok?'已提交 #'+seq+'，查委托与流水。':'本次拒单，见流水。')
 }else return
 contract=null;$('draft').readOnly=false;deadline=sec;explain()
}
function chart(){
 const ps=freeze?.ps||paths[idx],lo=Math.min(...ps)-10,hi=Math.max(...ps)+10
 points=ps.map((p,i)=>[i*569/(ps.length-1),12+174*(hi-p)/(hi-lo)])
 const arr=points.map(p=>p.join(',')).join(' '),col=ps.at(-1)>=base[idx]?'#276452':'#c53520'
 $('chart').innerHTML=Array.from({length:5},(_,i)=>'<path d="M0 '+(12+i*43.5)+'h569" stroke="#d5ccbb"/><text x="630" y="'+(17+i*43.5)+'" font-size="13">'+money(hi-i*(hi-lo)/4)+'</text>').join('')+
 '<polygon points="0,216 '+arr+' 569,216" fill="'+col+'16"/><polyline points="'+arr+'" stroke="'+col+'" stroke-width="3" fill="none"/>'
}
let points=[]
function quotes(){
 $('status').textContent=freeze?'回看中':'● 实时'
 const p=prices[idx],delta=p-base[idx]
 $('price').textContent=money(p);$('change').textContent=(delta>=0?'+':'')+(100*delta/base[idx]).toFixed(2)+'%'
 $('change').style.color=delta>=0?'#276452':'#c53520'
 $('at').textContent=freeze?'实时价 / 图停于 '+freeze.t:stamp()+'　分时'
 $('ticker').textContent=stock[idx]
 $('book').textContent=[3,2,1,-1,-2,-3].map(k=>(k>0?'卖':'买')+Math.abs(k)+'　　 '+money(p+k)+'　　 '+(10+Math.abs((sec*3+k*31)%85))).join('\n')
 chart();balance()
}
function choose(i){
 idx=i;freeze=null;$('freeze').textContent='Ⅱ　停在此刻'
 document.querySelectorAll('.symbol').forEach((b,j)=>b.classList.toggle('selected',i===j))
 $('limit').value=money(prices[i]);cancelMove();quotes()
}
document.querySelectorAll('.symbol').forEach(b=>b.onclick=()=>choose(+b.dataset.stock))
$('freeze').onclick=()=>{freeze=freeze?null:{t:stamp(),ps:paths[idx].slice()};$('freeze').textContent=freeze?'▶　回到实时':'Ⅱ　停在此刻';cancelMove();quotes()}
const bulletins=[['东港加开夜班','七号泊位本周增加夜间装卸。'],['安克索披露订单','新订单将在下月分批交货。'],['潮汐检修延期','二号机组仍在等待备用件。'],['午前拍卖预告','旧海洋馆的所有权将再次挂牌。']]
function inject(k){
 if(!live)return
 if(k==='both'||k==='story'){headline('供应商暂停发货','停运范围尚未确认。与行情同期，原因待查。');look('news')}
 if(k==='rev'&&!contract){revision++;stale=true;proto='';deadline=sec+90;explain();ledger('报价已换版，截止时间变更')}
 if(k==='both'&&!contract&&!stale){deadline=Math.min(deadline,sec+32);explain()}
 if(['drop','both','rise'].includes(k))shock={i:idx,n:14,dir:k==='rise'?1:-1}
 if(k==='calm'){shock=null;cancelMove()}
}
document.querySelectorAll('[data-inject]').forEach(b=>b.onclick=()=>{inject(b.dataset.inject);$('controls').hidden=true})
function tick(){
 if(!live)return
 sec++;const prev=prices.slice()
 prices.forEach((p,i)=>{
   let d=Math.round(rand()*24-12)
   if(shock?.i===i){d=shock.dir*85;if(!--shock.n)shock=null}
   else if(sec<=20&&i===0&&p===5000)d=0
   prices[i]=Math.max(100,p+d);paths[i].push(prices[i]);paths[i].shift()
 })
 if(sec%43===0){headline(...bulletins[Math.floor(sec/43)%4]);look('news')}
 if(sec>=deadline&&!contract&&!stale&&!issued){stale=true;proto='';explain()}
 trigger(prev);fill();quotes();observe(prev[idx])
}
