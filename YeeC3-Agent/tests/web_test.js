const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const html=fs.readFileSync('web/index.html','utf8');
const element=()=>({value:'',checked:false,hidden:false,disabled:false,children:[],
 setAttribute(k,v){this[k]=v},reset(){},replaceChildren(...nodes){this.children=nodes},
 append(...nodes){this.children.push(...nodes)},add(node){this.children.push(node)}});
const ids=Object.fromEntries([...html.matchAll(/\bid="(\w+)"/g)].map(m=>[m[1],element()]));
assert.match(html,/<div id="app" hidden>/);
const event={preventDefault(){}};
let status={provisioning:true,can_service:false,can_net:true,service:false,volume:35,ip:'192.168.4.1',ssid:'home',board:'Xmini-C3',check:'untested',phase:'READY',uptime_s:1800};
let token='test',calls=[],poll;
const store={},loc={hash:'',pathname:'/',search:''};
const cfg={ok:true,scope:'device',voices:[{name:'甲',id:'a',desc:'测试'}],voice:'a',system_prompt:'你好',speech_rate:0,volume:50,thinking:false,llm_model:'qwen'};
const ctx={
 document:{getElementById:id=>ids[id],createElement:element,addEventListener:()=>{}},
 window:{addEventListener:()=>{}},location:loc,history:{replaceState:(state,title,url)=>{const i=url.indexOf('#');loc.hash=i>=0?url.slice(i):''}},
 Option:class{constructor(text,value){this.text=text;this.value=value}},
 setTimeout:(fn,ms)=>{if(ms!==15000)poll=fn;return ms},clearTimeout:()=>{},AbortController,confirm:()=>true,
 sessionStorage:{getItem:key=>store[key]??null,setItem:(key,value)=>{store[key]=String(value)},removeItem:key=>{delete store[key]}},
 fetch:async(path,request)=>{
  calls.push({path,...request});
  if(path==='/api/portal')return {status:403,ok:false,json:async()=>({error:'当前不在配网模式'})};
  const headers=request.headers;
  const login=path==='/api/login';
  const ok=login?headers['X-Yee-User']==='admin'&&headers['X-Yee-Pass']==='correct':headers['X-Yee-Session']===token;
  if(!login)assert(!headers['X-Yee-Pass']);
  let data={error:'失败'};
  if(ok)switch(path){
   case '/api/login':data={session:token};break;
   case '/api/status':data={...status};break;
   case '/api/networks':data=[{ssid:'<test>',rssi:-50}];break;
   case '/api/check':status.check='running';data={check:'running'};break;
   case '/api/agent':if(request.body)Object.assign(cfg,JSON.parse(request.body));data={...cfg};break;
   default:data={saved:true};
  }
  return {status:ok?200:login?403:401,ok,json:async()=>data};
 }
};
vm.runInNewContext(html.split('<script>')[1].split('</script>')[0],ctx);
async function login(){ids.user.value='admin';ids.password.value='correct';await ids.login.onsubmit(event)}
(async()=>{
 assert.equal(calls.filter(c=>c.path!=='/api/portal').length,0);
 await ids.login.onsubmit(event);
 assert.equal(ids.gate.hidden,false);assert.equal(calls.filter(c=>c.path==='/api/login').length,1);
 await login();
 assert(ids.gate.hidden&&ids.tab2.disabled&&ids.tab3.disabled&&!ids.page1.hidden);
 assert.equal(store['yee-session'],token);assert.equal(loc.hash,'#view-network');
 await ids.scan.onclick();assert.equal(ids.networks.children[1].value,'<test>');
 ids.ssid.value='new';ids.wifiPass.value='test1234';await ids.network.onsubmit(event);
 assert.equal(calls.at(-1).path,'/api/wifi');assert.equal(ids.app.hidden,true);
 status={...status,online:true,can_service:true,provisioning:false,service:true,root:'https://a.test/',heartbeat:true,check:'ready',agent_version:'1.10.0',saved_networks:['home','office']};
 await login();assert(!ids.page0.hidden&&!ids.tab1.disabled&&!ids.tab2.disabled);
 assert.equal(ids.savedBox.hidden,false);assert.equal(ids.savedWifi.children.length,2);
 assert.equal(loc.hash,'#view-status');assert.equal(ids.socket.value,'wss://a.test/ws');
 assert.equal(ids.agentVersion.textContent,'服务端版本 1.10.0');
 Object.assign(status,{full_check_ms:410,full_connections:1,ws_wait_ms:32,ws_upgrade_ms:168,
    ws_hello_ms:60,mic_ready_ms:282,tls_resume_attempted:true});
 await poll();
 const metrics=Object.fromEntries(ids.metrics.children.map(cell=>cell.children.map(node=>node.textContent)));
 assert.equal(metrics['完整检测 / 建连次数'],'410 ms / 1');
 assert.equal(metrics['按键至可说话'],'282 ms');
 assert.equal(metrics['建连前等待 / WS 建连'],'32 ms / 168 ms');
 assert.equal(metrics['协议应答 / TLS 恢复尝试'],'60 ms / 是');
 ids.tab2.onclick();assert.equal(loc.hash,'#view-service');ids.root.value='https://draft.test';await poll();
 assert.equal(ids.root.value,'https://draft.test');
 const count=calls.length;await ids.connection.onsubmit(event);assert.equal(calls.length,count);
 await ids.probe.onclick();assert.equal(ids.probe.disabled,true);
 status.check='ready';await poll();assert.equal(ids.probe.disabled,false);
 ids.tab3.onclick();assert.equal(loc.hash,'#view-ai');await new Promise(setImmediate);assert.equal(ids.prompt.value,'你好');
 ids.prompt.value='新提示词';await poll();assert.equal(ids.prompt.value,'新提示词');
 await ids.ai.onsubmit(event);assert.deepEqual(JSON.parse(calls.at(-1).body),{system_prompt:'新提示词'});
 cfg.volume=30;ids.volume.value=70;await ids.ai.onsubmit(event);
 assert.match(ids.message.textContent,/已变化/);assert.equal(cfg.volume,30);
 ids.tab1.onclick();ids.ssid.value='home';ids.wifiPass.value='';await ids.network.onsubmit(event);
 assert.equal(calls.at(-1).path,'/api/wifi');
 await login();token='expired';await ids.refresh.onclick();assert(ids.app.hidden&&!ids.gate.hidden);
 assert.equal(store['yee-session'],undefined);
 await login();await ids.factory.onclick();
 assert.equal(calls.at(-1).path,'/api/factory-reset');
 assert(ids.app.hidden&&!ids.gate.hidden);assert.equal(store['yee-session'],undefined);
 const restored='restore-token',store2={'yee-session':restored},calls2=[],loc2={hash:'#view-network',pathname:'/',search:''};
 const ids2=Object.fromEntries([...html.matchAll(/\bid="(\w+)"/g)].map(m=>[m[1],element()]));
 const ctx2={document:{getElementById:id=>ids2[id],createElement:element,addEventListener:()=>{}},
  window:{addEventListener:()=>{}},location:loc2,history:{replaceState:(state,title,url)=>{const i=url.indexOf('#');loc2.hash=i>=0?url.slice(i):''}},
  Option:class{constructor(text,value){this.text=text;this.value=value}},setTimeout:(fn,ms)=>ms,clearTimeout:()=>{},
  AbortController,confirm:()=>true,
  sessionStorage:{getItem:key=>store2[key]??null,setItem:(key,value)=>{store2[key]=String(value)},removeItem:key=>{delete store2[key]}},
  fetch:async(path,request)=>{
   calls2.push({path,...request});
   const ok=request.headers['X-Yee-Session']===restored;
   return {status:ok?200:401,ok,json:async()=>ok?{...status}:{error:'登录已失效'}};
  }};
 vm.runInNewContext(html.split('<script>')[1].split('</script>')[0],ctx2);
 await new Promise(setImmediate);
 assert.equal(calls2.length,1);assert.equal(calls2[0].path,'/api/status');
 assert.equal(calls2[0].headers['X-Yee-Session'],restored);
 assert.equal(ids2.gate.hidden,true);assert.equal(ids2.app.hidden,false);
 assert.equal(ids2.title.textContent,'网络配置');assert.equal(loc2.hash,'#view-network');
 const pStatus={provisioning:true,can_net:true,can_service:false,service:false,online:false,audio:false,
  volume:35,ip:'192.168.4.1',ssid:'',board:'Xmini-C3',check:'untested',phase:'READY',uptime_s:60};
 const storeP={},locP={hash:'',pathname:'/',search:''},callsP=[];
 const idsP=Object.fromEntries([...html.matchAll(/\bid="(\w+)"/g)].map(m=>[m[1],element()]));
 const ctxP={document:{getElementById:id=>idsP[id],createElement:element,addEventListener:()=>{}},
  window:{addEventListener:()=>{}},location:locP,history:{replaceState:(state,title,url)=>{const i=url.indexOf('#');locP.hash=i>=0?url.slice(i):''}},
  Option:class{constructor(text,value){this.text=text;this.value=value}},setTimeout:()=>0,clearTimeout:()=>{},
  AbortController,confirm:()=>true,
  sessionStorage:{getItem:()=>null,setItem:(key,value)=>{storeP[key]=String(value)},removeItem:key=>{delete storeP[key]}},
  fetch:async(path,request)=>{
   callsP.push({path,...request});
   if(path==='/api/portal')return {status:200,ok:true,json:async()=>({provisioning:true})};
   if(path==='/api/status')return {status:200,ok:true,json:async()=>({...pStatus})};
   if(path==='/api/networks')return {status:200,ok:true,json:async()=>[{ssid:'home',rssi:-40}]};
   if(path==='/api/wifi')return {status:202,ok:true,json:async()=>({pending:true})};
   return {status:403,ok:false,json:async()=>({error:'当前不在配网模式'})};
  }};
 vm.runInNewContext(html.split('<script>')[1].split('</script>')[0],ctxP);
 await new Promise(setImmediate);
 assert.equal(callsP[0].path,'/api/portal');assert.equal(callsP[1].path,'/api/status');
 assert.equal(idsP.gate.hidden,true);assert.equal(idsP.app.hidden,false);
 assert.equal(idsP.app.className,'portal');assert.equal(idsP.tabs.hidden,true);assert.equal(idsP.logout.hidden,true);
 assert.equal(idsP.title.textContent,'首次配网');assert.equal(locP.hash,'#view-network');
 idsP.ssid.value='home';idsP.wifiPass.value='12345678';await idsP.network.onsubmit(event);
 assert.equal(callsP.at(-1).path,'/api/wifi');assert.match(idsP.message.textContent,/已保存/);
 assert.equal(idsP.app.hidden,false);
 console.log('PASS web: login, expiry, factory reset, menu anchors, first-run provisioning, AP/LAN Wi-Fi, status poll, probe, AI patch and conflict');
})().catch(e=>{console.error(e);process.exitCode=1});
