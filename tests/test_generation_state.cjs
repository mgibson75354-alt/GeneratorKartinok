'use strict';
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const web = path.join(__dirname, '../frontend');
const read = p => readFileSync(path.join(web,p),'utf8');
const makeNode = () => ({
  value:'', files:[], checked:false, disabled:false, textContent:'', href:'',
  listeners:{}, classList:{add(){},remove(){},toggle(){}},
  addEventListener(type,fn){this.listeners[type]=fn;},
  removeAttribute(attr){delete this[attr];},
  getAttribute(attr){return this[attr];},
  querySelectorAll(){ return []; }, scrollIntoView(){}, append(){}, replaceChildren(){},
});
const nodes = new Map([...read('index.html').matchAll(/\bid="([^"]+)"/g)].map(([,id]) => [id,makeNode()]));
const n = id => {assert.ok(nodes.has(id), id);return nodes.get(id);};
n('model').value='grok';n('aspect').value='4:5';n('style').value='realistic';
n('payment-link').href='payment.html';
const data='user=%7B%22id%22%3A42%7D&hash=test';
const url=new URL('https://max-generator-web.website.yandexcloud.net/index.html#WebAppData='+encodeURIComponent(data));
const replies = {}, posts = [], authBodies = [];
const window={location:url,APP_CONFIG:{API_BASE:'https://example.invalid'},scrollTo(){}};
const json=(obj,status=200)=>({json:async()=>obj,status,ok:status<400});
let seq=0;
const context=vm.createContext({
  window,URL,URLSearchParams,FormData,Blob,setTimeout,crypto:{randomUUID:()=> 'request-'+(++seq)},
  document:{getElementById:n,querySelectorAll(){return [];},createElement:makeNode},
  async fetch(url,opts) {
    const p=new URL(url).pathname;
    switch(p){
      case '/api/auth':authBodies.push(JSON.parse(opts.body));return json({token:'session'});
      case '/api/profile':return json({generation_enabled:true,available_providers:['reapi'],
        provider_default:'reapi',available_models:['grok','grok_detail'],wallet:{available:10000},model_prices:{grok:400,grok_detail:650}});
      case '/api/history':return json({jobs:replies.jobs??[],movements:[]});
      case '/api/payments/orders':return json({items:[]});
      case '/api/reference':return replies.reference();
      case '/api/generate':posts.push(JSON.parse(opts.body));return replies.generate();
      default: throw Error(p);
    }
  }
});
const run = js => vm.runInContext(js,context);
const flush = () => new Promise(resolve=>setImmediate(resolve));
const set = (id,value,event='change') => { const a=n(id); a.value=value; (a.listeners[event]??a['on'+event])();};
const completed=()=>json({status:'completed',image_url:'https://example.invalid/result.webp',job_id:'done'});
(async()=>{
  assert.ok(!read('index.html').includes('id="rights"'));
  run(read('max-launch.js')); run(read('app.js')); await flush();
  assert.deepEqual(authBodies,[{init_data:data}]);
  const payment=new URL(n('payment-link').href);
  assert.equal(payment.pathname,'/payment.html');
  assert.equal(new URLSearchParams(payment.hash.slice(1)).get('WebAppData'),data);
  assert.equal(n('generate').disabled,true);
  set('prompt','   ','input'); assert.equal(n('generate').disabled,true);
  set('prompt','Кот','input'); assert.equal(n('generate').disabled,false);
  let finish;
  replies.generate=()=>new Promise(resolve=>{finish=resolve;});
  const running=n('generate').onclick();
  assert.equal(n('generate').disabled,true);
  await n('generate').onclick(); assert.equal(posts.length,1);
  assert.deepEqual(posts[0],{provider:'reapi',model:'grok',prompt:'Кот',style:'realistic',aspect:'4:5',mode:'text',reference_key:'',request_id:'request-1'});
  finish(completed());await running;
  assert.equal(n('generate').disabled,true);
  assert.deepEqual(['prompt','model','style','aspect'].map(id=>n(id).value),['Кот','grok','realistic','4:5']);
  for(const [field,alt,old] of [['model','grok_detail','grok'],['style','art','realistic'],['aspect','1:1','4:5']]){
    set(field,alt);assert.equal(n('generate').disabled,false,field);
    set(field,old);assert.equal(n('generate').disabled,true);
  }
  n('reference-toggle').checked=true;n('reference-toggle').onchange();
  assert.equal(n('generate').disabled,true);
  let upload;
  n('reference').files=[new Blob(['synthetic'])];
  replies.reference=()=>new Promise(resolve=>{upload=resolve;});
  const uploading=n('reference').onchange();
  assert.equal(n('generate').disabled,true);
  upload(json({reference_key:'r1',preview_url:'https://example.invalid/ref.webp'}));
  await uploading;assert.equal(n('generate').disabled,false);
  replies.generate=async()=>completed();
  await n('generate').onclick();
  assert.equal(posts[1].reference_key,'r1');assert.equal(n('reference-preview').src,'https://example.invalid/ref.webp');
  assert.equal(n('generate').disabled,true);
  // A stale upload must not undo a newer selection or re-enable accidentally.
  replies.reference=()=>new Promise(resolve=>{upload=resolve;});
  const stale=n('reference').onchange();
  n('reference-toggle').checked=false;n('reference-toggle').onchange();
  upload(json({reference_key:'stale',preview_url:'https://example.invalid/stale.webp'}));await stale;
  assert.equal(n('reference-preview').src,undefined);
  // A lost response never submits the changed prompt as another paid request.
  replies.generate=async()=>{throw Error('offline');};
  await n('generate').onclick();const lost=posts.at(-1);
  set('prompt','Новая идея','input');
  await n('generate').onclick();assert.equal(posts.at(-1),lost);
  set('prompt','Кот','input'); replies.generate=async()=>completed();
  await n('generate').onclick();assert.deepEqual(posts.at(-1),lost);
  set('prompt','Новая идея','input');await n('generate').onclick();
  assert.notEqual(posts.at(-1).request_id,lost.request_id);
  assert.equal(posts.at(-1).prompt,'Новая идея');
  set('prompt',' ','input');assert.equal(n('generate').disabled,true);
  const payNodes = new Map([...read('payment.html').matchAll(/\bid="([^"]+)"/g)].map(([,id]) => [id,makeNode()]));
  const back = payNodes.get('generator-link');
  back.href = 'index.html';
  const payAuth = [];
  const payWindow = {location:payment,APP_CONFIG:window.APP_CONFIG,addEventListener(){}};
  const payContext = vm.createContext({
    window:payWindow,URL,URLSearchParams,FormData,Blob,setTimeout,
    document:{getElementById:id=>payNodes.get(id),addEventListener(){},querySelectorAll(){return [];},createElement:makeNode},
    async fetch(url,opts) {
      const p=new URL(url).pathname;
      if(p==='/api/auth') {payAuth.push(JSON.parse(opts.body));return json({token:'session'});}
      if(p==='/api/profile')return json({payments_enabled:true,wallet:{available:10000}});
      if(p==='/api/payments/orders')return json({orders:[]});
      throw Error(p);
    }
  });
  vm.runInContext(read('max-launch.js'),payContext);
  vm.runInContext(read('payment.js'),payContext);
  await flush();
  assert.deepEqual(payAuth,[{init_data:data}]);
  const returned = new URL(back.href);
  assert.equal(returned.pathname,'/index.html');
  assert.equal(new URLSearchParams(returned.hash.slice(1)).get('WebAppData'),data);
  console.log('PASS: form state, reference, duplicate protection, and MAX round trip to payment');
})().catch(e=>{console.error(e);process.exitCode=1;});
