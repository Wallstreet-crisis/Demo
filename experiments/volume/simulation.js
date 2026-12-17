// One-way deck contacts. Fixed-step integration also makes seeking the entry repeatable.
const step=1/120, duration=6, foot=10
function platform(y,z,hx=358,hz=40){return new T.Box3(new V(-40-hx,y-9,z-hz),new V(-40+hx,y,z+hz))}
function state(){return {x:-130,y:-86,z:26,vy:0,ground:true,speed:0,hit:0}}
function integrate(b,old,deck,dt){
 const before=b.y
 b.hit=Math.max(0,b.hit-dt*3.5)
 b.vy-=1760*dt
 b.y+=b.vy*dt
 const d0=before-old.max.y,d1=b.y-deck.max.y
 const overlap=b.x+foot>deck.min.x&&b.x-foot<deck.max.x&&b.z+foot>deck.min.z&&b.z-foot<deck.max.z
 const rising=deck.max.y>=old.max.y
 const crosses=d0>=-.001&&d1<=0
 if(overlap&&(crosses||(b.ground&&rising))){
   if(!b.ground&&b.vy<-90){b.hit=1;b.speed=-b.vy}
   b.y=deck.max.y;b.vy=0;b.ground=true
 }else b.ground=false
}
function entryDeck(u){
 const rise=ease(.43,.61,u),sink=ease(.698,.744,u)
 return platform(-86+130*(rise-sink),26)
}
function entryAt(u){
 const b=state()
 let old=entryDeck(0)
 for(let k=1;k<=Math.round(u*duration/step);k++){
   const deck=entryDeck(k*step/duration)
   integrate(b,old,deck,step);old=deck
 }
 return b
}
let debug=false,trial='',elapsed=0,acc=0,body3=state(),layout=0,view='desk'
function support(){
 const pulse=ease(.1,.32,elapsed)-ease(1.28,2.04,elapsed)
 // A depth withdrawal removes overlap even though the projected rectangles overlap.
 const dz=trial==='depth'?230*pulse:0
 return platform(-86+108*layout+(trial==='bump'?-143*pulse:0),26-dz)
}
function simulate(dt){
 acc+=dt
 while(acc>=step){
   const prev=support()
   elapsed+=step
   layout+=Math.max(-step*2.6,Math.min(step*2.6,(view==='desk'?0:1)-layout))
   const next=support()
   integrate(body3,prev,next,step)
   // A lower shelf catches a missed landing. Lift back only after the deck has returned.
   if(body3.y<=-309){
     if(body3.vy<0){body3.hit=1;body3.speed=-body3.vy}
     body3.y=-309;body3.vy=0
     if(elapsed>2.09)body3.vy=1100
   }
   if(elapsed>2.78)trial=''
   acc-=step
 }
}
const outline=new T.Box3Helper(platform(-86,26),0x008878)
const feet=new T.Box3Helper(platform(-86,26),0xee2142)
scene.add(outline,feet)
function inspect(deck,b){
 outline.visible=feet.visible=debug
 $('meter').hidden=!debug
 if(!debug)return
 outline.box.copy(deck)
 feet.box.min.set(b.x-foot,b.y,b.z-foot);feet.box.max.set(b.x+foot,b.y+16,b.z+foot)
 $('meter').textContent=(b.ground?'接触':'脱离')+'　脚 Y '+b.y.toFixed(0)+'　平台 Y '+deck.max.y.toFixed(0)+'　深度差 '+Math.round(b.z-deck.getCenter(new V()).z)+'　落速 '+Math.round(b.speed)
}
