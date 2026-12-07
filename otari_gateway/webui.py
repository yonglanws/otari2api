"""Embedded single-page dashboard (no build step, no external assets)."""

INDEX_HTML = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Otari 聚合网关</title>
<style>
:root{--bg:#080b12;--bg2:#0d1220;--panel:rgba(22,28,44,.72);--line:rgba(120,150,220,.14);
--txt:#e8edf7;--dim:#8794ad;--ok:#34d399;--warn:#fbbf24;--err:#f87171;--acc:#60a5fa;
--acc2:#a78bfa;--glass:blur(14px)}
*{box-sizing:border-box}
html,body{height:100%}
body{margin:0;color:var(--txt);font:14px/1.55 -apple-system,"Segoe UI",Roboto,"Noto Sans SC",sans-serif;
background:radial-gradient(1200px 600px at 15% -10%,#13224a 0%,transparent 60%),
radial-gradient(900px 500px at 90% 0%,#2a1450 0%,transparent 55%),var(--bg);
background-attachment:fixed}
header{position:sticky;top:0;z-index:5;display:flex;align-items:center;gap:12px;
padding:14px 26px;border-bottom:1px solid var(--line);
background:rgba(8,11,18,.72);backdrop-filter:var(--glass)}
.logo{width:26px;height:26px;border-radius:8px;
background:linear-gradient(135deg,var(--acc),var(--acc2));display:grid;place-items:center;
font-weight:800;font-size:13px;color:#0b1020}
header h1{font-size:16px;margin:0;font-weight:650;letter-spacing:.3px}
.dot{width:8px;height:8px;border-radius:50%;background:var(--ok);
box-shadow:0 0 10px var(--ok);animation:pulse 2.4s infinite}
@keyframes pulse{50%{opacity:.45}}
.meta{margin-left:auto;color:var(--dim);font-size:12px}
main{max-width:1220px;margin:0 auto;padding:22px 26px 60px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(165px,1fr));gap:14px;margin-bottom:18px}
.card{position:relative;background:var(--panel);border:1px solid var(--line);border-radius:14px;
padding:15px 16px;backdrop-filter:var(--glass);overflow:hidden;transition:.2s}
.card:hover{transform:translateY(-2px);border-color:rgba(120,150,220,.3)}
.card .ico{position:absolute;right:12px;top:12px;opacity:.5}
.card .k{color:var(--dim);font-size:12px;margin-bottom:6px}
.card .v{font-size:24px;font-weight:700;letter-spacing:.5px}
.card .v small{font-size:12px;color:var(--dim);font-weight:400;margin-left:4px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:14px;
margin-bottom:18px;backdrop-filter:var(--glass);overflow:hidden}
.panel h2{display:flex;align-items:center;flex-wrap:wrap;gap:8px;font-size:13.5px;margin:0;
padding:13px 18px;border-bottom:1px solid var(--line);font-weight:600;color:#cdd8ee}
.panel h2 .sub{color:var(--dim);font-weight:400;font-size:12px;margin-left:auto}
.panel .body{padding:16px 18px}
.scroll{max-height:420px;overflow:auto}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:9px 12px;border-bottom:1px solid rgba(120,150,220,.08);white-space:nowrap}
th{color:var(--dim);font-weight:500;font-size:11.5px;text-transform:uppercase;letter-spacing:.6px}
tbody tr{transition:.15s}
tbody tr:hover td{background:rgba(96,165,250,.05)}
.badge{display:inline-flex;align-items:center;gap:5px;padding:2px 9px;border-radius:99px;
font-size:11px;border:1px solid}
.badge::before{content:"";width:5px;height:5px;border-radius:50%;background:currentColor}
.b-ok{color:var(--ok);border-color:rgba(52,211,153,.4);background:rgba(52,211,153,.08)}
.b-cool{color:var(--warn);border-color:rgba(251,191,36,.4);background:rgba(251,191,36,.08)}
.b-deg{color:#fb923c;border-color:rgba(251,146,60,.4);background:rgba(251,146,60,.08)}
.b-dis{color:var(--err);border-color:rgba(248,113,113,.4);background:rgba(248,113,113,.08)}
.mono{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:12px;color:#b9c6e2}
.bar{height:4px;border-radius:99px;background:rgba(120,150,220,.12);overflow:hidden;width:86px}
.bar i{display:block;height:100%;border-radius:99px;
background:linear-gradient(90deg,var(--ok),#22d3ee)}
button{background:rgba(96,165,250,.1);color:#cfe0ff;border:1px solid rgba(96,165,250,.35);
border-radius:9px;padding:7px 15px;cursor:pointer;font-size:13px;transition:.18s}
button:hover{background:rgba(96,165,250,.2);border-color:var(--acc);box-shadow:0 0 14px rgba(96,165,250,.25)}
button.primary{background:linear-gradient(135deg,#2563eb,#7c3aed);border:none;color:#fff;font-weight:600}
button.primary:hover{filter:brightness(1.12);box-shadow:0 0 18px rgba(124,58,237,.45)}
input,select,textarea{background:rgba(8,11,18,.7);border:1px solid var(--line);border-radius:9px;
color:var(--txt);padding:9px 12px;font-size:13px;width:100%;outline:none;transition:.18s}
input:focus,select:focus,textarea:focus{border-color:var(--acc);box-shadow:0 0 0 3px rgba(96,165,250,.12)}
.row{display:flex;gap:10px;margin-bottom:10px;flex-wrap:wrap}
.row>*{flex:1;min-width:130px}
.chat{display:flex;flex-direction:column;gap:10px;min-height:120px;max-height:340px;overflow:auto;
padding:4px 2px}
.msg{max-width:82%;padding:10px 14px;border-radius:14px;font-size:13.5px;line-height:1.6;
white-space:pre-wrap;word-break:break-word}
.msg.u{align-self:flex-end;background:linear-gradient(135deg,#1d4ed8,#6d28d9);border-bottom-right-radius:4px}
.msg.a{align-self:flex-start;background:rgba(120,150,220,.1);border:1px solid var(--line);
border-bottom-left-radius:4px}
.msg.sys{align-self:center;color:var(--dim);font-size:12px;background:none}
.dim{color:var(--dim)}
.spark{width:100%;height:56px;display:block}
#login{position:fixed;inset:0;background:rgba(5,8,14,.85);backdrop-filter:blur(8px);
display:flex;align-items:center;justify-content:center;z-index:9}
#login .box{background:var(--panel);border:1px solid var(--line);border-radius:18px;
padding:30px;width:320px;backdrop-filter:var(--glass);box-shadow:0 30px 80px rgba(0,0,0,.5)}
#login h3{margin:0 0 6px;font-size:17px}
#login p{margin:0 0 16px;color:var(--dim);font-size:12.5px}
#search{width:170px;padding:5px 10px;font-size:12px}
.modal{position:fixed;inset:0;background:rgba(5,8,14,.8);backdrop-filter:blur(8px);
display:flex;align-items:center;justify-content:center;z-index:20}
.modal-box{background:var(--panel);border:1px solid var(--line);border-radius:16px;
padding:22px;width:min(560px,92vw);max-height:90vh;overflow:auto;backdrop-filter:var(--glass);
box-shadow:0 30px 80px rgba(0,0,0,.5)}
.modal-box h3{margin:0 0 14px;font-size:16px}
.modal-box label{display:block;color:var(--dim);font-size:12px;margin:10px 0 5px}
.tabs{display:flex;gap:8px;margin-bottom:12px}
.tab{background:none;border:1px solid var(--line);color:var(--dim);padding:5px 14px;
border-radius:8px;font-size:12.5px}
.tab.active{background:rgba(96,165,250,.15);border-color:rgba(96,165,250,.5);color:#cfe0ff}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.actions{display:flex;justify-content:flex-end;gap:10px;margin-top:16px}
.err{color:var(--err);font-size:12px;min-height:16px;margin-top:8px}
.hint{color:var(--dim);font-size:12px;margin:0 0 8px}
.toast{position:fixed;right:22px;bottom:22px;padding:10px 16px;border-radius:10px;
background:rgba(22,28,44,.95);border:1px solid var(--line);color:var(--txt);font-size:13px;
opacity:0;transform:translateY(8px);transition:.2s;z-index:30;pointer-events:none;max-width:80vw}
.toast.show{opacity:1;transform:none}
.toast.ok{border-color:rgba(52,211,153,.5);color:var(--ok)}
.toast.err{border-color:rgba(248,113,113,.5);color:var(--err)}
@media(max-width:640px){header{padding:12px 14px}main{padding:16px 14px 40px}
.grid2{grid-template-columns:1fr}}
::-webkit-scrollbar{width:9px;height:9px}
::-webkit-scrollbar-thumb{background:rgba(120,150,220,.2);border-radius:99px}
::-webkit-scrollbar-track{background:transparent}
</style></head><body>

<div id="login"><div class="box">
<h3>Otari 聚合网关</h3><p>输入管理密码进入控制台</p>
<input id="pw" type="password" placeholder="管理密码" style="margin-bottom:12px">
<button class="primary" style="width:100%" onclick="login()">进入</button>
<div id="lerr" style="color:var(--err);font-size:12px;margin-top:8px;height:14px"></div>
</div></div>

<header>
<span class="logo">O</span><h1>Otari 聚合网关</h1><span class="dot" id="health"></span>
<span class="meta" id="sub">连接中…</span>
</header>
<main>
<div class="cards">
<div class="card"><svg class="ico" width="18" height="18" fill="none" stroke="#60a5fa" stroke-width="1.7" viewBox="0 0 24 24"><circle cx="9" cy="8" r="3.4"/><path d="M2.8 20c.8-3.4 3.2-5 6.2-5s5.4 1.6 6.2 5"/><circle cx="17.5" cy="9.5" r="2.6"/><path d="M15.5 15.5c2.8.2 4.8 1.7 5.6 4.5"/></svg>
<div class="k">账号总数</div><div class="v" id="c_total">-</div></div>
<div class="card"><svg class="ico" width="18" height="18" fill="none" stroke="#34d399" stroke-width="1.7" viewBox="0 0 24 24"><path d="M12 3v3M12 18v3M3 12h3M18 12h3"/><circle cx="12" cy="12" r="4.2"/></svg>
<div class="k">可用 Key</div><div class="v" id="c_avail" style="color:var(--ok)">-</div></div>
<div class="card"><svg class="ico" width="18" height="18" fill="none" stroke="#fbbf24" stroke-width="1.7" viewBox="0 0 24 24"><path d="M12 8v5l3 2"/><circle cx="12" cy="12" r="8.4"/></svg>
<div class="k">冷却 / 熔断 / 禁用</div><div class="v" id="c_cool" style="color:var(--warn)">-</div></div>
<div class="card"><svg class="ico" width="18" height="18" fill="none" stroke="#a78bfa" stroke-width="1.7" viewBox="0 0 24 24"><rect x="3" y="6" width="18" height="13" rx="2.5"/><path d="M3 10h18M7 15h4"/></svg>
<div class="k">总余额 (USD)</div><div class="v" id="c_bal">-</div></div>
<div class="card"><svg class="ico" width="18" height="18" fill="none" stroke="#22d3ee" stroke-width="1.7" viewBox="0 0 24 24"><path d="M4 17l4-6 3.5 3L16 8l4 5"/><path d="M4 20h16"/></svg>
<div class="k">请求总数</div><div class="v" id="c_req">-</div></div>
<div class="card"><svg class="ico" width="18" height="18" fill="none" stroke="#f87171" stroke-width="1.7" viewBox="0 0 24 24"><path d="M12 8v5"/><circle cx="12" cy="16.5" r=".8" fill="#f87171"/><path d="M10.3 4.3 2.8 17.6A2 2 0 0 0 4.5 20.6h15a2 2 0 0 0 1.7-3L13.7 4.3a2 2 0 0 0-3.4 0Z"/></svg>
<div class="k">错误数</div><div class="v" id="c_err" style="color:var(--err)">-</div></div>
</div>

<div class="panel"><h2>请求趋势<span class="sub">最近 60 分钟</span></h2>
<div class="body" style="padding:8px 14px"><svg class="spark" id="spark" preserveAspectRatio="none"></svg></div></div>

<div class="panel"><h2>Key 池<span class="sub" id="pool_sub"></span>
<input id="search" placeholder="搜索邮箱 / Key / 状态" oninput="renderPool()">
<select id="strategy" style="width:auto;margin-left:12px;padding:4px 10px;font-size:12px"
 onchange="setStrategy()">
<option value="weighted">加权抽签</option>
<option value="round_robin">轮询</option>
<option value="sequential">顺序耗尽</option>
</select>
<button style="margin-left:8px;padding:4px 12px;font-size:12px" onclick="refreshBalances()">刷新余额</button>
<button class="primary" style="margin-left:8px;padding:4px 12px;font-size:12px"
 onclick="openAddAccount()">添加账号</button></h2>
<div class="scroll"><table><thead><tr><th>#</th><th>邮箱</th><th>Key</th><th>余额</th><th>状态</th>
<th>并发</th><th>权重</th><th>请求</th><th>错误</th><th>最后使用</th></tr></thead>
<tbody id="pool"></tbody></table></div></div>

<div class="panel"><h2>在线测试<span class="sub">会话粘性已启用，同一会话固定同一账号</span></h2>
<div class="body">
<div class="row"><select id="t_model"></select>
<input id="t_conv" placeholder="conversation id（可选，测试粘性用）" style="max-width:260px"></div>
<div class="chat" id="chat"><div class="msg sys">输入消息开始测试</div></div>
<div class="row" style="margin-top:10px"><textarea id="t_prompt" rows="2" placeholder="输入消息，Enter 发送">用一句话介绍你自己</textarea></div>
<div class="row" style="justify-content:flex-end;margin-bottom:0">
<button class="primary" onclick="testChat()">发送</button></div>
</div></div>

<div class="panel"><h2>请求日志<span class="sub">最近 80 条</span></h2>
<div class="scroll" style="max-height:300px"><table><thead><tr><th>时间</th><th>模型</th>
<th>Key</th><th>状态</th><th>耗时</th></tr></thead><tbody id="log"></tbody></table></div></div>
</main>

<div id="addModal" class="modal" style="display:none">
<div class="modal-box">
<h3>添加账号</h3>
<div class="tabs">
<button id="tabSingle" class="tab active" onclick="switchTab('single')">单个添加</button>
<button id="tabBulk" class="tab" onclick="switchTab('bulk')">批量导入</button>
</div>
<div id="singlePane">
<label>API Key *</label>
<input id="a_key" placeholder="otk_..." autocomplete="off">
<div class="grid2">
<div><label>邮箱</label><input id="a_email" placeholder="可选" autocomplete="off"></div>
<div><label>密码</label><input id="a_password" type="password"
 placeholder="可选，用于刷新余额" autocomplete="new-password"></div>
</div>
<label>余额</label>
<input id="a_balance" type="number" step="0.0001" min="0" placeholder="可选，默认 0">
<div id="a_err" class="err"></div>
<div class="actions"><button onclick="closeAddAccount()">取消</button>
<button class="primary" onclick="submitAccount()">添加</button></div>
</div>
<div id="bulkPane" style="display:none">
<p class="hint">每行一个 JSON 对象，空行忽略。例如：
<code>{"api_key":"otk_...","email":"a@x.com","password":"...","balance":0}</code></p>
<textarea id="a_lines" rows="9"
 placeholder='{"api_key":"otk_...","email":"a@x.com","password":"...","balance":0}'></textarea>
<div id="b_err" class="err"></div>
<div class="actions"><button onclick="closeAddAccount()">取消</button>
<button class="primary" onclick="submitBulk()">导入</button></div>
</div>
</div></div>
<div id="toast" class="toast"></div>

<script>
let GW=sessionStorage.getItem('gw_token')||'';
let lastStats=null;
function hdr(extra){return Object.assign({'Content-Type':'application/json','Authorization':'Bearer '+GW},extra||{});}
function esc(v){return String(v===undefined||v===null?'':v).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
async function login(){
  const pw=document.getElementById('pw').value;
  const r=await fetch('/admin/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:pw})});
  if(r.ok){GW=pw;sessionStorage.setItem('gw_token',pw);document.getElementById('login').style.display='none';tick();loadModels();}
  else document.getElementById('lerr').textContent='密码错误';
}
function showLogin(){GW='';sessionStorage.removeItem('gw_token');document.getElementById('login').style.display='flex';}
document.getElementById('pw').addEventListener('keydown',e=>{if(e.key==='Enter')login();});
function fmtTs(t){if(!t)return '-';const d=new Date(t*1000);return d.toLocaleTimeString('zh-CN',{hour12:false});}
const badgeMap={ok:'b-ok',cooling:'b-cool',degraded:'b-deg',breaker:'b-dis',disabled:'b-dis'};
const labelMap={ok:'正常',cooling:'冷却',degraded:'降级',breaker:'熔断',disabled:'禁用'};
function spark(data){
  const svg=document.getElementById('spark');const W=svg.clientWidth||800,H=56;
  const max=Math.max(1,...data);const n=data.length;
  let pts=[];
  for(let i=0;i<n;i++){const x=(i/(n-1))*W;const y=H-4-(data[i]/max)*(H-10);pts.push(x.toFixed(1)+','+y.toFixed(1));}
  svg.setAttribute('viewBox','0 0 '+W+' '+H);
  svg.innerHTML='<defs><linearGradient id="g" x1="0" y1="0" x2="0" y2="1">'
    +'<stop offset="0" stop-color="#60a5fa" stop-opacity=".35"/><stop offset="1" stop-color="#60a5fa" stop-opacity="0"/></linearGradient></defs>'
    +'<polygon points="0,'+H+' '+pts.join(' ')+' '+W+','+H+'" fill="url(#g)"/>'
    +'<polyline points="'+pts.join(' ')+'" fill="none" stroke="#60a5fa" stroke-width="1.8" stroke-linejoin="round"/>';
}
async function tick(){
  try{
    const r=await fetch('/admin/stats',{headers:hdr()});
    if(r.status===401){showLogin();return;}
    if(!r.ok)throw 0;
    const d=await r.json();
    document.getElementById('health').style.background='var(--ok)';
    document.getElementById('c_total').textContent=d.pool.total;
    document.getElementById('c_avail').textContent=d.pool.ok;
    document.getElementById('c_cool').textContent=d.pool.cooling+' / '+d.pool.breaker+' / '+d.pool.disabled;
    document.getElementById('c_bal').textContent=d.pool.balance_total.toFixed(2);
    document.getElementById('c_req').textContent=d.stats.total_reqs;
    document.getElementById('c_err').textContent=d.stats.total_errs;
    document.getElementById('pool_sub').textContent='并发 '+d.pool.in_flight+' · 粘性 '+d.pool.binds
      +(d.pool.proxies?(' · 代理 '+d.pool.proxies+(d.pool.proxy_cooling?'（冷却'+d.pool.proxy_cooling+'）':'')):'');
    const sel=document.getElementById('strategy');
    if(sel && document.activeElement!==sel) sel.value=d.pool.strategy;
    const up=d.stats.uptime_s;
    document.getElementById('sub').textContent='运行 '+Math.floor(up/3600)+'h'+Math.floor(up%3600/60)+'m · 更新于 '+new Date().toLocaleTimeString('zh-CN',{hour12:false});
    lastStats=d;
    renderPool();
    renderLog(d.log||[]);
    spark(d.series||[]);
  }catch(e){document.getElementById('health').style.background='var(--err)';}
}
function renderPool(){
  if(!lastStats)return;
  const q=(document.getElementById('search').value||'').trim().toLowerCase();
  const rows=(lastStats.rows||[]).filter(r=>{
    if(!q)return true;
    return [r.email,r.key,r.status,labelMap[r.status]||''].join(' ').toLowerCase().includes(q);
  });
  const tbody=document.getElementById('pool');
  if(!rows.length){
    tbody.innerHTML='<tr><td colspan="10" class="dim" style="text-align:center;padding:26px">'
      +(q?'没有匹配的账号':'暂无账号，点击右上角「添加账号」')+'</td></tr>';
    return;
  }
  tbody.innerHTML=rows.map((r,i)=>{
    const bal=parseFloat(r.balance||0);const pct=Math.min(100,bal/2*100);
    return `<tr><td class="dim">${i+1}</td><td>${esc(r.email||'-')}</td>
    <td class="mono">${esc(r.key)}</td>
    <td><div style="display:flex;align-items:center;gap:8px">$${bal.toFixed(4)}
    <div class="bar"><i style="width:${pct}%"></i></div></div></td>
    <td><span class="badge ${badgeMap[r.status]||'b-ok'}">${labelMap[r.status]||esc(r.status)}</span></td>
    <td>${r.in_flight||0}</td><td class="mono">${r.weight??'-'}</td>
    <td>${r.reqs}</td><td>${r.errs}</td>
    <td class="dim">${fmtTs(r.last_used)}</td></tr>`;}).join('');
}
function renderLog(log){
  document.getElementById('log').innerHTML=log.map(e=>`<tr>
    <td class="dim">${fmtTs(e.ts)}</td><td>${esc(e.model||'-')}</td>
    <td class="mono">${esc((e.key||'').slice(0,16))}…</td>
    <td style="color:${e.status===200?'var(--ok)':'var(--err)'}">${e.status}</td>
    <td class="dim">${e.ms?e.ms+'ms':'-'}</td></tr>`).join('');
}
let toastTimer=null;
function toast(msg,ok=true){
  const el=document.getElementById('toast');
  el.textContent=msg;
  el.className='toast show '+(ok?'ok':'err');
  clearTimeout(toastTimer);
  toastTimer=setTimeout(()=>{el.className='toast';},3500);
}
function openAddAccount(){
  document.getElementById('addModal').style.display='flex';
  document.getElementById('a_err').textContent='';
  document.getElementById('b_err').textContent='';
  switchTab('single');
  setTimeout(()=>document.getElementById('a_key').focus(),50);
}
function closeAddAccount(){document.getElementById('addModal').style.display='none';}
function switchTab(which){
  const single=which==='single';
  document.getElementById('tabSingle').classList.toggle('active',single);
  document.getElementById('tabBulk').classList.toggle('active',!single);
  document.getElementById('singlePane').style.display=single?'block':'none';
  document.getElementById('bulkPane').style.display=single?'none':'block';
}
async function submitAccount(){
  const err=document.getElementById('a_err');
  const key=document.getElementById('a_key').value.trim();
  const email=document.getElementById('a_email').value.trim();
  const password=document.getElementById('a_password').value;
  const balance=document.getElementById('a_balance').value;
  if(!key){err.textContent='API Key 不能为空';return;}
  const payload={api_key:key};
  if(email)payload.email=email;
  if(password)payload.password=password;
  if(balance!==''){
    const num=Number(balance);
    if(!Number.isFinite(num)){err.textContent='余额必须是数字';return;}
    payload.balance=num;
  }
  err.textContent='';
  let r;
  try{
    r=await fetch('/admin/accounts',{method:'POST',headers:hdr(),body:JSON.stringify(payload)});
  }catch(e){err.textContent='网络错误，请重试';return;}
  const d=await r.json().catch(()=>({}));
  if(r.ok&&d.added){
    toast('已添加账号');
    closeAddAccount();
    document.getElementById('a_key').value='';
    document.getElementById('a_email').value='';
    document.getElementById('a_password').value='';
    document.getElementById('a_balance').value='';
    tick();
    return;
  }
  const msg=(d.errors&&d.errors[0]&&d.errors[0].error)
    ||(d.error&&d.error.message)
    ||(d.skipped?'API Key 已存在':'添加失败');
  err.textContent=msg;
}
async function submitBulk(){
  const err=document.getElementById('b_err');
  const raw=document.getElementById('a_lines').value;
  const accounts=[];const bad=[];
  raw.split(/\r?\n/).forEach((line,i)=>{
    const s=line.trim();if(!s)return;
    try{
      const obj=JSON.parse(s);
      if(!obj||typeof obj!=='object'||Array.isArray(obj))throw 0;
      accounts.push(obj);
    }catch(e){bad.push('第 '+(i+1)+' 行不是合法 JSON');}
  });
  if(bad.length){err.textContent=bad.slice(0,3).join('；');return;}
  if(!accounts.length){err.textContent='没有可导入的账号';return;}
  err.textContent='';
  let r;
  try{
    r=await fetch('/admin/accounts',{method:'POST',headers:hdr(),body:JSON.stringify({accounts})});
  }catch(e){err.textContent='网络错误，请重试';return;}
  const d=await r.json().catch(()=>({}));
  if(!r.ok){err.textContent=(d.error&&d.error.message)||'导入失败';return;}
  const parts=[];
  if(d.added)parts.push('添加 '+d.added+' 个');
  if(d.skipped)parts.push('跳过重复 '+d.skipped+' 个');
  if(d.errors&&d.errors.length)parts.push('失败 '+d.errors.length+' 个');
  toast(parts.join('，')||'没有变化',!(d.errors&&d.errors.length));
  if(d.errors&&d.errors.length){
    err.textContent=d.errors.slice(0,5).map(e=>{
      const where=(e.index===null||e.index===undefined)?'文件':'第 '+(e.index+1)+' 条';
      return where+'：'+e.error;
    }).join('；');
  }
  if(d.added){
    tick();
    if(!(d.errors&&d.errors.length)){closeAddAccount();document.getElementById('a_lines').value='';}
  }
}
document.addEventListener('keydown',e=>{if(e.key==='Escape')closeAddAccount();});
setInterval(()=>{if(GW)tick();},5000);
window.addEventListener('resize',()=>{if(GW)tick();});
async function loadModels(){
  try{
    const r=await fetch('/v1/models',{headers:hdr()});
    if(!r.ok)return;
    const d=await r.json();
    const ids=(d.data||[]).map(m=>m.id);
    const prefer=['google/gemini-2.5-flash','mistralai/mistral-small-latest','alibaba/qwen3-30b-a3b'];
    const list=[...new Set([...prefer.filter(p=>ids.includes(p)),...ids])].slice(0,200);
    document.getElementById('t_model').innerHTML=list.map(id=>'<option>'+esc(id)+'</option>').join('');
  }catch(e){}
}
function addMsg(cls,text){
  const c=document.getElementById('chat');
  const div=document.createElement('div');
  div.className='msg '+cls;div.textContent=text;
  c.appendChild(div);c.scrollTop=c.scrollHeight;return div;
}
async function testChat(){
  const model=document.getElementById('t_model').value;
  const prompt=document.getElementById('t_prompt').value.trim();
  const conv=document.getElementById('t_conv').value.trim();
  if(!prompt)return;
  addMsg('u',prompt);
  const ai=addMsg('a','…');
  const t0=Date.now();
  const headers=hdr(conv?{'X-Conversation-ID':conv}:{});
  try{
    const r=await fetch('/v1/chat/completions',{method:'POST',headers,
      body:JSON.stringify({model,messages:[{role:'user',content:prompt}],max_tokens:512})});
    const d=await r.json();
    const txt=(d.choices&&d.choices[0]&&d.choices[0].message&&d.choices[0].message.content)
      ||d.error&&JSON.stringify(d.error)||JSON.stringify(d,null,1);
    ai.textContent=txt+'\n\n['+(Date.now()-t0)+'ms · HTTP '+r.status+']';
  }catch(e){ai.textContent='失败: '+e;}
}
async function setStrategy(){
  const st=document.getElementById('strategy').value;
  let r;
  try{
    r=await fetch('/admin/strategy',{method:'POST',headers:hdr(),body:JSON.stringify({strategy:st})});
  }catch(e){toast('切换策略失败',false);return;}
  if(!r.ok){toast('切换策略失败',false);return;}
  toast('策略已切换');
  tick();
}
async function refreshBalances(){
  let r;
  try{
    r=await fetch('/admin/refresh-balance',{method:'POST',headers:hdr()});
  }catch(e){toast('刷新余额失败',false);return;}
  if(!r.ok){toast('刷新余额失败',false);return;}
  const d=await r.json().catch(()=>({}));
  toast(d.started?'已开始刷新余额':'已有刷新任务在运行');
  setTimeout(tick,1500);
}
if(GW){document.getElementById('login').style.display='none';tick();loadModels();}
</script></body></html>
"""
