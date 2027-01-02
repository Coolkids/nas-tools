// 离线界面原型。所有数值、对象和故障均为示例，刷新重置，无网络请求。
'use strict'
const $ = s => document.querySelector(s)
const glyphs = {
  movie:'M3 5h18v14H3z M3 10h18 M6 5l3 5 M12 5l3 5 M18 5l3 5',
  home:'M3 10l9-7 9 7v10h-6v-7H9v7H3z',
  search:'M17 10.5a6.5 6.5 0 1 1-13 0 6.5 6.5 0 1 1 13 0 M16 16l5 5',
  explore:'M22 12A10 10 0 1 1 2 12a10 10 0 1 1 20 0 M16 8l-2.5 5.5L8 16l2.5-5.5z',
  video:'M3 7h18v13H3z M6 3.5h12 M10 11l5 2.5-5 2.5z',
  download:'M12 3v12l5-5 M12 15l-5-5 M4 16v4h16v-4',
  folder:'M3 5h7l2 2h9v12H3z M3 10h18',
  tools:'M14 4a6 6 0 0 0-7 7L3 15a3 3 0 0 0 5 5l5-5a6 6 0 0 0 7-7l-4 4-5-5z',
  settings:'M9 3l-.6 2.4L6.6 6.5 4 6 2 10l2 1.6v1.3L2.2 15l2.3 3.6 2.3-.6 1.9 1 .8 2.5h5l.8-2.5 1.9-1 2.3.6 2.3-3.6-1.8-2.1v-1.3L22 10l-2-4-2.6.5-1.8-1.1L15 3z M15.3 12a3.3 3.3 0 1 1-6.6 0 3.3 3.3 0 1 1 6.6 0',
  tune:'M3 7h5m4 0h9M3 17h10m4 0h4M8 4v6h4V4zM13 14v6h4v-6z',
  clock:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 6.5V12l3.5 2',
  shield:'M12 2l8 3v6q0 7-8 11-8-4-8-11V5z M8.5 11.5l2.5 2.5 4.5-5',
  picture:'M10 20H3V4h18v7 M5 17l4-5 2 2 3-4 1 1 M20 16.5a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0 M19 19l3 3 M8 8h1',
  chip:'M5 5h14v14H5z M9 9h6v6H9z M9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3M19 9h3m-3 6h3',
  db:'M3.5 6c0-4.5 17-4.5 17 0s-17 4.5-17 0v12c0 4.5 17 4.5 17 0V6 M3.5 12c0 4.5 17 4.5 17 0',
  flask:'M9 3h6 M10 3v7l-6 9q-1 2 1 2h14q2 0 1-2l-6-9V3 M8 14h8',
  terminal:'M2.5 4.5h19v15h-19z M6 9l3 3-3 3 M12 15h5',
  moon:'M20.5 14.5A9 9 0 0 1 9.5 3.5a9 9 0 1 0 11 11z',
  bell:'M5 10a7 7 0 0 1 14 0v3l2 4H3l2-4z M10 20q2 2 4 0',
  person:'M16 8a4 4 0 1 1-8 0 4 4 0 1 1 8 0M4 20q0-6 8-6t8 6z',
  warning:'M10.3 4q1.7-3 3.4 0l8 14q1.2 2-1.4 2H3.7q-2.6 0-1.4-2z M12 9v4m0 3v.2',
  error:'M21.5 12a9.5 9.5 0 1 1-19 0 9.5 9.5 0 1 1 19 0 M12 7v6m0 3.5v.1',
  check:'M4 12l5 5 11-11', x:'M6 6l12 12M18 6L6 18',
  arrow:'M20 12H4m6-6-6 6 6 6', left:'M15 6l-6 6 6 6', right:'M9 6l6 6-6 6',
  down:'M6 9l6 6 6-6', menu:'M3 5h18M3 12h18M3 19h18',
  more:'M5 12h.1m6.9 0h.1m6.9 0h.1',
  graph:'M3 19h18M3 15l6-7 5 5 7-9',
  activity:'M2 12h5l4-9 4 18 3-9h4',
  layers:'M2 8l10-5 10 5-10 5zM2 12l10 5 10-5M2 16l10 5 10-5',
  refresh:'M20.5 10A8.6 8.6 0 0 0 5 7l-1 2M4 4v5h5 M3.5 14A8.6 8.6 0 0 0 19 17l1-2M20 20v-5h-5',
  history:'M3 5v5h5M4 9a8.8 8.8 0 1 1 .3 7M12 7v5l4 2',
  info:'M21.5 12a9.5 9.5 0 1 1-19 0 9.5 9.5 0 1 1 19 0M12 11v5m0-9v.2',
  bars:'M4 20V10h3v10zM11 20V4h3v16zM18 20v-7h3v7z',
  gauge:'M4 18a10 10 0 1 1 16 0H4zM12 14l5-6 M6 12h1 M12 6v1',
  pie:'M10 3a9 9 0 1 0 11 11H10z M14 2v8h8a9 9 0 0 0-8-8',
  book:'M5 3h14v18H5zM9 8h6M9 12h6M9 16h3',
  link:'M10 14l4-4M12 6l2-2a4 4 0 0 1 6 6l-3 3M12 18l-2 2a4 4 0 0 1-6-6l3-3'
}
const icon = (key,size=20) => `<svg aria-hidden="true" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="${key==='more'?4:1.85}" stroke-linecap="round" stroke-linejoin="round"><path d="${glyphs[key]}"/></svg>`
const action = (label, key, event, cls='') => `<button class="${cls}" data-act="${event}">${key?icon(key,18):''}${label}</button>`
const tool = (key,label,event,cls='') => `<button class="tool ${cls}" data-act="${event}" title="${label}" aria-label="${label}">${icon(key,22)}</button>`
const badge = (type, label) => `<span class="badge ${type}">${icon(type==='ok'?'check':type==='warn'?'warning':type==='err'?'error':'history',15)}${label}</span>`
const fmt = n => n.toLocaleString('en-US')
const groups=[['settings','系统'],['video','媒体'],['clock','服务'],['shield','安全'],['picture','媒体识别'],['chip','缓存','cache'],['db','数据库','database'],['flask','实验室']]
const mainGroups=[['home','概览'],['search','资源搜索'],['explore','探索'],['video','订阅'],['download','下载'],['folder','整理'],['tools','服务与工具'],['settings','设置','settings']]
const tabs=[['tune','基础设置','settings'],['link','MCP 管理'],['book','媒体识别记录'],['tune','自定义识别词'],['download','下载器'],['layers','下载设置'],['refresh','目录同步'],['search','索引器']]
const bottom=[mainGroups[0],...mainGroups.slice(2,5),['more','更多','settings']]
let page, selected, isDb, isAlert, isHistory, httpOnly=false, rule='全部', source='全部来源', period='1h', compactNav=false
let previous='valkey', at=0, toastTimer, disconnected=false
const clock = (s=0) => new Date((14*3600+30*60+at+s)*1000).toISOString().slice(11,19)
const navItem = ([key,label,url],active,tail='') => `<button class="navitem ${active?'current':''}" data-act="${url||'outside'}">${icon(key)}<span>${label}</span>${tail}</button>`
function shell(){
  const count=activeAlerts().length
  return `<header>
    ${tool('menu','打开导航','settings','hamburger')}
    <button class="brand" data-act="valkey"><b>${icon('movie',23)}</b><span>NAStool</span></button>
    <strong class="phone-title">NAStool</strong>
    <div class="search">${icon('search')}<span>搜索资源...</span>${icon('tune',18)}${action('搜索','','outside','primary')}</div>
    <div class="tools">
      ${tool('moon','切换主题','theme','theme')}${tool('bell','消息中心','outside')}
      <button data-act="alerts" title="告警中心" aria-label="告警中心，${count} 条活动告警" class="tool alarm ${isAlert?'on':''}">${icon('warning',23)}${count?`<b class="${activeAlerts().some(a=>a.error)?'':'amber'}">${count}</b>`:''}</button>
      ${tool('terminal','实时日志','log')}
      <button class="account" data-act="account" aria-label="账号"><b>${icon('person',20)}</b><span>账号</span>${icon('down',16)}</button>
    </div>
  </header>
  <aside>
    <div class="sidenav">${mainGroups.map((m,i)=>(i===2?'<hr>':'')+navItem(m,false,i>=2?icon('down',16):'')).join('')}
    ${isAlert?'':`<nav>${tabs.map((t,i)=>navItem(t,!i)).join('')}</nav>`}</div>
    ${action(compactNav?'展开菜单':'收起菜单',compactNav?'right':'left','collapse','collapse')}
  </aside>
  <footer>${bottom.map((b,i)=>navItem(b,i===4&&!isAlert)).join('')}</footer>`
}
function settings(){
  const metrics=['valkey','mongodb','offline','limited'].includes(page)
  const name=isDb?'数据库':'缓存', id=isDb?'database':'cache'
  const off=page==='offline'||(!isDb&&disconnected), limited=page==='limited'
  const status=off?badge('err','连接中断'):badge('ok','连接正常')
  return `<main class="settings">
    <h1>基础设置</h1>
    <div class="layout">
      <nav class="subnav">${groups.map(g=>navItem(g,g[2]===id)).join('')}</nav>
      <section class="editor">
        <div class="compact-back">${action('基础设置','arrow','settings')}${icon('right',15)}${name}</div>
        <div class="heading">
          <div class="service ${off?'err':'ok'}">${icon(isDb?'db':'chip',26)}</div>
          <div class="identity"><div><h2>${isDb?'MongoDB':'Valkey'}</h2>${status}</div>
          <span>${limited?'外部服务':'容器内置'} · ${isDb?'nastools · rs0':'127.0.0.1:6379 · DB 0'}</span></div>
          ${action(metrics?'刷新':'刷新统计','refresh','refresh','outline refresh')}
        </div>
        <div class="tabline"><div class="tabs">${action(`${name}管理`,'',id,metrics?'':'active')}${action('性能指标','',isDb?'mongodb':'valkey',metrics?'active':'')}</div>
          <span class="stamp"><span class="desktop-time">${off?'上次成功 14:27:30':metrics?`每 15 秒刷新 · ${clock()} 更新`:`统计于 ${clock()}`}</span><span class="phone-time">${off?'上次 14:27:30':clock()+' 更新'}</span></span>
        </div>
        ${metrics?performanceView(off,limited):isDb?dbOverview():cacheOverview(off)}
      </section>
    </div>
  </main>`
}

// 时序图只使用示意数据。纵坐标和悬停读数由同一数组生成。
const series = {
  commands:[0,2000,1248, [660,720,570,810,790,900,810,935,1020,740,700,680,965,850,1240,1460,1410,1750,1390,1350,1070,1150,1080,960,880,790,870,1000,915,1180,1040,1380,1480,1190,1250,1000,1150,910,980,960,1160,1250,1220,1590,1430,1410,1600,1248]],
  read:[0,200,136,[72,65,80,59,62,78,74,85,120,96,102,94,75,80,71,83,117,122,157,138,170,115,120,105,93,110,92,102,94,78,94,81,120,115,126,155,140,162,116,130,110,107,121,118,147,164,139,136]],
  write:[0,200,34,[18,20,15,21,18,29,23,18,36,28,23,19,24,20,24,38,32,45,36,56,42,39,30,24,27,34,24,38,26,31,32,20,26,27,24,28,39,44,65,48,46,38,44,30,27,41,29,34]],
  memory:[200,260,238.6,[212,212,211,216,216,215,220,221,223,225,221,220,222,226,224,225,230,231,234,232,232,234,236,237,237,236,235,237,235,236,237,238.6]],
  latency:[0,12,5.2,[3.1,4.2,3.3,4.8,5.2,4.2,8.4,6.3,4.4,4.7,4.3,5.9,5.2,6.1,4.9,4.4,4.9,5.2,6.8,5.1,5.3,5.1,4.3,5.4,4.5,4.1,6.2,5.4,6.2,4.8,4.6,5.2]]
}
const periods={'15m':900,'1h':3600,'6h':21600}
const colors={commands:'var(--blue)',read:'var(--blue)',write:'var(--teal)',memory:'var(--teal)',latency:'var(--purple)'}
function chart(keys,unit,small=false,off=false){
  const [min,max]=series[keys[0]], ticks=small?3:4
  const W=800,H=160, n=small?4:6
  const coords=keys.map(key=>{
    const [, ,last,path]=series[key]
    const values=path.map((v,i)=>period==='1h'||i===path.length-1?v:+(min+(v-min)*(.76+.17*Math.cos(i*(period==='6h'?2:3)))).toFixed(key==='memory'||key==='latency'?1:0))
    const points=values.map((v,i)=>[i*W/(values.length-1),H-(v-min)*H/(max-min)])
    if(off) points.splice(-Math.max(1,Math.round(150/periods[period]*values.length)))
    return {key,points,values,last}
  })
  const xlabels=Array.from({length:n+1},(_,i)=>`<span>${clock(-periods[period]*(1-i/n)).slice(0,5)}</span>`).join('')
  const ylabels=Array.from({length:ticks+1},(_,i)=>`<span>${fmt(max-(max-min)*i/ticks)}</span>`).join('')
  return `<div class="plot ${small?'small':''}" tabindex="0" role="img" aria-label="${keys.map(k=>series[k][2]+' '+unit).join('，')}，方向键浏览示例数据" data-chart="${keys.join(',')}" data-unit="${unit}" data-values='${JSON.stringify(coords.map(c=>c.values.slice(0,c.points.length)))}'>
    <div class="y-axis">${ylabels}</div>
    <div class="canvas"><svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true">
      ${Array.from({length:ticks+1},(_,i)=>`<path d="M0 ${i*H/ticks}h${W}" stroke="var(--grid)" stroke-dasharray="${i===ticks?'none':'4 4'}" vector-effect="non-scaling-stroke"/>`).join('')}
      ${coords.map(({key,points})=>{
        const line='M'+points.map(p=>p.join(',')).join(' L')
        return `<defs><linearGradient id="${key}" x2="0" y2="1"><stop stop-color="${colors[key]}" stop-opacity=".20"/><stop offset="1" stop-color="${colors[key]}" stop-opacity=".015"/></linearGradient></defs>
          <path d="${line} L${points.at(-1)[0]},${H} L0,${H}Z" fill="url(#${key})"/>
          <path d="${line}" vector-effect="non-scaling-stroke" fill="none" stroke="${colors[key]}" stroke-width="${small?2.2:2.5}" stroke-linejoin="round" stroke-linecap="round"/>`
      }).join('')}
    </svg>${coords.map(c=>`<i class="point" style="left:${c.points.at(-1)[0]/W*100}%;top:${c.points.at(-1)[1]/H*100}%;color:${colors[c.key]}"></i>`).join('')}
    <div class="x-axis">${xlabels}</div><div class="cursor" hidden><span></span></div></div>
  </div>`
}
const kpi = ([key,label,num,unit,sub,tone='blue'])=>`<article class="card kpi ${tone}"><div class="label">${icon(key,18)}${label}</div><strong>${num}${unit?`<small>${unit}</small>`:''}</strong><div class="note">${sub}</div></article>`
const stats = rows => rows.map(([label,value])=>`<div class="stat"><span>${label}</span><strong>${value}</strong></div>`).join('')
const alertStrip = (content,button='',event='alerts',tone='warn')=>`<div role="status" class="strip ${tone}">${icon(tone==='err'?'error':'info')}<span>${content}</span>${button?action(button,'',event):''}</div>`
function performanceView(off,limited){
  const cards=isDb?[
    ['gauge','连接延迟','1.26','ms','PING 往返耗时'],
    ['download','读取速率','136','次/秒','应用读命令','teal'],
    ['graph','写入速率','34','次/秒','应用写命令','purple'],
    ['db','整库物理占用',limited?'—':'3.84',limited?'':'GiB',limited?'缺少统计权限':'含数据与索引','orange']
  ]:[
    ['layers','应用缓存内存','186.40','MiB','估算 · 12,486 条'],
    ['chip','实例已用内存','238.60','MiB','未设置内存上限','teal'],
    ['pie','实例命中率','96.8','%','最近 5 分钟','purple'],
    ['gauge','连接延迟','0.84','ms','PING 往返耗时','orange']
  ]
  if(off) cards.forEach(c=>{ c[2]='—';c[3]='';c[4]='连接中断' })
  const heading=isDb?'应用读写速率':'实例命令吞吐量'
  return `${off?alertStrip('Valkey 无法连接，已保留中断前的趋势。','查看告警','alerts/vk','err'):limited?alertStrip('当前账号无法读取 dbStats，仍可查看应用读写与延迟。'):''}
    <div class="kpis">${cards.map(kpi).join('')}</div>
    <article class="card trend">
      <div class="row"><h3>${heading}</h3>
        <div class="seg">${['15m','1h','6h'].map((p,i)=>action(['15 分钟','1 小时','6 小时'][i],'','period-'+p,p===period?'active':'')).join('')}</div>
      </div>
      <div class="legend">${isDb?'<span>读取 <b>136</b> 次/秒</span><span>写入 <b>34</b> 次/秒</span>':`<span>命令 <b>${off?'—':'1,248'}</b> 次/秒</span>`}</div>
      ${chart(isDb?['read','write']:['commands'],'次/秒',false,off)}
    </article>
    <div class="pair">
      <article class="card secondary"><div class="row"><h3>${isDb?'命令耗时 P95':'实例内存趋势'}</h3><span>${off?'—':isDb?'5.2 ms':'238.60 MiB'}</span></div>
        ${chart([isDb?'latency':'memory'],isDb?'ms':'MiB',true,off)}
      </article>
      <article class="card secondary facts">
        ${isDb?`<div class="row"><h3>存储分布</h3><span>nastools</span></div>
        ${limited?'<p class="limited">暂时无法获取空间统计<br>请检查 dbStats 权限</p>':`<div class="bar"><i style="width:81.25%"></i></div>
          ${stats([['<i class="dot"></i>数据分配空间','3.12 GiB'],['<i class="dot teal"></i>索引占用','0.72 GiB'],['逻辑数据量','5.26 GiB']])}`}`:
        `<div class="row"><h3>实例统计</h3><span>Valkey</span></div>${stats([['客户端连接',off?'—':'18'],['内存峰值',off?'—':'264.20 MiB'],['近 5 分钟过期键',off?'—':'346'],['近 5 分钟淘汰键',off?'—':'0']])}`}
      </article>
    </div>
    <div class="footnote">${icon('info',16)}${isDb?'读写速率和耗时仅统计 NAStool 发往当前业务库的命令。':'应用缓存内存为当前命名空间的抽样估算，实例指标覆盖整个 Valkey。'}</div>`
}
const cacheData=[
  ['媒体识别与 AI',6840,'112.60',[
    ['TMDB 作品详情',2460,'48.20','7 天'],['TMDB 搜索结果',1840,'24.80','1 天'],
    ['TMDB 单集详情',1220,'20.60','7 天'],['标题 → TMDB ID',630,'9.80','30 天'],
    ['AI 解析',420,'6.10','7 天'],['TMDB 媒体识别',270,'3.10','7 天']]],
  ['图片与网页',1330,'36.20',[['Fanart 图片',410,'8.40','1 天'],['登录壁纸',1,'1.20','1 天'],['图片与网页请求',919,'26.60','1 天']]],
  ['媒体资料',2450,'18.50',[['TMDB API 请求',1860,'12.70','1 天'],['豆瓣详情',590,'5.80','1 天']]],
  ['资源搜索',824,'10.10',[['Torznab 搜索',824,'10.10','5 分钟']]],
  ['TMDB 榜单',980,'8.50',[['TMDB 热门电影',520,'4.50','12 小时'],['TMDB 趋势',460,'4.00','12 小时']]],
  ['系统与认证',62,'0.50',[['API 认证令牌',42,'0.40','4 小时'],['配置加载',20,'0.10','10 秒']]]
]
function cacheOverview(off){
  const partial=page==='partial'&&!off
  const cards=[['layers','应用缓存内存','186.40','MiB','按缓存条目估算'],['bars','有效条数','12,486','','当前命名空间','teal'],['folder','缓存分组','6','','全部分组','purple'],['clock','最近统计',clock(),'','今天','orange']]
  if(partial) cards[0]=['layers','已统计内存','138.20','MiB','部分数据 · 缺 1 项']
  if(off) cards[3][2]='14:27:30'
  return `${off?alertStrip('Valkey 无法连接，显示上次成功统计。','查看告警','alerts/vk','err'):partial?alertStrip('TMDB 作品详情未取得有效样本，合计仅包含已统计的缓存。','重新统计','cache'):''}
    <div class="kpis">${cards.map(kpi).join('')}</div>
    <article class="card distribution" ${partial?'hidden':''}>
      <div class="row"><h3>缓存内存分布</h3>${action('连接设置','settings','outside','link')}</div>
      <div class="bar">${cacheData.map((c,i)=>`<i style="width:${c[2]/186.4*100}%;background:var(--c${i})"></i>`).join('')}</div>
      <div class="parts">${cacheData.map((c,i)=>`<span><i class="dot" style="background:var(--c${i})"></i>${c[0]} <b>${(c[2]/186.4*100).toFixed(1)}%</b></span>`).join('')}</div>
    </article>
    <section class="cache-list"><div class="row"><h3>缓存明细</h3><label>${icon('search',18)}<input id="query" placeholder="搜索缓存名称" aria-label="搜索缓存名称"></label></div>
      ${cacheData.map(([label,count,mem,items],i)=>`<details class="card" ${!i?'open':''}>
        <summary><i class="dot" style="background:var(--c${i})"></i><strong>${label}</strong><span>${fmt(count)} 条</span><b>${partial&&!i?'已统计 64.40':'约 '+mem} MiB</b>${icon('down',17)}</summary>
        <div class="cache-row labels"><span>缓存类型</span><span>有效条数</span><span>内存估算</span><span>有效期</span><span>操作</span></div>
        ${items.map(row=>`<div class="cache-row"><strong>${row[0]}</strong><span>${fmt(row[1])}<em> 条</em></span><b>${partial&&row[0]==='TMDB 作品详情'?'— 未采到样本':row[2]+' MiB'}</b><span><em>有效期 </em>${row[3]}</span><div>${action('有效期设置','','outside','link')}${action('清理','','outside','danger')}</div></div>`).join('')}
      </details>`).join('')}<p hidden id="no-cache">暂无符合条件的缓存</p>
    </section>`
}
function dbOverview(){
  return `<div class="kpis">${[['layers','应用记录数','864,321','','上次精确统计'],['db','整库物理占用','3.84','GiB','含数据与索引','teal'],['folder','逻辑数据量','5.26','GiB','业务库数据','purple'],['clock','最近备份','02:00','','今天','orange']].map(kpi).join('')}</div>
  <article class="card secondary facts"><div class="row"><h3>数据库管理</h3>${action('连接设置','settings','outside','link')}</div>${stats([['数据库名','nastools'],['副本集','rs0'],['服务端版本','9.0.9']])}
  <div class="row">${action('精确统计','graph','outside','link')}${action('备份与恢复','history','outside','link')}</div></article>`
}

// 同一时刻的活动告警和历史记录。#offline 切到独立的 Valkey 断连场景。
const alerts=[
  {id:'job',error:true,group:'下载器',name:'qBittorrent',title:'下载任务失败',number:1,first:'14:28:36',last:'14:28:36',manual:true,
    code:'DOWNLOAD_FAILED',reason:'任务 #8241 写入文件失败，下载已停止。',advice:'检查下载目录的剩余空间和写入权限。确认任务已恢复或已取消后，手动清除这条告警。',target:'正在下载'},
  {id:'nfo',error:true,group:'媒体刮削',name:'剧集 #321 · S02E05',title:'剧集 NFO 保存失败',number:1,first:'14:27:51',last:'14:27:51',manual:true,
    code:'NFO_WRITE_FAILED',facts:[['失败环节','元数据写入 · 权限不足']],reason:'视频转移已完成，但本集的 NFO 文件未写入。',advice:'检查剧集目录的写入权限，重新刮削这一集。确认 NFO 已生成后，手动清除告警。',target:'转移历史'},
  {id:'tls',error:true,group:'外部服务',name:'Jellyfin · 媒体库',title:'TLS 证书校验失败',number:2,first:'14:23:41',last:'14:27:12',
    code:'HTTP_TLS_FAILED',http:'GET · TLS 握手失败',facts:[['操作','同步媒体库']],reason:'证书校验未通过，未收到 HTTP 响应。媒体库仍显示上次同步的内容。',advice:'检查服务器时间、证书有效期和域名。该连接下次成功读取媒体库后自动清除。',target:'媒体服务器'},
  {id:'conn',http:'GET · 连接被拒绝',error:true,group:'索引器',name:'Jackett · 站点 A',title:'索引器连接失败',number:6,first:'14:12:05',last:'14:26:18',
    code:'INDEXER_CONNECT_FAILED',reason:'连接被拒绝，该站点未返回搜索结果。',advice:'检查 Jackett 服务和网络连接。同一站点下次成功返回有效搜索响应后，告警会自动清除。',target:'索引器设置'},
  {id:'worker',error:true,group:'系统内部',name:'目录同步 · 任务 #607',title:'目录同步任务异常',number:1,first:'14:24:26',last:'14:24:26',manual:true,
    code:'SYNC_TASK_FAILED',facts:[['失败环节','文件扫描 · I/O 错误']],reason:'扫描媒体目录时读取失败，本次任务提前结束。',advice:'检查挂载状态和文件读取权限。核对本次未处理的文件后，手动清除告警。',target:'目录同步'},
  {id:'tmdb',group:'TMDB',name:'TMDB · 剧集详情',title:'TMDB 请求受限',number:7,first:'14:23:03',last:'14:29:58',
    code:'TMDB_RATE_LIMITED',http:'GET · HTTP 429',facts:[['服务端建议等待','60 秒']],reason:'剧集详情接口触发限流。7 次查询在重试后仍未取得有效响应。',advice:'按服务端提示等待，避免立即批量重试。同一配置的剧集详情接口再次返回有效数据后自动清除。',target:'媒体识别记录'},
  {id:'timeout',http:'POST · 连接超时',group:'下载器',name:'Transmission',title:'下载器连接超时',number:3,first:'14:18:42',last:'14:29:42',
    code:'DOWNLOADER_TIMEOUT',reason:'读取任务列表时，下载器未在限定时间内响应。',advice:'检查下载器的网络和运行状态。连续两次成功读取该下载器的状态后，告警会自动清除。',target:'下载器设置'},
  {id:'art',group:'图片资源',name:'剧集 #482 · 第 2 季',title:'季海报下载失败',number:3,first:'14:17:25',last:'14:25:17',
    code:'ARTWORK_FETCH_FAILED',http:'GET · HTTP 503',facts:[['资源','TMDB 图片服务 · 季海报']],reason:'图片服务暂时不可用。本季海报未下载，剧集资料和背景图已保存。',advice:'稍后重新刮削该季。系统确认同一季海报已成功下载并写入后自动清除。',target:'转移历史'},
  {id:'search',http:'GET · 响应超时',group:'索引器',name:'Prowlarr · 站点 B',title:'索引器搜索超时',number:4,first:'14:08:14',last:'14:22:10',
    code:'INDEXER_SEARCH_TIMEOUT',reason:'站点在 120 秒内未完成响应，本次检索已停止。',advice:'检查站点可用性和代理配置。同一站点下次成功返回有效搜索响应后，告警会自动清除。',target:'索引器设置'},
  {id:'mongo',error:true,group:'数据库',name:'MongoDB · nastools',title:'数据库无法连接',number:5,first:'13:46:00',last:'13:47:00',closed:'13:47:30',
    code:'MONGODB_UNREACHABLE',reason:'无法连接数据库，订阅和下载历史暂时不可用。',advice:'当前业务库已连续两次成功响应连接探测，系统已自动清除告警。',target:'性能指标',route:'mongodb'},
  {id:'cache',error:true,group:'缓存',name:'Valkey · DB 0',title:'缓存无法连接',number:3,first:'13:25:15',last:'13:25:45',closed:'13:26:15',
    code:'VALKEY_UNREACHABLE',reason:'无法连接 Valkey，缓存读写受到影响。',advice:'Valkey 已连续两次成功响应连接探测，系统已自动清除告警。',target:'性能指标',route:'valkey'},
  {id:'past',error:true,group:'下载器',name:'qBittorrent',title:'下载提交结果未知',number:1,first:'12:50:05',last:'12:50:05',manual:true,closed:'12:57:31',
    code:'SUBMISSION_UNKNOWN',reason:'提交任务后连接中断，无法确定下载器是否已接收任务。',advice:'请先在下载器核对任务。系统不会自动重复提交。',target:'正在下载'}
]
const sources=['全部来源','媒体刮削','图片资源','TMDB','外部服务','系统内部','索引器','下载器','缓存','数据库']
function activeAlerts(){ return alerts.filter(a=>!a.closed) }
function level(a){ return a.error?badge('err','错误'):badge('warn','警告') }
function resolution(a){ return a.closed?(a.manual?'手动清除':'自动恢复'):(a.manual?'需手动清除':'恢复后自动清除') }
function detail(a){
  const done=!!a.closed
  return `<section class="card detail">
    <div class="detail-top">${action('返回列表','arrow','back','back-list')}<h3>告警详情</h3>${done?badge(a.manual?'muted':'ok',resolution(a)):`<span class="state">${resolution(a)}</span>`}</div>
    <div class="detail-inner">
      <div class="title">${level(a)}<h2>${a.title}</h2></div>
      <p>${a.reason}</p>
      <div class="metadata">
        ${stats([['来源',a.group],['对象',a.name],...(a.facts||[]),...(a.http?[['外部请求',a.http]]:[]),['事件代码',`<code>${a.code}</code>`]])}
      </div>
      <div class="advice"><strong>${icon(done?'check':'info',17)}${done?'处理记录':'处理建议'}</strong><p>${done&&a.manual?'管理员已手动清除告警。清除操作不影响实际任务。':a.advice}</p></div>
      <h4>事件时间线</h4>
      <div class="timeline">
        ${done?`<div class="resolved"><time>${a.closed}</time>${a.manual?'管理员手动清除':'检测到恢复，已自动清除'}</div>`:''}
        ${a.number>1?`<div><time>${a.last}</time>最近发生，累计 ${a.number} 次</div>`:''}
        <div><time>${a.first}</time>首次发生${a.number===1?' · 共 1 次':''}</div>
      </div>
    </div>
    <div class="detail-actions">${action('关联日志','terminal','log','link')}${action(a.target,'',a.route||'outside','outline')}${a.manual&&!done?action('清除告警','',`clear-${a.id}`,'primary'):''}</div>
  </section>`
}
function alertView(){
  const root=isHistory?'history':'alerts'
  const all=alerts.filter(a=>isHistory?!!a.closed:!a.closed)
  if(isHistory) all.sort((a,b)=>b.closed.localeCompare(a.closed))
  const matches=all.filter(a=>(!httpOnly||a.http)&&(source==='全部来源'||a.group===source))
  const rows=matches.filter(a=>rule==='全部'||(rule==='错误')===!!a.error)
  const current=rows.find(a=>a.id===selected)||rows[0]
  return `<main class="alerts ${selected&&current?'drill':''}">
    <div class="alert-head"><div class="row"><div class="title">${action('','arrow','return','return')}<h1>告警中心</h1></div><div class="clock"><span>更新于 ${clock()}</span>${tool('refresh','刷新告警','refresh')}</div></div>
      <div class="tabline"><div class="tabs">${action(`活动告警 <b>${activeAlerts().length}</b>`,'','alerts',isHistory?'':'active')}${action('历史记录','history','history',isHistory?'active':'')}</div>
        <label class="http-filter"><input type="checkbox" id="http-only" ${httpOnly?'checked':''}><span>仅外部 HTTP</span></label>
      </div>
    </div>
    <div class="inbox">
    <section class="card records">
      <div class="filters">
        <div class="pills">${['全部','错误','警告'].map((l,i)=>action(`${l} <b>${i?matches.filter(a=>!!a.error===(i===1)).length:matches.length}</b>`,'',`rule-${l}`,rule===l?'active':'')).join('')}</div>
        <label class="source">${icon('tune',16)}<select id="source" aria-label="按来源筛选">${sources.map(s=>`<option ${s===source?'selected':''}>${s}</option>`).join('')}</select>${icon('down',14)}</label>
      </div>
      <div class="record-list">
        ${rows.map(a=>`<button class="record ${current===a?'chosen':''}" data-act="${root}/${a.id}">
          <span class="r-body">
            <span class="r-top">${level(a)}<strong>${a.title}</strong><time>${a.closed||a.last}</time></span>
            <span class="r-meta">${a.name}<b>·</b>${a.number} 次${a.http?`<small>${a.http.split(' · ')[1]}</small>`:''}</span>
            <span class="r-bottom ${a.closed&&!a.manual?'resolved':''}">${icon(a.closed?'check':a.manual?'person':'refresh',15)}${resolution(a)}</span>
          </span>${icon('right',18)}
        </button>`).join('')||`<div class="empty">${icon('shield',38)}<h3>${all.length?'暂无符合条件的告警':isHistory?'暂无历史记录':'当前没有活动告警'}</h3>${all.length?action('重置筛选','','reset','link'):''}</div>`}
      </div>
    </section>
    ${current?detail(current):''}
    </div></main>`
}
function showDialog(title,html,buttons){
  const dialog=$('#modal')
  dialog.innerHTML=`<div class="row"><h2 id="dialog-title">${title}</h2>${tool('x','关闭','close')}</div>${html}${buttons?`<div class="modal-actions">${buttons}</div>`:''}`
  if(!dialog.open)dialog.showModal()
}
function toast(msg){
  clearTimeout(toastTimer)
  $('#toast').textContent=msg
  toastTimer=setTimeout(()=>$('#toast').textContent='',2400)
}
function route(){
  const [slug,id,mode]=location.hash.slice(1).split('/')
  if(mode==='http')httpOnly=true
  const target=alerts.find(a=>a.id===id)
  if(target&&!target.http)httpOnly=false
  if(target&&source!==target.group)source='全部来源'
  if(target&&rule!==(target.error?'错误':'警告'))rule='全部'
  page=slug||'valkey'
  selected=id
  isDb=['database','mongodb','limited'].includes(page)
  isAlert=['alerts','history'].includes(page)
  isHistory=page==='history'
  if((page==='offline'||id==='vk')&&!alerts.some(a=>a.id==='vk'&&a.closed)){
    disconnected=true
    if(!alerts.some(a=>a.id==='vk')) alerts.unshift({...alerts.find(a=>a.id==='cache'),id:'vk',first:'14:27:45',last:'14:30:00',number:10,closed:null,route:'offline',advice:'检查 Valkey 服务和网络连接。连续两次探测成功后，系统会自动清除告警。'})
  }
  if(page==='offline'&&!disconnected)page='valkey'
  if(!isAlert)previous=page
  if(selected&&!alerts.some(a=>a.id===selected&&!!a.closed===isHistory))selected=undefined
  render()
  window.scrollTo(0,0)
  if(location.hash==='#alerts/job/confirm'&&selected==='job')handle('clear-job')
}
function render(){
  document.body.classList.toggle('mini',compactNav)
  $('#app').innerHTML=shell()+(isAlert?alertView():settings())
  const list=$('.record-list'), chosen=$('.record.chosen')
  if(list&&chosen&&list.scrollHeight>list.clientHeight){
    const shift=chosen.getBoundingClientRect().bottom-list.getBoundingClientRect().bottom
    if(shift>0)list.scrollTop=Math.ceil(shift)
  }
  document.title=`${isAlert?'告警中心':isDb?'MongoDB':'Valkey'} · NAStool 设计稿`
}
function navigate(next){
  if(next==='valkey'&&disconnected)next='offline'
  if(next==='partial'&&disconnected){toast('请先模拟连接恢复或重置示例');return}
  if(location.hash==='#'+next)route()
  else location.hash=next
}
function handle(event){
  const [key,arg]=event.split('-')
  const dialog=$('#modal')
  if(dialog.open)dialog.close()
  if(event==='close')return
  if(event==='theme')return document.body.classList.toggle('dark')
  if(event==='collapse'){ compactNav=!compactNav;return render() }
  if(event==='refresh'){ if(page!=='offline')at+=15;render();return toast('示例快照已刷新') }
  if(event==='outside')return toast('本次设计范围外，原功能保留')
  if(event==='log')return showDialog('实时日志',`<p>${isAlert?'按当前告警定位相关日志，过期时提示记录已轮转。':'此处打开原有实时日志窗口。'}</p>`,action('返回','','close','outline'))
  if(event==='settings')return showDialog('基础设置',`<div class="menu-list">${groups.map(g=>navItem(g,false,icon('right',16))).join('')}</div>`)
  if(event==='account')return showDialog('原型预览',`<div class="menu-list">${[['moon','切换主题','theme'],['chip','缓存管理','cache'],['graph','Valkey 性能指标','valkey'],['db','MongoDB 性能指标','mongodb'],['warning','告警中心','alerts'],['error','演示缓存断连','offline'],['layers','演示内存部分缺失','partial'],['shield','演示统计权限受限','limited'],['refresh','模拟可自愈故障恢复','recover'],['history','重置示例','restart']].map(t=>navItem(t,false,icon('right',16))).join('')}</div>`)
  if(event==='restart'){ history.replaceState(null,'','#valkey');return location.reload() }
  if(event==='recover'){
    for(const a of activeAlerts())if(!a.manual){
      a.closed=clock()
      a.advice=({art:'同一季海报已补写完成并通过校验。',tmdb:'本次剧集详情请求已返回有效数据，限流解除。',tls:'证书校验通过，已成功读取同一媒体库。',timeout:'下载器连续两次成功响应状态请求。',vk:'Valkey 连续两次连接探测成功。'})[a.id]||'已取得该对象的有效响应，系统已自动清除告警。'
      if(a.id==='vk')a.route='valkey'
    }
    disconnected=false; httpOnly=false;rule='全部';source='全部来源';previous='valkey'
    navigate('history');return toast('可自愈告警已转入历史记录')
  }
  if(event==='return')return navigate(previous)
  if(event==='offline'&&alerts.some(a=>a.id==='vk'&&a.closed)){
    alerts.splice(alerts.findIndex(a=>a.id==='vk'),1)
  }
  if(event==='back')return navigate(isHistory?'history':'alerts')
  if(key==='period'){period=arg;return render()}
  if(key==='clear')return showDialog('清除这条告警？',`<p>“${alerts.find(a=>a.id===arg).title}”将移入历史记录。${arg==='job'?'此操作只清除告警，不会删除或重新提交下载任务。':'清除后仍保留历史记录，不会重新执行任务或改动文件。'}</p>`,action('取消','','close','outline')+action('确认清除','',`confirm-${arg}`,'primary'))
  if(key==='confirm'){
    const a=activeAlerts().find(a=>a.id===arg&&a.manual)
    if(a){a.closed=clock();toast('已清除告警，可在历史记录中查看')}
    return navigate('alerts')
  }
  if(key==='http'){httpOnly=!httpOnly;return navigate(isHistory?'history':'alerts')}
  if(key==='rule'||key==='reset'||key==='source'){
    if(key==='reset')httpOnly=false
    if(key!=='source')rule=arg||'全部'
    if(key!=='rule')source=arg||'全部来源'
    return navigate(isHistory?'history':'alerts')
  }
  if(event==='alerts'||event==='history'||event==='alerts/vk'){httpOnly=false;rule='全部';source='全部来源'}
  navigate(event)
}
document.addEventListener('click',e=>{
  const b=e.target.closest('[data-act]')
  if(b)handle(b.dataset.act)
})
document.addEventListener('change',e=>{if(e.target.id==='source')handle('source-'+e.target.value);if(e.target.id==='http-only')handle('http')})
document.addEventListener('input',e=>{
  if(e.target.id!=='query')return
  const term=e.target.value.trim().toLowerCase()
  const groups=[...document.querySelectorAll('details')]
  groups.forEach((g,i)=>{
    g.hidden=!g.textContent.toLowerCase().includes(term)
    g.open=term?!g.hidden:!i
  })
  $('#no-cache').hidden=groups.some(g=>!g.hidden)
})
function readPlot(target,event){
  const [first,second]=JSON.parse(target.dataset.values)
  const cursor=target.querySelector('.cursor')
  const {width,left}=cursor.parentElement.getBoundingClientRect()
  const total=series[target.dataset.chart.split(',')[0]][3].length-1
  const idx=event.type==='keydown'?+(target.dataset.index??first.length-1)+(event.key==='ArrowLeft'?-1:1):Math.round((event.clientX-left)/width*total)
  const i=Math.max(0,Math.min(idx,first.length-1))
  target.dataset.index=i
  cursor.hidden=false
  cursor.style.left=(i/total*100)+'%'
  cursor.classList.toggle('flip',i/total>.5)
  cursor.firstChild.textContent=clock(-periods[period]*(1-i/total))+' · '+(second?`读 ${first[i]} / 写 ${second[i]}`:fmt(first[i]))+' '+target.dataset.unit
}
for(const type of ['pointermove','pointerdown','keydown','focusout','pointerout']){
  document.addEventListener(type,e=>{
    const plot=e.target.closest('.plot')
    if(!plot)return
    if(type==='pointerout'&&plot.contains(e.relatedTarget))return
    if(type==='focusout'||type==='pointerout'||e.key==='Escape')plot.querySelector('.cursor').hidden=true
    else if(type!=='keydown'||['ArrowLeft','ArrowRight'].includes(e.key))readPlot(plot,e)
  })
}
window.addEventListener('hashchange',route)
route()
