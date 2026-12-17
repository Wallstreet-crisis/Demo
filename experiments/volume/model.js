// World units correspond to design pixels on the terminal plane at z = 0.
const surface=$('actor'),gl=surface.getContext('webgl2',{antialias:true,alpha:true})
if(!gl){$('fallback').hidden=false;throw Error('WebGL2 unavailable')}
const renderer=new T.WebGLRenderer({canvas:surface,context:gl,alpha:true,antialias:true})
const scene=new T.Scene(),cam=new T.PerspectiveCamera(2*Math.atan(450/1080)*180/Math.PI,1.6,1,4000)
const V=T.Vector3,pi=Math.PI,ink=0x222536,hair=0x332e40,cream=0xffefca,gold=0xffac16,skin=0xffcea3,red=0xed4924
const mix=(a,b,t)=>a+(b-a)*t, clip=x=>Math.max(0,Math.min(1,x))
function ease(a,b,t){let x=clip((t-a)/(b-a));return x*x*(3-2*x)}
const arc=(a,b,t)=>Math.sin(pi*clip((t-a)/(b-a)))
const mats=new Map()
function put(parent,m,x,y,z){parent.add(m);m.position.set(x,y,z);return m}
function group(parent,x=0,y=0,z=0){return put(parent,new T.Group(),x,y,z)}
function mesh(parent,geo,color,x,y,z){
 if(!mats.has(color))mats.set(color,new T.MeshStandardMaterial({color,roughness:.84,flatShading:false}))
 return put(parent,new T.Mesh(geo,mats.get(color)),x,y,z)
}
const ball=new T.SphereGeometry(1,22,16)
function egg(p,x,y,z,a,b,d,f){const o=mesh(p,ball,f,x,y,z);o.scale.set(a,b,d);return o}
function block(p,x,y,z,a,b,d,f,r=0){
 return mesh(p,r?new T.RoundedBoxGeometry(a,b,d,2,r):new T.BoxGeometry(a,b,d),f,x,y,z)
}
function hoop(p,x,y,z,r,t,col){return mesh(p,new T.TorusGeometry(r,t,8,64),col,x,y,z)}
scene.add(new T.HemisphereLight(0xfff7e4,0xe3ddea,1.95))
put(scene,new T.DirectionalLight(0xffefd4,2.25),-250,480,-360)
put(scene,new T.DirectionalLight(0xffedc4,1.55),90,300,230)
const room3=group(scene),sofa=group(room3,-130,-86,53)
block(sofa,0,-29,0,307,51,103,0xc53019,14)
block(sofa,0,-8,0,301,22,100,0xff682b,8)
block(sofa,0,39,53,309,104,34,red,14)
for(const s of [-1,1]){
 block(sofa,132*s,4,0,40,81,114,red,13)
 block(sofa,60*s,44,35,117,80,24,0xff652b,11)
}
block(room3,0,-150,0,2200,18,2200,0x324954)
block(room3,-40,4,910,3200,1700,20,0x94d8e8)
egg(room3,185,138,802,151,151,10,0xfff6c7)
for(let i=-12;i<=12;i++){
 const h=65+Math.sin(i*72)*81
 block(room3,i*72,h-165,610+51*Math.sin(i),68,285,86,i%3?0x618696:0x385975)
 block(room3,i*72,h-62,546,43,7,5,cream)
}
for(const x of [-550,-280,65,420]){
 block(room3,x,37,255,17,510,35,ink)
 block(room3,x,37,233,9,510,11,red)
}
for(let i=0;i<3;i++)block(room3,-15,-100+i*25,230,1750,6,8,ink)
hoop(room3,-74,14,280,231,17,red)
hoop(room3,-74,14,281,246,4,ink)
for(let i=0;i<9;i++)block(room3,490,-60+i*43,0,50,14,920,i%3?0x66858a:gold)
block(room3,-302,-77,-70,89,8,120,0xc67348,3)
block(room3,-300,-113,-70,12,72,12,ink)
mesh(room3,new T.CylinderGeometry(13,11,26,24),cream,-282,-60,-69)
hoop(room3,-295,-61,-69,8,2,cream)
egg(room3,-282,-47,-69,11,1,11,0x532e1e)
const lip=group(scene)
block(lip,0,-4,0,716,8,80,ink,2)
block(lip,0,-3,40,710,4,1,gold)
const root=group(scene),hip=group(root),torso=group(hip),head=group(torso,0,73,0)
const ears=[],arms=[],legs=[],eyes=[],pupils=[],links=[]
egg(torso,0,21,0,31,34,23,0x38425a)
egg(torso,0,40,-6,35,16,28,0x485068)
block(torso,0,15,22,43,12,4,ink,2)
block(torso,-2,21,22,6,63,5,gold,2).rotation.z=-.6
block(torso,-19,5,24,19,26,8,ink,3)
block(torso,-19,7,29,14,14,1,0x8ed9cf)
block(torso,0,19,-23,24,19,3,ink,1)
for(let i=-1;i<=1;i++)block(torso,i*6,19,-25,3,12,1,gold).rotation.z=-.32
egg(head,0,3,-4,43,40,40,hair)
egg(head,0,-4,13,35,30,28,skin)
for(let s of [-1,1]){
 const ear=group(head,s*26,29,0);ears.push(ear)
 mesh(ear,new T.CylinderGeometry(1,18,33,4),hair,0,12,0).rotation.y=pi/4
 mesh(ear,new T.CylinderGeometry(.8,11,23,4),0xe77c66,0,12,5).rotation.y=pi/4
 if(s===1)block(ear,6,16,10,13,8,3,gold,1)
 egg(head,s*34,-7,14,11,32,15,hair).rotation.z=s*.11
 egg(head,s*16,28,20,19,17,17,hair)
 const eye=group(head,s*14,-5,38);eyes.push(eye);eye.rotation.y=s*.31
 egg(eye,0,0,0,6.6,7.3,1.8,cream)
 pupils.push(egg(eye,0,.5,1,4.2,6.6,1.9,0x502e27))
 egg(eye,0,1,3,1.8,2,1,gold)
 egg(eye,1,4,3,1.2,1.2,1,0xffffff)
 block(eye,0,7,0,15,3,3,ink,1).rotation.z=s*.08
 egg(head,s*19,-14,33,5,1.5,1.7,0xf28674)
 const arm=group(torso,s*25,33,0);arms.push(arm)
 egg(arm,0,-15,0,12,22,13,0x454965)
 block(arm,0,-31,0,19,9,19,ink,3)
 egg(arm,0,-37,0,7,8,8,skin)
 const leg=group(hip,s*13,1,0);legs.push(leg)
 egg(leg,0,-12,0,10,17,10,ink)
 const knee=group(leg,0,-21,0)
 egg(knee,0,-9,0,8,13,8,ink)
 block(knee,0,-20,5,20,11,28,cream,5)
 block(knee,0,-24,5,21,4,29,0x9e6653,2)
}
for(let i=-2;i<=2;i++)egg(head,i*11,19+Math.abs(i)*2,33-Math.abs(i)*3,10,15,6,hair).rotation.z=.3+i*.12
egg(head,-36,-28,12,7,31,8,hair)
for(const s of [-1,1]){
 const g=group(head,s*15,26,32)
 g.rotation.x=-.58
 egg(g,0,0,0,15,10,4,ink)
 egg(g,0,0,2,13,8,5,gold)
 block(g,3,0,7,2,10,1,cream).rotation.z=-.55
}
const mouth=egg(head,0,-18,37,4,1,1.8,0x872e33)
for(let i=0;i<14;i++)links.push(egg(hip,0,0,0,5.5,5.5,5.5,i===10?gold:hair))
function pose(t,sit,fall,hit,glance,lookUp,rest){
 const blink=t%3.8<.11
 hip.position.y=47-24*sit
 torso.rotation.z=-hit*.13+fall*.24+.019*Math.sin(2*t)
 torso.rotation.x=.17*sit+.32*rest-.32*fall
 head.rotation.y=glance*.54
 head.rotation.x=-lookUp*.31+rest*.4+.045*Math.sin(2.1*t)
 head.rotation.z=.08*Math.sin(t*1.7)-fall*.2
 mouth.scale.y=1+fall*4+hit*2
 for(let i=0;i<2;i++){
   const s=2*i-1
   legs[i].rotation.x=-sit*1.49+fall*s*.7
   legs[i].children[1].rotation.x=sit*(1.52+.17*Math.sin(t*2+s))+.48*fall
   ears[i].rotation.z=s*(-.25-.21*Math.sin(t*3+i)-fall*.6)-(i?.18:0)
   eyes[i].scale.y=blink?.1:1-.82*rest
   pupils[i].position.x=glance*2
   arms[i].rotation.z=s*(.19+fall*(1.8+.3*Math.sin(t*13+i))+Math.abs(glance)*.15)
   arms[i].rotation.x=-.25*sit-(i?lookUp*1.65:0)
 }
 for(let i=0;i<links.length;i++){
   const f=i/13
   links[i].position.set(-18-47*Math.sin(f*2.1)+Math.sin(3*t-f*3)*13*f,4+48*f*f+fall*f*18,-16-f*17)
 }
}
