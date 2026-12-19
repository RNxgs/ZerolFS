// @ts-nocheck
// 由 2.3.0 一起看页面脚本迁入（Vue 3 工程内模块）：移除内联事件，改由根节点委托调用。
export function initWatchLegacy() {
var W=window.WR||{};
var v=document.getElementById('v');
var hls=null, cid=null, st=null, lastVer=-1, lastPver=-1, lastCv=0;
// 上一次收到的状态锚点时间（服务端 wall）：它一变就说明锚点被重设过
var lastWall=null;
var isHost=false, drag=false, dragT=0, entering=false, ended=false, joined=false;
var SEG=2, lastGen=0, epSig='', subGen=0;
// 这一路转码是从源的第几秒开始转的（房主拖到没转好的地方时服务端会重建一路，
// 新的一路从目标前 2 秒起转，<video> 的 currentTime 又从 0 算起）。
// 所以：绝对位置 = currentTime + off，currentTime = 绝对位置 - off。
var off=(typeof W.start==='number')?W.start:0;
// 片头倒计时
var cdInt=null, cdUntil=0;
// 状态同步：优先 SSE，连不上退回长轮询
var es=null, esOpened=false, esFails=0, syncStarted=false, esRetryT=null;
// 服务端认下来的名字（房主就是署名，观众是填的昵称）；断线重连时要带回去，
// 不然在服务端眼里是个没名字的陌生人，只能显示成「访客N」
var myName='';
// 这台设备的身份（32 位 hex）：昵称、头像、配色都挂在它下面，换房间也认得。
// 存两处：localStorage（主）+ cookie（1 年，兜底）。只存 localStorage 的话，
// 用户一「清除浏览数据」（哪怕只清了本地存储）身份就没了，昵称头像全丢。
function ckGet(k){
  try{
    var m=document.cookie.match(new RegExp('(?:^|; )'+k+'=([^;]*)'));
    return m?decodeURIComponent(m[1]):'';
  }catch(e){ return ''; }
}
function ckSet(k,v){
  try{ document.cookie=k+'='+encodeURIComponent(v)+';path=/;max-age=31536000;samesite=lax'; }catch(e){}
}
function devId(lsKey){
  try{
    var v=localStorage.getItem(lsKey)||ckGet(lsKey);
    if(!/^[0-9a-f]{32}$/.test(v||'')){
      var a=new Uint8Array(16);
      (window.crypto||window.msCrypto).getRandomValues(a);
      v=Array.prototype.map.call(a,function(b){
        return ('0'+b.toString(16)).slice(-2);
      }).join('');
    }
    try{ localStorage.setItem(lsKey,v); }catch(e){}
    ckSet(lsKey,v);
    return v;
  }catch(e){ return ckGet(lsKey)||''; }
}
var VID=devId('fs_vid');
// 设备私钥：资料/头像写入时要它。和 VID 分开存——VID 会广播出去，这个不会。
var VKEY=devId('fs_vkey');

function $(id){return document.getElementById(id);}
function sleep(ms){return new Promise(function(r){setTimeout(r,ms);});}
function toAbs(local){ return (local||0)+off; }
function toLocal(abs){ var t=(abs||0)-off; return t>0?t:0; }
// 播放头换算一律以「本地收到 state 的时刻」为基准（见 onState 里的 lw）。
// 以前拿 state.wall 当「服务端现在几点」来估时钟，可那个字段是「上次开播/拖动的
// 锚点时间」，估着估着目标位置就冻在锚点上，画面每隔几秒往回跳一次。
function pad(n){return n<10?'0'+n:''+n;}
function fmt(s){
  s=Math.max(0,Math.floor(s||0));
  var h=Math.floor(s/3600), m=Math.floor(s%3600/60), x=s%60;
  return h? h+':'+pad(m)+':'+pad(x) : m+':'+pad(x);
}
// 步长文案：5 / 7.5（别显示成 5.0）
function fmtStep(s){
  s=+s||5;
  return (Math.abs(s*10-Math.round(s)*10)>0.5)?s.toFixed(1):String(Math.round(s));
}
var _ht=null, _playWarnT=0;
// 自己刚按过暂停的时刻：这之后两秒内别自动续播，否则会和手上的操作抢
var userPauseAt=0;
function hint(msg){
  var el=$('hint');
  if(!el) return;
  el.textContent=msg||'';
  el.style.display=msg?'block':'none';
  if(_ht) clearTimeout(_ht);
  if(msg){
    _ht=setTimeout(function(){el.style.display='none';},5000);
    // 提示挂在控制条里，而全屏时控制条会自动淡出——淡出状态下弹出的
    // 「正在定位…」「这段还没转好」等于没弹，先把控制条叫回来
    ctlShow();
  }
}
function hkey(){
  var h=location.hash||'';
  return h.indexOf('#h=')===0?h.slice(3):'';
}
// 观众昵称：存 localStorage，填过一次以后刷新/重进都不再弹。
// 只在「非房主」时调用——房主就是 owner，不用填。
function wUiPrompt(message, value){
  return new Promise(function(resolve){
    var old = document.getElementById('zfs-wdlg');
    if(old) old.remove();
    var mask = document.createElement('div');
    mask.id = 'zfs-wdlg';
    mask.className = 'zfs-dlg-mask';
    var box = document.createElement('div');
    box.className = 'zfs-dlg';
    box.setAttribute('role', 'dialog');
    box.setAttribute('aria-modal', 'true');
    var h = document.createElement('h3');
    h.textContent = '一起看';
    var msg = document.createElement('div');
    msg.className = 'zfs-dlg-msg';
    msg.textContent = String(message || '');
    var inp = document.createElement('input');
    inp.className = 'zfs-dlg-in';
    inp.type = 'text';
    inp.maxLength = 16;
    inp.value = value == null ? '' : String(value);
    var acts = document.createElement('div');
    acts.className = 'zfs-dlg-acts';
    var okb = document.createElement('button');
    okb.type = 'button';
    okb.className = 'btn';
    okb.textContent = '进入房间';
    var done = false;
    function finish(val){
      if(done) return;
      done = true;
      document.removeEventListener('keydown', onKey, true);
      try{ mask.remove(); }catch(e){}
      resolve(val);
    }
    function onKey(e){
      if(e.key === 'Escape'){ e.preventDefault(); e.stopPropagation(); finish(''); }
      else if(e.key === 'Enter' && document.activeElement === inp){
        e.preventDefault(); e.stopPropagation(); finish(inp.value);
      }
    }
    okb.addEventListener('click', function(){ finish(inp.value); });
    box.appendChild(h); box.appendChild(msg); box.appendChild(inp); box.appendChild(acts);
    acts.appendChild(okb);
    mask.appendChild(box);
    document.addEventListener('keydown', onKey, true);
    document.body.appendChild(mask);
    setTimeout(function(){ try{ inp.focus(); }catch(e){} }, 20);
  });
}
async function nick(){
  var k='fs_nick';
  try{
    var old=localStorage.getItem(k);
    if(old&&old.trim()) return old.trim().slice(0,16);
  }catch(e){}
  var n='';
  try{ n=(await wUiPrompt('给自己起个昵称，房主能看到是谁进来了','')||'').trim(); }catch(e){}
  n=n.slice(0,16)||'观众';
  try{ localStorage.setItem(k,n); }catch(e){}
  return n;
}
// 改了昵称要能同步到所有人：服务端更新成员名 + ver+1，其他人 poll 后实时看到。
// 以前用 window.prompt()，部分浏览器会静默忽略（点了没反应），改成页内小弹层。
function renameMe(){
  if(!cid||!joined) return;
  if(_pop){ closePop(); return; }        // 已经开着 → 再点一次收起
  var old='';
  try{ old=localStorage.getItem('fs_nick')||''; }catch(e){}
  var me=meMember();
  if(me && me.name) old=me.name;
  var btn=document.querySelector('#peers .pacts [data-act="rename"]');
  openPop(btn||document.body, function(box){
    box.innerHTML='<div class="popttl">改昵称</div>'
      +'<input class="popin" id="popName" maxlength="16" value="'+escHtml(old)+'">'
      +'<div class="popfoot"><button class="pbtn" id="popOk">确定</button></div>';
    var inp=box.querySelector('#popName');
    setTimeout(function(){ try{ inp.focus(); inp.select(); }catch(e){} },20);
    function ok(){
      var n=(inp.value||'').trim().slice(0,16);
      if(!n){ hint('昵称不能为空'); return; }
      closePop();
      if(n!==old) renameSave(n);
    }
    box.querySelector('#popOk').onclick=ok;
    inp.onkeydown=function(e){
      if(e.key==='Enter'){ e.preventDefault(); ok(); }
      else if(e.key==='Escape'){ e.preventDefault(); closePop(); }
    };
  });
}
function renameSave(n){
  try{ localStorage.setItem('fs_nick',n); }catch(e){}
  // 走个人资料：改完存到这台设备名下，换房间、下次再来都还是这个名字
  var url = VID ? '/api/profile?k='+encodeURIComponent(W.k)
                : '/watch/'+W.rid+'/nick?k='+encodeURIComponent(W.k);
  var body = VID ? {vid:VID,name:n,vkey:VKEY} : {c:cid,name:n,s:memberSec};
  fetch(url,{
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify(body)
  }).then(function(r){return r.json();}).then(function(j){
    if(!j.ok){ hint(j.msg||'改名没生效'); return; }
    myName=n;
    hint('昵称已改成「'+n+'」');
  }).catch(function(){ hint('网络断了，改名可能没生效'); });
}
// 观众手动对齐一次房主进度（进度条只有房主能拖，这里给观众一个主动同步的口子）
function syncNow(){
  if(!st||ended) return;
  applyPlayback(st,true);
  hint('已同步到房主当前进度');
}
function loadMedia(src,isHls){
  if(hls){ try{hls.destroy();}catch(e){} hls=null; }
  try{ var _ts=v.querySelectorAll('track'); for(var _i=0;_i<_ts.length;_i++) _ts[_i].remove(); }catch(e){}
  W.src=src; W.hls=!!isHls;
  if(!src) return;
  if(isHls&&W.sub&&src.indexOf('index.m3u8')>=0){
    var subUrl=W.src.replace('index.m3u8','sub.vtt');
    // 代次标记：频繁拖动会连续重建多路，每一路都起一个 fetch 轮询去等它自己的
    // sub.vtt。字幕文件扫全片要十几秒，多路并发时旧一路的字幕可能比新一路还晚
    // 生成——若让旧轮询把旧字幕挂上去，它的时间戳基准（旧起点）和当前这路视频
    // 对不上，字幕就永远匹配不到 currentTime，表现为「一直没字幕」。只认最新代次。
    var myGen=++subGen;
    (function waitSub(n){
      fetch(subUrl).then(function(r){
        if(r.ok){ if(myGen===subGen) attachSub(subUrl); return; }
        if(myGen===subGen&&n<40) setTimeout(function(){waitSub(n+1);},3000);
      }).catch(function(){ if(myGen===subGen&&n<40) setTimeout(function(){waitSub(n+1);},3000); });
    })(0);
  }
  // Safari / iOS 用引擎自带的 HLS：hls.js 走 MSE，Safari 的 MSE 解不了 HEVC，
  // 原生 HLS 反而能硬解，还支持 AirPlay
  var _saf=/safari/i.test(navigator.userAgent)
    &&!/chrome|chromium|edg|crios|fxios/i.test(navigator.userAgent);
  if(isHls&&!_saf&&window.Hls&&window.Hls.isSupported()){
    hls=new window.Hls({enableWorker:false,maxBufferLength:60,backBufferLength:30,startPosition:0});
    hls.on(window.Hls.Events.ERROR,function(e,d){
      if(!d||!d.fatal) return;
      // 正在拖进度条时出现 404 属于正常：松手后服务端会重建那一段
      if(drag) return;
      if(d.type==='networkError'){
        // 分片 404 = 这段还没转到这里，或者会话已经空闲被清理；
        // m3u8 5xx = 转码整个挂了（内存/显卡不够最常见）。
        // 以前一律说「内存或显卡不够」，明明刷新一下就能恢复的情况也被吓一跳。
        fetch(W.src).then(function(r){
          if(r.ok){ hint('这段还没转好，等一会儿，或者让房主往回拖一点'); return; }
          if(r.status===404||r.status===403){
            hint('播放会话已经结束（长时间没请求会自动清理）：刷新页面就能接着看');
            return;
          }
          hint('转码失败：这台机器的内存或显卡不够，详情看控制器的日志');
        }).catch(function(){ hint('播放出错（'+d.type+'）'); });
        return;
      }
      hint('播放出错（'+d.type+'）');
    });
    hls.loadSource(src);
    hls.attachMedia(v);
  }else{ v.src=src; }
}
// 字幕文件确认就绪后，把它挂成一个默认显示的 <track>。sub.vtt 的时间轴是源片的
// 绝对时间（从片头起算）；拖动重建换流后视频 currentTime 会从新起点重新走，字幕
// 会因此偏一个 off —— 这是 <track> 的固有行为，属已知限制（重建那一下字幕短暂错位，
// 回到片头或下一集就恢复）
function attachSub(u){
  var _ts=v.querySelectorAll('track');for(var _i=0;_i<_ts.length;_i++)_ts[_i].remove();
  var _t2=document.createElement('track');
  _t2.kind='subtitles';_t2.label='中文';_t2.srclang='zh';_t2.default=true;
  _t2.addEventListener('load',function(){try{_t2.track.mode='showing';}catch(e){}});
  _t2.src=u; v.appendChild(_t2);
  // 兜底：个别浏览器/时序下 load 事件不触发或 default 不生效，字幕会一直停在
  // disabled。这里延迟再强制切到「显示」，保证 track 一定进入 showing。
  setTimeout(function(){
    try{ if(_t2.track && _t2.track.mode!=='showing') _t2.track.mode='showing'; }catch(e){}
  }, 800);
}
function initPlayer(){ loadMedia(W.src,W.hls); }
function ctl(d){
  var body={op:d.op};
  if(d.t!=null) body.t=d.t;
  // 服务端靠 cid 认出「这句话是谁说的」，不发的话聊天一律显示「访客」
  if(cid) body.c=cid;
  if(memberSec) body.s=memberSec;
  body.h=hkey();
  return fetch('/watch/'+W.rid+'/ctl?k='+encodeURIComponent(W.k),{
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify(body)
  }).then(function(r){return r.json();}).then(function(j){
    if(j&&!j.ok){ hint(j.msg||'操作没生效'); return; }
    if(j&&j.note) hint(j.note);
    if(j&&j.state){ lastVer=j.state.ver; onState(j.state); }
  }).catch(function(){ hint('网络断了，操作可能没生效'); });
}
function WR_step(dir){
  if(!st||ended) return;
  // 以本地播放头为准：st.t 是「上一次操作时的锚点」，用它加减会跳回老位置
  var cur=toAbs((typeof v.currentTime==='number'&&!isNaN(v.currentTime))?v.currentTime:0);
  var step=(W.step||5);
  var dur=st.duration||(isFinite(v.duration)?v.duration:0)||0;
  var t=Math.max(0,Math.min(dur||1e9, cur+dir*step));
  if(isHost){
    // 先本地跳，再广播：服务端回来的状态不会再纠正房主的播放头，等他回包才有反应就迟了
    try{ v.currentTime=toLocal(t); }catch(e){}
    ctl({op:'seek', t:t});
    return;
  }
  // 观众：只动自己这台（不打扰别人），点「同步」再回到房主进度。
  // 5 秒内不自动纠偏：否则每秒的对齐循环会立刻把人拉回去，看起来像按坏了。
  window.__localSkip = Date.now()/1000 + 5;
  try{ v.currentTime=toLocal(t); }catch(e){}
  hint('本地'+(dir>0?'前进':'后退')+' '+fmtStep(step)+' 秒（5 秒后自动跟随），点「同步」立刻回到房主进度');
}
window.WR_step=WR_step;
// 聊天里那一行的头像：和观众列表同一套素材（上传过的用图，没传过用首字）
function chatAvatar(m){
  // 用 Array.from 取第一个「字符」：slice(0,1) 会把 emoji 切成半个代理对，头像位置显示成乱码
  var ini=escHtml((Array.from(m.name||'?')[0])||'?');
  if(m.avatar) return '<img class="cav" src="'+escHtml(m.avatar)+'" alt="">';
  return '<span class="cav cav-t" style="background:'
    +escHtml(m.color||'#59616e')+'">'+ini+'</span>';
}
function renderChat(m){
  var box=$('chatlog'); if(!box) return;
  var div=document.createElement('div');
  div.className='cline';
  // 昵称色跟着发消息的人走（他自己挑的，默认白）；消息里带的是当时的头像/颜色，
  // 所以中途改名换色也不会把历史消息一起改掉。
  div.innerHTML=chatAvatar(m)
    +'<span class="ctext"><span class="cname" style="color:'
    +escHtml(m.nick_color||'#ffffff')+'">'+escHtml(m.name||'')+':</span>'
    +escHtml(m.text||'')+'</span>';
  if(fsNow()){
    // 全屏浮层：老消息在上、新消息往下长，最新的贴着底部输入栏
    box.appendChild(div);
    box.scrollTop=box.scrollHeight;
    fitFsChat();
    return;
  }
  // 非全屏：从新往旧，新消息插到最上面，最新一条紧贴输入栏。
  // 正在往上翻历史的时候别把它拽回顶部——按插入高度补一次 scrollTop，
  // 视觉上位置不动（否则老消息会「跳」一下）。
  var atTop=box.scrollTop<8;
  var h0=box.scrollHeight;
  box.insertBefore(div, box.firstChild);
  if(atTop) box.scrollTop=0;
  else box.scrollTop=box.scrollTop+(box.scrollHeight-h0);
}
// 全屏浮层只露最近 10 条，更早的往上滚轮翻——消息一多整块就压在画面上。
// 十行的高度不是常量（每条可能折行），所以按实际 DOM 量一次，窗口变了再量。
function fitFsChat(){
  var box=$('chatlog'); if(!box) return;
  if(!fsNow()){ if(box.style.maxHeight) box.style.maxHeight=''; return; }
  var kids=box.children, n=kids.length;
  if(n<=10){                       // 十条以内不限高，交给 flex 撑满
    if(box.style.maxHeight) box.style.maxHeight='';
    box.scrollTop=box.scrollHeight;
    return;
  }
  var first=kids[n-10], last=kids[n-1];
  // offsetTop 已经带上了条目之间的 margin，第一个再补 3px 的上边距
  var h=(last.offsetTop+last.offsetHeight)-first.offsetTop+6;
  box.style.maxHeight=Math.max(48,Math.round(h))+'px';
  box.scrollTop=box.scrollHeight;
}
// 进出全屏时聊天顺序是反的（非全屏新→旧，全屏旧→新）：把现有节点翻一次，
// 否则已经显示的消息会一直保持进门时的顺序。
function flipChatOrder(){
  var box=$('chatlog'); if(!box) return;
  var kids=Array.prototype.slice.call(box.children);
  for(var i=0;i<kids.length;i++) box.insertBefore(kids[i], box.firstChild);
  box.scrollTop=fsNow()?box.scrollHeight:0;
  fitFsChat();
}
function focusChatInput(){
  var inp=$('chatin'); if(!inp) return;
  // preventScroll：别让浏览器为了露出输入框去滚页面——
  // 以前按下回车整块聊天会「往上跳一下」，就是这一下自动滚动造成的
  try{ inp.focus({preventScroll:true}); }
  catch(e){ try{ inp.focus(); }catch(_e){} }
}
function WR_chat(){
  if(!joined) return;
  var inp=$('chatin'), cc=$('chatcard');
  if(!inp||!cc) return;
  var t=(inp.value||'').trim();
  if(!t){
    // 没打字再按一次回车 = 取消输入：全屏下整行收起（非全屏常驻，nocode 不生效）
    cc.classList.remove('typing');
    try{ if(document.activeElement===inp) inp.blur(); }catch(e){}
    cc.classList.add('nocode');
    idleRestart(1200);
    return;
  }
  inp.value='';
  ctl({op:'chat', t:t});
  // 发完就收：全屏下输入栏收回去（占位留着，记录不动）
  // 想接着说再按一下回车就回来
  cc.classList.remove('typing');
  try{ if(document.activeElement===inp) inp.blur(); }catch(e){}
  cc.classList.add('nocode');
  idleRestart(1200);
}
window.WR_chat=WR_chat;
// 回车的第一下：把光标送进聊天框（收起着的先展开）
function chatFocus(){
  var cc=$('chatcard');
  if(!cc) return;
  // 只把聊天区叫回来，**不碰控制条**：以前这里调 ctlShow()，
  // 结果按下回车想打字，进度条/控制条先弹出来挡一下
  if(cc.classList.contains('mini')) WR_chatmin();
  // 全屏空闲态下 .hide 还挂着：这里不去摘它——让它继续压着「聊天」标题和
  // 「收起」按钮（画面干净），只给输入栏那一行挂 .typing 让它显形。
  // 占位是常驻的，所以显形／隐身都不会再顶动上面的聊天记录。
  cc.classList.add('typing');
  // 先把样式算一遍：visibility:hidden → visible 是同一帧改的，不等一次重排
  // 直接 focus 会落空（光标进不去）。**别用 setTimeout 再 focus 一次**——
  // 那样发完消息 40ms 后焦点又被拽回输入框，空格/F 这些快捷键全被输入框吃掉，
  // 而且 hideBar 看成「还在打字」，标题和「收起」就永远藏不下去了。
  try{ void cc.offsetHeight; }catch(e){}
  focusChatInput();
  // 叫醒即重新计时：打完字（失焦）就收回去，不会一直杵着
  idleRestart(4000);                   // 打字期间由 hideBar 的 typing 判断兜住
}
window.WR_chatFocus=chatFocus;
// 全屏时把聊天收成一个小按钮，免得挡住画面
function WR_chatmin(){
  var cc=$('chatcard'); if(!cc) return;
  var mini=!cc.classList.contains('mini');
  if(mini) cc.classList.add('mini'); else cc.classList.remove('mini');
  var b=$('chatmin'); if(b) b.textContent=mini?'聊天':'收起';
  placeChat();
  // 从「聊天」小按钮展开：就当用户是想说话，直接进打字态（光标进输入框）
  if(!mini){ setTimeout(chatFocus,20); }
}
window.WR_chatmin=WR_chatmin;
function toggle(){
  if(!st||ended) return;
  var wasPlaying=st.playing;
  if(wasPlaying){ userPauseAt=Date.now()/1000; try{v.pause();}catch(e){} }
  else{ v.play().catch(function(){}); }
  ctl({op:wasPlaying?'pause':'play'});
}
function applyPlayback(s,force){
  var _n=Date.now()/1000;
  var exp=s.t+(s.playing?(_n-(s.lw||_n))*s.rate:0);
  // 不再按 2 秒网格取整：remux copy 的分片按源关键帧切（可能 5~10 秒），
  // 按 2 秒网格 seek 会反复对不齐、卡死黑屏。hls.js 自己会对齐到分片边界。
  var tgt=toLocal(exp);
  if(!(tgt>=0)) tgt=0;
  // 片头倒计时没走完：先在原地数 3-2-1，到点大家一起开画面
  if(s.playing&&s.cd&&s.cd>0.05){
    cdStart(s.cd);
    try{ if(!v.paused) v.pause(); }catch(e){}
    return;
  }
  cdStop();
  var d=v.currentTime-tgt;
  // 房主就是基准：他自己的播放头永远不自动纠正（递进/回退都会让画面突跳），
  // 观众才需要对齐。force 只用于「主动点同步」「换集」这类明确操作。
  if(force||(!isHost&&Math.abs(d)>0.7)){
    try{ v.currentTime=tgt; }catch(e){}
  }
  if(s.playing){
    if(v.paused) v.play().catch(function(){
      var _t=Date.now()/1000;
      if(_t-_playWarnT>10){ _playWarnT=_t; hint('浏览器拦了自动播放，点一下画面'); }
    });
  }else if(!v.paused){ try{ v.pause(); }catch(e){} }
  try{ v.playbackRate=s.rate; }catch(e){}
}
// 片头 3-2-1：服务端只告诉我们「还剩几秒」，倒计时按本地时钟走，
// 这样对端时钟差几分钟也不影响。数完自己 play()，不需要再等一次网络往返。
function cdStart(left){
  if(cdInt) return;
  var el=$('cd');
  cdUntil=Date.now()/1000+left;
  function step(){
    var rest=cdUntil-Date.now()/1000;
    if(el){
      if(rest>0.05){
        // 3.4 秒要显示「3」不是「4」：先减半秒再向上取整，每个数字停 1 秒左右
        el.style.display='flex';
        el.textContent=String(Math.max(1,Math.ceil(rest-0.5)));
      }else{
        el.style.display='none'; el.textContent='';
      }
    }
    if(rest<=0.05){
      cdStop();
      if(st&&st.playing){ try{ v.play().catch(function(){}); }catch(e){} }
    }
  }
  step();
  cdInt=setInterval(step,100);
}
function cdStop(){
  if(cdInt){ clearInterval(cdInt); cdInt=null; }
  var el=$('cd');
  if(el&&el.style.display!=='none'){ el.style.display='none'; el.textContent=''; }
}
function onState(s,first){
  var prevEp=(st&&typeof st.ep==='number')?st.ep:-1;
  var nowS=Date.now()/1000;
  var changed=first||s.ver!==lastVer;
  // pver 没变 = 只是有人说话/进出房间：状态照样刷新，但别去动播放头
  var pchg=(typeof s.pver!=='number')||first||s.pver!==lastPver;
  // lw（本地收到锚点的时刻）什么时候重设？
  // 判据不是 pver，而是「锚点本身被重设过」——服务端 pause/play/seek/rate/tick
  // 都会把 wall 推到当时，wall 变 = 新锚点。房主每 8 秒 tick 一次是**只抬 ver、
  // 不抬 pver** 的软更新，以前只认 pver 就会拿「新的 t」配「几分钟前的 lw」，
  // exp 一路超前，观众那边每秒往前跳一点，看起来就是「一秒秒地快进」，
  // 房主自己（不自动纠偏）完全没事。age 是服务端算好的「锚点已建立多久」，
  // 拿它回推 lw 还不吃两台机器的时钟差。
  var wallOk=(typeof s.wall==='number');
  var anchorChg=first||pchg||(wallOk&&lastWall!==null&&s.wall!==lastWall);
  // 兜底：wall 没变却和本地推算差出好几秒（同一个 wall 撞两回的极端情况）
  if(!anchorChg && st && typeof st.t==='number' && typeof st.lw==='number'){
    var _guess=st.t+(st.playing?(nowS-st.lw)*((typeof st.rate==='number')?st.rate:1):0);
    if(typeof s.t==='number' && Math.abs(s.t-_guess)>2) anchorChg=true;
  }
  if(wallOk) lastWall=s.wall;
  s.lw=anchorChg
    ?(nowS-(typeof s.age==='number'?Math.max(0,s.age):0))
    :((st&&typeof st.lw==='number')?st.lw:nowS);
  if(typeof s.pver==='number') lastPver=s.pver;
  var gen=(typeof s.gen==='number')?s.gen:0;
  var genChanged=gen!==lastGen;
  st=s;
  if(changed) lastVer=s.ver;
  if(s.info) renderInfo(s.info);
  if(genChanged){
    // 换集 / 拖动重建：服务端换了流，所有人换源、按新时间轴重新对齐
    lastGen=gen;
    if(typeof s.start==='number') off=s.start;
    if(s.src) loadMedia(s.src,s.hls);
    // 集数没变却换了流 = 房主拖到了还没转出来的地方，服务端正在重新转
    if(!first&&prevEp>=0&&s.ep===prevEp) hint('正在定位…');
    applyPlayback(s,true);
  }else if(pchg&&!drag){
    applyPlayback(s,first);
  }
  render();
}
function escHtml(s){
  return String(s).replace(/[&<>"]/g,function(c){
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];
  });
}
function epNo(i){ i=i+1; return (i<10?'0':'')+i; }
function renderEps(){
  var box=$('epbox');
  if(!box||!st) return;
  var eps=st.eps||[];
  if(eps.length<1) return;
  var sig=(st.gen||0)+'|'+st.ep+'|'+eps.length;
  if(sig===epSig) return;          // 同一集就不重建，免得每秒刷新把滚动位置也弄没了
  var keep=box.scrollTop;
  epSig=sig;
  var html='';
  for(var i=0;i<eps.length;i++){
    // 两集一排时格子窄，长文件名会折行/看不全，补个 title 悬停能看全
    html+='<div class="ep'+(i===st.ep?' on':'')+'" data-i="'+i+'" data-wract="ep">'
      +'<span class="epn">'+epNo(i)+'</span><span title="'+escHtml(eps[i])+'">'
      +escHtml(eps[i])+'</span></div>';
  }
  box.innerHTML=html;
  box.scrollTop=keep;
}
function switchEp(i){
  if(!joined||ended||!st) return;
  if(!isHost){ hint('只有房主能换集'); return; }
  if(st.ep===i) return;
  hint('正在换到第 '+(i+1)+' 集…');
  fetch('/watch/'+W.rid+'/ep?k='+encodeURIComponent(W.k),{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({i:i,h:hkey()})
  }).then(function(r){return r.json();}).then(function(j){
    if(!j.ok){ hint(j.msg||'换集失败'); return; }
    if(j.state) onState(j.state,true);
  }).catch(function(){ hint('网络断了，换集可能没生效'); });
}
function epClick(el){
  var i=parseInt(el.getAttribute('data-i'),10);
  if(!isNaN(i)) switchEp(i);
}
window.WR_ep=epClick;
function render(){
  if(!st) return;
  var wt=$('wtitle'); if(wt&&st.title) wt.textContent='《'+st.title+'》';
  var dur=st.duration||(isFinite(v.duration)?v.duration:0)||0;
  // 拖动时 dragT 已经是绝对位置；平时把本地播放头换算回绝对位置再显示
  var cur=drag?dragT:toAbs(v.currentTime||0);
  var c=$('clock'); if(c) c.textContent=fmt(cur)+' / '+fmt(dur);
  var f=$('fill'); if(f) f.style.width=(dur?Math.min(100,cur/dur*100):0)+'%';
  var p=$('pp');
  if(p){ p.textContent=st.playing?'暂停':'继续'; p.disabled=ended; }
  var ms=st.members||[];
  // innerHTML 插入闪烁绿点：昵称先 escHtml 再拼，别把 textContent 的免疫弄丢
  // 这里只列昵称：IP/归属地会显示成「Natter·x.x.x.x·中国 广东 电信」一长串，
  // 挤在人数后面既难读，又像把「运营商」也当成了一个观众。要查 IP 去控制台看。
  var names=ms.map(function(m){
    return escHtml(m.name)+(m.host?'（房主）':'');
  }).join(' · ');
  var whoHtml=ms.length?('<span class="wdot"></span>'+(ms.length+' 人在线 · '+names)):'还没有人';
  var w=$('who'); if(w && w.__who!==whoHtml){ w.innerHTML=whoHtml; w.__who=whoHtml; }
  var _st=fmtStep(W.step);
  var _sb=$('bksec'); if(_sb) _sb.textContent=_st;
  var _sf=$('fwsec'); if(_sf) _sf.textContent=_st;
  // 快进/快退只有房主能用，观众那边就别摆两个按不动的按钮
  var _bk=$('bk'); if(_bk) _bk.style.display=isHost?'':'none';
  var _fw=$('fw'); if(_fw) _fw.style.display=isHost?'':'none';
  var r=$('role'); if(r) r.textContent=isHost?'你是房主，进度由你控制':'跟随中，进度由房主控制';
  var aud=joined&&!isHost;
  var sb=$('sync'); if(sb) sb.style.display=aud?'':'none';
  var rn=$('rn'); if(rn) rn.style.display=aud?'':'none';
  renderEps();
  renderPeers();
  placeChat();
}
// 观众列表：一行一个人（头像 + 昵称 + 麦克风/扬声器状态），房主名字橙色；
// 正在说话的头像外圈亮绿。全屏浮层里同一份数据渲染成聊天上方那一竖列。
function avatarTag(m,cls){
  // 用 Array.from 取第一个「字符」：slice(0,1) 会把 emoji 切成半个代理对，头像位置显示成乱码
  var ini=escHtml((Array.from(m.name||'?')[0])||'?');
  if(m.avatar){
    return '<img class="'+cls+'" src="'+escHtml(m.avatar)+'" alt="">';
  }
  return '<span class="'+cls+' pav-t" style="background:'
    +escHtml(m.color||'#9aa4b2')+'">'+ini+'</span>';
}
// 麦克风 / 扬声器：只分「开」「关」，关的时候图标灰下去并划一道叉
function avIcons(m){
  var micOn=!!m.mic, spkOn=!!m.spk;
  var M='<svg class="pico'+(micOn?' on':'')+'" viewBox="0 0 24 24">'
    +'<path d="M12 3.6a2.7 2.7 0 0 1 2.7 2.7v5.1a2.7 2.7 0 0 1-5.4 0V6.3A2.7 2.7 0 0 1 12 3.6z"/>'
    +'<path d="M6.6 11a5.4 5.4 0 0 0 10.8 0M12 16.4V19.6"/>'
    +(micOn?'':'<path d="M4.2 4.2l15.6 15.6"/>')+'</svg>';
  var S='<svg class="pico'+(spkOn?' on':'')+'" viewBox="0 0 24 24">'
    +'<path d="M4.5 9.2h3.2L12.4 6v12L7.7 14.8H4.5z"/>'
    +(spkOn?'<path d="M15.6 9.4a4.2 4.2 0 0 1 0 5.2M18 7a7.4 7.4 0 0 1 0 10"/>'
            :'<path d="M15.4 9.6l4.2 4.8M19.6 9.6l-4.2 4.8"/>')
    +'</svg>';
  return '<span class="pavs" title="麦克风'+(micOn?'开':'关')+' · 扬声器'
    +(spkOn?'开':'关')+'">'+M+S+'</span>';
}
// 自己那三个按钮（色块 / 改名 / 换头像）：**不跟在自己那一行里**，
// 单独放在观众列表最后一行靠右——也就是卡片的右下角。名字和图标那行本来
// 就挤，再塞三个按钮会把「换头像」挤出卡片。
function myActions(ms){
  var me=null;
  for(var i=0;i<ms.length;i++){ if(ms[i].cid===cid){ me=ms[i]; break; } }
  if(!me) return '';
  return '<div class="pacts">'
    // 颜色选择器放在「改名」左边：改的是聊天里自己昵称的字色（默认白）
    + '<button class="pbtn psw" data-act="color" data-wract="nickColor"'
    + ' title="聊天里的昵称颜色（默认白色）"'
    + '><span class="swatch" style="background:'
    + escHtml(me.nick_color||'#ffffff')+'"></span></button>'
    + (me.host ? '' : '<button class="pbtn" data-act="rename"'
                + ' data-wract="rename">改名</button>')
    + '<button class="pbtn" data-act="avatar" data-wract="avatarPick">换头像</button>'
    + '</div>';
}
function renderPeers(){
  var ms=(st&&st.members)||[];
  // 开头这个 V/v 是「自己进没进语音」：它变了也要重绘（下面全屏那一列看它）
  var sig=(vOn?'V':'v')+'|'+ms.map(function(m){
    return [m.cid,m.name,m.avatar||'',m.color||'',m.nick_color||'',
            m.host?1:0,m.speaking?1:0,m.mic?1:0,m.spk?1:0,m.voice?1:0].join('|');
  }).join('~');
  var box=$('peers');
  if(box&&box.__sig!==sig){
    box.__sig=sig;
    box.innerHTML=(ms.length?ms.map(function(m){
      // 昵称跟着自己挑的颜色走（没设过就是普通文字色），列表里能直接预览效果
      var nc=m.nick_color?' style="color:'+escHtml(m.nick_color)+'"':'';
      return '<div class="prow'+(m.host?' host':'')+(m.speaking?' speaking':'')+'">'
        + avatarTag(m,'pav')
        + '<span class="pn"'+nc+'>'+escHtml(m.name)+(m.host?'（房主）':'')+'</span>'
        + avIcons(m)
        + '</div>';
    }).join(''):'<div class="muted" style="font-size:12.5px">还没有人</div>')
      + myActions(ms);
  }
  var fb=$('fspeers');
  if(fb&&fb.__sig!==sig){
    fb.__sig=sig;
    // **只有自己进了语音才显示**：没进语音时你听不到任何人，
    // 别人在不在语音跟你没关系，头像挂在那儿纯属挡视线。
    // 进了语音就只列语音里的人（说话的外圈亮绿），没进语音的也不列。
    fb.innerHTML = vOn ? ms.filter(function(m){ return m.voice; }).map(function(m){
      return avatarTag(m,'fsp'+(m.speaking?' on':''));
    }).join('') : '';
  }
  vSyncPeers();
}
// ---- 语音：WebRTC 两两直连，服务端只转发信令
// 音频不走服务器：延迟 120~200ms，而且不占上行带宽。
var memberSec='';          // join 响应里下发的私有凭证：改昵称/退出/语音都靠它
var vOn=false, vMic=null, vCtx=null, vLocal=null, vMicGain=null, vMixGain=null;
var vPeers={}, vAnalyser=null, vSpeakOn=false, vSpeakT=null, vLastLvl=0, vLastState=0;
var vMixLevel=100;
var vMicLevel=0;          // 麦克风拉条位置，默认 0 = 静音

// 拉条吸附：拖到这几个刻度附近时"粘"上去，方便精确停在常用值
var V_SNAP_MIC=[0,50,100,150,200], V_SNAP_MIX=[0,50,100];
function vSnap(v,pts,tol){
  for(var i=0;i<pts.length;i++){ if(Math.abs(v-pts[i])<=tol) return pts[i]; }
  return v;
}

// 百分比改成可点击输入：想传 66% 不用拿鼠标一点点对
function vBindPct(el,max,onSet){
  if(!el||el.__bound) return;
  el.__bound=true;
  el.style.cursor='text'; el.title='点一下输入数值';
  el.onclick=function(){
    if(el.tagName==='INPUT') return;
    var inp=document.createElement('input');
    inp.type='text'; inp.value=parseInt(el.textContent,10)||0;
    inp.className=el.className;
    inp.style.cssText='width:40px;text-align:right;font-size:11px;color:var(--link);'
      +'background:var(--surface);border:1px solid var(--link);border-radius:4px;padding:0 2px';
    el.replaceWith(inp); inp.focus(); inp.select();
    function done(commit){
      var v=commit?parseInt(String(inp.value).replace(/[^0-9]/g,''),10):null;
      inp.replaceWith(el);
      if(v!==null&&!isNaN(v)){
        v=Math.max(0,Math.min(max,v));
        onSet(v); el.textContent=v+'%';
      }
    }
    inp.onblur=function(){ done(true); };
    inp.onkeydown=function(ev){
      if(ev.key==='Enter'){ ev.preventDefault(); inp.blur(); }
      else if(ev.key==='Escape'){ ev.preventDefault(); done(false); }
    };
  };
}

// 拉条位置 → 发送音量。track.enabled 也要跟着切：
// 音频引擎没跑起来时发送走的是原始麦克风流，那条路不经过 GainNode。
function vApplyMic(){
  if(vMicGain) vMicGain.gain.value=vMicLevel/100;
  if(vMic) vMic.getAudioTracks().forEach(function(t){ t.enabled = vMicLevel>0; });
}
// 国内可用的公共 STUN；两边都是全锥型 NAT 时直接打洞，失败会提示但不会崩
var V_ICE=[
  {urls:'stun:stun.miwifi.com:3478'},
  {urls:'stun:stun.l.google.com:19302'}
];
// 没配 TURN：openrelay 那个公共中继已经停服（域名解析到 192.0.2.1 这种占位地址），
// 留着只会让 ICE 白白多等几秒。同 WiFi / 能打洞的场景本身不需要中继。

function vBtn(){
  var b=$('vjoin'); if(!b) return;
  b.textContent=vOn?'退出':'加入';
  if(vOn) b.classList.add('on'); else b.classList.remove('on');
}
async function WR_vjoin(){
  if(vOn){ vLeave(); return; }
  if(!joined){ hint('先加入房间'); return; }
  if(!navigator.mediaDevices||!navigator.mediaDevices.getUserMedia){
    hint('这个地址拿不到麦克风：浏览器要求 HTTPS 或 localhost（127.0.0.1）');
    return;
  }
  // AudioContext 必须在这里就建：iOS Safari 只认"用户点击的同步栈"，
  // 放到 await getUserMedia 之后创建会一直 suspended —— 表现就是完全没声音
  try{
    vCtx=new (window.AudioContext||window.webkitAudioContext)();
    if(vCtx.state==='suspended'){ vCtx.resume(); }
  }catch(e){ vCtx=null; }
  if(!vCtx){ hint('这个浏览器不支持网页音频'); return; }
  try{
    vMic=await navigator.mediaDevices.getUserMedia({audio:{
      echoCancellation:true, noiseSuppression:true, autoGainControl:true,
      channelCount:1}});
  }catch(e){
    try{ vCtx.close(); }catch(e2){}
    vCtx=null;
    hint('麦克风打不开：'+(e&&e.name==='NotAllowedError'
      ?'你拒绝了权限，点地址栏左边的图标可以改':'设备被别的程序占用了'));
    return;
  }
  try{ await vCtx.resume(); }catch(e){}
  var src=vCtx.createMediaStreamSource(vMic);
  // 麦克风音量：自己听不到自己，但对方听到的大小由这里决定
  vMicGain=vCtx.createGain(); vMicGain.gain.value=1;
  var dest=vCtx.createMediaStreamDestination();
  src.connect(vMicGain); vMicGain.connect(dest);
  vLocal=dest.stream;
  // 其他人的总音量：所有远端音源最后汇到这一个 GainNode
  vMixGain=vCtx.createGain(); vMixGain.gain.value=1;
  vMixGain.connect(vCtx.destination);
  vAnalyser=vCtx.createAnalyser(); vAnalyser.fftSize=512;
  // 接在音量条之后：拉到 0 就不该再亮头像了（以前接的是原始麦克风，静音照样亮）
  vMicGain.connect(vAnalyser);
  // 发送端兜底：引擎没跑起来时上面那张图是哑的，对方一点声音都收不到。
  // 宁可退回原始麦克风流——先保证出声，音量条的事后面再说。
  if(vCtx.state!=='running'){
    vLocal=vMic;
    hint('音频引擎未启动，已改用原始麦克风发送（音量条暂不生效）');
  }
  // 默认静音：进来先只听。要说话把麦克风拉条往右拉
  vMicLevel=0;
  vApplyMic();
  if($('vmicpct')) $('vmicpct').textContent='0%';
  if($('vmic')) $('vmic').value=0;
  vOn=true; vBtn();
  vAvLast='';                            // 新的一次入语音：让下面这报真的发出去
  if($('vpanel')) $('vpanel').style.display='';
  if($('vmic')) $('vmic').oninput=function(e){
    var raw=+e.target.value||0, v=vSnap(raw,V_SNAP_MIC,4);
    if(v!==raw) e.target.value=v;          // 粘住常用刻度
    vMicLevel=v;
    vApplyMic();
    vReportAv();
    if($('vmicpct')) $('vmicpct').textContent=v+'%';
  };
  vBindPct($('vmicpct'),200,function(v){
    vMicLevel=v; vApplyMic(); vReportAv();
    if($('vmic')) $('vmic').value=v;
  });
  if($('vmix')) $('vmix').oninput=function(e){
    var raw=+e.target.value||0, v=vSnap(raw,V_SNAP_MIX,4);
    if(v!==raw) e.target.value=v;
    vMixLevel=v;
    vReportAv();
    if($('vmixpct')) $('vmixpct').textContent=v+'%';
    Object.keys(vPeers).forEach(vApplyVol);
  };
  vBindPct($('vmixpct'),100,function(v){
    vMixLevel=v;
    vReportAv();
    if($('vmix')) $('vmix').value=v;
    Object.keys(vPeers).forEach(vApplyVol);
  });
  var d={};
  try{
    var r=await fetch('/watch/'+W.rid+'/voice?k='+encodeURIComponent(W.k),{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({c:cid,op:'join',s:memberSec})});
    d=await r.json();
  }catch(e){ d={}; }
  // 只有 cid 大的一边主动发 offer：两边判断一致，不会同时 offer 打架
  (d.peers||[]).forEach(function(pid){
    if(String(cid)>String(pid)) vOffer(pid);
  });
  vSpeakStart();
  vReportAv();          // 进来先静音、扬声器是开的：让列表里一开始就显示对
  renderPeers();        // 进语音：全屏那列要出现语音里的人
}
window.WR_vjoin=WR_vjoin;

var vIceBusy={};
// 重启 ICE：重新收集候选并重新协商。切网后唯一的自救手段。
function vRestartIce(pid){
  var P=vPeers[pid];
  if(!P||vIceBusy[pid]) return;
  if(P.pc.connectionState==='connected') return;
  vIceBusy[pid]=1;
  setTimeout(function(){ vIceBusy[pid]=0; },6000);
  try{
    P.pc.restartIce();
    P.pc.createOffer({iceRestart:true}).then(function(off){
      return P.pc.setLocalDescription(off);
    }).then(function(){
      var d=P.pc.localDescription;
      vSignal(pid,'offer',{type:d.type,sdp:d.sdp});
    }).catch(function(){ vIceBusy[pid]=0; });
  }catch(e){ vIceBusy[pid]=0; }
}

function vSignal(to,kind,data){
  if(!to) return;
  try{
    fetch('/watch/'+W.rid+'/voice?k='+encodeURIComponent(W.k),{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({c:cid,op:'signal',to:to,kind:kind,data:data,s:memberSec})
    }).catch(function(){});
  }catch(e){}
}
function vPc(pid){
  if(vPeers[pid]) return vPeers[pid];
  var pc=new RTCPeerConnection({iceServers:V_ICE});
  var P={pc:pc,gain:null,pending:[]};
  vPeers[pid]=P;
  if(vLocal) vLocal.getTracks().forEach(function(t){ pc.addTrack(t,vLocal); });
  pc.onicecandidate=function(e){
    if(e.candidate) vSignal(pid,'cand',e.candidate.toJSON());
  };
  pc.ontrack=function(e){
    var stream=e.streams&&e.streams[0];
    if(!stream) return;
    // 用 <audio> 直接播：不经过 AudioContext。AudioContext 一旦是 suspended，
    // 整张音频图都不出声，而且 iOS/部分安卓上很难保证恢复。audio 元素只受
    // 自动播放策略约束，点了按钮之后一定放得出来。
    var a=P.audio;
    if(!a){
      a=document.createElement('audio');
      a.autoplay=true; a.playsInline=true;
      document.body.appendChild(a);
      P.audio=a;
    }
    a.srcObject=stream;
    P.gain={gain:{value:1}};      // 兼容旧引用/状态判断
    vApplyVol(pid);
    a.play().catch(function(){
      hint('浏览器拦住了音频播放，点一下页面任意位置即可');
    });
    vRenderPeerGains();
  };
  pc.onconnectionstatechange=function(){
    // 断线（典型场景：手机从 WiFi 切到移动数据，IP 变了，原来那条链路整个作废）
    // 必须重启 ICE 重新收集候选，否则会一直卡在 connecting 直到手动退出重进
    if(pc.connectionState==='failed'||pc.connectionState==='disconnected'){
      hint('网络变了，正在重连语音…');
      var wait=pc.connectionState==='failed'?0:2500;   // disconnected 先等它自愈
      setTimeout(function(){ vRestartIce(pid); },wait+Math.random()*1200);
    }
    if(pc.connectionState==='failed'){
    }
  };
  return P;
}
async function vOffer(pid){
  var P=vPc(pid);
  try{
    var offer=await P.pc.createOffer();
    await P.pc.setLocalDescription(offer);
    vSignal(pid,'offer',offer);
  }catch(e){}
}
async function vFlushCand(pid){
  var P=vPeers[pid]; if(!P||!P.pending||!P.pending.length) return;
  var list=P.pending; P.pending=[];
  for(var i=0;i<list.length;i++){
    try{ await P.pc.addIceCandidate(list[i]); }catch(e){}
  }
}
async function vOnSignal(msg){
  if(!vOn||!msg||!msg.from) return;
  var pid=msg.from;
  if(msg.kind==='offer'){
    var P=vPc(pid);
    try{ await P.pc.setRemoteDescription(new RTCSessionDescription(msg.data)); }
    catch(e){ return; }
    await vFlushCand(pid);
    try{
      var ans=await P.pc.createAnswer();
      await P.pc.setLocalDescription(ans);
      vSignal(pid,'answer',ans);
    }catch(e){}
    return;
  }
  if(msg.kind==='answer'){
    var P2=vPeers[pid]; if(!P2) return;
    try{ await P2.pc.setRemoteDescription(new RTCSessionDescription(msg.data)); }
    catch(e){ return; }
    await vFlushCand(pid);
    return;
  }
  if(msg.kind==='cand'){
    var P3=vPeers[pid]||vPc(pid);
    if(!P3.pc.remoteDescription){ P3.pending.push(msg.data); return; }
    try{ await P3.pc.addIceCandidate(msg.data); }catch(e){}
  }
}
// 状态里谁的 voice 变了，就补连/断开——两端都按 cid 大小分工，不会重复建连
function vSyncPeers(){
  if(!vOn) return;
  var ms=(st&&st.members)||[];
  ms.forEach(function(m){
    if(m.cid===cid||!m.voice) return;
    if(!vPeers[m.cid]&&String(cid)>String(m.cid)) vOffer(m.cid);
  });
  Object.keys(vPeers).forEach(function(pid){
    var m=null;
    for(var i=0;i<ms.length;i++) if(ms[i].cid===pid){ m=ms[i]; break; }
    if(!m||!m.voice){
      // 连 <audio> 一起收掉：只 close 不删元素，反复进出语音会一直往 DOM 里堆
      var _P=vPeers[pid];
      try{ _P.pc.close(); }catch(e){}
      try{ if(_P.audio){ _P.audio.srcObject=null; _P.audio.remove(); } }catch(e){}
      delete vPeers[pid];
    }
  });
  vRenderPeerGains();
}
// 语音连接状态：每秒刷一次，卡在哪一步一眼能看出来
function vRefreshStates(){
  var box=$('vper'); if(!box) return;
  Array.prototype.forEach.call(box.querySelectorAll('[data-peer]'),function(row){
    var pid=row.getAttribute('data-peer'), P=vPeers[pid], el=row.querySelector('.vst');
    if(!el) return;
    if(!P){ el.textContent='—'; el.style.color='var(--muted)'; return; }
    var st=P.pc.connectionState;
    var heard=!!P.gain;
    var txt='连接中', col='var(--sky)';
    if(st==='connected'){ txt=heard?'有声':'已连·无音轨'; col=heard?'var(--ok)':'var(--sky)'; }
    else if(st==='failed'){ txt='连不上'; col='var(--err)'; }
    else if(st==='disconnected'){ txt='断了'; col='var(--err)'; }
    else if(st==='closed'){ txt='已关闭'; col='var(--muted)'; }
    el.textContent=txt; el.style.color=col;
  });
}
// 按当前两个拉条给某个人算音量（0~1）：总音量 × 他自己的比例
function vApplyVol(pid){
  var P=vPeers[pid];
  if(!P||!P.audio) return;
  var mix=(vMixLevel||100)/100;
  var own=(P.level==null?100:P.level)/100;
  P.audio.volume=Math.max(0,Math.min(1,mix*own));
}
function vRenderPeerGains(){
  var box=$('vper'); if(!box) return;
  var ids=[];
  Object.keys(vPeers).forEach(function(p){ if(vPeers[p].gain) ids.push(p); });
  var sig=ids.join(',');
  if(box.__sig===sig) return;
  box.__sig=sig;
  var ms=(st&&st.members)||[];
  box.innerHTML=ids.map(function(pid){
    var nm='观众';
    for(var i=0;i<ms.length;i++) if(ms[i].cid===pid){ nm=ms[i].name; break; }
    return '<div class="vrow" data-peer="'+escHtml(pid)+'">'
      +'<span style="min-width:0;flex:0 1 auto;overflow:hidden;text-overflow:ellipsis;'
      +'white-space:nowrap">'+escHtml(nm)+'</span>'
      +'<span class="vst" style="font-size:10.5px;flex:0 0 auto">…</span>'
      +'<input type="range" min="0" max="150" value="100" data-pid="'+escHtml(pid)+'"'
      +' style="flex:0 0 54px">'
      +'<span class="vpct" data-pct="'+escHtml(pid)+'">100%</span></div>';
  }).join('');
  Array.prototype.forEach.call(box.querySelectorAll('input'),function(inp){
    inp.oninput=function(){
      var pid=inp.getAttribute('data-pid'), P=vPeers[pid];
      if(!P) return;
      P.level=+inp.value||0;
      vApplyVol(pid);
      var pc=box.querySelector('[data-pct="'+pid+'"]');
      if(pc) pc.textContent=P.level+'%';
    };
  });
}
// 说话检测：只看本地麦克风的 RMS，状态变化时才报（最多 400ms 一次）
function vSpeakStart(){
  if(vSpeakT) clearInterval(vSpeakT);
  var buf=new Uint8Array(512);
  vSpeakT=setInterval(function(){
    if(!vOn||!vAnalyser) return;
    vAnalyser.getByteTimeDomainData(buf);
    var sum=0;
    for(var i=0;i<buf.length;i++){ var x=(buf[i]-128)/128; sum+=x*x; }
    var on=Math.sqrt(sum/buf.length)>0.045;
    var now=Date.now();
    if(now-vLastState>1000){ vLastState=now; vRefreshStates(); }
    if(on!==vSpeakOn&&(now-vLastLvl>400)){
      vSpeakOn=on; vLastLvl=now;
      try{
        fetch('/watch/'+W.rid+'/voice?k='+encodeURIComponent(W.k),{
          method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({c:cid,op:'level',on:on,s:memberSec})
        }).catch(function(){});
      }catch(e){}
    }
  },250);
}
function vLeave(){
  if(vOn){
    Object.keys(vPeers).forEach(function(pid){
      try{ vPeers[pid].pc.close(); }catch(e){}
      try{ if(vPeers[pid].audio) vPeers[pid].audio.remove(); }catch(e){}
    });
    vPeers={};
    if(vMic) vMic.getTracks().forEach(function(t){ try{ t.stop(); }catch(e){} });
    try{ if(vCtx) vCtx.close(); }catch(e){}
    vMic=null; vCtx=null; vLocal=null; vMicGain=null; vMixGain=null; vAnalyser=null;
    vMicLevel=0;                     // 下次进来还是先静音
    if(vSpeakT){ clearInterval(vSpeakT); vSpeakT=null; }
    vSpeakOn=false;
    if($('vper')){ $('vper').innerHTML=''; $('vper').__sig=''; }
    if($('vpanel')) $('vpanel').style.display='none';
    try{
      fetch('/watch/'+W.rid+'/voice?k='+encodeURIComponent(W.k),{
        method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({c:cid,op:'leave',s:memberSec})
      }).catch(function(){});
    }catch(e){}
  }
  vOn=false; vBtn();
  renderPeers();          // 退出语音：全屏那列头像要跟着清掉
}
// ---- 小弹层：色板和改名共用 ------------------------------------------------
// 以前色块用「隐藏的 input[type=color] + click()」，改名用 window.prompt()。
// 这两个在部分浏览器/企业策略下会被静默拦掉（点下去什么都不发生），
// 用户看到的就是「按钮是死的」。这里全部改成页内自绘，原生取色器只当
// 「自定义」的兜底。
var _pop=null, _popOff=null, _popAnchor=null;
function closePop(){
  if(_pop){ try{ _pop.remove(); }catch(e){} _pop=null; }
  if(_popOff){ document.removeEventListener('mousedown',_popOff,true); _popOff=null; }
  _popAnchor=null;
}
function openPop(anchor, build){
  closePop();
  var el=document.createElement('div');
  el.className='pop';
  document.body.appendChild(el);
  build(el);
  var r=anchor.getBoundingClientRect();
  var w=el.offsetWidth, h=el.offsetHeight;
  var left=Math.max(8, Math.min(r.left, window.innerWidth-w-8));
  var top=r.bottom+6;
  if(top+h>window.innerHeight-8) top=Math.max(8, r.top-h-6);
  el.style.left=left+'px'; el.style.top=top+'px';
  _pop=el; _popAnchor=anchor;
  _popOff=function(ev){
    if(!_pop) return;
    if(_pop.contains(ev.target)) return;
    // 点的是「触发它的那个按钮」：不在这里关，交给按钮的 onclick 去 toggle，
    // 否则永远是「一关就又被点开」，用户会觉得弹层收不起来。
    if(_popAnchor && _popAnchor.contains(ev.target)) return;
    closePop();
  };
  setTimeout(function(){ document.addEventListener('mousedown',_popOff,true); },0);
  return el;
}
// 常用色：白（默认）、暖黄、粉、紫、蓝、青、绿、橙、金、灰
var NICK_COLORS=['#ffffff','#ffd166','#ff8fa3','#c58cff','#7fb3ff',
                 '#5ad2c8','#5ec97b','#ff9f43','#e0c060','#9aa4b2'];
function meMember(){
  var ms=(st&&st.members)||[];
  for(var i=0;i<ms.length;i++){ if(ms[i].cid===cid) return ms[i]; }
  return null;
}
// 聊天里昵称的字色：点色块弹一块小色板，选完立刻存（默认白）
function WR_nickColor(){
  if(!joined){ hint('先加入房间'); return; }
  if(_pop){ closePop(); return; }        // 已经开着 → 再点一次收起
  var btn=document.querySelector('#peers .pacts [data-act="color"]');
  var me=meMember();
  var cur=(me&&me.nick_color)||'#ffffff';
  openPop(btn||document.body, function(box){
    var html='<div class="popttl">聊天里的昵称颜色</div><div class="swrow">';
    for(var i=0;i<NICK_COLORS.length;i++){
      var c=NICK_COLORS[i];
      html+='<button class="sw2'+(c===cur?' on':'')+'" data-c="'+c+'"'
          + ' style="background:'+c+'" title="'+c+'"></button>';
    }
    html+='</div><div class="popfoot">'
        + '<button class="pbtn" data-custom="1">自定义…</button></div>';
    box.innerHTML=html;
    box.addEventListener('click', function(ev){
      var t=ev.target;
      if(t.getAttribute('data-custom')){
        nativeColor(cur);
        return;
      }
      var c=t.getAttribute('data-c');
      if(c){ closePop(); if(c!==cur) nickColorSave(c); }
    });
  });
}
window.WR_nickColor=WR_nickColor;
// 自定义颜色：这里才用原生取色器。showPicker() 是 Chrome 99+ 的专用接口，
// 比 click() 稳（不受元素在不在视口里影响），失败再退回 click()。
function nativeColor(cur){
  var inp=document.createElement('input');
  inp.type='color';
  inp.value=cur;
  inp.style.cssText='position:fixed;left:0;top:0;width:1px;height:1px;'
                   +'opacity:0;pointer-events:none';
  document.body.appendChild(inp);
  var done=false;
  inp.addEventListener('change', function(){
    done=true;
    var c=String(inp.value||'').toLowerCase();
    try{ inp.remove(); }catch(e){}
    if(/^#[0-9a-f]{6}$/.test(c) && c!==cur) nickColorSave(c);
  });
  // 取消选色：Chrome 会发 cancel，用它收拾临时元素。
  // 不用定时器——用户要是开着取色器想了半分钟，定时器一到元素就没了，选完也不生效。
  inp.addEventListener('cancel', function(){ try{ inp.remove(); }catch(e){} });
  try{ if(inp.showPicker) inp.showPicker(); else inp.click(); }
  catch(e){ try{ inp.click(); }catch(_e){ hint('这个浏览器不让调取色器，用上面的预设色吧'); } }
}
function nickColorSave(c){
  fetch('/api/profile?k='+encodeURIComponent(W.k),{
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({vid:VID,nick_color:c,vkey:VKEY})
  }).then(function(r){return r.json();}).then(function(j){
    if(j&&j.ok) hint('聊天里的昵称颜色改好了');
    else hint((j&&j.msg)||'颜色没存上');
  }).catch(function(){ hint('网络断了，颜色可能没存上'); });
}
// 麦克风 / 扬声器开没开：只报「开」「关」两个布尔值。
// 别人不需要知道你把音量拖到多少，而且服务端只在状态真变了才广播。
var vAvLast='';
function vReportAv(){
  if(!vOn||!cid) return;
  var mic=vMicLevel>0, spk=vMixLevel>0;
  var key=(mic?'1':'0')+(spk?'1':'0');
  if(key===vAvLast) return;
  vAvLast=key;
  try{
    fetch('/watch/'+W.rid+'/voice?k='+encodeURIComponent(W.k),{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({c:cid,op:'av',mic:mic,spk:spk,s:memberSec})
    }).catch(function(){});
  }catch(e){}
}
// 换头像：选图 → canvas 居中裁成正方形 → 128×128 jpeg（约 10KB）→ 上传。
// 在浏览器里压好再传，服务端就不用装任何图像处理库。
function WR_avatarPick(){  if(!VID){ hint('这个浏览器存不下身份（可能禁了 localStorage），换一个试试'); return; }
  if(!joined){ hint('先加入房间'); return; }
  var inp=document.createElement('input');
  inp.type='file';
  inp.accept='image/*';
  inp.onchange=function(){
    var f=inp.files&&inp.files[0];
    if(f) cropAvatar(f);
  };
  inp.click();
}
window.WR_avatarPick=WR_avatarPick;
function cropAvatar(file){
  if(file.size>8*1024*1024){ hint('原图太大了，8MB 以内'); return; }
  var url=URL.createObjectURL(file);
  var img=new Image();
  img.onload=function(){
    try{
      var s=Math.min(img.width||0,img.height||0);
      if(!s){ hint('这张图尺寸读不出来，换一张'); URL.revokeObjectURL(url); return; }
      var c=document.createElement('canvas');
      c.width=c.height=128;
      var g=c.getContext('2d');
      g.drawImage(img,(img.width-s)/2,(img.height-s)/2,s,s,0,0,128,128);
      c.toBlob(function(b){
        URL.revokeObjectURL(url);
        if(!b){ hint('这张图转不成 JPEG，换一张'); return; }
        uploadAvatar(b);
      },'image/jpeg',0.86);
    }catch(e){
      URL.revokeObjectURL(url);
      hint('这张图处理不了，换一张');
    }
  };
  img.onerror=function(){ URL.revokeObjectURL(url); hint('这张图读不出来，换一张'); };
  img.src=url;
}
function uploadAvatar(blob){
  hint('正在上传头像…');
  var hdrs={'Content-Type':'image/jpeg','X-Vid':VID,'X-Vkey':VKEY};
  // 房主上传的是「站长头像」：存服务端一份，换浏览器/清缓存都还在
  if(isHost && hkey()) hdrs['X-Owner']=hkey();
  fetch('/avatar?k='+encodeURIComponent(W.k),{
    method:'POST',
    headers:hdrs,
    body:blob
  }).then(function(r){return r.json();}).then(function(j){
    if(j&&j.ok) hint(j.owner?'站长头像换好了（以后都记着）':'头像换好了');
    else hint((j&&j.msg)||'头像没换成功');
  }).catch(function(){ hint('网络断了，头像没传上去'); });
}
// 左侧「视频信息」面板：分辨率/编码/码率/帧率/声道/时长，
// 全部是观众实际看到的（转码后）数字
function renderInfo(nfo){
  var box=$('minfobox');
  if(!box||!nfo) return;
  var rows=[];
  if(nfo.w&&nfo.h) rows.push(['分辨率', nfo.w+'×'+nfo.h]);
  if(nfo.fps) rows.push(['帧率', (+nfo.fps)+' fps']);
  if(nfo.color) rows.push(['色彩', nfo.color]);
  if(nfo.br) rows.push(['码率', nfo.br+' Mbps']);
  if(nfo.codec) rows.push(['编码', nfo.codec]);
  if(nfo.ch) rows.push(['声道', nfo.ch]);
  if(nfo.dur) rows.push(['时长', fmt(nfo.dur)]);
  if(W.trk){
    if(W.trk.audio) rows.push(['音轨', W.trk.audio]);
    if(W.trk.sub) rows.push(['字幕', W.trk.sub]);
  }
  box.innerHTML = rows.map(function(r){
    return '<div class="krow"><span class="k">'+r[0]+'</span><span>'+r[1]+'</span></div>';
  }).join('');
}
function endRoom(msg,title){
  ended=true;
  if(cdInt){ cdStop(); }
  if(st) st.playing=false;          // 倒计时结束时就不该再 play()
  closeSync();
  if(hls){ try{hls.destroy();}catch(e){} }
  try{v.pause();}catch(e){}
  var g=$('gate');
  if(g){
    g.style.display='flex';
    g.innerHTML='<div style="font-size:16px;color:var(--text)">'+escHtml(title||'房间已结束')+'</div>'
      +'<div class="sub" style="margin:0">'+escHtml(msg||'')+'</div>';
  }
  render();
}
function initTrack(){
  var tr=$('track');
  if(!tr) return;
  function at(e){
    var r=tr.getBoundingClientRect();
    var p=(e.clientX-r.left)/Math.max(1,r.width);
    p=Math.min(1,Math.max(0,p));
    var dur=st&&st.duration?st.duration:(isFinite(v.duration)?v.duration:0)||0;
    dragT=p*dur;                       // 绝对位置（进度条画的是整片）
    var t=W.hls?Math.floor(dragT/SEG)*SEG:dragT;
    try{ v.currentTime=toLocal(t); }catch(err){}
    render();
  }
  tr.addEventListener('pointerdown',function(e){
    if(!isHost){ hint('进度由房主控制'); return; }
    if(!st||ended) return;
    drag=true;
    try{ tr.setPointerCapture(e.pointerId); }catch(err){}
    at(e);
  });
  tr.addEventListener('pointermove',function(e){ if(drag) at(e); });
  tr.addEventListener('pointerup',function(){
    if(!drag) return;
    drag=false;
    ctl({op:'seek',t:dragT});
  });
  tr.addEventListener('pointercancel',function(){ drag=false; });
}
async function join(){
  var body={h:hkey()};
  if(!hkey()) body.name=await nick();
  if(VID) body.vid=VID;            // 有身份就带上：昵称/头像从服务端资料取
  // 刷新页面会重新 join：带上这一页原来的 cid，服务端认出来就是同一个人，
  // 不会在「在线人数」里多算一个（以前刷三次就变成 3 人）
  try{
    var old=sessionStorage.getItem('fs_cid_'+W.rid);
    if(old) body.c=old;
  }catch(e){}
  var r=await fetch('/watch/'+W.rid+'/join?k='+encodeURIComponent(W.k),{
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify(body)
  });
  var d={};
  try{ d=await r.json(); }
  catch(e){
    // 房间结束/口令失效走的是 HTML 错误页，r.json() 会抛
    // "Unexpected token '<'"。这里换成一句人话。
    throw new Error(r.status===404?'房间已经结束了'
      :(r.status===403?'这条链接已失效，找分享者要新的':'加入失败（HTTP '+r.status+'）'));
  }
  if(!d.ok) throw new Error(d.msg||'房间已结束');
  cid=d.cid; isHost=!!d.host; joined=true; memberSec=d.sec||'';
  myName=d.name||'';
  try{ sessionStorage.setItem('fs_cid_'+W.rid,cid); }catch(e){}
  $('gate').style.display='none';
  var wb=$('wbox'); if(wb) wb.classList.remove('prejoin');
  if(d.state) onState(d.state,true);
  render();
  startSync();
}
// 状态同步：优先 SSE（一条长连接，服务端有变化就推），连不上再退回长轮询。
// 长轮询每轮都要重新建一次请求，观众端延迟 0.3~1 秒；SSE 能压到 0.2 秒以内。
function startSync(){
  if(syncStarted||ended) return;
  syncStarted=true;
  if(window.EventSource){
    try{
      es=new EventSource('/watch/'+W.rid+'/events?c='+encodeURIComponent(cid||'')
        +'&v='+lastVer+'&cv='+lastCv+'&k='+encodeURIComponent(W.k)
        +'&n='+encodeURIComponent(myName||'')+'&h='+encodeURIComponent(hkey()||'')
        +'&vid='+encodeURIComponent(VID||''));
    }catch(e){ es=null; }
  }
  if(!es){ loop(); return; }
  es.onopen=function(){ esOpened=true; esFails=0; };
  es.onmessage=function(ev){
    var d=null;
    try{ d=JSON.parse(ev.data); }catch(e){ return; }
    if(handlePayload(d)) closeSync();
  };
  es.onerror=function(){
    if(ended) return;
    // readyState=2（CLOSED）：服务端回了非 200 / 内容类型不对，或者房间已经关了。
    // 这时不要再让 EventSource 自己重连，直接退成长轮询。
    if(es&&es.readyState===2){ closeSync(); loop(); return; }
    // 一直连不上（代理不认 SSE）：两次失败就退
    esFails++;
    if(!esOpened&&esFails>=2){ closeSync(); loop(); return; }
    // 正常断线（服务端每 30 分钟主动收尾一次 / 网络抖一下）：自己重连，
    // **带上最新的 v/cv**。交给 EventSource 自动重连的话它用的是最初那条 URL，
    // v/cv 停在开局，服务端会把聊天消息从头再推一遍 —— 表现是聊天记录
    // 每隔半小时整段重复一次。
    closeSync();
    esRetryT=setTimeout(function(){
      esRetryT=null;
      startSync();
    },1200);
  };
}
function closeSync(){
  if(esRetryT){ clearTimeout(esRetryT); esRetryT=null; }
  if(es){ try{es.close();}catch(e){} es=null; }
  syncStarted=false;
}
// 一份状态/聊天增量怎么落地：长轮询和 SSE 共用这一段，免得两套逻辑各错各的。
// 返回 true 表示「这个房间到此为止了」。
function handlePayload(d){
  if(!d) return false;
  if(d.closed){ endRoom('房主结束了这个房间'); return true; }
  if(d.ok===false){ endRoom(d.msg||'链接已失效', '无法继续观看'); return true; }
  if(d.chat){ d.chat.forEach(renderChat); if(typeof d.cver==='number') lastCv=d.cver; }
  if(d.voice){ d.voice.forEach(function(m){ try{ vOnSignal(m); }catch(e){} }); }
  if(d.state){ onState(d.state); }
  return false;
}
async function loop(){
  while(!ended){
    try{
      var r=await fetch('/watch/'+W.rid+'/poll?c='+cid+'&v='+lastVer+'&cv='+lastCv
        +'&k='+encodeURIComponent(W.k)
        +'&n='+encodeURIComponent(myName||'')+'&h='+encodeURIComponent(hkey()||'')
        +'&vid='+encodeURIComponent(VID||''));
      var d=await r.json();
      if(handlePayload(d)) return;
    }catch(e){
      await sleep(1500);
    }
    await sleep(30);
  }
}
function enter(){
  if(entering||ended) return;
  entering=true;
  var b=$('join');
  if(b){ b.disabled=true; b.textContent='正在加入…'; }
  var w=$('wait'); if(w) w.textContent='正在连接…';
  initPlayer();
  v.play().catch(function(){});
  join().catch(function(e){
    if(w) w.textContent='加入失败：'+(e&&e.message?e.message:e);
    if(b){ b.disabled=false; b.textContent='重试'; }
    entering=false;
  });
}
v.addEventListener('click',function(){
  if(!joined) return;
  if(st&&st.playing&&v.paused) v.play().catch(function(){});
});
// 元数据就绪之前设 currentTime 会被播放器丢掉（HLS 尤其如此），
// 所以载入完成后必须再对齐一次，否则「加入房间」会停在片头。
v.addEventListener('loadedmetadata',function(){
  if(st) applyPlayback(st,true);
});
// 解不了的时候给个说人话的解释（Safari 碰上 hev1 的 HEVC 就是这种黑屏），
// 别让人一直对着黑屏点。
v.addEventListener('error',function(){
  var e=v.error;
  if(e&&e.code===4){
    hint('这台设备解不了这个视频的编码（HEVC/HDR 最常见）：换台设备，'
       + '或用目录里的「视频转码工具」转成 H.264 再看');
  }else{
    hint('视频加载失败，点一下画面重试；一直不行就换 Chrome 打开');
  }
});
setInterval(function(){
  if(!st||drag||v.seeking||ended) return;
  render();
  // 房间在播、这台却停着：补一次 play()。倒计时结束那一下画面常常还没就绪
  // （hls.js 首片没到、或者浏览器拦了自动播放），以前没有任何地方会再叫它，
  // 房主就一直停在暂停状态自己不知道，观众却在跟着服务端往下走。
  if(st.playing&&v.paused&&!cdInt&&v.readyState>=2
     &&Date.now()/1000-userPauseAt>2){
    v.play().catch(function(){});
  }
  // 房主是全屋的基准：他的画面绝不自动纠正——一纠正就是肉眼可见的倒退。
  // 反过来由他定期把真实播放头报上去（见下面的 tick），让观众照着对齐。
  if(isHost) return;
  if(Date.now()/1000 < (window.__localSkip||0)) return;   // 刚手动步进过：先让人看 5 秒
  if(cdInt||!st.playing||v.readyState<3) return;   // 倒计时中别去纠
  var exp=st.t+(Date.now()/1000-(st.lw||Date.now()/1000))*st.rate;
  var tgt=toLocal(exp);          // 本地播放头 = 绝对位置 - 这一路的起点
  var d=v.currentTime-tgt;
  // 误差大了直接 seek（会跳一下，但音画永远对齐）；只对 0.7~1.5 秒的小误差
  // 用 playbackRate 平滑追——超过 1.5 秒还靠变速追，MSE 下音轨重采样容易和画面
  // 越拉越开（音画不同步），而且追得久，不如跳一下干脆。
  if(d>1.5||d<-1.5){ try{ v.currentTime=tgt; }catch(e){} }
  else if(Math.abs(d)>0.7){ try{ v.playbackRate=st.rate*(d>0?0.97:1.03); }catch(e){} }
  else if(Math.abs(v.playbackRate-st.rate)>0.001){ try{ v.playbackRate=st.rate; }catch(e){} }
},1000);
// 房主每 8 秒汇报一次真实播放头：服务端锚点跟着他的画面走，观众才有准确参照
// （不吃这一口的话，房主一卡顿，服务端还以为大家该在更后面，观众就全飘了）
setInterval(function(){
  if(!isHost||!joined||ended||drag||!st||!st.playing) return;
  if(!v||v.paused||v.seeking||v.readyState<2) return;
  ctl({op:'tick', t:toAbs(v.currentTime)});
},8000);
// 全屏：铺满的是「画面 + 控制条」那一整块（#wbox），这样全屏里还能暂停、拖进度。
// 只给 <video> 全屏的话，自定义控制条会被挡在外面，看片时连暂停都按不到。
function fullToggle(){
  var d=document;
  var fe=d.fullscreenElement||d.webkitFullscreenElement||d.mozFullScreenElement;
  if(fe){
    (d.exitFullscreen||d.webkitExitFullscreen||d.mozCancelFullScreen||function(){}).call(d);
    return;
  }
  var box=$('wbox');
  if(!box) return;
  var rq=box.requestFullscreen||box.webkitRequestFullscreen||box.mozRequestFullScreen;
  if(rq){
    // 新版浏览器返回 Promise：不给全屏时是 reject，不是 throw，得单独兜住，
    // 否则控制台里会留一条吓人的未捕获异常
    try{
      var pr=rq.call(box);
      if(pr&&pr.catch) pr.catch(function(){ hint('浏览器拦了这次全屏，再点一次试试'); });
    }catch(e){ hint('这个浏览器不让全屏'); }
    return;
  }
  if(v.webkitEnterFullscreen){ v.webkitEnterFullscreen(); return; }   // iOS Safari：只能让播放器自己全屏
  hint('这个浏览器不支持全屏');
}
function fsLabel(){
  var b=$('fs');
  if(!b) return;
  b.textContent=(document.fullscreenElement||document.webkitFullscreenElement
                 ||document.mozFullScreenElement)?'缩小':'全屏';
}
document.addEventListener('fullscreenchange',fsLabel);
document.addEventListener('webkitfullscreenchange',fsLabel);
document.addEventListener('mozfullscreenchange',fsLabel);

// 全屏时控制条自动淡出：鼠标 2.5 秒不动就藏起来，一动就出来（暂停时保持可见）
var idleT=null;
function fsNow(){
  return !!(document.fullscreenElement||document.webkitFullscreenElement
            ||document.mozFullScreenElement);
}
function ctlShow(){
  var c=$('wctl'), b=$('wbox'), cc0=$('chatcard');
  if(c) c.classList.remove('hide');
  if(cc0) cc0.classList.remove('hide');
  if(b) b.classList.remove('idle');
  idleRestart(2500);
}
// 重新起一次「多久没动就淡出」的计时。chatFocus/发送完都要来一下：
// 以前按下回车只是把 .hide 摘掉，却没人重新排这个计时器，
// 于是「聊天」标题和「收起」按钮就永远挂在画面上了（用户反馈的那个）。
function idleRestart(ms){
  if(idleT) clearTimeout(idleT);
  idleT=setTimeout(hideBar,ms||2500);
}
function hideBar(){
  if(!joined) return;                  // 还没进房间就别藏，免得找不到「加入」
  if(st&&!st.playing) return;          // 暂停着就别藏，不然想按继续都找不到
  // 有提示正显示着（「正在定位…」「这段还没转好」）就先别藏：
  // 提示文字挂在控制条里，条一淡出等于把提示也藏了
  var hp=$('hint');
  if(hp&&hp.style.display!=='none'){
    idleT=setTimeout(hideBar,1500);
    return;
  }
  var c2=$('wctl'), bb=$('wbox'), cc=$('chatcard'), inp=$('chatin');
  // 正在打字：控制条照样淡出，鼠标也别藏（要能点发送）。聊天卡片整块进
  // 「隐身」态也没关系——输入栏靠 .typing 显形（CSS），标题和收起按钮跟着藏，
  // 画面更干净；占位一直留着，所以显形/隐身都不会顶动聊天记录。
  var typing=!!(inp&&document.activeElement===inp);
  if(c2) c2.classList.add('hide');
  if(cc&&fsNow()) cc.classList.add('hide');
  if(bb&&fsNow()&&!typing) bb.classList.add('idle');
}
// 全屏时聊天区贴住控制条上沿：控制条高度会随「提示/在线人数」变，
// 写死 bottom 会压住进度条，所以按实际高度算一次。
function placeChat(){
  var c=$('wctl'), cc=$('chatcard');
  if(!cc) return;
  // 进出全屏时聊天是两套顺序（非全屏新→旧、全屏旧→新），切换的一瞬间翻一次
  var _fs=fsNow();
  if(cc.__fs===undefined){ cc.__fs=_fs; }
  else if(cc.__fs!==_fs){ cc.__fs=_fs; flipChatOrder(); }
  if(!_fs){
    cc.style.bottom=''; cc.style.maxHeight=''; cc.__auto=0;
    fitFsChat();                     // 把全屏时加在记录区上的限高摘掉
    // 退出全屏要把「收起」复位，否则窗口模式里聊天还是缩着的
    if(cc.classList.contains('mini')){
      cc.classList.remove('mini');
      var b2=$('chatmin'); if(b2) b2.textContent='收起';
    }
    return;
  }
  // 全屏默认把输入栏收起来（占位照留）：画面干净，按回车随时叫出来。
  // 只加类不动布局——.nocode 在全屏里是 visibility:hidden，行高一直在。
  if(!cc.classList.contains('nocode')) cc.classList.add('nocode');
  // 手机（竖屏横屏都算）：聊天块往画面上一压就是半个屏，进全屏先收成
  // 「聊天」小按钮，想看再点开；电脑/平板够大就照常摆着
  if(Math.min(window.innerWidth,window.innerHeight)<640){
    if(!cc.__auto){
      cc.__auto=1;
      if(!cc.classList.contains('mini')) WR_chatmin();
    }
  }else if(cc.__auto){
    cc.__auto=0;
    if(cc.classList.contains('mini')) WR_chatmin();
  }
  var h=Math.round((c&&c.getBoundingClientRect().height)||0);
  // 和控制条留出空隙：贴太近时输入框下沿几乎顶在「暂停」上
  var b=h+24;
  // 高度必须设上限：消息一多，滚动条能一路拉满、直接压在画面上
  var mh=Math.max(140, Math.min(Math.round(window.innerHeight*0.42),
                                Math.round(window.innerHeight-b-24)));
  if(cc.__b!==b){ cc.style.bottom=b+'px'; cc.__b=b; }
  if(cc.__mh!==mh){ cc.style.maxHeight=mh+'px'; cc.__mh=mh; }
  fitFsChat();                       // 卡片高度定了，才知道记录区该露几行
}
window.addEventListener('resize',placeChat);
window.WR_placeChat=placeChat;
// 空格 暂停/继续，← / → 前进后退，F 全屏，回车 打字/发送；在输入框里打字时不拦
document.addEventListener('keydown',function(e){
  var t=e.target||{};
  var tag=(t.tagName||'').toUpperCase();
  if(tag==='INPUT'||tag==='TEXTAREA'||tag==='SELECT'||t.isContentEditable) return;
  if(e.altKey||e.ctrlKey||e.metaKey) return;
  // 回车：看片时按一下，光标就进聊天框、可以打字；打完在框里再按一次回车发送
  // （发送走输入框自己的 Enter；没打字就不发）
  if(e.key==='Enter'){
    if(!joined) return;              // 还没加入房间：别抢「加入一起看」的回车
    e.preventDefault();
    chatFocus();
    return;
  }
  if(e.key===' '||e.code==='Space'){
    e.preventDefault();
    if(joined&&!ended) toggle();
    return;
  }
  if(e.key==='ArrowLeft'){ e.preventDefault(); WR_step(-1); return; }
  if(e.key==='ArrowRight'){ e.preventDefault(); WR_step(1); return; }
  if(e.key==='f'||e.key==='F'){ e.preventDefault(); WR_full(); return; }
});
document.addEventListener('mousemove',ctlShow);
document.addEventListener('touchstart',function(){ ctlShow(); },{passive:true});
document.addEventListener('fullscreenchange',function(){ if(fsNow()) ctlShow(); placeChat(); });
document.addEventListener('webkitfullscreenchange',function(){ if(fsNow()) ctlShow(); placeChat(); });
window.WR_show=ctlShow;
window.WR_full=fullToggle;
window.WR_enter=enter;
window.WR_toggle=toggle;
window.WR_rename=renameMe;
window.WR_sync=syncNow;
window.addEventListener('pagehide',function(){
  if(!cid) return;
  try{ vLeave(); }catch(e){}
  try{
    navigator.sendBeacon('/watch/'+W.rid+'/leave?k='+encodeURIComponent(W.k),
      new Blob([JSON.stringify({c:cid,s:memberSec})],{type:'application/json'}));
  }catch(e){}
});
// 输入框失焦（点了画面、按 Esc、发送完）：退出 .typing 并重新排空闲计时，
// 全屏下很快就会把输入栏收回去。延迟 140ms 是给「点按钮」留的余地：
// mousedown 引起失焦、mouseup 才派 click，中间那一瞬不能先把这一行藏掉。
(function(){
  var inp=$('chatin');
  if(!inp) return;
  var offT=null;
  inp.addEventListener('blur',function(){
    if(offT) clearTimeout(offT);
    offT=setTimeout(function(){
      offT=null;
      var cc=$('chatcard');
      if(cc) cc.classList.remove('typing');
      idleRestart(1500);
    },140);
  });
  inp.addEventListener('focus',function(){
    if(offT){ clearTimeout(offT); offT=null; }
  });
})();
initTrack();

}
