// Run in this directory with node check.cjs. Browser section needs Playwright + Chrome.
const assert=require('node:assert/strict')
const fs=require('node:fs'),vm=require('node:vm')
const read=name=>fs.readFileSync(name,'utf8')
const check=vm.runInNewContext(read('three.min.js')+'\n'+`
const scene=new T.Scene(),V=T.Vector3
const ease=(a,b,t)=>{const f=Math.max(0,Math.min(1,(t-a)/(b-a)));return f*f*(3-2*f)}
`+read('simulation.js')+`
;()=>{
 const entry=[.62,.74,.88].map(t=>entryAt(t).ground)
 const tests={}
 for(const key of ['depth','bump']){
  body3=state();acc=elapsed=0;trial=key
  let low=Infinity,air=false
  for(let i=0;i<400;i++){
   simulate(1/120);low=Math.min(low,body3.y);air||=!body3.ground
  }
  tests[key]=[low,air,body3.ground,body3.y]
 }
 const miss=state()
 miss.x=460
 integrate(miss,support(),support(),step)
 return {entry,tests,miss:miss.ground}
}`,{AbortController})
const results=JSON.parse(JSON.stringify(check()))
console.log(results)
assert.deepEqual(results.entry,[true,false,true])
assert.deepEqual(results.tests.depth,[-309,true,true,-86])
assert.deepEqual(results.tests.bump,[-229,true,true,-86])
assert.equal(results.miss,false)
if(process.argv.includes('--physics'))process.exit()
const {chromium}=require('playwright')
;(async()=>{
 const browser=await chromium.launch({channel:'chrome'})
 try{
 const p=await browser.newPage({viewport:{width:1280,height:800}})
 const errors=[]
 p.on('pageerror',err=>errors.push(err.message))
 p.setDefaultTimeout(12000)
 await p.goto(require('url').pathToFileURL(process.cwd()+'/index.html').href)
 await p.click('#enter')
 await p.click('#intel')
 await p.click('#buyIntel')
 await p.click('#convert')
 assert.match(await p.innerText('#balance'),/9990/)
 assert.match(await p.innerText('#contract h2'),/071/)
 await p.click('#assets')
 assert.match(await p.innerText('#audit'),/情报阅读权/)
 await p.click('#desk')
 await p.click('#lab');await p.click('#debug')
 await p.click('#lab');await p.click('#depth')
 await p.waitForFunction(()=>document.querySelector('#meter').innerText.includes('脱离'))
 await p.waitForFunction(()=>document.querySelector('#meter').innerText.includes('接触'))
 await p.click('#lab');await p.click('#again')
 await p.locator('#seek').evaluate(el=>{el.value=740;el.dispatchEvent(new Event('input'))})
 await p.waitForFunction(()=>document.querySelector('#meter').innerText.includes('脱离'))
 await p.click('#skip')
 await p.click('#lab')
 await p.click('#draft')
 await p.click('#lab');await p.click('[data-inject=both]')
 assert.equal(await p.evaluate(()=>document.activeElement.id),'draft')
 assert.deepEqual(errors,[])
 console.log('PASS: WebGL, news, portfolio, contact, seek, editing')
 } finally {await browser.close()}
})()
