import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {Miniflare,convertV4MiniflareOptions} from 'miniflare';
const script=readFileSync(new URL('../.build/actions/index.js',import.meta.url),'utf8');
// Test the actual deployed compatibility date, not an unrelated Workerd default.
const wrangler=readFileSync(new URL('../wrangler.jsonc',import.meta.url),'utf8');
const compatibilityDate=wrangler.match(/"compatibility_date"\s*:\s*"(\d{4}-\d{2}-\d{2})"/)?.[1];
assert.ok(compatibilityDate,'Wrangler compatibility_date must be declared');
const version='33333333-3333-4333-8333-333333333333';
const requestId='11111111-1111-4111-8111-111111111111';
function fixture(caller){
 let external=0;
 const mf=new Miniflare(convertV4MiniflareOptions({port:0,workers:[
  {name:'cloudflare-actions',modules:true,script,compatibilityDate,
   bindings:{CF_VERSION_METADATA:{id:version},
    BARK_DEVICE_KEY:'12345678901234567890',
    BARK_ENCRYPTION_KEY:'12345678901234567890123456789012'},
   outboundService:async request=>{
    external++;
    assert.equal(request.url,'https://api.day.app/push');
    const envelope=await request.json();
    assert.equal(Object.hasOwn(envelope,'body'),false);
    return Response.json({code:200});
   }},
  {name:'caller',modules:true,compatibilityDate,
   serviceBindings:{ACTIONS:{name:'cloudflare-actions',entrypoint:'ActionsEntrypoint'}},script:caller},
 ]}));
 return {mf,external:()=>external};
}

test('one real workerd Service Binding exposes only retained Actions and zero retired/Owner routes',async()=>{
 const caller=`export default {async fetch(request,env){const q=new URL(request.url).searchParams;
  const action=q.get('action');
  try{
   if(q.has('list'))return Response.json(await env.ACTIONS.listActions());
   if(q.has('contract'))return Response.json(await env.ACTIONS.getContract(action,q.has('digest')?q.get('digest'):undefined));
   if(q.has('receipt'))return Response.json(await env.ACTIONS.getReceipt(action,{}));
   if(q.has('binding'))return Response.json(await env.ACTIONS.getBinding(action));
   return Response.json(await env.ACTIONS.execute(action,{}));
  }catch(e){return new Response(e.message,{status:403});}}};`;
 const {mf,external}=fixture(caller);
 try{
  const client=await mf.getWorker('caller');
  const get=path=>client.fetch('https://caller.example/'+path);
  const list=(await(await get('?list=1')).json()).map(x=>x.action_id);
  assert.deepEqual(list,['bark.send_notification','email.send']);
  for(const action of list){
   const current=await(await get('?contract=1&action='+action)).json();
   assert.equal(current.deployment_id,version);
   assert.match(current.contract_digest,/^[a-f0-9]{64}$/);
   assert.deepEqual(await(await get('?contract=1&action='+action+'&digest='+current.contract_digest)).json(),current);
   assert.equal((await get('?contract=1&action='+action+'&digest='+('0'.repeat(64)))).status,403);
   assert.equal((await get('?receipt=1&action='+action)).status,403);
   assert.equal((await get('?binding=1&action='+action)).status,403);
  }
  for(const legacy of ['dub.shorten_url','envshare.share_text','diagnostic.ping',
   'weixin.send_text','weixin.notify_download','weixin.legacy_send','litterbox.upload_file']){
   for(const operation of ['contract=1&','receipt=1&','binding=1&','']){
    const uri='?'+operation+'action='+legacy;
    assert.equal((await get(uri)).status,403,uri);
   }
  }
  for(const uri of ['https://weixin-owner.example.org/','https://weixin-owner.example.org/setup',
   'https://weixin-owner.example.org/qr','https://weixin-owner.example.org/mcp']){
   assert.equal((await mf.dispatchFetch(uri)).status,404,uri);
  }
  assert.equal(external(),0);
 }finally{await mf.dispose();}
});

test('real workerd binding accepts flat Bark input and the historical envelope with unchanged receipts',async()=>{
 const caller=`export default {async fetch(request,env){
  const notification={body:'Spec 21 isolated test',title:'Encrypted'};
  const data=new TextEncoder().encode(JSON.stringify(notification));
  const digest=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',data)),
   b=>b.toString(16).padStart(2,'0')).join('');
  const contract=await env.ACTIONS.getContract('bark.send_notification');
  const result=await env.ACTIONS.execute('bark.send_notification',{
   invocation_id:'${requestId}',deployment_id:contract.deployment_id,
   contract_digest:contract.contract_digest,input_digest:digest,
   ...(new URL(request.url).searchParams.has('legacy')?{notification}:notification)});
  return Response.json(result);
 }};`;
 const {mf,external}=fixture(caller);
 try{
  const client=await mf.getWorker('caller');
  const reply=await(await client.fetch('https://caller.example/')).json();
  assert.equal(reply.status,'accepted');
  assert.equal(external(),1);
  assert.equal(reply.input_digest.length,64);
  const legacy=await(await client.fetch('https://caller.example/?legacy=1')).json();
  assert.deepEqual(legacy,reply);
  assert.equal(external(),2);
 }finally{await mf.dispose();}
});


test('real private RPC forwards near-limit UTF-8 structured Email to local native binding',async()=>{
 const email={to:'fixture@example.invalid',subject:'合成日报',text:'中文'.repeat(3000),html:'<p>'+ '报告'.repeat(1050)+'</p>'};
 const size=Buffer.byteLength(JSON.stringify(email));
 assert.equal(size,24384);
 const config=JSON.parse(readFileSync(new URL('../wrangler.generated.jsonc',import.meta.url),'utf8'));
 const caller=`export default {async fetch(request,env){
  const input=await request.json(), contract=await env.ACTIONS.getContract('email.send');
  const canonical=Object.fromEntries(Object.entries(input).sort(([a],[b])=>a.localeCompare(b,'en')));
  const hash=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(JSON.stringify(canonical)));
  const input_digest=Array.from(new Uint8Array(hash),v=>v.toString(16).padStart(2,'0')).join('');
  return Response.json(await env.ACTIONS.execute('email.send',{...input,invocation_id:'${requestId}',deployment_id:contract.deployment_id,contract_digest:contract.contract_digest,input_digest}));
 }}`;
 const mf=new Miniflare(convertV4MiniflareOptions({port:0,workers:[
  {name:'cloudflare-actions',modules:true,script,compatibilityDate,
   email:{send_email:config.send_email},bindings:{...config.vars,CF_VERSION_METADATA:{id:version}}},
  {name:'caller',modules:true,compatibilityDate,serviceBindings:{ACTIONS:{name:'cloudflare-actions',entrypoint:'ActionsEntrypoint'}},script:caller},
 ]}));
 try{
  const result=await(await(await mf.getWorker('caller')).fetch('https://caller.example/',{method:'POST',body:JSON.stringify(email)})).json();
  assert.equal(result.status,'accepted');
  assert.equal(typeof result.message_id,'string');
  assert.ok(result.message_id.trim());
 }finally{await mf.dispose();}
});
